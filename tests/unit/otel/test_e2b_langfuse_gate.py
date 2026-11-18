"""e2b_sandbox must not install Langfuse's OTel provider while langfuse_tracing is off (R2/R14)."""

from __future__ import annotations

import pytest

FAKE_LANGFUSE_ENV = {
    "LANGFUSE_PUBLIC_KEY": "pk-lf-fake",
    "LANGFUSE_SECRET_KEY": "sk-lf-fake",
    "LANGFUSE_HOST": "http://127.0.0.1:9",
    "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
}

CHECK_PROVIDER = """
from opentelemetry import trace

import cuga.backend.tools_env.code_sandbox.e2b_sandbox as e2b

provider = trace.get_tracer_provider()
processors = getattr(getattr(provider, "_active_span_processor", None), "_span_processors", ())
names = [type(p).__name__ for p in processors]
print("PROVIDER", type(provider).__name__, names)
"""


@pytest.mark.unit
def test_setting_off_installs_no_langfuse_provider(run_python):
    code = (
        CHECK_PROVIDER
        + """
assert type(provider).__name__ == "ProxyTracerProvider", type(provider).__name__
assert "LangfuseSpanProcessor" not in names
assert isinstance(e2b._langfuse(), e2b._NoopLangfuse)
assert not hasattr(e2b.execute_code_in_e2b, "__wrapped__")
with e2b._langfuse().start_as_current_observation(as_type="span", name="x", input={}):
    e2b._langfuse().update_current_span(metadata={"k": 1}, output="o")
"""
    )
    run_python(code, env={**FAKE_LANGFUSE_ENV, "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "false"})


@pytest.mark.unit
def test_setting_on_uses_langfuse(run_python):
    # Control: the same check sees Langfuse's processor when tracing is on.
    code = (
        CHECK_PROVIDER
        + """
e2b._langfuse()
provider = trace.get_tracer_provider()
names = [type(p).__name__ for p in provider._active_span_processor._span_processors]
assert "LangfuseSpanProcessor" in names, names
"""
    )
    run_python(code, env={**FAKE_LANGFUSE_ENV, "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true"})


@pytest.mark.unit
def test_setting_on_passes_capture_input_through_unchanged(run_python):
    # capture_input=None (no argument in the original @observe) must reach langfuse.observe as
    # None so LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED still applies; False stays False.
    code = """
import langfuse

calls = {}

def fake_observe(*, as_type, capture_input):
    def decorate(func):
        calls[func.__qualname__] = {"as_type": as_type, "capture_input": capture_input}
        return func
    return decorate

langfuse.observe = fake_observe

import cuga.backend.tools_env.code_sandbox.e2b_sandbox  # noqa: F401

assert calls == {
    "E2BSandboxCache.get_or_create": {"as_type": "span", "capture_input": None},
    "execute_in_e2b_sandbox_lite": {"as_type": "span", "capture_input": None},
    "execute_code_in_e2b": {"as_type": "span", "capture_input": False},
}, calls
"""
    run_python(code, env={**FAKE_LANGFUSE_ENV, "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true"})


REAL_OBSERVE_CAPTURE = """
import os

from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import cuga.backend.tools_env.code_sandbox.e2b_sandbox as e2b

e2b._langfuse()  # installs Langfuse's global SDK provider
exporter = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

cache = e2b.E2BSandboxCache.__new__(e2b.E2BSandboxCache)
cache._sandboxes = {}
cache._lazy_cleanup = lambda thread_id: None
cache._create_sandbox = lambda thread_id: "sandbox"
assert cache.get_or_create("secret-thread-id") == "sandbox"

(span,) = [s for s in exporter.get_finished_spans() if s.name == "get_or_create"]
captured = "langfuse.observation.input" in span.attributes
print("CAPTURED", captured, flush=True)  # os._exit below skips the stdout flush
assert captured is EXPECT_CAPTURED, dict(span.attributes)
os._exit(0)  # skip the exit-time export retries to the fake Langfuse host
"""


@pytest.mark.unit
@pytest.mark.parametrize("io_capture, expect_captured", [("false", False), ("true", True)])
def test_setting_on_real_observe_honors_io_capture_env(run_python, io_capture, expect_captured):
    # SF1: with langfuse_tracing on, the real langfuse.observe must defer to
    # LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED for get_or_create (no forced capture_input=True).
    run_python(
        f"EXPECT_CAPTURED = {expect_captured}\n" + REAL_OBSERVE_CAPTURE,
        env={
            **FAKE_LANGFUSE_ENV,
            "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true",
            "LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED": io_capture,
        },
    )

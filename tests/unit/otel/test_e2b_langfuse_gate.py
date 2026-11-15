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

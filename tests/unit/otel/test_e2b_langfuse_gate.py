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

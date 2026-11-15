"""Content-capture policy: capture off/on, truncation, serialization, exception gating (R8/R12)."""

from __future__ import annotations

import pytest

from cuga.backend.observability.otel.content import (
    DEFAULT_MAX_CONTENT_LENGTH,
    TRUNCATION_MARKER,
    ContentPolicy,
    content_policy,
    content_value,
    error_type,
    exception_attributes,
    serialize,
    truncate,
)


class _ToolFailure(RuntimeError):
    pass


def _raise_secret() -> BaseException:
    try:
        raise _ToolFailure("secret prompt text")
    except _ToolFailure as exc:
        return exc


@pytest.mark.unit
def test_policy_defaults_to_off(make_settings):
    policy = content_policy(make_settings())
    assert policy == ContentPolicy(capture=False, max_length=DEFAULT_MAX_CONTENT_LENGTH)


@pytest.mark.unit
def test_policy_reads_setting_only(monkeypatch, make_settings):
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "true")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT", "true")
    assert content_policy(make_settings(capture=False)).capture is False
    assert content_policy(make_settings(capture=True, max_length=100)) == ContentPolicy(True, 100)


@pytest.mark.unit
@pytest.mark.parametrize("bad", [0, -5, "abc", None])
def test_policy_invalid_length_falls_back(bad, make_settings):
    assert content_policy(make_settings(max_length=bad)).max_length == DEFAULT_MAX_CONTENT_LENGTH


@pytest.mark.unit
def test_policy_missing_section_is_off():
    assert content_policy(object()) == ContentPolicy()


@pytest.mark.unit
def test_truncate_keeps_short_text_and_marks_long_text():
    assert truncate("short", max_length=10) == "short"
    cut = truncate("x" * 100, max_length=30)
    assert len(cut) == 30
    assert cut.endswith(TRUNCATION_MARKER)
    assert cut.startswith("x" * (30 - len(TRUNCATION_MARKER)))


@pytest.mark.unit
def test_serialize():
    assert serialize("plain") == "plain"
    assert serialize({"q": "héllo", "n": 1}) == '{"q": "héllo", "n": 1}'
    assert serialize({"obj": object}) == '{"obj": "' + str(object) + '"}'


@pytest.mark.unit
def test_content_value_off_returns_none():
    assert content_value({"prompt": "hi"}, policy=ContentPolicy(capture=False)) is None


@pytest.mark.unit
def test_content_value_on_serializes_and_truncates():
    policy = ContentPolicy(capture=True, max_length=20)
    assert content_value({"a": 1}, policy=policy) == '{"a": 1}'
    long_value = content_value("y" * 50, policy=policy)
    assert len(long_value) == 20 and long_value.endswith(TRUNCATION_MARKER)


@pytest.mark.unit
def test_error_type_names():
    assert error_type(ValueError("x")) == "ValueError"
    assert error_type(_ToolFailure("x")) == f"{__name__}._ToolFailure"


@pytest.mark.unit
def test_exception_capture_off_records_type_only():
    attributes = exception_attributes(_raise_secret(), policy=ContentPolicy(capture=False))
    assert attributes == {"exception.type": f"{__name__}._ToolFailure"}
    assert "secret prompt text" not in str(attributes)


@pytest.mark.unit
def test_exception_capture_on_records_message_and_truncated_stack():
    policy = ContentPolicy(capture=True, max_length=60)
    attributes = exception_attributes(_raise_secret(), policy=policy)
    assert attributes["exception.message"] == "secret prompt text"
    assert len(attributes["exception.stacktrace"]) == 60
    assert attributes["exception.stacktrace"].endswith(TRUNCATION_MARKER)

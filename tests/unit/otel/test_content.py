"""The content settings: ``capture_message_content`` and ``max_content_length``."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from loguru import logger

from cuga.backend.observability.otel.content import TRUNCATION_MARKER, ContentPolicy, content_policy, truncate

pytestmark = pytest.mark.unit


@pytest.fixture
def warnings():
    messages: list[str] = []
    handler = logger.add(lambda message: messages.append(message.record["message"]), level="WARNING")
    yield messages
    logger.remove(handler)


def _policy(**otel) -> ContentPolicy:
    return content_policy(SimpleNamespace(observability=SimpleNamespace(otel=SimpleNamespace(**otel))))


def test_defaults_are_off_and_unlimited(warnings):
    assert content_policy(SimpleNamespace()) == ContentPolicy(capture=False, max_length=0)
    assert not warnings


@pytest.mark.parametrize("value", [True, "true", "True", "1", 1, "on", "yes"])
def test_capture_on(value):
    assert _policy(capture_message_content=value).capture is True


@pytest.mark.parametrize("value", [False, "false", "0", 0, "off", "no", "", "ture"])
def test_capture_needs_a_clear_yes(value):
    assert _policy(capture_message_content=value).capture is False


@pytest.mark.parametrize(("value", "used"), [(0, 0), (256, 256), (257, 257), ("1000", 1000)])
def test_valid_lengths(warnings, value, used):
    assert _policy(max_content_length=value).max_length == used
    assert not warnings


@pytest.mark.parametrize(
    ("value", "used"), [(1, 256), (255, 256), (-1, 0), ("abc", 0), (300.5, 0), ("", 0), (True, 0)]
)
def test_other_lengths_give_one_warning(warnings, value, used):
    assert _policy(max_content_length=value).max_length == used
    (message,) = warnings
    assert "observability.otel.max_content_length" in message


@pytest.mark.parametrize(
    ("value", "as_json"), [("structured", False), ("json", True), (" JSON ", True), ("Structured", False)]
)
def test_the_format_of_content(warnings, value, as_json):
    assert _policy(content_format=value).as_json is as_json
    assert not warnings


@pytest.mark.parametrize("value", ["yaml", "", True])
def test_an_unknown_format_gives_a_warning_and_the_default(warnings, value):
    assert _policy(content_format=value).as_json is False
    (message,) = warnings
    assert "observability.otel.content_format" in message


def test_truncate_counts_the_marker():
    assert truncate("x" * 256, 256) == "x" * 256
    cut = truncate("x" * 257, 256)
    assert len(cut) == 256 and cut.endswith(TRUNCATION_MARKER)
    assert truncate("x" * 5000, 0) == "x" * 5000

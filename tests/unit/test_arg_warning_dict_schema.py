"""make_arg_warning_callable must accept a JSON-schema dict for args_schema.

Regression test for issue #1295: MCPAdapter tools carry args_schema as a plain
JSON-schema dict rather than a Pydantic BaseModel, which previously caused
  AttributeError: 'dict' object has no attribute 'model_fields'
in prepare_node.py during agent initialisation.
"""

from typing import Optional

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.arg_warning import (
    make_arg_warning_callable,
)

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ADD_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "a": {"title": "A", "type": "integer"},
        "b": {"title": "B", "type": "integer"},
    },
    "required": ["a", "b"],
}


def _sync_add(a: int, b: int) -> int:
    return a + b


async def _async_add(a: int, b: int) -> int:
    return a + b


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_dict_schema_does_not_raise():
    """make_arg_warning_callable must not raise when args_schema is a dict."""
    wrapped = make_arg_warning_callable(_sync_add, _ADD_SCHEMA, enable=True)
    assert wrapped is not _sync_add, "expected a wrapper, not the original callable"


@pytest.mark.asyncio
async def test_dict_schema_async_wrapper_forwards_correctly():
    """Async tool wrapped with a dict schema forwards kwargs and returns correctly."""
    wrapped = make_arg_warning_callable(_async_add, _ADD_SCHEMA, enable=True)
    result = await wrapped(a=2, b=3)
    assert result == 5


def test_dict_schema_sync_wrapper_forwards_correctly():
    """Sync tool wrapped with a dict schema forwards kwargs and returns correctly."""
    wrapped = make_arg_warning_callable(_sync_add, _ADD_SCHEMA, enable=True)
    result = wrapped(a=10, b=7)
    assert result == 17


def test_dict_schema_emits_warning_for_stringized_int():
    """Wrapper should log a warning when a stringized integer is passed.

    Uses a recording callable so the wrapper completes without TypeError, then
    asserts the Loguru warning via a temporary sink (warn_suspect_kwargs logs
    through Loguru, not stdlib logging, so caplog would miss it).
    """
    from loguru import logger

    # Recording callable: accepts any kwargs, never raises.
    received: list = []

    def _record(**kwargs):
        received.append(kwargs)

    wrapped = make_arg_warning_callable(_record, _ADD_SCHEMA, enable=True)

    captured: list = []
    sink_id = logger.add(lambda msg: captured.append(msg), level="WARNING")
    try:
        wrapped(a="2", b=3)
    finally:
        logger.remove(sink_id)

    assert received == [{"a": "2", "b": 3}], "wrapper must forward kwargs unchanged"
    assert any("stringized integer" in str(m) for m in captured), (
        "expected an [arg-warning] about a stringized integer in Loguru output"
    )


def test_dict_schema_no_warning_for_correct_args():
    """No warning is emitted for well-formed scalar arguments.

    Uses a temporary Loguru sink (see test_dict_schema_emits_warning_for_stringized_int
    for why caplog is not used here).
    """
    from loguru import logger

    wrapped = make_arg_warning_callable(_sync_add, _ADD_SCHEMA, enable=True)

    captured: list = []
    sink_id = logger.add(lambda msg: captured.append(msg), level="WARNING")
    try:
        wrapped(a=2, b=3)
    finally:
        logger.remove(sink_id)

    assert not any("[arg-warning]" in str(m) for m in captured)


def test_dict_schema_disabled_returns_original():
    """When enable=False the original callable is returned unchanged."""
    result = make_arg_warning_callable(_sync_add, _ADD_SCHEMA, enable=False)
    assert result is _sync_add


def test_none_schema_returns_original():
    """None schema (tool has no input schema) still returns original callable."""
    result = make_arg_warning_callable(_sync_add, None, enable=True)
    assert result is _sync_add


def test_empty_properties_dict_schema_does_not_raise():
    """An MCPAdapter tool with no properties in its schema must not crash."""
    schema: dict = {"type": "object", "properties": {}}
    wrapped = make_arg_warning_callable(_sync_add, schema, enable=True)
    result = wrapped(a=1, b=2)
    assert result == 3


def test_pydantic_model_schema_still_works():
    """Pydantic BaseModel path must be unaffected by the dict-schema fix."""
    from pydantic import BaseModel

    class AddInput(BaseModel):
        a: int
        b: int

    wrapped = make_arg_warning_callable(_sync_add, AddInput, enable=True)
    result = wrapped(a=4, b=5)
    assert result == 9

"""find_tools compact result (advanced_features.cuga_lite_find_tools_compact)."""

from __future__ import annotations

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import _render_find_tools_markdown
from cuga.config import settings

from .test_find_tools_schema_trim import _tool

SCHEMA = {
    "type": "object",
    "properties": {"invoice_id": {"type": "string"}, "note": {"type": "string"}},
    "required": ["invoice_id"],
}


@pytest.fixture
def compact():
    old = getattr(settings.advanced_features, "cuga_lite_find_tools_compact", False)
    settings.advanced_features.cuga_lite_find_tools_compact = True
    yield
    settings.advanced_features.cuga_lite_find_tools_compact = old


@pytest.mark.unit
def test_compact_keeps_name_description_and_parameter_names_only(compact):
    tool = _tool(
        name="acme_invoice_void",
        input=SCHEMA,
        output_schema={"type": "object", "properties": {"id": {"type": "integer"}}},
        params_doc="- `invoice_id`: str (required)",
        response_doc="Returns (on success) - Response Schema:\n{\"type\": \"object\"}",
    )
    md = _render_find_tools_markdown("void", [tool], {"acme_invoice_void": "Voids one invoice. " + "x" * 600})
    assert "## 1. `acme_invoice_void`" in md
    assert "**Parameters:** invoice_id (required), note (the full schema comes with the tool)" in md
    assert "Response Schema" not in md and "Input Schema" not in md and "Output Schema" not in md
    assert len(md.split("**Description:** ")[1].split("\n")[0]) == 400


@pytest.mark.unit
def test_off_by_default_the_result_is_unchanged():
    tool = _tool(name="acme_invoice_void", input=SCHEMA, params_doc="- `invoice_id`: str (required)")
    md = _render_find_tools_markdown("void", [tool], {"acme_invoice_void": "Voids one invoice."})
    assert "- `invoice_id`: str (required)" in md and "the full schema comes with the tool" not in md

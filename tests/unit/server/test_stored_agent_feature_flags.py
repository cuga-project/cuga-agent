"""Agent configs saved by older versions keep their per-agent ``advanced_features`` keys.

The global ``advanced_features.cuga_lite_max_steps`` setting moved to ``cuga_lite.max_steps``;
the per-agent key stored in the Manage agent config did not move and must still apply.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter
from cuga.backend.server.manage_routes.helpers import (
    extract_agent_feature_overrides,
    merge_feature_flags_defaults,
)
from cuga.config import settings

pytestmark = pytest.mark.unit

# A Manage agent config as an older version saved it.
STORED = {
    "advanced_features": {
        "enable_todos": True,
        "reflection_enabled": True,
        "enable_filesystem_tools": True,
        "shortlisting_tool_threshold": 12,
        "cuga_lite_max_steps": 9,
    }
}


def test_stored_per_agent_keys_still_apply(monkeypatch):
    monkeypatch.setattr(settings.cuga_lite, "max_steps", 70)
    assert extract_agent_feature_overrides(STORED) == {
        "enable_todos": True,
        "reflection_enabled": True,
        "shortlisting_tool_threshold": 12,
        "cuga_lite_max_steps": 9,
        "enable_filesystem_tools": True,
    }
    config = {"advanced_features": dict(STORED["advanced_features"])}
    merge_feature_flags_defaults(config)
    flags = config["feature_flags"]
    assert (flags["max_steps"], flags["shortlisting_tool_threshold"]) == (9, 12)
    assert flags["enable_todos"] and flags["reflection"] and flags["enable_filesystem_tools"]


def test_max_steps_falls_back_to_the_new_global_key(monkeypatch):
    monkeypatch.setattr(settings.cuga_lite, "max_steps", 33)
    assert extract_agent_feature_overrides({})["cuga_lite_max_steps"] is None
    config: dict = {}
    merge_feature_flags_defaults(config)
    assert config["feature_flags"]["max_steps"] == 33
    adapter = AgentGraphAdapter.__new__(AgentGraphAdapter)
    assert adapter.resolve_max_steps(SimpleNamespace(cuga_lite_max_steps=None), None) == 33
    assert adapter.resolve_max_steps(SimpleNamespace(cuga_lite_max_steps=9), None) == 9
    assert adapter.resolve_max_steps(SimpleNamespace(cuga_lite_max_steps=9), 4) == 4

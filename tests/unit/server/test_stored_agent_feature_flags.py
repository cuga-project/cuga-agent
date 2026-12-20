"""Agent configs saved by older versions keep their per-agent ``advanced_features`` keys."""

from __future__ import annotations

import pytest

from cuga.backend.server.manage_routes.helpers import merge_feature_flags_defaults
from cuga.config import settings


@pytest.mark.unit
def test_stored_per_agent_keys_still_apply(monkeypatch):
    monkeypatch.setattr(settings.cuga_lite, "max_steps", 33)
    # Globals differ from the shipped values (70, false), so both the stored and the fallback checks can fail.
    monkeypatch.setattr(settings.reflection, "enabled", True)
    stored = {
        "advanced_features": {
            "enable_todos": True,
            "reflection_enabled": False,
            "enable_filesystem_tools": True,
            "shortlisting_tool_threshold": 12,
            "cuga_lite_max_steps": 9,
        }
    }
    merge_feature_flags_defaults(stored)
    flags = stored["feature_flags"]
    assert (flags["max_steps"], flags["shortlisting_tool_threshold"]) == (9, 12)
    assert flags["enable_todos"] and flags["enable_filesystem_tools"] and flags["reflection"] is False
    # Without a stored key the new global key applies.
    empty: dict = {}
    merge_feature_flags_defaults(empty)
    assert (empty["feature_flags"]["max_steps"], empty["feature_flags"]["reflection"]) == (33, True)

"""Agent configs saved by older versions keep their per-agent ``advanced_features`` keys.

The global ``advanced_features.cuga_lite_max_steps`` setting moved to ``cuga_lite.max_steps``
and ``advanced_features.reflection_enabled`` moved to ``reflection.enabled``; the per-agent keys
stored in the Manage agent config did not move and must still apply.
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


@pytest.mark.parametrize("global_value", [True, False])
def test_reflection_falls_back_to_the_new_global_key(monkeypatch, global_value):
    monkeypatch.setattr(settings.reflection, "enabled", global_value)
    config: dict = {}
    merge_feature_flags_defaults(config)
    assert config["feature_flags"]["reflection"] is global_value
    # A stored per-agent flag still wins over the global setting.
    for key in ("reflection", "reflection_enabled"):
        stored = {"advanced_features": {key: not global_value}}
        merge_feature_flags_defaults(stored)
        assert stored["feature_flags"]["reflection"] is (not global_value)


@pytest.fixture
def _stored_config(monkeypatch):
    """Serve one stored agent config to ``_runtime_tools_flags``; the Manage execd toggle is off."""
    from unittest.mock import AsyncMock

    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import connection

    monkeypatch.setattr(connection, "is_enabled", lambda: False)

    def serve(config: dict) -> None:
        monkeypatch.setattr(
            "cuga.backend.server.config_store.load_config", AsyncMock(return_value=(config, 1))
        )

    return serve


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sandbox", "shell_backend", "stored", "expected"),
    [
        # The old per-agent enable_shell_tool = true means shell_backend = "sandbox".
        ("native", "none", True, True),
        ("opensandbox", "none", True, True),
        ("e2b", "none", True, False),  # follows execution.sandbox: no E2B shell backend
        # The stored flag off wins over an explicit backend.
        ("native", "local", False, False),
        # Without a stored flag the global execution.shell_backend decides.
        ("native", "sandbox", None, True),
        ("native", "none", None, False),
    ],
)
async def test_stored_enable_shell_tool_is_a_per_agent_shell_backend(
    monkeypatch, _stored_config, sandbox, shell_backend, stored, expected
):
    from cuga.backend.server import main

    monkeypatch.setattr(settings.execution, "sandbox", sandbox)
    monkeypatch.setattr(settings.execution, "shell_backend", shell_backend)
    adv = {"enable_filesystem_tools": False}
    if stored is not None:
        adv["enable_shell_tool"] = stored
    _stored_config({"advanced_features": adv})
    assert await main._runtime_tools_flags("cuga-default", use_draft=False) == (expected, False)


@pytest.mark.asyncio
async def test_explicit_filesystem_backend_does_not_turn_on_stored_off_filesystem_tools(
    monkeypatch, _stored_config
):
    from cuga.backend.server import main

    monkeypatch.setattr(settings.execution, "filesystem_backend", "host")
    _stored_config({"advanced_features": {"enable_filesystem_tools": False}})
    assert (await main._runtime_tools_flags("cuga-default", use_draft=False))[1] is False
    _stored_config({"advanced_features": {"enable_filesystem_tools": True}})
    assert (await main._runtime_tools_flags("cuga-default", use_draft=False))[1] is True

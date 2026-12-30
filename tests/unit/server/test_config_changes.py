"""Configuration fingerprint, stale-interrupt decision table and config-change notices (#774)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Literal, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from typing_extensions import TypedDict

from cuga.backend.server import main as main_mod
from cuga.backend.server.config_fingerprint import (
    ConfigDecision,
    ConfigFingerprint,
    agent_config_hash,
    classify_config_change,
    compute_fingerprint,
)

pytestmark = pytest.mark.unit

OLD = compute_fingerprint({"tools": [{"name": "search"}]})
NEW = compute_fingerprint({"tools": [{"name": "search"}, {"name": "browser"}]})


def _scope(fp: Optional[ConfigFingerprint], **extra) -> dict:
    scope = dict(extra)
    if fp is not None:
        scope["config_fingerprint"] = fp.to_scope_dict()
    return scope


def _with_runtime(fp: ConfigFingerprint, runtime_ver: str) -> ConfigFingerprint:
    return ConfigFingerprint(agent_hash=fp.agent_hash, runtime_ver=runtime_ver)


# --- decision table -------------------------------------------------------------------------

OLD_RUNTIME = _with_runtime(OLD, "0.0.1")
NEW_RUNTIME = _with_runtime(OLD, "9.9.9")


@pytest.mark.parametrize(
    "scope, current, pending, expected_version, decision",
    [
        (_scope(OLD), NEW, False, None, ConfigDecision.NOTICE),
        (_scope(OLD_RUNTIME), NEW_RUNTIME, False, None, ConfigDecision.NONE),
        (_scope(OLD), NEW, True, None, ConfigDecision.CANCEL_PENDING),
        (_scope(OLD_RUNTIME), NEW_RUNTIME, True, None, ConfigDecision.CANCEL_PENDING),
        (_scope(OLD), OLD, False, None, ConfigDecision.NONE),
        (_scope(OLD), OLD, True, None, ConfigDecision.NONE),
        # Checkpoints from before fingerprints fall back to the published version.
        ({"published_config_version": "3"}, NEW, False, "4", ConfigDecision.NONE),
        ({"published_config_version": "3"}, NEW, True, "4", ConfigDecision.CANCEL_PENDING),
        ({"published_config_version": "3"}, NEW, True, "3", ConfigDecision.NONE),
        # So does a graph built without a fingerprint.
        (_scope(OLD, published_config_version="3"), None, True, "4", ConfigDecision.CANCEL_PENDING),
    ],
    ids=[
        "completed-agent-changed",
        "completed-runtime-only",
        "pending-agent-changed",
        "pending-runtime-only",
        "completed-unchanged",
        "pending-unchanged",
        "completed-legacy",
        "pending-legacy-moved",
        "pending-legacy-same",
        "pending-graph-without-fingerprint",
    ],
)
def test_decision_table(scope, current, pending, expected_version, decision):
    assert classify_config_change(scope, current, pending, expected_version) is decision


# --- what changes the agent hash --------------------------------------------------------------


@pytest.mark.parametrize(
    "base, other, same",
    [
        (
            {"tools": [{"name": "search", "include": ["app1"]}]},
            {"tools": [{"name": "search", "include": ["app2"]}]},
            False,
        ),
        (
            {"updated_at": "2024-01-01", "tools": [{"name": "search", "created_at": "2024-01-01"}]},
            {"updated_at": "2025-12-31", "tools": [{"name": "search", "created_at": "2025-12-31"}]},
            True,
        ),
        # A bare credential never reaches the digest input: rotating it changes nothing.
        ({"llm": {"api_key": "sk-abc"}}, {"llm": {}}, True),  # pragma: allowlist secret
        ({"llm": {"api_key": "sk-xyz"}}, {"llm": {}}, True),  # pragma: allowlist secret
        # A secret reference is configuration: pointing at another secret changes the hash.
        (
            {"llm": {"api_key": "vault://prod/llm-key"}},
            {"llm": {"api_key": "vault://staging/llm-key"}},
            False,
        ),
        (
            {"llm": {"api_key": "env://PROD_OPENAI_KEY"}},  # pragma: allowlist secret
            {"llm": {"api_key": "env://STAGING_OPENAI_KEY"}},  # pragma: allowlist secret
            False,
        ),
        (
            {"llm": {"api_key": "db://openai-prod"}},  # pragma: allowlist secret
            {"llm": {"api_key": "db://openai-staging"}},  # pragma: allowlist secret
            False,
        ),
        ({"llm": {"api_key": "aws://prod/openai"}}, {"llm": {"api_key": "aws://staging/openai"}}, False),
        # Publish applies the config with the knowledge secret and without the export-only state.
        (
            {"knowledge": {"embedding_api_key": "sk-live", "enabled": True}},  # pragma: allowlist secret
            {
                "knowledge": {"embedding_api_key": "", "enabled": True},
                "knowledge_state": {"collection": "kb"},
            },
            True,
        ),
    ],
    ids=[
        "tool-include-list",
        "volatile-keys",
        "secret-value",
        "secret-value-rotated",
        "vault-ref",
        "env-ref",
        "db-ref",
        "aws-ref",
        "published-snapshot",
    ],
)
def test_agent_hash(base, other, same):
    assert (agent_config_hash(base) == agent_config_hash(other)) is same


async def test_applying_policies_leaves_the_config_hash_unchanged():
    """Publish applies policies before it stamps the fingerprint; normalization must not edit the config."""
    from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage

    class _Storage:
        def __init__(self):
            self.added = []

        async def add_policy(self, policy):
            self.added.append(policy)

    config = {
        "policies": {
            "enablePolicies": True,
            "policies": [
                {
                    "id": "tool_approval_1",
                    "name": "Approve writes",
                    "description": "Require approval",
                    "policy_type": "tool_approval",
                    "triggers": [],
                    "required_tools": ["filesystem_write_file"],
                }
            ],
        }
    }
    before = agent_config_hash(config)
    storage = _Storage()

    result = await apply_policies_data_to_storage(
        storage, config["policies"]["policies"], clear_existing=False
    )

    assert result["count"] == 1
    assert storage.added[0].required_tools == ["filesystem_write_file"]
    assert agent_config_hash(config) == before


# --- _cancel_pending_interrupt against a real LangGraph ------------------------------------


class _S(TypedDict, total=False):
    log: str
    hitl_action: Optional[str]


def _approval_graph(interrupt_after=None):
    """ask -> wait (dynamic interrupt) -> act: the shape of a tool-approval turn."""

    def ask(_s) -> Command[Literal["wait"]]:
        return Command(update={"log": "asked", "hitl_action": "approve?"}, goto="wait")

    def wait(_s) -> Command[Literal["act"]]:
        interrupt("approve?")
        return Command(update={"log": "approved"}, goto="act")

    def act(_s):
        return {"log": "acted"}

    builder = StateGraph(_S)
    builder.add_node("ask", ask)
    builder.add_node("wait", wait)
    builder.add_node("act", act)
    builder.add_edge(START, "ask")
    builder.add_edge("act", END)
    return builder.compile(checkpointer=MemorySaver(), interrupt_after=interrupt_after)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_after", [None, ["ask"]], ids=["dynamic", "static"])
async def test_cancel_pending_interrupt_clears_the_pause_and_keeps_history(interrupt_after):
    graph = _approval_graph(interrupt_after)
    config = {"configurable": {"thread_id": "t"}}
    await graph.ainvoke({"log": "start"}, config)
    assert (await graph.aget_state(config)).next == ("wait",)

    assert await main_mod._cancel_pending_interrupt(graph, "t") is True

    after = await graph.aget_state(config)
    assert after.next == ()
    assert after.values["log"] == "asked"  # history is untouched, and the cancelled action never ran
    assert after.values["hitl_action"] is None  # the stale approval request is gone


# --- event_stream: notices ------------------------------------------------------------------


def _event_stream_agent(graph, fingerprint):
    return SimpleNamespace(
        graph=graph,
        _checkpoint_config_version="4",
        _config_fingerprint=fingerprint,
        policy_system=None,
        enable_todos=None,
        reflection_enabled=None,
        shortlisting_tool_threshold=None,
        cuga_lite_max_steps=None,
        enable_filesystem_tools=None,
        special_instructions=None,
        chat=None,
    )


async def _run_event_stream(
    monkeypatch,
    run_agent,
    *,
    saved: dict,
    scope_seen: Optional[dict] = None,
    stored_config: Optional[dict] = None,
    store_error: Optional[Exception] = None,
    refreshed_agent=None,
    stored_version: str = "4",
    graph_seen: Optional[list] = None,
    referenced_configs: Optional[dict] = None,
    resume: bool = False,
):
    from cuga.backend.cuga_graph.utils.agent_loop import AgentLoopAnswer

    class _ImmediateLoop:
        def __init__(self, **_kwargs):
            if graph_seen is not None:
                graph_seen.append(_kwargs["graph"])

        def get_langfuse_trace_id(self):
            return None

        async def run_stream(self, **kwargs):
            if scope_seen is not None:
                scope_seen.update(kwargs["state"].service_scope)
            yield AgentLoopAnswer(end=True, answer="done", tools=[])

    async def fake_save(**kwargs):
        saved.update(kwargs)

    import cuga.backend.cuga_graph.utils.controller  # noqa: F401

    async def load_published_config(version, agent_id):
        if store_error:
            raise store_error
        if agent_id == "sales-east":
            return stored_config if stored_config is not None else {}, stored_version
        child = (referenced_configs or {}).get(agent_id)
        if isinstance(child, Exception):
            raise child
        return child, stored_version

    # The published config the turn lease re-reads: same version, same content as the graph's.
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_config",
        AsyncMock(side_effect=load_published_config),
    )
    if stored_config is not None:
        replacement = refreshed_agent or _event_stream_agent(
            run_agent.graph, compute_fingerprint(stored_config)
        )
        monkeypatch.setattr(main_mod, "_refresh_published_graph", AsyncMock(return_value=replacement))
    monkeypatch.setattr("cuga.backend.cuga_graph.utils.agent_loop.AgentLoop", _ImmediateLoop)
    monkeypatch.setattr(main_mod, "_assert_run_thread_access", AsyncMock())
    monkeypatch.setattr(main_mod, "_save_conversation_and_events_async", fake_save)
    monkeypatch.setattr(main_mod, "_knowledge_enabled_for_app_state", lambda _state: False)
    monkeypatch.setattr(main_mod, "_rehydrate_citation_ledger", AsyncMock())
    monkeypatch.setattr(main_mod, "_dispatch_slash_for_stream", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod.app_state, "agent_id", "cuga-default")
    monkeypatch.setattr(main_mod.app_state, "current_llm", "default-llm")
    monkeypatch.setattr(main_mod.app_state, "stop_events", {})
    monkeypatch.setattr(main_mod.app_state, "output_format", None)
    monkeypatch.setattr(main_mod.app_state, "knowledge_provider", None)
    return [
        chunk
        async for chunk in main_mod.event_stream(
            "hello",
            api_mode=True,
            thread_id="thread-1",
            agent=run_agent,
            agent_id="sales-east",
            current_llm=None,
            issued_thread_id="thread-1",
            resume=SimpleNamespace() if resume else None,
        )
    ]


def _completed_checkpoint(fp: Optional[ConfigFingerprint]):
    from cuga.backend.cuga_graph.state.agent_state import default_state

    state = default_state(page=None, observation=None, goal="")
    if fp is not None:
        state.service_scope["config_fingerprint"] = fp.to_scope_dict()
    return SimpleNamespace(values=state.model_dump(), next=())


@pytest.mark.asyncio
async def test_event_stream_emits_config_changed_after_thread_created_and_keeps_it_out_of_history(
    monkeypatch,
):
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=_completed_checkpoint(OLD))
    saved: dict = {}

    chunks = await _run_event_stream(monkeypatch, _event_stream_agent(graph, NEW), saved=saved)

    names = [chunk.split("\n", 1)[0] for chunk in chunks]
    assert names[:2] == ["event: thread_created", "event: config_changed"]
    payload = json.loads(chunks[1].split("data: ", 1)[1])
    assert payload == {"previous_agent_hash": OLD.short_hash(), "current_agent_hash": NEW.short_hash()}
    assert names[-1] == "event: Answer"
    assert {e["event_name"] for e in saved["events"]} == {"UserMessage", "Answer"}


# --- upgrade, end to end through event_stream ----------------------------------------------


async def test_pending_interrupt_from_before_an_upgrade_is_cancelled_with_a_notice(monkeypatch):
    from cuga.backend.cuga_graph.state.agent_state import default_state

    config = {"tools": [{"name": "search"}]}
    monkeypatch.setattr("cuga.backend.server.config_fingerprint.runtime_version", lambda: "0.3.0")
    before_upgrade = compute_fingerprint(config)
    monkeypatch.setattr("cuga.backend.server.config_fingerprint.runtime_version", lambda: "0.4.0")
    after_upgrade = compute_fingerprint(config)
    assert before_upgrade.agent_hash == after_upgrade.agent_hash  # only the runtime changed

    state = default_state(page=None, observation=None, goal="")
    state.service_scope["config_fingerprint"] = before_upgrade.to_scope_dict()
    values = state.model_dump()
    pending = {"next": ("WaitForResponse",)}

    async def aget_state(_config):
        return SimpleNamespace(values=values, next=pending["next"])

    async def aupdate_state(_config, _update, as_node=None):
        if as_node == "__end__":
            pending["next"] = ()

    graph = MagicMock()
    graph.aget_state = AsyncMock(side_effect=aget_state)
    graph.aupdate_state = AsyncMock(side_effect=aupdate_state)
    saved: dict = {}

    chunks = await _run_event_stream(
        monkeypatch, _event_stream_agent(graph, after_upgrade), saved=saved, scope_seen=(seen := {})
    )

    names = [chunk.split("\n", 1)[0] for chunk in chunks]
    assert names[:2] == ["event: thread_created", "event: pending_cancelled"]
    assert json.loads(chunks[1].split("data: ", 1)[1]) == {"reason": "config_changed"}
    assert "event: config_changed" not in names  # the agent did not change, only the runtime
    assert names[-1] == "event: Answer"  # the new request then runs on the cancelled thread
    assert graph.aupdate_state.await_count == 2  # the stale approval was cleared, then dropped
    assert pending["next"] == ()
    assert seen["config_fingerprint"] == after_upgrade.to_scope_dict()
    assert {e["event_name"] for e in saved["events"]} == {"UserMessage", "Answer"}


# --- in-place policy updates at an unchanged published version ----------------------------


async def test_same_version_policy_rewrite_cancels_a_pending_approval(monkeypatch):
    """A tool-guard sync rewrites the published config in place; the graph is not rebuilt."""
    from cuga.backend.cuga_graph.state.agent_state import default_state

    built_from = {"policies": {"policies": [{"id": "p1", "tool_guards": {"delete": {"code": "v1"}}}]}}
    rewritten = {"policies": {"policies": [{"id": "p1", "tool_guards": {"delete": {"code": "v2"}}}]}}
    at_build = compute_fingerprint(built_from)
    assert at_build.agent_hash != compute_fingerprint(rewritten).agent_hash

    state = default_state(page=None, observation=None, goal="")
    state.service_scope["config_fingerprint"] = at_build.to_scope_dict()
    values = state.model_dump()
    pending = {"next": ("WaitForResponse",)}

    async def aget_state(_config):
        return SimpleNamespace(values=values, next=pending["next"])

    async def aupdate_state(_config, _update, as_node=None):
        if as_node == "__end__":
            pending["next"] = ()

    graph = MagicMock()
    graph.aget_state = AsyncMock(side_effect=aget_state)
    graph.aupdate_state = AsyncMock(side_effect=aupdate_state)
    run_agent = _event_stream_agent(graph, at_build)  # the graph still carries the build-time hash
    rebuilt_graph = MagicMock()
    rebuilt_graph.aget_state = AsyncMock(return_value=_completed_checkpoint(at_build))
    seen = []

    chunks = await _run_event_stream(
        monkeypatch,
        run_agent,
        saved={},
        stored_config=rewritten,
        refreshed_agent=_event_stream_agent(rebuilt_graph, compute_fingerprint(rewritten)),
        graph_seen=seen,
    )

    names = [chunk.split("\n", 1)[0] for chunk in chunks]
    assert "event: pending_cancelled" in names
    assert pending["next"] == ()
    # The old graph retains its build identity; a replacement graph handles the new message.
    assert run_agent._config_fingerprint.agent_hash == at_build.agent_hash
    assert seen == [rebuilt_graph]
    main_mod._refresh_published_graph.assert_awaited_once()


@pytest.mark.parametrize("stored_version", ["4", "5"], ids=["same-version-rewrite", "remote-publish"])
async def test_changed_published_config_rebuilds_the_graph_and_is_announced(monkeypatch, stored_version):
    """Another replica published, or a sync rewrote the config in place: rebuild, then notify."""
    built_from = {"tools": [{"name": "old"}]}
    rewritten = {"tools": [{"name": "new"}]}
    at_build = compute_fingerprint(built_from)
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=_completed_checkpoint(at_build))
    rebuilt_graph = MagicMock()
    rebuilt_graph.aget_state = AsyncMock(return_value=_completed_checkpoint(at_build))
    rebuilt = _event_stream_agent(rebuilt_graph, compute_fingerprint(rewritten))
    rebuilt._checkpoint_config_version = stored_version
    seen = []
    scope_seen = {}

    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, at_build),
        saved={},
        stored_config=rewritten,
        stored_version=stored_version,
        refreshed_agent=rebuilt,
        graph_seen=seen,
        scope_seen=scope_seen,
    )

    names = [chunk.split("\n", 1)[0] for chunk in chunks]
    assert names[:2] == ["event: thread_created", "event: config_changed"]
    assert seen == [rebuilt_graph]
    assert scope_seen["config_fingerprint"]["agent_hash"] == compute_fingerprint(rewritten).agent_hash
    main_mod._refresh_published_graph.assert_awaited_once()


@pytest.mark.parametrize("resume", [False, True], ids=["new-message", "approval-response"])
async def test_unreadable_published_config_preserves_pending_approval(monkeypatch, resume):
    from cuga.backend.cuga_graph.state.agent_state import default_state

    state = default_state(page=None, observation=None, goal="")
    state.service_scope["config_fingerprint"] = OLD.to_scope_dict()
    values = state.model_dump()
    pending = {"next": ("WaitForResponse",)}

    async def aupdate_state(_config, _update, as_node=None):
        if as_node == "__end__":
            pending["next"] = ()

    graph = MagicMock()
    graph.aget_state = AsyncMock(side_effect=lambda _c: SimpleNamespace(values=values, next=pending["next"]))
    graph.aupdate_state = AsyncMock(side_effect=aupdate_state)

    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, OLD),
        saved=(saved := {}),
        store_error=RuntimeError("store down"),
        resume=resume,
    )

    assert any("Could not verify the published configuration" in chunk for chunk in chunks)
    assert not any("pending_cancelled" in chunk for chunk in chunks)
    assert pending["next"] == ("WaitForResponse",)
    graph.aupdate_state.assert_not_awaited()
    assert saved == {}


@pytest.mark.parametrize(
    "field",
    ["_vector_config_hash", "_adaptation_hash", "_glossary_hash"],
)
def test_knowledge_bookkeeping_does_not_invalidate_pending_approval(field):
    before = {"knowledge": {"embedding_model": "model-a", field: "old"}}
    after = {"knowledge": {"embedding_model": "model-a", field: "new"}}
    fingerprint = compute_fingerprint(before)
    assert (
        classify_config_change(_scope(fingerprint), compute_fingerprint(after), True) is ConfigDecision.NONE
    )
    after["knowledge"]["embedding_model"] = "model-b"
    assert agent_config_hash(before) != agent_config_hash(after)


@pytest.mark.parametrize("field", ["version", "updated_at", "created_at", "knowledge_state"])
def test_tool_environment_metadata_names_are_behavior_fields(field):
    before = {"tools": [{"env": {field: "old"}}]}
    after = {"tools": [{"env": {field: "new"}}]}
    assert agent_config_hash(before) != agent_config_hash(after)


@pytest.mark.parametrize(
    "field", ["GITHUB_TOKEN", "client_secret", "openai_api_key", "aws_secret_access_key"]
)
def test_secret_field_names_use_manage_redaction_rules(field):
    assert agent_config_hash({"tools": [{"env": {field: "test-value"}}]}) == agent_config_hash(
        {"tools": [{"env": {}}]}
    )


@pytest.mark.parametrize(
    "path, before, after",
    [
        (("llm", "max_tokens"), 1000, 2000),
        (("tools", "auth", "tokenEnvVar"), "A2A_TOKEN", "OTHER_TOKEN"),
    ],
    ids=["max_tokens", "tokenEnvVar"],
)
def test_settings_named_like_secrets_stay_in_the_fingerprint(path, before, after):
    def build(value):
        section, *rest = path
        if section == "tools":
            return {"tools": [{"name": "a2a", rest[0]: {rest[1]: value}}]}
        return {section: {rest[0]: value}}

    assert agent_config_hash(build(before)) != agent_config_hash(build(after))


def test_published_knowledge_reference_matches_applied_config_without_mutating_it():
    from copy import deepcopy

    applied = {"knowledge": {"embedding_api_key": "vault://example/key", "enabled": True}}
    original = deepcopy(applied)
    stored = {"knowledge": {"embedding_api_key": "", "enabled": True}, "knowledge_state": {}}
    assert agent_config_hash(applied) == agent_config_hash(stored)
    assert applied == original


async def test_successful_reindex_persistence_does_not_invalidate_pending_approval(monkeypatch):
    from copy import deepcopy

    from cuga.backend.server.manage_routes.knowledge_reindex import persist_active_vector_config

    knowledge = {"embedding_model": "model-a", "chunk_size": 100, "_vector_config_hash": "old"}
    published = {"knowledge": knowledge}
    before = compute_fingerprint(published)
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_config", AsyncMock(return_value=(deepcopy(published), 4))
    )
    monkeypatch.setattr("cuga.backend.server.config_store.load_draft", AsyncMock(return_value={}))
    monkeypatch.setattr("cuga.backend.server.config_store.save_draft", AsyncMock())
    updated = AsyncMock()
    monkeypatch.setattr("cuga.backend.server.config_store.update_published_config_at_version", updated)
    engine = SimpleNamespace(_config=SimpleNamespace(embedding_model="model-a", chunk_size=100))
    await persist_active_vector_config("sales-east", engine, "new")
    after = updated.call_args.args[0]
    assert after["knowledge"]["_vector_config_hash"] == "new"
    assert classify_config_change(_scope(before), compute_fingerprint(after), True) is ConfigDecision.NONE


async def test_reindex_bookkeeping_does_not_emit_notice_or_rebuild(monkeypatch):
    before = {"knowledge": {"embedding_model": "model-a", "_vector_config_hash": "old"}}
    after = {"knowledge": {"embedding_model": "model-a", "_vector_config_hash": "new"}}
    fingerprint = compute_fingerprint(before)
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=_completed_checkpoint(fingerprint))
    chunks = await _run_event_stream(
        monkeypatch, _event_stream_agent(graph, fingerprint), saved={}, stored_config=after
    )
    assert not any('config_changed' in chunk or 'pending_cancelled' in chunk for chunk in chunks)
    main_mod._refresh_published_graph.assert_not_awaited()


async def test_supervisor_fingerprint_tracks_child_content_not_publish_metadata(monkeypatch):
    from cuga.backend.server.config_fingerprint import compute_published_fingerprint

    supervisor = {
        "agent": {"kind": "supervisor"},
        "supervisor": {
            "subAgents": [{"kind": "internal", "ref": "child"}, {"kind": "internal", "ref": "child"}]
        },
    }
    child = {"special_instructions": "old", "version": 1}
    loader = AsyncMock(side_effect=lambda version, agent_id: (dict(child), child["version"]))
    monkeypatch.setattr("cuga.backend.server.config_store.load_config", loader)
    before = await compute_published_fingerprint(supervisor)
    assert loader.await_count == 1  # duplicate roster references need one read
    child["version"] = 2
    assert await compute_published_fingerprint(supervisor) == before
    child["special_instructions"] = "new"
    after = await compute_published_fingerprint(supervisor)
    assert classify_config_change(_scope(before), after, True) is ConfigDecision.CANCEL_PENDING


@pytest.mark.parametrize("pending", [False, True], ids=["completed", "approval"])
async def test_remote_child_publish_invalidates_cached_supervisor(monkeypatch, pending):
    from cuga.backend.server.config_fingerprint import compute_published_fingerprint

    supervisor = {
        "agent": {"kind": "supervisor"},
        "supervisor": {"subAgents": [{"kind": "internal", "ref": "child"}]},
    }
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_config",
        AsyncMock(return_value=({"special_instructions": "old"}, 1)),
    )
    before = await compute_published_fingerprint(supervisor)
    snapshot = _completed_checkpoint(before)
    if pending:
        snapshot.next = ("WaitForResponse",)
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=snapshot)
    graph.aupdate_state = AsyncMock()
    cancelled = AsyncMock(return_value=True)
    monkeypatch.setattr(main_mod, "_cancel_pending_interrupt", cancelled)
    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, before),
        saved={},
        stored_config=supervisor,
        referenced_configs={"child": {"special_instructions": "new"}},
    )
    assert any(("pending_cancelled" if pending else "config_changed") in chunk for chunk in chunks)
    main_mod._refresh_published_graph.assert_awaited_once()
    assert cancelled.await_count == int(pending)


async def test_unreadable_child_preserves_pending_approval(monkeypatch):
    graph = MagicMock()
    snapshot = _completed_checkpoint(OLD)
    snapshot.next = ("WaitForResponse",)
    graph.aget_state = AsyncMock(return_value=snapshot)
    cancelled = AsyncMock()
    monkeypatch.setattr(main_mod, "_cancel_pending_interrupt", cancelled)
    supervisor = {
        "agent": {"kind": "supervisor"},
        "supervisor": {"subAgents": [{"kind": "internal", "ref": "child"}]},
    }
    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, OLD),
        saved={},
        stored_config=supervisor,
        referenced_configs={"child": RuntimeError("storage unavailable")},
    )
    assert any("Could not verify referenced sub-agent" in chunk for chunk in chunks)
    cancelled.assert_not_awaited()
    main_mod._refresh_published_graph.assert_not_awaited()


async def test_missing_child_matches_the_graph_that_skips_it(monkeypatch):
    """A deleted or draft-only child is skipped by the builder, so it must not block the supervisor."""
    from cuga.backend.server.config_fingerprint import compute_published_fingerprint

    supervisor = {
        "agent": {"kind": "supervisor"},
        "supervisor": {"subAgents": [{"kind": "internal", "ref": "gone"}]},
    }
    monkeypatch.setattr("cuga.backend.server.config_store.load_config", AsyncMock(return_value=(None, None)))
    without_child = await compute_published_fingerprint(supervisor)
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_config", AsyncMock(return_value=({"tools": []}, "1"))
    )
    assert (await compute_published_fingerprint(supervisor)) != without_child

    snapshot = _completed_checkpoint(without_child)
    snapshot.next = ("WaitForResponse",)
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=snapshot)
    cancelled = AsyncMock()
    monkeypatch.setattr(main_mod, "_cancel_pending_interrupt", cancelled)
    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, without_child),
        saved={},
        stored_config=supervisor,
        referenced_configs={},
    )
    assert not any("Could not verify" in chunk or "pending_cancelled" in chunk for chunk in chunks)
    cancelled.assert_not_awaited()
    main_mod._refresh_published_graph.assert_not_awaited()


async def test_unchanged_republish_on_another_replica_resumes_the_approval(monkeypatch):
    """Stored version 5, graph version 4, same content: the approval resumes on every replica."""
    config = {"tools": [{"name": "search"}]}
    fingerprint = compute_fingerprint(config)
    snapshot = _completed_checkpoint(fingerprint)
    snapshot.next = ("WaitForResponse",)
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=snapshot)
    rebuilt_graph = MagicMock()
    rebuilt_graph.aget_state = AsyncMock(return_value=snapshot)
    rebuilt = _event_stream_agent(rebuilt_graph, fingerprint)
    rebuilt._checkpoint_config_version = "5"
    cancelled = AsyncMock()
    monkeypatch.setattr(main_mod, "_cancel_pending_interrupt", cancelled)
    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, fingerprint),
        saved={},
        stored_config=config,
        stored_version="5",
        refreshed_agent=rebuilt,
    )
    assert not any("pending_cancelled" in chunk or "config_changed" in chunk for chunk in chunks)
    cancelled.assert_not_awaited()
    main_mod._refresh_published_graph.assert_awaited_once()


@pytest.mark.parametrize("resume", [False, True], ids=["follow-up", "approval-response"])
async def test_checkpoint_read_failure_does_not_start_empty_turn(monkeypatch, resume):
    graph = MagicMock()
    graph.aget_state = AsyncMock(side_effect=RuntimeError("temporary database timeout"))
    graph.aupdate_state = AsyncMock()
    seen = []
    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, OLD),
        saved=(saved := {}),
        graph_seen=seen,
        resume=resume,
    )
    assert any("Could not read conversation state" in chunk for chunk in chunks)
    assert saved == {}
    assert seen == []
    graph.aupdate_state.assert_not_awaited()


async def test_failed_read_after_legitimate_cancellation_does_not_overwrite_memory(monkeypatch):
    snapshot = _completed_checkpoint(OLD)
    snapshot.next = ("WaitForResponse",)
    graph = MagicMock()
    graph.aget_state = AsyncMock(side_effect=[snapshot, RuntimeError("temporary database timeout")])
    monkeypatch.setattr(main_mod, "_cancel_pending_interrupt", AsyncMock(return_value=True))
    seen = []
    chunks = await _run_event_stream(
        monkeypatch,
        _event_stream_agent(graph, NEW),
        saved=(saved := {}),
        graph_seen=seen,
    )
    assert any("Could not read conversation state" in chunk for chunk in chunks)
    assert saved == {}
    assert seen == []


# --- event_stream: which agent the trace shows -----------------------------------------------


@pytest.mark.asyncio
async def test_the_trace_shows_the_agent_before_the_checks_and_the_graph_that_runs(monkeypatch):
    recorded = AsyncMock()
    monkeypatch.setattr(main_mod, "server_agent", recorded)
    graph = MagicMock()
    graph.aget_state = AsyncMock(return_value=_completed_checkpoint(OLD))
    old, new = _event_stream_agent(graph, OLD), _event_stream_agent(graph, NEW)
    await _run_event_stream(
        monkeypatch, old, saved={}, stored_config={"tools": []}, stored_version="5", refreshed_agent=new
    )
    first = ("sales-east", old, "thread-1")  # with the conversation, which the user may use
    assert [call.args for call in recorded.await_args_list] == [first, ("sales-east", new)]

    recorded.reset_mock()  # a turn that ends in the checks
    chunks = await _run_event_stream(monkeypatch, old, saved={}, store_error=OSError("x"))
    assert "Could not verify" in "".join(chunks)
    assert [call.args for call in recorded.await_args_list] == [first]

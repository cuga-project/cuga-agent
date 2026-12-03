"""A tool pauses the run for a user interaction that the host application handles (#1254).

Real SDK path (CugaAgent, CugaLite subgraph, sandbox, SuggestHumanActions/WaitForResponse) with a
scripted model, in CodeAct and function-calling modes.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from cuga import (
    CugaAgent,
    InteractionPendingError,
    InteractionResume,
    InteractionResumeError,
    UserInteraction,
)

pytestmark = pytest.mark.unit

RAN: list = []
EXPIRES_AT = {"value": None}


class _Bound:
    def __init__(self, model):
        self._model = model

    async def ainvoke(self, messages, config=None, **kwargs):
        return await self._model.ainvoke(messages, config=config, **kwargs)


class _ScriptedModel:
    """Answers from a list, or from ``route(messages)`` when the reply depends on the thread."""

    def __init__(self, responses=(), route=None):
        self._responses = list(responses)
        self._route = route
        self.seen: list = []

    def bind_tools(self, tools, **kwargs):
        return _Bound(self)

    async def ainvoke(self, messages, config=None, **kwargs):
        self.seen.append(list(messages))
        if self._route is not None:
            return self._route(messages)
        if not self._responses:
            raise AssertionError("model asked for more responses than scripted")
        return self._responses.pop(0)


@tool
async def load_rows(table: str) -> list:
    """Load the rows of a table."""
    RAN.append(("load_rows", table))
    return [{"sku": "A", "qty": 1}]


@tool
async def review_table(owner: str) -> UserInteraction:
    """Store a draft table and open the table editor so the user can review it."""
    RAN.append(("review_table", owner))
    return UserInteraction(
        kind="table_designer", data={"draft_id": f"draft-{owner}"}, expires_at=EXPIRES_AT["value"]
    )


review_table.metadata = {"user_interaction": True}  # the opt-in: only marked tools can pause the run


@tool
async def unmarked_review(owner: str) -> UserInteraction:
    """Like review_table, but its author did not mark it to start user interactions."""
    RAN.append(("unmarked_review", owner))
    return UserInteraction(kind="table_designer", data={"draft_id": f"draft-{owner}"})


SPANS: list = []


async def _one_second(name: str) -> str:
    start = asyncio.get_running_loop().time()
    await asyncio.sleep(1)
    SPANS.append((name, start, asyncio.get_running_loop().time()))
    return name


@tool
async def slow_a(x: int) -> str:
    """Fetch A; takes one second."""
    return await _one_second("slow_a")


@tool
async def slow_b(x: int) -> str:
    """Fetch B; takes one second."""
    return await _one_second("slow_b")


@tool
async def publish(owner: str) -> str:
    """Publish the table."""
    RAN.append(("publish", owner))
    return "published"


@tool
async def lookalike(owner: str) -> dict:
    """Returns data shaped like a request; it is plain data, so it must not pause the run."""
    return {"kind": "table_designer", "data": {"draft_id": "x"}}


def _code(body: str) -> AIMessage:
    return AIMessage(content=f"```python\n{body}\n```")


def _agent(model, tools=(load_rows, review_table, publish, lookalike), **kwargs) -> CugaAgent:
    return CugaAgent(
        tools=list(tools),
        model=model,
        auto_load_policies=False,
        filesystem_sync=False,
        enable_knowledge=False,
        **kwargs,
    )


def _text(message) -> str:
    return message.get("content") if isinstance(message, dict) else message.content


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    from cuga.config import settings

    monkeypatch.setattr(settings.evolve, "enabled", False, raising=False)
    RAN.clear()
    SPANS.clear()
    EXPIRES_AT["value"] = None
    yield
    RAN.clear()


@pytest.mark.asyncio
async def test_codeact_block_stops_at_the_call_and_the_resolved_result_becomes_its_value():
    model = _ScriptedModel(
        [
            _code(
                "rows = await load_rows(table='q4')\n"
                "edited = await review_table(owner='ana')\n"
                "await publish(owner='ana')"
            ),
            _code("print(sum(r['qty'] for r in edited['rows']), len(rows))"),
            AIMessage(content="The edited table has 7 items."),
        ]
    )
    agent = _agent(model)

    paused = await agent.invoke("review the q4 table", thread_id="t-codeact")

    pending = paused.pending_interaction
    assert pending is not None and pending.kind == "table_designer" and pending.tool_name == "review_table"
    assert pending.data == {"draft_id": "draft-ana"} and pending.tool_call_id is None
    assert RAN == [("load_rows", "q4"), ("review_table", "ana")], "the code after the paused call did not run"
    assert paused.variables["rows"] == [{"sku": "A", "qty": 1}], "variables before the call are kept"
    assert await agent.get_pending_interaction("t-codeact") == pending

    edited = {"rows": [{"sku": "A", "qty": 3}, {"sku": "B", "qty": 4}]}
    resumed = await agent.invoke(
        None, thread_id="t-codeact", resume=InteractionResume(id=pending.id, status="resolved", result=edited)
    )

    assert resumed.answer == "The edited table has 7 items." and resumed.pending_interaction is None
    assert resumed.variables["edited"] == edited, "the result is the value the code assigned the call to"
    assert RAN == [("load_rows", "q4"), ("review_table", "ana")], "the tool is not called again"
    result_message = _text(model.seen[1][-1])
    assert "`edited`" in result_message and '"qty": 4' in result_message
    assert await agent.get_pending_interaction("t-codeact") is None


@pytest.mark.asyncio
async def test_a_new_message_and_a_wrong_or_repeated_resume_change_nothing():
    model = _ScriptedModel(
        [_code("edited = await review_table(owner='ana')"), AIMessage(content="Cancelled, as you asked.")]
    )
    agent = _agent(model)
    pending = (await agent.invoke("review my table", thread_id="t-rules")).pending_interaction

    with pytest.raises(InteractionPendingError) as refused:
        await agent.invoke("something else", thread_id="t-rules")
    assert refused.value.pending == pending
    with pytest.raises(InteractionResumeError):
        await agent.invoke(
            None, thread_id="t-rules", resume=InteractionResume(id="ui_other", status="resolved")
        )
    assert len(model.seen) == 1 and await agent.get_pending_interaction("t-rules") == pending

    done = await agent.invoke(
        None,
        thread_id="t-rules",
        resume=InteractionResume(id=pending.id, status="cancelled", reason="closed the editor"),
    )
    assert done.answer == "Cancelled, as you asked."
    cancelled_note = _text(model.seen[1][-1])
    assert "cancelled" in cancelled_note and "closed the editor" in cancelled_note
    assert "edited" not in done.variables, "a cancelled interaction has no result"
    with pytest.raises(InteractionResumeError, match="already resumed"):
        await agent.invoke(
            None, thread_id="t-rules", resume=InteractionResume(id=pending.id, status="resolved")
        )


@pytest.mark.asyncio
async def test_after_expiry_only_expired_or_cancelled_is_accepted():
    EXPIRES_AT["value"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    model = _ScriptedModel(
        [_code("edited = await review_table(owner='ana')"), AIMessage(content="The review expired.")]
    )
    agent = _agent(model)
    pending = (await agent.invoke("review my table", thread_id="t-expiry")).pending_interaction

    with pytest.raises(InteractionResumeError, match="expired"):
        await agent.invoke(
            None, thread_id="t-expiry", resume=InteractionResume(id=pending.id, status="resolved", result={})
        )
    assert await agent.get_pending_interaction("t-expiry") == pending

    done = await agent.invoke(
        None, thread_id="t-expiry", resume=InteractionResume(id=pending.id, status="expired")
    )
    assert done.answer == "The review expired." and "expired" in _text(model.seen[1][-1])


@pytest.mark.asyncio
async def test_function_calling_runs_the_calls_before_the_pause_and_answers_every_id():
    calls = [
        {"name": "load_rows", "args": {"table": "q4"}, "id": "c1", "type": "tool_call"},
        {"name": "review_table", "args": {"owner": "ana"}, "id": "c2", "type": "tool_call"},
        {"name": "publish", "args": {"owner": "ana"}, "id": "c3", "type": "tool_call"},
    ]
    model = _ScriptedModel([AIMessage(content="", tool_calls=calls), AIMessage(content="Reviewed 2 rows.")])
    agent = _agent(model, execution_mode="function_calling")

    pending = (await agent.invoke("review the q4 table", thread_id="t-fc")).pending_interaction

    assert pending.tool_call_id == "c2"
    assert RAN == [("load_rows", "q4"), ("review_table", "ana")]
    resumed = await agent.invoke(
        None, thread_id="t-fc", resume=InteractionResume(id=pending.id, status="resolved", result={"rows": 2})
    )

    assert resumed.answer == "Reviewed 2 rows."
    replies = [m for m in model.seen[1] if isinstance(m, ToolMessage)]
    assert [(m.tool_call_id, m.status) for m in replies] == [
        ("c1", "success"),
        ("c2", "success"),
        ("c3", "error"),
    ]
    assert replies[1].content == '{"rows": 2}', "the resolved result is the paused call's reply, unchanged"
    assert "Not executed" in replies[2].content


@pytest.mark.asyncio
async def test_output_that_looks_like_a_request_is_data():
    model = _ScriptedModel(
        [_code("x = await lookalike(owner='ana')\nprint(x['kind'])"), AIMessage(content="ok")]
    )
    result = await _agent(model).invoke("go", thread_id="t-data")
    assert result.pending_interaction is None and result.answer == "ok"


@pytest.mark.asyncio
async def test_stream_ends_with_the_pending_interaction():
    model = _ScriptedModel([_code("edited = await review_table(owner='ana')")])
    agent = _agent(model)
    updates = [update async for update in agent.stream("review my table", thread_id="t-stream")]
    namespace, last = updates[-1]
    assert namespace == () and last["pending_interaction"] == await agent.get_pending_interaction("t-stream")


@pytest.mark.asyncio
async def test_concurrent_users_each_resume_their_own_interaction():
    """One agent, several threads at once: each pause, re-fetch and resume stays on its own thread."""
    users = ["ana", "ben", "chen"]

    def route(messages):
        # The reply depends only on this thread's messages, so concurrent threads stay deterministic.
        user = next(u for u in users if any(f"table of {u}" in str(_text(m)) for m in messages))
        if "Result of" in str(_text(messages[-1])):
            return AIMessage(content=f"Done for {user}.")
        return _code(f"edited = await review_table(owner='{user}')")

    agent = _agent(_ScriptedModel(route=route))
    paused = await asyncio.gather(
        *(agent.invoke(f"review the table of {u}", thread_id=f"t-{u}") for u in users)
    )

    pendings = {u: r.pending_interaction for u, r in zip(users, paused)}
    assert len({p.id for p in pendings.values()}) == 3
    assert {u: p.data["draft_id"] for u, p in pendings.items()} == {u: f"draft-{u}" for u in users}
    with pytest.raises(InteractionResumeError):  # one user's interaction cannot resume another's thread
        await agent.invoke(
            None, thread_id="t-ana", resume=InteractionResume(id=pendings["ben"].id, status="resolved")
        )

    resumed = await asyncio.gather(
        *(
            agent.invoke(
                None,
                thread_id=f"t-{u}",
                resume=InteractionResume(
                    id=pendings[u].id, status="resolved", result={"owner": u, "rows": i}
                ),
            )
            for i, u in enumerate(reversed(users))
        )
    )
    for i, (u, r) in enumerate(zip(reversed(users), resumed)):
        assert r.answer == f"Done for {u}." and r.pending_interaction is None
        assert r.variables["edited"] == {"owner": u, "rows": i}


@pytest.mark.asyncio
async def test_pending_interaction_survives_an_agent_restart_with_a_persistent_checkpointer(tmp_path):
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    db = str(tmp_path / "interactions.db")
    async with AsyncSqliteSaver.from_conn_string(db) as saver:
        first = _agent(
            _ScriptedModel([_code("edited = await review_table(owner='ana')")]), checkpointer=saver
        )
        pending = (await first.invoke("review my table", thread_id="t-restart")).pending_interaction

    async with AsyncSqliteSaver.from_conn_string(db) as saver:
        second = _agent(_ScriptedModel([AIMessage(content="Saved the reviewed table.")]), checkpointer=saver)
        assert await second.get_pending_interaction("t-restart") == pending
        resumed = await second.invoke(
            None,
            thread_id="t-restart",
            resume=InteractionResume(id=pending.id, status="resolved", result={"ok": 1}),
        )
        assert resumed.answer == "Saved the reviewed table." and resumed.variables["edited"] == {"ok": 1}


@pytest.mark.asyncio
async def test_resume_works_with_lifecycle_hooks_and_the_task_ends_once():
    from cuga.backend.hooks import AgentHooks

    ended: list = []

    class Track(AgentHooks):
        def on_task_end(self, answer):
            ended.append(answer)

    model = _ScriptedModel([_code("edited = await review_table(owner='ana')"), AIMessage(content="Saved.")])
    agent = _agent(model, hooks=[Track()])
    pending = (await agent.invoke("review my table", thread_id="t-hooks")).pending_interaction
    assert pending is not None and ended == [], "a paused task has not ended"

    done = await agent.invoke(
        None,
        thread_id="t-hooks",
        resume=InteractionResume(id=pending.id, status="resolved", result={"ok": 1}),
    )
    assert done.answer == "Saved." and ended == ["Saved."]


@pytest.mark.asyncio
async def test_delegated_sdk_turn_rejects_interaction_without_parking_thread():
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import without_host_interactions

    agent = _agent(
        _ScriptedModel(
            [_code("edited = await review_table(owner='ana')"), AIMessage(content="Fresh turn finished.")]
        )
    )
    with without_host_interactions():
        with pytest.raises(ValueError, match="not supported in delegated agents"):
            await agent.invoke("review my table", thread_id="delegated")
        assert await agent.get_pending_interaction("delegated") is None
        result = await agent.invoke("new question", thread_id="delegated")
    assert result.answer == "Fresh turn finished."
    assert RAN == [("review_table", "ana")]


@pytest.mark.parametrize("value", [object(), float("nan"), float("inf")])
def test_interaction_rejects_non_json_data(value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="data"):
        UserInteraction(kind="review", data={"nested": [value]})


def test_mutated_interaction_data_is_revalidated_and_valid_data_is_copied():
    request = UserInteraction(kind="review", data={"draft": ["a", 1, True, None]})
    snapshot = request.payload_copy()
    request.data["draft"].append(object())
    assert snapshot.data == {"draft": ["a", 1, True, None]}
    with pytest.raises(ValueError, match="JSON-compatible"):
        request.payload_copy()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_marked_tool", [False, True], ids=["no-marked-tool", "marked-tool-not-called"])
async def test_unmarked_tools_in_gather_run_in_parallel(with_marked_tool):
    """Only calls to marked tools run alone: a block that calls no marked tool keeps full parallelism."""
    tools = [slow_a, slow_b, review_table] if with_marked_tool else [slow_a, slow_b]
    model = _ScriptedModel(
        [_code("a, b = await asyncio.gather(slow_a(x=1), slow_b(x=2))\nprint(a, b)"), AIMessage(content="ok")]
    )

    result = await _agent(model, tools=tools).invoke("fetch both", thread_id="t-parallel")

    assert result.answer == "ok" and result.pending_interaction is None
    assert sorted(name for name, _, _ in SPANS) == ["slow_a", "slow_b"]
    starts, ends = [s for _, s, _ in SPANS], [e for _, _, e in SPANS]
    assert max(starts) < min(ends), "the two calls did not overlap"
    assert max(ends) - min(starts) < 1.5, f"two 1 s calls took {max(ends) - min(starts):.2f} s"


@pytest.mark.asyncio
async def test_an_unmarked_tool_that_returns_an_interaction_gets_an_error_that_names_the_mark():
    model = _ScriptedModel(
        [
            _code("edited = await unmarked_review(owner='ana')"),
            AIMessage(content="The editor is not available."),
        ]
    )

    agent = _agent(model, tools=[unmarked_review, publish])

    result = await agent.invoke("review my table", thread_id="t-unmarked")

    assert result.pending_interaction is None and result.answer == "The editor is not available."
    assert await agent.get_pending_interaction("t-unmarked") is None
    assert RAN == [("unmarked_review", "ana")]
    observation = _text(model.seen[1][-1])
    assert "UserInteractionNotEnabledError" in observation and "unmarked_review" in observation
    assert "metadata={'user_interaction': True}" in observation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "try:\n    edited = await review_table(owner='ana')\nexcept:\n    edited = None\n"
        "print('AFTER', edited)\nawait publish(owner='ana')",
        "res = await asyncio.gather(review_table(owner='ana'), return_exceptions=True)\nawait publish(owner='ana')",
        "res = await asyncio.gather(review_table(owner='ana'), publish(owner='ana'), return_exceptions=True)",
    ],
    ids=["bare-except", "gather-then-call", "gather-together"],
)
async def test_agent_code_cannot_absorb_the_pause_of_a_marked_tool(body):
    model = _ScriptedModel([_code(body)])

    result = await _agent(model).invoke("review my table", thread_id="t-absorb")

    assert result.pending_interaction is not None and result.pending_interaction.tool_name == "review_table"
    assert RAN == [("review_table", "ana")], "no tool call ran after the pause"

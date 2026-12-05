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


# Regression tests for the decision review of PR #1256 (one per fixed finding).


def _sdk_agent(model, **kwargs) -> CugaAgent:
    return CugaAgent(
        model=model, auto_load_policies=False, filesystem_sync=False, enable_knowledge=False, **kwargs
    )


def _provider(*tools):
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider

    return DirectLangChainToolsProvider(tools=list(tools), app_name="runtime_tools")


def _observed_shapes(system_prompt: str) -> str:
    """The "Observed tool output shapes" section of a system prompt, or ""."""
    start = system_prompt.find("Observed tool output shapes")
    if start < 0:
        return ""
    end = system_prompt.find("\n## ", start)
    return system_prompt[start : end if end >= 0 else None]


@pytest.mark.asyncio
async def test_a_marked_tool_pauses_with_a_tool_provider_and_hooks():
    """The hooks layer around a caller's tool_provider must not hide the mark (review Q3)."""
    from cuga.backend.hooks import AgentHooks

    model = _ScriptedModel([_code("edited = await review_table(owner='ana')"), AIMessage(content="Saved.")])
    agent = _sdk_agent(model, tool_provider=_provider(review_table, publish), hooks=[AgentHooks()])

    paused = await agent.invoke("review my table", thread_id="t-provider-hooks", track_tool_calls=True)

    assert paused.pending_interaction is not None and paused.pending_interaction.tool_name == "review_table"
    assert [c["name"] for c in paused.tool_calls] == ["review_table"], "the call is recorded once"
    resumed = await agent.invoke(
        None,
        thread_id="t-provider-hooks",
        resume=InteractionResume(id=paused.pending_interaction.id, status="resolved", result={"ok": 1}),
    )
    assert resumed.answer == "Saved." and resumed.variables["edited"] == {"ok": 1}
    assert RAN == [("review_table", "ana")]


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", ["tools", "tools+hooks", "provider+hooks"])
async def test_a_paused_call_is_recorded_as_paused_and_teaches_no_output_shape(setup):
    """Review Q12: the recorder must not record a paused call as a success that returned None."""
    from cuga.backend.hooks import AgentHooks

    model = _ScriptedModel([_code("edited = await review_table(owner='ana')"), AIMessage(content="ok")])
    if setup == "provider+hooks":
        agent = _sdk_agent(model, tool_provider=_provider(review_table, publish), hooks=[AgentHooks()])
    else:
        agent = _agent(
            model, tools=[review_table, publish], hooks=[AgentHooks()] if setup == "tools+hooks" else None
        )

    paused = await agent.invoke("review my table", thread_id="t-record", track_tool_calls=True)

    (call,) = paused.tool_calls
    assert call["name"] == "review_table" and call["paused"] is True
    assert call["succeeded"] is False and call["result"] is None and call["error"] is None
    await agent.invoke(
        None,
        thread_id="t-record",
        resume=InteractionResume(id=paused.pending_interaction.id, status="resolved", result={"rows": []}),
    )
    assert "review_table" not in _observed_shapes(_text(model.seen[1][0]))


@pytest.mark.asyncio
async def test_a_marked_tool_that_records_itself_teaches_no_output_shape_when_it_pauses():
    """Review Q12: a recorder inside the pause wrapper (@tracked_tool) sees the request as a normal return."""
    from cuga import tracked_tool

    @tool
    @tracked_tool
    async def open_editor(owner: str):
        """Open the table editor; this tool records its own calls."""
        return UserInteraction(kind="table_designer", data={"draft_id": f"draft-{owner}"})

    open_editor.metadata = {"user_interaction": True}
    model = _ScriptedModel([_code("edited = await open_editor(owner='ana')"), AIMessage(content="ok")])
    agent = _agent(model, tools=[open_editor, publish])
    pending = (await agent.invoke("review my table", thread_id="t-self-recording")).pending_interaction

    await agent.invoke(
        None,
        thread_id="t-self-recording",
        resume=InteractionResume(id=pending.id, status="resolved", result={"rows": []}),
    )
    assert "open_editor" not in _observed_shapes(_text(model.seen[1][0]))


def _review_then_publish(messages):
    """Pause in the first turn; after the resume, publish once, then answer."""
    texts = [str(_text(m)) for m in messages]
    if any("PUBLISHED" in t for t in texts):
        return AIMessage(content="Published.")
    if any("Result of `review_table" in t for t in texts):
        return _code("print('PUBLISHED', await publish(owner='ana'))")
    return _code("edited = await review_table(owner='ana')")


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["invoke", "stream"])
async def test_two_resumes_at_the_same_time_run_the_rest_of_the_task_once(second):
    """Review Q10: a second resume that starts while the first one runs is refused and changes nothing."""
    agent = _agent(_ScriptedModel(route=_review_then_publish))
    pending = (await agent.invoke("review and publish", thread_id="t-twice")).pending_interaction
    resume = InteractionResume(id=pending.id, status="resolved", result={"rows": [1]})

    async def resume_by_stream():
        return [update async for update in agent.stream(None, thread_id="t-twice", resume=resume)]

    outcomes = await asyncio.gather(
        agent.invoke(None, thread_id="t-twice", resume=resume),
        agent.invoke(None, thread_id="t-twice", resume=resume) if second == "invoke" else resume_by_stream(),
        return_exceptions=True,
    )

    refused = [o for o in outcomes if isinstance(o, BaseException)]
    assert len(refused) == 1 and isinstance(refused[0], InteractionResumeError), outcomes
    assert "is running" in str(refused[0])
    assert RAN.count(("publish", "ana")) == 1, "the tool after the interaction ran once"
    with pytest.raises(InteractionResumeError, match="already resumed"):
        await agent.invoke(None, thread_id="t-twice", resume=resume)


def test_the_resume_claim_holds_across_threads():
    """The claim behind Q10 uses a thread lock, so a resume from another thread's event loop is refused too."""
    import threading
    from types import SimpleNamespace

    from cuga.sdk import _interaction_resume_claim

    agent, resume = SimpleNamespace(), InteractionResume(id="ui_1", status="cancelled")
    held, release = threading.Event(), threading.Event()

    async def hold():
        with _interaction_resume_claim(agent, "t", None, resume):
            held.set()
            await asyncio.to_thread(release.wait, 5)

    async def claim():
        with _interaction_resume_claim(agent, "t", None, resume):
            return "claimed"

    holder = threading.Thread(target=asyncio.run, args=(hold(),))
    holder.start()
    try:
        assert held.wait(5)
        with pytest.raises(InteractionResumeError, match="is running"):
            asyncio.run(claim())
        assert asyncio.run(_claim_other_thread(agent)) == "claimed", "another thread id is not affected"
    finally:
        release.set()
        holder.join(5)
    assert asyncio.run(claim()) == "claimed", "the claim is released when the first resume ends"


async def _claim_other_thread(agent):
    from cuga.sdk import _interaction_resume_claim

    with _interaction_resume_claim(agent, "other", None, InteractionResume(id="ui_2", status="cancelled")):
        return "claimed"


@pytest.mark.asyncio
async def test_stream_refuses_a_new_message_when_the_thread_state_cannot_be_read(monkeypatch):
    """Review Q7: the check before a new message in stream() is strict, as in invoke()."""
    model = _ScriptedModel([_code("edited = await review_table(owner='ana')"), AIMessage(content="answered")])
    agent = _agent(model)
    pending = (await agent.invoke("review my table", thread_id="t-unreadable")).pending_interaction
    real = CugaAgent.get_pending_interaction
    failures: list = []

    async def fails_once(self, thread_id):
        if not failures:
            failures.append(thread_id)
            raise ConnectionError("checkpoint store is not reachable")
        return await real(self, thread_id)

    monkeypatch.setattr(CugaAgent, "get_pending_interaction", fails_once)

    with pytest.raises(RuntimeError, match="Could not read conversation state"):
        async for _ in agent.stream("something else", thread_id="t-unreadable"):
            pass

    assert failures == ["t-unreadable"] and len(model.seen) == 1, "the new message did not run"
    assert await real(agent, "t-unreadable") == pending


@pytest.mark.asyncio
async def test_a_hook_cannot_answer_a_new_message_while_an_interaction_waits():
    """Review Q7: the pending check runs before an on_user_message hook can answer."""
    from cuga.backend.hooks import AgentHooks, HookResult

    seen: list = []

    class AnswersOtherMessages(AgentHooks):
        def on_user_message(self, message, thread_id):
            seen.append(message)
            return HookResult(answer="answered by a hook") if message == "something else" else None

    model = _ScriptedModel([_code("edited = await review_table(owner='ana')")])
    agent = _agent(model, hooks=[AnswersOtherMessages()])
    pending = (await agent.invoke("review my table", thread_id="t-hook-answer")).pending_interaction

    with pytest.raises(InteractionPendingError):
        await agent.invoke("something else", thread_id="t-hook-answer")

    assert seen == ["review my table"], "the hook did not see the refused message"
    assert await agent.get_pending_interaction("t-hook-answer") == pending


@tool
async def edit_draft(mode: str):
    """Read the draft (mode='read'), or open the draft editor for the user (mode='ui')."""
    RAN.append(("edit_draft", mode))
    if mode == "ui":
        return UserInteraction(kind="draft_editor", data={"draft_id": "d1"})
    return {"draft": "as read"}


edit_draft.metadata = {"user_interaction": True}


@pytest.mark.asyncio
async def test_the_result_goes_to_the_variable_of_the_call_that_paused():
    """Review Q11: a block that calls the same marked tool twice, and only the second call pauses."""
    model = _ScriptedModel(
        [
            _code("current = await edit_draft(mode='read')\nedited = await edit_draft(mode='ui')"),
            _code("print(current, edited)"),
            AIMessage(content="done"),
        ]
    )
    agent = _agent(model, tools=[edit_draft, publish])
    pending = (await agent.invoke("edit the draft", thread_id="t-two-calls")).pending_interaction

    resumed = await agent.invoke(
        None,
        thread_id="t-two-calls",
        resume=InteractionResume(id=pending.id, status="resolved", result={"draft": "edited"}),
    )

    assert resumed.variables["current"] == {"draft": "as read"}, "the earlier call keeps its result"
    assert resumed.variables["edited"] == {"draft": "edited"}
    assert "`edited`" in _text(model.seen[1][-1])


def test_assigned_variable_does_not_guess_between_two_names():
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import assigned_variable

    two_names = "current = await edit_draft(mode='read')\nedited = await edit_draft(mode='ui')"
    assert assigned_variable(two_names, "edit_draft") is None, "without the pause line, not known"
    assert assigned_variable(two_names, "edit_draft", line=2) == "edited"
    assert assigned_variable(two_names, "edit_draft", line=1) == "current"
    assert (
        assigned_variable("x = await edit_draft(mode='a')\nx = await edit_draft(mode='b')", "edit_draft")
        == "x"
    )
    assert assigned_variable("x = await edit_draft(mode='ui')\nprint(x)", "edit_draft") == "x"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, kept",
    [
        ("rows = ['draft']\nedited = await review_table(owner='ana')", True),
        ("rows = ['draft']\nres = await asyncio.gather(review_table(owner='ana'))", True),
        (
            "rows = ['draft']\ntry:\n    edited = await review_table(owner='ana')\nexcept:\n    pass\nrows.clear()",
            False,
        ),
        (
            "rows = ['draft']\nres = await asyncio.gather(review_table(owner='ana'), return_exceptions=True)\nrows.clear()",
            False,
        ),
    ],
    ids=["stopped", "stopped-in-gather", "caught-then-changed", "absorbed-by-gather"],
)
async def test_the_pause_note_tells_whether_the_variables_are_as_they_were_at_the_pause(body, kept):
    """Review Q4: when the block's code caught the pause and ran on, the note must not claim the values were kept."""
    model = _ScriptedModel([_code(body), AIMessage(content="ok")])
    agent = _agent(model)
    pending = (await agent.invoke("review my table", thread_id="t-note")).pending_interaction

    await agent.invoke(None, thread_id="t-note", resume=InteractionResume(id=pending.id, status="cancelled"))

    note = next(str(_text(m)) for m in model.seen[1] if "Execution paused at" in str(_text(m)))
    assert ("Variables computed before the pause were preserved" in note) is kept
    assert ("could not keep the block's variables as they were at the pause" in note) is not kept

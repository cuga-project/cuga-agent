"""An agent that operates an application keeps the other features of CUGA's agent.

Each test turns one feature on next to an environment: streaming, a policy of each kind, the guidelines and the
saved trajectories of Evolve, tracing to Langfuse, and the summary of a long conversation. The model is scripted, and
nothing outside this machine is called.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from tests.unit.computer_use.test_agent_end_to_end import (
    SIGN_ON,
    TASK,
    Bench,
    approval,
    cancelling,
    prompt_text,
    screen_and_reply,
    settings_for_an_agent,
    status_of,
    the_screens,
    until_done,
)

pytestmark = pytest.mark.unit

STATUS = "What is the status of order 1183?"
ANSWER = "Order 1183 is open. Total 129.00."
REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)


def system_of(messages: List[Any]) -> str:
    return next(str(m.content) for m in messages if isinstance(m, SystemMessage))


# ── Streaming ────────────────────────────────────────────────────────────────


async def test_streaming_pauses_for_the_approval_and_goes_on_after_it():
    bench = await Bench({"Cancel": cancelling("1182", "the customer asked")}).start()
    config = {"configurable": {"thread_id": "streamed"}}
    try:
        async for _ in bench.agent.stream(TASK, thread_id="streamed"):
            pass
        paused = (await bench.agent.graph.aget_state(config)).next
        before = list(bench.opened[-1].cancellations)
        async for _ in bench.agent.stream(None, thread_id="streamed", action_response=approval(True)):
            pass
        after = (await bench.agent.graph.aget_state(config)).next
    finally:
        await bench.close()

    assert paused == ("WaitForResponse",) and before == []
    assert after == () and bench.opened[-1].cancellations == [("1182", "the customer asked")], "once"


# ── Policies ─────────────────────────────────────────────────────────────────


async def test_an_intent_guard_stops_a_task_before_the_application_is_touched():
    bench = await Bench({"Cancel": cancelling("1182", "the customer asked")}).start()
    try:
        await bench.agent.policies.add_intent_guard(
            name="No cancellations", keywords=["cancel"], response="Orders are not cancelled here."
        )
        result = await bench.agent.invoke(TASK, thread_id="guarded")
    finally:
        await bench.close()

    assert "Orders are not cancelled here." in result.answer
    assert bench.model.seen == [] and bench.opened == [], "the model was not asked, and nothing was opened"


async def test_a_playbook_reaches_the_model_with_the_screen():
    bench = await Bench({"status": status_of("1183")}).start()
    try:
        await bench.agent.policies.add_playbook(
            name="Status of an order", content="Say the total as the screen shows it.", keywords=["status"]
        )
        result = await bench.agent.invoke(STATUS, thread_id="playbook")
    finally:
        await bench.close()

    assert result.answer == ANSWER
    first = bench.model.seen[0]
    assert "Say the total as the screen shows it." in prompt_text(first)
    assert "## The application (order-desk)" in the_screens(first), (
        "and the application's part is still there"
    )


async def test_an_output_formatter_formats_the_answer_and_never_the_request_for_approval():
    bench = await Bench(
        {"status": status_of("1183"), "Cancel": cancelling("1182", "the customer asked")}
    ).start()
    try:
        await bench.agent.policies.add_output_formatter(
            name="One answer",
            format_config="Answered by the order desk.",
            format_type="direct",
            keywords=["order"],
        )
        read = await bench.agent.invoke(STATUS, thread_id="formatted")
        paused = await bench.agent.invoke(TASK, thread_id="asks")
        waiting = bench.use.pending("asks")
        state = await bench.agent.graph.aget_state({"configurable": {"thread_id": "asks"}})
        done = await bench.agent.invoke(None, thread_id="asks", action_response=approval(True))
    finally:
        await bench.close()

    assert read.answer == "Answered by the order desk."
    assert waiting is not None and waiting.summary in state.values["hitl_action"]["description"]
    assert waiting.summary in paused.answer, "the person still reads what will be done"
    assert done.answer == "Answered by the order desk."
    assert bench.opened[-1].cancellations == [("1182", "the customer asked")]


# ── Evolve: guidelines before a task, the trajectory after it ────────────────


async def test_the_guidelines_of_evolve_reach_the_model_with_the_environments_instructions(monkeypatch):
    from cuga.backend.evolve import memory
    from cuga.config import settings

    async def guidelines(**_: Any) -> str:  # the arguments of the call are CUGA's, by keyword
        return "\n\n## Guidelines from earlier tasks\n- Read the total from the screen."

    monkeypatch.setattr(settings.evolve, "enabled", True, raising=False)
    monkeypatch.setattr(memory, "build_evolve_special_instructions_extension", guidelines)
    bench = await Bench({"status": status_of("1183")}).start()
    try:
        result = await bench.agent.invoke(STATUS, thread_id="guided")
    finally:
        await bench.close()

    assert result.answer == ANSWER
    system = system_of(bench.model.seen[0])
    assert "- Read the total from the screen." in system and "## Operating order-desk" in system
    assert "## The application" not in system, "the system message is the same from one call to the next"
    assert the_screens(bench.model.seen[0]).startswith("## The application (order-desk)"), (
        "the application's part comes after all of it, as the last message"
    )


async def test_the_server_saves_to_evolve_what_the_agent_did_in_the_application_and_no_secret(monkeypatch):
    from cuga.backend.evolve import integration, preferences
    from cuga.config import settings
    from tests.unit.computer_use.test_server_graph import Server

    saved: List[Any] = []

    async def save(messages: List[Any], task_id: str, success: bool, **_: Any) -> None:
        saved.append((list(messages), success))

    async def on(user_id: Optional[str]) -> bool:
        return True

    async def no_guidelines(**_: Any) -> str:
        return ""

    from cuga.backend.evolve import memory

    monkeypatch.setattr(settings.evolve, "enabled", True, raising=False)
    monkeypatch.setattr(settings.evolve, "async_save", False, raising=False)
    monkeypatch.setattr(memory, "build_evolve_special_instructions_extension", no_guidelines)
    monkeypatch.setattr(preferences, "memory_enabled", on)
    monkeypatch.setattr(integration.EvolveIntegration, "save_trajectory", staticmethod(save))
    server = Server({"What is the status": status_of("1183")})
    try:
        await server.start()
        stands, state = await server.turn("remembered", STATUS)
    finally:
        await server.close()

    assert stands == () and state.final_answer == ANSWER
    (messages, success), *_ = saved
    called = [call["name"] for m in messages if isinstance(m, AIMessage) for call in m.tool_calls]
    assert success and called == ["screen_look", "screen_type", "screen_press", "screen_type", "screen_press"]
    kept = json.dumps([str(m.content) for m in messages])
    assert "1183" in kept and SIGN_ON["password"] not in kept, "the password never reaches the trajectory"


# ── Tracing to Langfuse ──────────────────────────────────────────────────────


def test_tracing_to_langfuse_records_every_action_on_the_application(tmp_path):
    """The real Langfuse client and callbacks, with the spans sent to a collector on this machine. In a
    process of its own, so that Langfuse's client stays out of the other tests."""
    ran = subprocess.run(
        [sys.executable, __file__, "traced"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO), "CUGA_DBS_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert ran.returncode == 0, ran.stderr[-4000:]
    seen = json.loads(ran.stdout.strip().splitlines()[-1])
    assert seen["answer"] == ANSWER
    assert sorted(seen["tools"]) == sorted(
        ["screen_look", "screen_type", "screen_press", "screen_type", "screen_press"]
    ), "one observation for every action"
    assert seen["traces"] == 1


def _traced_run() -> Dict[str, Any]:
    import asyncio
    import gzip
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    spans: List[Any] = []

    class Collector(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            body = ExportTraceServiceRequest.FromString(data)
            spans.extend(span for r in body.resource_spans for s in r.scope_spans for span in s.spans)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    Thread(target=collector.serve_forever, daemon=True).start()
    os.environ.update(
        LANGFUSE_PUBLIC_KEY="pk-lf-cuga-synthetic-loopback",
        LANGFUSE_SECRET_KEY="sk-lf-cuga-synthetic-loopback",  # pragma: allowlist secret
        LANGFUSE_BASE_URL=f"http://127.0.0.1:{collector.server_port}",
        LANGFUSE_MEDIA_UPLOAD_ENABLED="false",
        LANGFUSE_FLUSH_INTERVAL="60",
        LANGFUSE_TIMEOUT="2",
    )

    from langfuse import get_client

    import cuga.backend.storage.facade as facade
    from cuga.backend.observability import langfuse_sdk as lf

    client = get_client()
    lf.enabled = lambda: True  # the setting only: the client, the callbacks and the export are real
    facade._local_db_path = lambda: os.path.join(os.getcwd(), "cuga.db")  # noqa: SLF001 - never the real one
    facade._storage_mode = lambda: "local"  # noqa: SLF001
    settings_for_an_agent(pytest.MonkeyPatch(), Path.cwd())

    async def run() -> str:
        bench = await Bench({"status": status_of("1183")}).start()
        try:
            return (await bench.agent.invoke(STATUS, thread_id="traced")).answer
        finally:
            await bench.close()

    try:
        answer = asyncio.run(run())
        lf.flush()
    finally:
        client.shutdown()
        collector.shutdown()

    def kind(span: Any) -> str:
        return {a.key: a.value.string_value for a in span.attributes}.get("langfuse.observation.type", "")

    return {
        "answer": answer,
        "tools": [span.name for span in spans if kind(span) == "tool"],
        "traces": len({span.trace_id for span in spans}),
    }


# ── A long conversation that CUGA summarizes ─────────────────────────────────


class Summarizing(BaseChatModel):
    """Follows a plan, and writes a summary when CUGA asks for one. CUGA's summarizer needs a chat model of
    LangChain's: given anything else it falls back to a window of the newest messages. Where the model stands in
    its plan is its own count, since a summary takes the earlier tool replies out of the conversation."""

    plan: List[Any]
    seen: List[Any] = Field(default_factory=list)
    summaries: int = 0

    @property
    def _llm_type(self) -> str:
        return "summarizing"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self.bind()

    def _generate(self, messages: List[Any], stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
        if not any(isinstance(m, SystemMessage) and "## Operating" in str(m.content) for m in messages):
            self.summaries += 1
            said = AIMessage(content="The order desk is open, and the order was found.")
            return ChatResult(generations=[ChatGeneration(message=said)])
        self.seen.append(list(messages))
        screen, last = screen_and_reply(messages)
        chosen = self.plan[len(self.seen) - 1](screen, last)
        if isinstance(chosen, str):
            said = AIMessage(content=chosen)
        else:
            name, arguments = chosen
            call = {"name": name, "args": arguments, "id": f"call_{len(self.seen)}", "type": "tool_call"}
            said = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=said)])


async def test_a_long_conversation_that_is_summarized_still_asks_once_and_changes_once(monkeypatch):
    from cuga.config import settings

    summary = settings.context_summarization
    monkeypatch.setattr(summary, "enabled", True, raising=False)
    monkeypatch.setattr(summary, "trigger_messages", 8, raising=False)
    monkeypatch.setattr(summary, "keep_last_n_messages", 4, raising=False)
    bench = Bench({})
    bench.model = Summarizing(plan=cancelling("1182", "the customer asked"))
    await bench.start()
    try:
        done, approvals = await until_done(bench, TASK, "long")
    finally:
        await bench.close()

    assert bench.model.summaries >= 1, "the conversation was summarized on the way"
    replies = sum(isinstance(m, ToolMessage) for m in bench.model.seen[-1])
    assert replies < len(bench.model.seen) - 1, "and the last call was given fewer replies than were made"
    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00" and approvals == 1
    assert bench.opened[-1].cancellations == [("1182", "the customer asked")], "once"


if __name__ == "__main__" and sys.argv[1:] == ["traced"]:
    print(json.dumps(_traced_run()))

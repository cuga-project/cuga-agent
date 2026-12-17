"""Tool and hook observations in the exported trace (#1277): a tool observation is a child of the step that ran it,
and what runs during the call (lifecycle hooks, and what the hooks record) is nested under it.

Uses the real Langfuse client and exporter with a loopback OTLP receiver, in a subprocess (the client is a singleton).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_tool_and_hook_observations_are_nested(tmp_path):
    result = subprocess.run(
        [sys.executable, __file__],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": os.defpath,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "LANG": "C.UTF-8",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _exercise_loopback():
    import asyncio
    import gzip
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from typing import TypedDict

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    spans = []

    class Collector(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            body = ExportTraceServiceRequest.FromString(data)
            spans.extend(span for r in body.resource_spans for s in r.scope_spans for span in s.spans)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Collector) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        os.environ.update(
            LANGFUSE_PUBLIC_KEY="pk-lf-cuga-synthetic-loopback",
            LANGFUSE_SECRET_KEY="sk-lf-cuga-synthetic-loopback",
            LANGFUSE_BASE_URL=f"http://127.0.0.1:{server.server_port}",
            LANGFUSE_MEDIA_UPLOAD_ENABLED="false",
            LANGFUSE_FLUSH_INTERVAL="60",
            LANGFUSE_TIMEOUT="2",
        )
        from langchain_core.tools import tool
        from langfuse import get_client
        from langgraph.graph import END, START, StateGraph

        from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import (
            ToolCallTracker,
            make_recording_awaitable,
        )
        from cuga.backend.hooks import AgentHooks, HookRegistry, wrap_tools_with_hooks
        from cuga.backend.observability import langfuse_sdk as lf

        lf.enabled = lambda: True  # isolate the setting, not the client, callbacks, spans or exporter

        @tool
        async def lookup(value: int) -> dict:
            """Return the value."""
            return {"value": value}

        @tool
        async def refund(value: int) -> dict:
            """Refund the value."""
            return {"refunded": value}

        @tool
        async def provider_tool(value: int) -> dict:
            """A tool that records its own call, as a registry or MCP tool does."""
            ToolCallTracker.record_call("provider_tool", {"value": value}, {"ok": value}, app_name="shop")
            return {"ok": value}

        class Policy(AgentHooks):
            def before_tool_call(self, tool, args):
                lf.record_event("policy.verdict", input=args, output="checked")
                with lf.observation("policy.lookup", as_type="tool", input={"tool": tool}) as step:
                    step.update(output={"rule": "r1"})
                if tool == "refund":
                    return "refunds are not allowed"
                return None

            def after_tool_call(self, tool, args, result):
                return "checked by policy" if tool == "lookup" else None

        registry = HookRegistry([Policy()])
        hooked = {t.name: t for t in wrap_tools_with_hooks([lookup, refund], registry)}
        # a direct tool: the recorder is outside the hooks wrapper (prepare node)
        call_lookup = make_recording_awaitable(hooked["lookup"].coroutine, "lookup", param_names=["value"])
        call_refund = make_recording_awaitable(hooked["refund"].coroutine, "refund", param_names=["value"])
        # a provider tool: it records itself inside the hooks wrapper
        call_provider = wrap_tools_with_hooks([provider_tool], registry)[0].coroutine
        find_tools = lf.traced_tool(lambda query: asyncio.sleep(0, result=[query]), "find_tools", ["query"])

        class State(TypedDict, total=False):
            out: str

        async def sandbox(state: State) -> State:
            assert (await call_lookup(3))["hook_note"] == "checked by policy"
            try:
                await call_refund(5)
                raise AssertionError("refund was not blocked")
            except Exception as exc:
                assert "refunds are not allowed" in str(exc)
            assert await call_provider(value=7) == {"ok": 7}
            assert await find_tools("orders") == ["orders"]
            ToolCallTracker.record_call("late_tool", {"a": 1}, "done", duration_ms=5.0)
            return {"out": "done"}

        builder = StateGraph(State)
        builder.add_node("sandbox", sandbox)
        builder.add_edge(START, "sandbox")
        builder.add_edge("sandbox", END)
        graph = builder.compile()

        async def run():
            config = {"configurable": {}}
            with registry.run("thread"):
                async with lf.run_trace("cuga.invoke", "hello", "thread", config) as trace:
                    await graph.ainvoke({}, config=config)
                    trace.end("bye")

        asyncio.run(run())
        get_client().flush()

    by_id = {s.span_id: s for s in spans}
    names = [s.name for s in spans]

    def attr(span, key):
        return next((a.value.string_value for a in span.attributes if a.key == key), None)

    def one(name, parent=None):
        found = [
            s for s in spans if s.name == name and (parent is None or s.parent_span_id == parent.span_id)
        ]
        assert len(found) == 1, (name, parent.name if parent is not None else None, names)
        return found[0]

    def children(span):
        return sorted(s.name for s in spans if s.parent_span_id == span.span_id)

    step = one("sandbox")
    assert by_id[step.parent_span_id].name != "sandbox"

    # a direct tool with hooks: one tool observation under the step, the hooks and their records under the tool
    lookup_obs = one("lookup", step)
    assert attr(lookup_obs, "langfuse.observation.type") == "tool"
    assert json.loads(attr(lookup_obs, "langfuse.observation.input")) == {"value": 3}
    # the result as the agent sees it, with the note of the after_tool_call hook
    assert json.loads(attr(lookup_obs, "langfuse.observation.output")) == {
        "value": 3,
        "hook_note": "checked by policy",
    }
    assert children(lookup_obs) == ["hook.after_tool_call (Policy)", "hook.before_tool_call (Policy)"]
    before = one("hook.before_tool_call (Policy)", lookup_obs)
    assert json.loads(attr(before, "langfuse.observation.input")) == {"tool": "lookup", "args": {"value": 3}}
    assert json.loads(attr(before, "langfuse.observation.output")) == {"outcome": "observe"}
    assert children(before) == ["policy.lookup", "policy.verdict"]
    assert attr(one("policy.lookup", before), "langfuse.observation.type") == "tool"
    after = one("hook.after_tool_call (Policy)", lookup_obs)
    assert json.loads(attr(after, "langfuse.observation.input"))["result"] == {"value": 3}
    assert json.loads(attr(after, "langfuse.observation.output")) == {
        "outcome": "note",
        "message": "checked by policy",
    }
    assert lookup_obs.start_time_unix_nano <= before.start_time_unix_nano
    assert after.end_time_unix_nano <= lookup_obs.end_time_unix_nano

    # a blocked call: still one tool observation, with the error, and the hook that blocked under it
    refund_obs = one("refund", step)
    assert attr(refund_obs, "langfuse.observation.level") == "ERROR"
    assert "refunds are not allowed" in attr(refund_obs, "langfuse.observation.status_message")
    blocked = one("hook.before_tool_call (Policy)", refund_obs)
    assert json.loads(attr(blocked, "langfuse.observation.output")) == {
        "outcome": "block",
        "message": "refunds are not allowed",
    }

    # a tool that records itself inside the hooks wrapper fills the open observation: no second one
    provider_obs = one("provider_tool", step)
    assert json.loads(attr(provider_obs, "langfuse.observation.output")) == {"ok": 7}
    assert "shop" in attr(provider_obs, "langfuse.observation.metadata.app")
    assert children(provider_obs) == ["hook.after_tool_call (Policy)", "hook.before_tool_call (Policy)"]

    # find_tools has a tool observation; a call recorded after it ended is under the step too
    assert json.loads(attr(one("find_tools", step), "langfuse.observation.output")) == ["orders"]
    one("late_tool", step)

    assert names.count("hook.before_tool_call (Policy)") == 3
    assert (
        sum(attr(s, "langfuse.observation.type") == "tool" for s in spans) == 5 + 3
    )  # tools + policy.lookup


if __name__ == "__main__":
    _exercise_loopback()

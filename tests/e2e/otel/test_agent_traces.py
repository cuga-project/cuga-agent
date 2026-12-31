"""Traces of whole turns, through the server, the registry and a sandbox as separate processes."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

import pytest

from .conftest import SCRIPTS_DIR, child_env
from .trace_rules import Turn, check_turns, is_agent, read_spans

pytestmark = [pytest.mark.e2e, pytest.mark.otel_collector]

TRACE_ID, CALLER = "0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331"


def _env(collector, service_name: str, *, capture: bool = False) -> dict[str, str]:
    return {
        **collector.env(),
        "DYNACONF_OBSERVABILITY__TRACING": "otel",
        "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": service_name,
        "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": str(capture).lower(),
        "DYNACONF_POLICY__ENABLED": "false",
        "CUGA_MOCK_LLM": "true",
    }


@pytest.fixture
def registry(tmp_path):
    """Start the registry with an MCP server under each name; gives ``(process, port)``."""
    processes = []

    def _start(env: dict[str, str], *servers: str) -> tuple[subprocess.Popen, int]:
        directory = tmp_path / "registry"
        directory.mkdir()
        config = {
            "mcpServers": {
                name: {
                    "command": sys.executable,
                    "args": [str(SCRIPTS_DIR / "accounts_mcp.py")],
                    "transport": "stdio",
                    "description": "Accounts",
                }
                for name in servers or ("digital_sales",)
            }
        }
        (directory / "mcp.yaml").write_text(json.dumps(config))
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        app = "cuga.backend.tools_env.registry.registry.api_registry_server:app"
        with (directory / "log").open("w") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", app, "--host", "127.0.0.1", "--port", str(port)],
                cwd=directory,
                env={**child_env(directory), **env, "MCP_SERVERS_FILE": str(directory / "mcp.yaml")},
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        processes.append(process)
        deadline = time.monotonic() + 90
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/applications", timeout=5).close()
                return process, port
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, (directory / "log").read_text()
                time.sleep(0.3)

    yield _start
    for process in processes:
        process.kill()
        process.wait()


def _spans(collector, service_name: str) -> list[dict]:
    return [
        {**span, "scope": scope.get("scope", {}).get("name", "")}
        for request in collector.requests("traces", service_name)
        for resource in json.loads(request)["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    ]


def _path(spans: list[dict], name: str) -> list[str]:
    """The names from the only span ``name`` up to the root that arrived."""
    by_id = {span["spanId"]: span for span in spans}
    (span,) = [s for s in spans if s["name"] == name]
    path = [name]
    while span := by_id.get(span.get("parentSpanId", "")):
        path.append(span["name"])
    return path


def _wait_for(collector, service_name: str, *names: str) -> list[dict]:
    assert collector.wait_for(
        lambda: set(names) <= {span["name"] for span in _spans(collector, service_name)}
    ), {span["name"] for span in _spans(collector, service_name)}
    collector.settle()
    return _spans(collector, service_name)


def _check_steps(spans: list[dict], capture: bool) -> None:
    """With content on, each step says what went in and what came out, unless it failed. Otherwise none does."""
    names = ("input.value", "input.mime_type", "output.value", "output.mime_type")
    if not capture:
        assert not [span["name"] for span in spans if set(names) & set(span["attributes"])]
        return
    steps = {"policy_check", "review", "run_hook", "prepare_context", "route", "prepare_final_answer"}
    found = [span for span in spans if span["name"].split(" ")[0] in steps]
    assert found
    for span in found:
        has = [name for name in names if name in span["attributes"]]
        failed = span["name"].startswith("run_hook") and span.get("status", {}).get("code") == 2
        assert has == list(names[:2] if failed else names), (span["name"], has)


def _stop(process: subprocess.Popen) -> None:
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=30)


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
def test_one_turn_is_one_trace(collector, run_cuga, registry, service_name, capture):
    env = _env(collector, service_name, capture=capture)
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    run_cuga("turn.py", f"00-{TRACE_ID}-{CALLER}-01", "/stream", env=env)
    _stop(process)
    spans = _wait_for(collector, service_name, "POST /stream", "POST /functions/call")

    turn = [span for span in spans if span["traceId"] == TRACE_ID]
    assert {span["traceId"] for span in spans if span["scope"] == "cuga"} == {TRACE_ID}
    assert [span["parentSpanId"] for span in turn if span["name"] == "POST /stream"] == [CALLER]
    # Exactly one span for the tool, although the registry runs it: its request is the child of that span.
    assert _path(turn, "POST /functions/call") == [
        "POST /functions/call",
        "execute_tool digital_sales_my_accounts",
        "execute_tool execute_code",
        "cuga.node CugaLite",
        "invoke_agent CugaAgent",
        "POST /stream",
    ]
    chats = [span for span in turn if span["name"].startswith("chat ")]
    names = {span["spanId"]: span["name"] for span in turn}
    assert chats and {names[span["parentSpanId"]] for span in chats} == {"cuga.node CugaLite"}
    steps = {names[s["spanId"]] for s in turn if s["scope"] == "cuga"} - {span["name"] for span in chats}
    assert steps == {
        "POST /stream", "invoke_agent CugaAgent", "route", "cuga.node CugaLite", "prepare_context", "prepare_final_answer",
        "execute_tool execute_code", "execute_tool digital_sales_my_accounts", "POST /functions/call",
    }  # fmt: skip
    assert not [span["name"] for span in turn if span.get("status", {}).get("code") == 2]

    _check_steps(read_spans(collector.requests("traces", service_name)), capture)
    received = "".join(
        r for signal in ("traces", "metrics", "logs") for r in collector.requests(signal, service_name)
    )
    assert "SECRET" not in received
    assert "gen_ai.client.inference.duration" in received and "gen_ai.execute_tool.duration" in received
    for text in ("TEXT-QUESTION", "TEXT-RESULT", "There are 50 accounts", "await digital_sales_my_accounts"):
        assert (text in received) == capture, text


def test_which_agent_answered(collector, run_cuga, registry, service_name):
    env = _env(collector, service_name) | {"DYNACONF_SUPERVISOR__REGISTRY_ENABLED": "true"}
    env |= {"CUGA_EVENTS_ENABLED": "true", "CUGA_RUN_ALLOW_UNAUTHENTICATED": "1"}  # /run is off by default
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    run_cuga("agents.py", env=env)
    _stop(process)
    _wait_for(collector, service_name, "POST /functions/call")
    spans = read_spans(collector.requests("traces", service_name))
    agents = {}
    for span in filter(is_agent, spans):
        names = ("gen_ai.agent.name", "cuga.agent.id", "gen_ai.agent.version")
        found = (span["name"], *(span["attributes"].get(name) for name in names))
        agents.setdefault(span["traceId"], []).append(found)

    server = [f"{number:032x}" for number in range(1, 9)]
    (sdk,) = set(agents) - set(server)
    assert {trace_id: sorted(found) for trace_id, found in agents.items()} == {
        server[0]: [("invoke_agent CugaAgent", "CugaAgent", "cuga-default", None)],
        server[1]: [("invoke_agent Sales two", "Sales two", "sales", "2")],
        server[2]: [("invoke_agent Support", "Support", "support", "1")],
        server[3]: [("invoke_agent Sales three", "Sales three", "sales", "3")],
        server[4]: [("invoke_agent Sales three", "Sales three", "sales", "draft")],
        server[5]: [
            ("invoke_agent Desk", "Desk", "desk", "1"),
            ("invoke_agent sales", "sales", "sales", "3"),
        ],
        server[6]: [("invoke_agent Main", "Main", "cuga-default", "1")],
        server[7]: [
            ("invoke_agent Front desk two", "Front desk two", "cuga", "2"),
            ("invoke_agent sales", "sales", "sales", "3"),
        ],
        # The same turn through the SDK: also one agent span.
        sdk: [("invoke_agent CugaAgent", "CugaAgent", None, None)],
    }
    names = (
        "CugaAgent",
        "Sales two",
        "Support",
        "Sales three",
        "Sales three",
        "Desk",
        "Main",
        "Front desk two",
    )
    turns = [
        Turn(trace_id, [], trace_id=trace_id, parent=CALLER, agent=name)
        for trace_id, name in zip(server, names)
    ]
    report = check_turns([*turns, Turn("sdk", [], trace_id=sdk)], spans)
    assert not report.broken and not report.model, report

    # Every tool has the name of the agent that called it.
    for trace_id, names in (
        (server[1], {"Sales two"}),
        (server[2], {"Support"}),
        (server[5], {"Desk", "sales"}),
    ):
        tools = [s for s in spans if s["traceId"] == trace_id and s["name"].startswith("execute_tool ")]
        assert {tool["attributes"].get("gen_ai.agent.name") for tool in tools} == names

    received = "".join(
        r for signal in ("traces", "metrics", "logs") for r in collector.requests(signal, service_name)
    )
    assert "TEXT-QUESTION" not in received


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
def test_how_a_turn_of_the_server_ended(collector, run_cuga, registry, service_name, capture):
    env = _env(collector, service_name, capture=capture) | {"DYNACONF_POLICY__ENABLED": "true"}
    env |= {"DYNACONF_SUPERVISOR__REGISTRY_ENABLED": "true"}
    env |= {"DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT": "json"}
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    output = run_cuga("outcomes.py", env=env).stdout
    _stop(process)
    _wait_for(collector, service_name, "POST /functions/call")
    spans = read_spans(collector.requests("traces", service_name))
    agents = {int(span["traceId"], 16): span for span in spans if is_agent(span)}
    # The tool needs an approval: the user allows it once, and denies it once. A supervisor also asks before it
    # delegates. The last question is forbidden.
    expected = ["paused", "answered", "paused", "blocked", "paused", "blocked"]
    found = [agents[number]["attributes"].get("cuga.outcome") for number in sorted(agents)]
    assert found == expected and len([s for s in spans if is_agent(s)]) == 6, found
    assert not [span["name"] for span in agents.values() if span.get("status", {}).get("code") == 2]
    # A turn after a pause is a trace of its own, in the same conversation.
    threads = json.loads(output.split("THREADS ")[1].splitlines()[0])
    for turn, thread in ((1, "1"), (2, "1"), (3, "3"), (4, "3"), (5, "5")):
        assert agents[turn]["attributes"]["gen_ai.conversation.id"] == threads[thread]

    checks = {
        (int(s["traceId"], 16), s["attributes"].get("cuga.outcome")): s
        for s in spans
        if s["name"] == "policy_check"
    }
    for check in ((1, "approval_required"), (2, "approved"), (4, "denied"), (6, "blocked")):
        assert 0 < checks[check]["attributes"]["cuga.policy.confidence"] <= 1, (check, checks[check])
    received = "".join(collector.requests("traces", service_name))
    if not capture:
        for text in (
            "TEXT-QUESTION",
            "Not allowed.",
            "There are 50 accounts",
            "May I?",
            "user_reply",
            "Keyword-triggered",
        ):
            assert text not in received, text
        return
    # What the user answered is the input of the turn that goes on.
    for turn, confirmed in ((2, True), (4, False)):
        (question,) = json.loads(agents[turn]["attributes"]["gen_ai.input.messages"])
        assert question == {"role": "user", "parts": [{"type": "user_reply", "confirmed": confirmed}]}, (
            question
        )
        assert "TEXT-QUESTION" in str(agents[turn - 1]["attributes"]["gen_ai.input.messages"])
    for check, found in checks.items():
        output = json.loads(found["attributes"]["output.value"])
        assert output.get("reasoning") or check[1] == "no_match", (check, output)
        assert output.get("confidence") == found["attributes"].get("cuga.policy.confidence"), (check, output)


@pytest.mark.parametrize("path", ["/run", "/a2a"])
def test_a_turn_whose_reader_stops_at_the_answer_is_complete(
    collector, run_cuga, registry, service_name, path
):
    # These routes stop reading the stream at the answer: that is not a cancelled turn.
    env = _env(collector, service_name, capture=True)
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    env |= {"CUGA_EVENTS_ENABLED": "true", "CUGA_RUN_ALLOW_UNAUTHENTICATED": "1"}  # /run is off by default
    run_cuga("turn.py", f"00-{TRACE_ID}-{CALLER}-01", path, env=env)
    _stop(process)
    spans = _wait_for(collector, service_name, f"POST {path}", "invoke_agent CugaAgent")
    assert _path(spans, "invoke_agent CugaAgent") == ["invoke_agent CugaAgent", f"POST {path}"]
    (run,) = [json.dumps(span) for span in spans if span["name"] == "invoke_agent CugaAgent"]
    assert "cancelled" not in run and "There are 50 accounts" in run, run


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
def test_a_tool_call_from_a_sandbox_is_in_the_trace_of_the_agent(
    collector, run_cuga, registry, service_name, capture
):
    env = _env(collector, service_name, capture=capture)
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    env["DYNACONF_SERVER_PORTS__FUNCTION_CALL_HOST"] = f"http://127.0.0.1:{port}"
    run_cuga("sandbox.py", env=env)
    _stop(process)
    spans = _wait_for(
        collector, service_name, "execute_tool digital_sales_my_accounts", "execute_tool execute_code"
    )
    assert _path(spans, "execute_tool digital_sales_my_accounts") == [
        "execute_tool digital_sales_my_accounts",
        "POST /functions/call",
        "execute_tool execute_code",
        "invoke_agent CugaAgent",
    ]
    received = "".join(collector.requests("traces", service_name))
    assert "SECRET" not in received
    for text in ("TEXT-ARGUMENT", "TEXT-RESULT"):
        assert (text in received) == capture, text


def test_the_registry_and_its_caller_record_json_text(collector, run_cuga, registry, service_name):
    env = _env(collector, service_name, capture=True)
    env["DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT"] = "json"
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    env["DYNACONF_SERVER_PORTS__FUNCTION_CALL_HOST"] = f"http://127.0.0.1:{port}"
    run_cuga("sandbox.py", env=env)
    _stop(process)
    tool, code = "execute_tool digital_sales_my_accounts", "execute_tool execute_code"
    _wait_for(collector, service_name, tool, code)
    spans = {span["name"]: span for span in read_spans(collector.requests("traces", service_name))}
    assert spans[tool]["traceId"] == spans[code]["traceId"]
    # The registry records the tool, and the process of the agent records the code.
    arguments, result = "gen_ai.tool.call.arguments", "gen_ai.tool.call.result"
    recorded = [spans[tool]["attributes"][arguments], spans[tool]["attributes"][result]]
    recorded.append(spans[code]["attributes"][arguments])
    assert all(isinstance(value, str) for value in recorded), recorded
    given, returned, ran = map(json.loads, recorded)
    assert given == {"note": "TEXT-ARGUMENT", "api_key": "***"}
    assert "TEXT-RESULT" in returned[0]["text"] and "digital_sales_my_accounts" in ran["code"]
    assert "SECRET" not in "".join(collector.requests("traces", service_name))


def test_the_input_and_output_of_the_steps_of_a_supervisor(collector, run_cuga, registry, service_name):
    # A whole turn of the server: the steps of the supervisor, and those of the agent that it calls.
    env = _env(collector, service_name, capture=True)
    env |= {"DYNACONF_POLICY__ENABLED": "true", "DYNACONF_SUPERVISOR__REGISTRY_ENABLED": "true"}
    env |= {"CUGA_EVENTS_ENABLED": "true", "CUGA_RUN_ALLOW_UNAUTHENTICATED": "1"}  # /run is off by default
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    run_cuga("agents.py", env=env)
    _stop(process)
    _wait_for(collector, service_name, "POST /functions/call")
    spans = read_spans(collector.requests("traces", service_name))
    _check_steps(spans, True)
    names = {span["spanId"]: span["name"] for span in spans}
    turn = [span for span in spans if span["traceId"] == f"{6:032x}"]

    def steps(name: str, parent: str) -> list[tuple[str, str]]:
        found = [s for s in turn if s["name"] == name and names[s["parentSpanId"]] == parent]
        found.sort(key=lambda s: int(s["startTimeUnixNano"]))
        return [(s["attributes"]["input.value"], s["attributes"]["output.value"]) for s in found]

    question = "list all my accounts, how many are there? TEXT-QUESTION"
    answer, nothing = "There are 50 accounts in total.", json.dumps({"decision": "no_match"})
    no_policy = json.dumps({"decision": "no_match", "reasoning": "No policies matched the current context"})
    assert steps("route", "invoke_agent Desk") == [(question, "CugaSupervisor")]
    for agent, loop, tool in (
        ("Desk", "CugaSupervisor", "delegate_to_sales"),
        ("sales", "CugaLite", "digital_sales_my_accounts"),
    ):
        ((asked, prepared),) = steps("prepare_context", f"cuga.node {loop}")
        assert asked == question and tool in json.loads(prepared)["tools"], prepared
        assert question not in json.loads(prepared)["prompt"]
        ((code, decision),) = steps("policy_check", f"cuga.node {loop}")
        assert f"await {tool}(" in code and decision == nothing
        assert steps("prepare_final_answer", f"invoke_agent {agent}") == [(answer, answer)]
    assert steps("policy_check", "prepare_context") == [(question, no_policy)] * 2


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
def test_policies_reviews_and_hooks(collector, run_cuga, service_name, capture):
    env = _env(collector, service_name, capture=capture) | {"DYNACONF_POLICY__ENABLED": "true"}
    env["DYNACONF_EVOLVE__ENABLED"] = "false"
    for setting in ("REFLECTION_ENABLED", "PRE_EXECUTE_VERIFY_ENABLED", "CUGA_LITE_NL_AUTO_CONTINUE"):
        env[f"DYNACONF_ADVANCED_FEATURES__{setting}"] = "true"
    assert "CHECKS DONE" in run_cuga("checks.py", env=env).stdout
    collector.settle()
    spans = read_spans(collector.requests("traces", service_name))
    traces = {s["attributes"]["gen_ai.conversation.id"]: s["traceId"] for s in filter(is_agent, spans)}
    report = check_turns([Turn(thread, [], trace_id=trace_id) for thread, trace_id in traces.items()], spans)
    assert set(traces) == {"one", "two"} and not report.broken and not report.model, report

    names = {span["spanId"]: span["name"] for span in spans}

    def found(thread: str, operation: str, *attributes: str) -> list[tuple]:
        """(parent, attributes ..., is an error), in the order of time."""
        steps = [s for s in spans if s["traceId"] == traces[thread] and s["name"].split(" ")[0] == operation]
        return [
            (
                names[s["parentSpanId"]],
                *(s["attributes"].get(name) for name in attributes),
                s.get("status", {}).get("code") == 2,
            )
            for s in sorted(steps, key=lambda s: int(s["startTimeUnixNano"]))
        ]

    agent, loop = "invoke_agent CugaAgent", "cuga.node CugaLite"
    policy = ("cuga.policy.type", "cuga.policy.name", "cuga.policy.stage", "cuga.outcome")
    checks = found("one", "policy_check", *policy)
    no_approval = (loop, "tool_approval", None, "tool", "no_match", False)  # of each of the two code blocks
    assert checks[:4] == [
        ("prepare_context", "playbook", "Steps", "input", "applied", False),
        no_approval,
        no_approval,
        ("execute_tool accounts_delete", "tool_guide", None, "tool", "blocked", False),
    ], checks
    assert [check[1:] for check in checks[4:]] == [("output_formatter", "Nice", "output", "applied", False)]
    assert found("two", "policy_check", *policy, "error.type") == [
        ("prepare_context", None, None, "input", None, "ConnectionError", True),
        (loop, "tool_approval", "Tool approval check failed", "tool", "approval_required", "ConnectionError", True),
    ]  # fmt: skip
    checked = [s["attributes"] for s in spans if s["name"] == "policy_check"]
    assert all(("cuga.policy.id" in c) == ("cuga.policy.name" in c) for c in checked), checked
    ids = {c["cuga.policy.name"]: c["cuga.policy.id"] for c in checked if "cuga.policy.id" in c}
    sure = {c["cuga.policy.name"]: c.get("cuga.policy.confidence") for c in checked if "cuga.policy.id" in c}
    assert sure.pop("Tool approval check failed") is None and all(0 < c <= 1 for c in sure.values()), sure
    assert ids.pop("Tool approval check failed") == "tool_approval_check_failed"  # of CUGA, not of a policy
    assert ids["Steps"].startswith("playbook_") and ids["Nice"].startswith("output_formatter_"), ids
    assert found("one", "review", "gen_ai.evaluation.name", "gen_ai.evaluation.score.label") == [
        (loop, "pre_execute_verify", "revise", False),
        (loop, "pre_execute_verify", "ok", False),
        (loop, "reflection", None, False),
        (loop, "auto_continue", "finalize", False),
    ]
    hooks = found("one", "run_hook", "cuga.hook.name", "cuga.hook.class", "cuga.outcome")
    assert hooks == [
        (agent, "on_user_message", "Watch", "observe", False),
        (loop, "before_llm_call", "Watch", None, True),
        (loop, "before_llm_call", "Watch", None, True),
        ("execute_tool accounts_post", "after_tool_call", "Watch", "note", False),
        (loop, "before_llm_call", "Watch", None, True),
        (agent, "before_reply", "Watch", "rewrite", False),
    ], hooks
    tools = {s["name"]: s for s in spans if s["name"].startswith("execute_tool accounts_")}
    blocked = tools["execute_tool accounts_delete"]
    assert blocked["attributes"]["cuga.outcome"] == "blocked" and not blocked.get("status", {}).get("code")
    # A review points to what it judged.
    judged = [
        names[s["links"][0]["spanId"]].split(" ")[0]
        for s in sorted(spans, key=lambda s: int(s["startTimeUnixNano"]))
        if s["name"].startswith("review")
    ]
    assert judged == ["chat", "chat", "execute_tool", "chat"], judged

    _check_steps(spans, capture)
    received = "".join(
        r for signal in ("traces", "metrics", "logs") for r in collector.requests(signal, service_name)
    )
    assert "SECRET" not in received
    if not capture:
        assert "TEXT" not in received
        return
    for text in ("ALERT", "ADVICE", "DETAIL", "BROKEN", "NOTE", "REWRITTEN", "STORE", "RESULT", "ARGUMENT"):
        assert f"TEXT-{text}" in received, text
    # The text of a review is on the review, and in its event.
    (alert,) = [
        s for s in spans if s["attributes"].get("gen_ai.evaluation.explanation") == "TEXT-ALERT password=***"
    ]
    (event,) = alert["events"]
    assert event["name"] == "gen_ai.evaluation.result" and "TEXT-ALERT password=***" in json.dumps(event)


@pytest.mark.skipif(not os.environ.get("CUGA_E2E_EXECD_URL"), reason="No execd sandbox: see README.md")
def test_a_turn_with_code_in_a_real_execd_sandbox(collector, run_cuga, registry, service_name):
    env = _env(collector, service_name, capture=True)
    process, port = registry(env)
    env["DYNACONF_SERVER_PORTS__REGISTRY"] = str(port)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env |= {
        "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE": "execd",
        "DYNACONF_ADVANCED_FEATURES__EXECD_URL": os.environ["CUGA_E2E_EXECD_URL"],
        "DYNACONF_ADVANCED_FEATURES__SANDBOX_CALLBACK_URL": f"http://host.docker.internal:{port}",
    }
    run_cuga("execd.py", str(port), f"00-{TRACE_ID}-{CALLER}-01", env=env)
    _stop(process)
    spans = _wait_for(collector, service_name, "POST /functions/call", "execute_tool delete")
    turn = [span for span in spans if span["traceId"] == TRACE_ID]
    assert _path(turn, "POST /functions/call") == [
        "POST /functions/call",
        "execute_tool digital_sales_my_accounts",
        "execute_tool execute_code",
        "cuga.node CugaLite",
        "invoke_agent CugaAgent",
        "POST /stream",
    ]
    assert not [span["name"] for span in turn if span.get("status", {}).get("code") == 2]
    by_name = {span["name"]: span for span in read_spans(collector.requests("traces", service_name))}
    # The tool that a hook blocks is not an error. The code is: only the text of the error comes back from execd.
    blocked = [span for span in spans if span["traceId"] == by_name["execute_tool delete"]["traceId"]]
    assert _path(blocked, "execute_tool delete")[1:] == [
        "execute_tool execute_code",
        "invoke_agent CugaAgent",
    ]
    codes = {s["name"]: s.get("status", {}).get("code") for s in blocked}
    assert by_name["execute_tool delete"]["attributes"]["cuga.outcome"] == "blocked"
    assert (codes["execute_tool delete"], codes["execute_tool execute_code"]) == (None, 2), codes
    kinds = {
        span["attributes"].get("cuga.sandbox.kind")
        for span in read_spans(collector.requests("traces", service_name))
        if span["name"] == "execute_tool execute_code"
    }
    assert kinds == {"execd"}


def test_a_registry_that_stops_right_after_a_call_sends_its_span(collector, registry, service_name):
    # The exporter sends every 5 s, and `cuga` kills the registry 3 s after SIGTERM.
    process, port = registry(_env(collector, service_name))
    body = {"app_name": "digital_sales", "function_name": "digital_sales_my_accounts", "args": {}}
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/functions/call",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "traceparent": "malformed"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert len(json.loads(response.read())["accounts"]) == 50
    body["function_name"] = "SECRET text of the model"  # a tool that the registry does not have
    unknown = urllib.request.Request(
        request.full_url, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(unknown, timeout=30).close()
    except urllib.error.HTTPError:
        pass
    started = time.monotonic()
    _stop(process)
    assert time.monotonic() - started < 3
    spans = _wait_for(collector, service_name, "POST /functions/call")
    for name in ("digital_sales_my_accounts", "unknown_tool"):
        assert _path(spans, f"execute_tool {name}")[1:] == ["POST /functions/call"]
    received = [r for data in ("traces", "metrics", "logs") for r in collector.requests(data, service_name)]
    assert "SECRET" not in "".join(received)


def test_every_tool_of_the_registry_is_recorded_by_name(collector, registry, service_name):
    process, port = registry(_env(collector, service_name), "digital_sales", "second")
    url = f"http://127.0.0.1:{port}"

    def call(app: str, name: str) -> None:
        body = json.dumps({"app_name": app, "function_name": name, "args": {}}).encode()
        request = urllib.request.Request(f"{url}/functions/call", body, {"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(request, timeout=30).close()
        except urllib.error.HTTPError:
            pass

    known = []
    for app in ("digital_sales", "second"):
        with urllib.request.urlopen(f"{url}/applications/{app}/apis", timeout=30) as response:
            names = list(json.loads(response.read()))
        for name in names:
            call(app, name)
        known += names
    assert len(known) == 4
    unknown = [known[0].upper(), f"{known[0]} ", known[0].removeprefix("digital_sales_")]
    for name in unknown:
        call("digital_sales", name)
    _stop(process)
    spans = _wait_for(collector, service_name, "execute_tool unknown_tool")
    recorded = Counter(span["name"] for span in spans if span["name"].startswith("execute_tool"))
    assert recorded == Counter([f"execute_tool {name}" for name in known + ["unknown_tool"] * 3])

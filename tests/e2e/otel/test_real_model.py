"""Applications with a real model: their traces keep the rules of ``trace_rules.py``.

The model comes from the variables that CUGA itself reads. Without a key (a fork, a developer's machine) the tests
are skipped; with a key they run.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections import Counter
from types import SimpleNamespace

import pytest

from .conftest import REPO_ROOT
from .trace_rules import TOOL, Turn, check_content, check_tools, check_turns, is_agent, read_spans

pytestmark = [pytest.mark.e2e, pytest.mark.otel_collector]

KEYS = {"openai": "OPENAI_API_KEY", "groq": "GROQ_API_KEY", "watsonx": "WATSONX_APIKEY"}
MODEL = ("AGENT_SETTING_CONFIG", "MODEL_NAME", "OPENAI_BASE_URL", "WATSONX_PROJECT_ID", "WATSONX_URL")


@pytest.fixture
def model_env() -> dict[str, str]:
    """The variables of the model. An empty one is a secret that GitHub does not give to a fork."""
    env = {name: os.environ[name] for name in (*KEYS.values(), *MODEL) if os.environ.get(name)}
    keys = [name for name in KEYS.values() if name in env]
    if not keys:
        pytest.skip(f"No key of a model provider: none of {', '.join(KEYS.values())} is set")
    file = env.get("AGENT_SETTING_CONFIG", "settings.openai.toml")
    settings = (REPO_ROOT / "src/cuga/configurations/models" / file).read_text(encoding="utf-8")
    platform = tomllib.loads(settings)["agent"]["code"]["model"]["platform"]
    assert KEYS.get(platform) in keys, (
        f"{file} selects {platform!r}, but the keys are {keys}: see KEYS and MODEL"
    )
    if "OPENAI_BASE_URL" not in env:
        env["OPENAI_BASE_URL"] = "https://api.openai.com/v1"  # child_env() points it at a closed port
    return env


@pytest.fixture
def run_turns(collector, run_cuga, model_env, service_name, tmp_path):
    return _runner(collector, run_cuga, model_env, service_name, tmp_path)


def _runner(collector, run_cuga, model_env, service_name, tmp_path):
    def _run(kind: str) -> tuple[list[Turn], list[dict]]:
        """Run the application; once more when the model gave no answer or did not use the tool."""
        problems = []
        for attempt in ("first", "second"):
            name = f"{service_name}-{attempt}"
            (tmp_path / "tools.log").write_text("")
            env = {
                **model_env,
                **collector.env(),
                "OTEL_SERVICE_NAME": name,
                "DYNACONF_OBSERVABILITY__TRACING": "otel",
                "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": name,
                "DYNACONF_POLICY__ENABLED": "false",
            }
            output = run_cuga("real_model.py", kind, env=env).stdout
            told = json.loads(output.splitlines()[-1])
            ran = Counter((tmp_path / "tools.log").read_text().split())
            # The process has ended, so it has sent everything.
            collector.settle()
            requests = [
                r for signal in ("traces", "metrics", "logs") for r in collector.requests(signal, name)
            ]
            spans = read_spans(collector.requests("traces", name))
            turns = [
                Turn(
                    turn["name"],
                    [told["question"], told["tool_data"], turn["answer"]],
                    answered=bool(turn["answer"]),
                    trace_id=turn["trace_id"],
                    agent=told["agent"],
                )
                for turn in told["turns"]
            ]
            report = check_turns(turns, spans)
            errors = [turn["error"] for turn in told["turns"] if turn["error"]]
            assert not errors or any("a call of the model failed" in text for text in report.model), (
                f"the application failed, and no span of a failed model call arrived: {errors}"
            )
            # Also when the model failed: these rules do not need a model that answered.
            broken = [
                *report.broken,
                *check_tools(ran, spans),
                *check_content([t for turn in turns for t in turn.private], requests),
            ]
            assert not broken, "\n".join(broken)
            if report.model or ran.total() < len(turns):
                problems.append(f"{attempt} run: tools {dict(ran)}, {report.model}, {errors}")
                continue
            return turns, spans
        pytest.fail(
            "The MODEL or its provider, not tracing: no good answer in two runs.\n" + "\n".join(problems),
            pytrace=False,
        )

    return _run


def test_an_application_with_its_own_spans(run_turns):
    turns, spans = run_turns("sdk")
    assert len({turn.trace_id for turn in turns}) == 2
    for turn in turns:
        (root,) = [s for s in spans if s["traceId"] == turn.trace_id and not s.get("parentSpanId")]
        assert root["name"] == "handle request"


def test_a_supervisor_with_a_sub_agent(run_turns):
    turns, spans = run_turns("supervisor")
    by_id = {span["spanId"]: span for span in spans}
    (tool, *_) = [span for span in spans if span["name"] == TOOL + "get_order_status"]
    agents, above = [], tool
    while above := by_id.get(above.get("parentSpanId", "")):
        if is_agent(above):
            agents.append(above["name"])
    assert agents == ["invoke_agent orders", "invoke_agent desk"]


QUESTION, STATUS = "What is the status of order 4711?", "waiting at the harbour since Tuesday"


def _attempt(model_failed: bool, **root) -> tuple[dict, list[dict]]:
    """What an application prints, and its spans."""
    usage = {"gen_ai.request.model": "m", "gen_ai.usage.input_tokens": "3", "gen_ai.usage.output_tokens": "4"}
    failed = {"attributes": {"error.type": "RateLimitError"}, "status": {"code": 2}}
    name = {"gen_ai.agent.name": "CugaAgent"}
    spans = [
        {"name": "invoke_agent CugaAgent", "spanId": "agent", "attributes": name, **root},
        {
            "name": "chat m",
            "spanId": "chat",
            "parentSpanId": "agent",
            **(failed if model_failed else {"attributes": usage}),
        },
        {"name": TOOL + "get_order_status", "spanId": "tool", "parentSpanId": "agent", "attributes": {}},
    ]
    answer, error = ("", "RateLimitError: x") if model_failed else ("It waits.", None)
    turn = {"name": "invoke", "answer": answer, "error": error, "trace_id": "t"}
    told = {"agent": "CugaAgent", "question": QUESTION, "tool_data": STATUS, "turns": [turn]}
    return told, spans


@pytest.mark.parametrize(
    ("root", "tool_span", "expected"),
    [
        ({}, True, None),  # only the provider had a problem
        ({}, False, "0 spans arrived"),
        ({"parentSpanId": "gone"}, True, "orphan"),
        ({"attributes": {"gen_ai.tool.name": QUESTION}}, True, "content is off"),
    ],
)
def test_an_attempt_that_is_repeated_is_checked_too(tmp_path, root, tool_span, expected):
    attempts = [_attempt(True, **root), _attempt(False)]
    if not tool_span:
        attempts[0][1].pop()
    sent = []

    def run_cuga(*args, **kwargs):
        told, spans = attempts.pop(0)
        for span in spans:
            pairs = span["attributes"].items()
            span |= {
                "traceId": "t",
                "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in pairs],
            }
        sent[:] = [json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})]
        (tmp_path / "tools.log").write_text("get_order_status\n")
        return SimpleNamespace(stdout=json.dumps(told))

    collector = SimpleNamespace(
        env=dict, settle=lambda: None, requests=lambda signal, name: sent if signal == "traces" else []
    )
    run = _runner(collector, run_cuga, {}, "test", tmp_path)
    if expected:
        with pytest.raises(AssertionError, match=expected):
            run("sdk")
    else:
        run("sdk")
        assert not attempts

"""Applications with a real model: their traces keep the rules of ``trace_rules.py``.

The model comes from the variables that CUGA itself reads. Without a key (a fork, a developer's machine) the tests
are skipped; with a key they run.
"""

from __future__ import annotations

import json
import os
import tomllib
import warnings
from collections import Counter
from types import SimpleNamespace

import pytest

from . import conftest
from .conftest import REPO_ROOT, StillRuns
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


def _told(stdout: str) -> dict | None:
    """What the application printed last: see scripts/real_model.py."""
    try:
        told = json.loads(stdout.splitlines()[-1])
    except (IndexError, ValueError):
        return None
    return told if isinstance(told, dict) and "turns" in told else None


def _runner(collector, run_cuga, model_env, service_name, tmp_path):
    def _run(kind: str) -> tuple[list[Turn], list[dict]]:
        """Run the application; once more when the model failed, gave no good answer or did not use the tool."""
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
            try:
                output = run_cuga("real_model.py", kind, env=env).stdout
            except StillRuns as e:  # the killed process did not send the rest, so its trace cannot be checked
                if _told(e.stdout):
                    pytest.fail(f"CUGA did not exit after its answer: {e}", pytrace=False)
                cause = f"{attempt} run: the MODEL or its provider is slow, or CUGA hangs"
                if attempt == "first":  # the next run can be good, and then nobody would know
                    warnings.warn(cause, stacklevel=2)
                problems.append(f"{cause}: {e}")
                continue
            told = _told(output)
            assert told, f"no result in the output: {output[-4000:]}"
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
                    step_limit=turn["step_limit"],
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
            no_answer = report.model_failed or any(turn.step_limit for turn in turns)
            if no_answer or ran.total() < len(turns):
                cause = f"{attempt} run: the MODEL or its provider, not tracing"
                problems.append(f"{cause}: tools {dict(ran)}, {report.model}, {errors}")
                continue
            for fact in report.model:  # the run is good, and nobody would see them
                warnings.warn(fact, stacklevel=2)
            return turns, spans
        pytest.fail("No good answer in two runs.\n" + "\n".join(problems), pytrace=False)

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
    turn = {"name": "invoke", "answer": answer, "error": error, "trace_id": "t", "step_limit": False}
    told = {"agent": "CugaAgent", "question": QUESTION, "tool_data": STATUS, "turns": [turn]}
    return told, spans


def _collector(sent: list[dict]) -> SimpleNamespace:
    """Has received the spans that are in ``sent`` when it is asked."""

    def requests(signal, name):
        if signal != "traces":
            return []
        spans = [
            {
                **span,
                "traceId": "t",
                "attributes": [
                    {"key": k, "value": {"stringValue": v}} for k, v in span["attributes"].items()
                ],
            }
            for span in sent
        ]
        return [json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})]

    return SimpleNamespace(env=dict, settle=lambda: None, requests=requests)


def _run_attempts(tmp_path, attempts: list[tuple[dict, list[dict]]]) -> None:
    """Run the application with these attempts, and remove each one that was used."""
    sent = []

    def run_cuga(*args, **kwargs):
        told, sent[:] = attempts.pop(0)
        (tmp_path / "tools.log").write_text("get_order_status\n")
        return SimpleNamespace(stdout=json.dumps(told))

    _runner(_collector(sent), run_cuga, {}, "test", tmp_path)("sdk")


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
    if expected:
        with pytest.raises(AssertionError, match=expected):
            _run_attempts(tmp_path, attempts)
    else:
        _run_attempts(tmp_path, attempts)
        assert not attempts


EMPTY = {"gen_ai.request.model": "m", "gen_ai.usage.input_tokens": "3", "gen_ai.usage.output_tokens": "0"}


@pytest.mark.parametrize(
    ("chat", "turn", "told"),
    [
        ({"attributes": EMPTY}, {}, "invoke: an empty answer of the model"),
        (
            {"attributes": {"gen_ai.request.model": "m", "cuga.outcome": "cancelled"}},
            {},
            "invoke: a call of the model was cancelled",
        ),
        ({"attributes": EMPTY}, {"answer": ""}, None),
        ({"attributes": {"error.type": "RateLimitError"}, "status": {"code": 2}}, {}, None),
        ({"attributes": EMPTY}, {"step_limit": True}, None),  # the notice is no good answer
    ],
    ids=["empty", "cancelled", "no answer", "failed", "step limit"],
)
def test_only_a_failure_or_no_good_answer_repeats_an_attempt(tmp_path, chat, turn, told):
    """``told``: the warning of a good run. None: the attempt is repeated."""

    def attempt():
        result, spans = _attempt(False)
        result["turns"][0] |= turn
        return result, [*spans, {"name": "chat m", "spanId": "other", "parentSpanId": "agent", **chat}]

    attempts = [attempt(), attempt()]
    if told is None:
        with pytest.raises(pytest.fail.Exception, match="second run: the MODEL or its provider, not tracing"):
            _run_attempts(tmp_path, attempts)
    else:
        with pytest.warns(UserWarning) as warned:
            _run_attempts(tmp_path, attempts)
        assert [str(warning.message) for warning in warned] == [told]
    assert len(attempts) == (0 if told is None else 1)


HANGS = "import sys, time\nprint('LAST WORDS', file=sys.stderr, flush=True)\n{}\ntime.sleep(60)"


@pytest.fixture
def run_hanging(tmp_path, monkeypatch, run_cuga):
    """Attempts with the real run_cuga(): a process that prints ``result`` and hangs, then ``later``, then it hangs again."""
    monkeypatch.setattr(conftest, "SCRIPTS_DIR", tmp_path)

    def _run(result: str, *later: tuple[dict, list[dict]]) -> None:
        (tmp_path / "real_model.py").write_text(HANGS.format(f"print({result!r}, flush=True)"))
        attempts, sent = [None, *later], []

        def run(*args, env):
            if not (attempt := attempts.pop(0) if attempts else None):
                return run_cuga(*args, env=env, timeout=2)
            told, sent[:] = attempt
            (tmp_path / "tools.log").write_text("get_order_status\n")
            return SimpleNamespace(stdout=json.dumps(told))

        _runner(_collector(sent), run, {}, "test", tmp_path)("sdk")

    return _run


SLOW = "first run: the MODEL or its provider is slow, or CUGA hangs"


def test_a_run_that_does_not_end_in_time_is_repeated_with_a_warning(run_hanging):
    with pytest.warns(UserWarning, match=SLOW):
        run_hanging("some output", _attempt(False))


def test_each_run_without_a_good_answer_has_its_own_cause(run_hanging):
    with pytest.warns(UserWarning, match=SLOW), pytest.raises(pytest.fail.Exception) as error:
        run_hanging("")
    assert str(error.value).count("is slow, or CUGA hangs") == str(error.value).count("LAST WORDS") == 2
    with pytest.warns(UserWarning, match=SLOW), pytest.raises(pytest.fail.Exception) as error:
        run_hanging("", _attempt(True))
    assert SLOW in str(error.value) and "second run: the MODEL or its provider, not tracing" in str(
        error.value
    )


def test_a_process_that_hangs_after_its_answer_is_not_repeated(run_hanging):
    told, _ = _attempt(False)
    with pytest.raises(pytest.fail.Exception, match="(?s)CUGA did not exit after its answer.*LAST WORDS"):
        run_hanging(json.dumps(told), _attempt(False))

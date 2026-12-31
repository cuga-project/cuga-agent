"""The step-loop measurement tools in ``src/system_tests/profiling/step_loop``.

The tracer's arithmetic and the tables are checked with made-up spans. One test
runs a real two-step turn in a subprocess, so the tool is known to work against
the SDK as it is today.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

TOOL_DIR = Path(__file__).resolve().parents[2] / "src" / "system_tests" / "profiling" / "step_loop"


@pytest.fixture(scope="module")
def tools():
    """The two scripts, imported the way they import each other: from their own directory."""
    sys.path.insert(0, str(TOOL_DIR))
    try:
        import measure_step_loop
        import steptrace

        yield SimpleNamespace(measure=measure_step_loop, trace=steptrace)
    finally:
        sys.path.remove(str(TOOL_DIR))
        for name in ("measure_step_loop", "steptrace"):
            sys.modules.pop(name, None)


class _Clock:
    """A clock that returns the readings it was given, one per call."""

    def __init__(self, *readings: float) -> None:
        self._readings = list(readings)

    def __call__(self) -> float:
        return self._readings.pop(0)


def test_a_span_measures_the_time_between_two_clock_readings(tools):
    trace = tools.trace.StepTrace(clock=_Clock(10.0, 10.25))

    with trace.span("model", step=3, turn=1) as extra:
        extra["chars"] = 120

    (span,) = trace.spans
    assert (span.name, span.step, span.seconds) == ("model", 3, 0.25)
    assert span.attrs == {"turn": 1, "chars": 120}
    assert span.to_row()["chars"] == 120


def test_a_span_is_recorded_when_its_block_raises(tools):
    trace = tools.trace.StepTrace(clock=_Clock(1.0, 4.0))

    with pytest.raises(RuntimeError):
        with trace.span("tool"):
            raise RuntimeError("the tool failed")

    assert [s.seconds for s in trace.spans] == [3.0]


def test_record_refuses_a_span_that_ends_before_it_starts(tools):
    with pytest.raises(ValueError, match="ends before it starts"):
        tools.trace.StepTrace().record("model", 2.0, 1.0)


def test_totals_count_only_spans_that_lie_inside_the_window(tools):
    trace = tools.trace.StepTrace()
    trace.record("checkpoint", 1.0, 2.0, bytes=100)
    trace.record("checkpoint", 5.0, 5.5, bytes=40)
    trace.record("checkpoint", 9.0, 12.0, bytes=7)  # ends after the window
    trace.record("model", 5.0, 6.0)

    assert trace.total("checkpoint") == 4.5
    assert trace.total("checkpoint", within=(0.0, 10.0)) == 1.5
    assert trace.count("checkpoint", within=(0.0, 10.0)) == 2
    assert trace.sum_attr("checkpoint", "bytes", within=(0.0, 10.0)) == 140
    assert [s.start for s in trace.named("checkpoint")] == [1.0, 5.0, 9.0]


def test_percentile_is_the_nearest_rank(tools):
    values = [0.5, 0.1, 0.4, 0.2, 0.3]

    assert tools.trace.percentile(values, 0.5) == 0.3
    assert tools.trace.percentile(values, 0.95) == 0.5
    assert tools.trace.percentile([7.0], 0.95) == 7.0
    with pytest.raises(ValueError):
        tools.trace.percentile([], 0.5)
    assert tools.trace.describe([])["count"] == 0
    assert tools.trace.describe(values)["max"] == 0.5


@pytest.mark.parametrize("size", [200, 4000, 24000])
def test_a_page_is_close_to_the_requested_size_and_says_what_comes_next(tools, size):
    middle = tools.measure.page_text(2, 5, size)
    last = tools.measure.page_text(5, 5, size)

    assert size - 80 <= len(middle) <= size
    assert middle.splitlines()[-1] == "Next: read page 3."
    assert tools.measure.CODE_WORD in last.splitlines()[-1]


def test_each_tool_call_is_paired_with_the_model_calls_around_it(tools):
    trace = tools.trace.StepTrace()
    trace.record("model", 0.0, 1.0, chars=100, messages=2)
    trace.record("checkpoint", 1.1, 1.2, bytes=10)
    trace.record("tool", 1.5, 1.6)
    trace.record("checkpoint", 1.7, 1.9, bytes=30)
    trace.record("model", 2.0, 3.0, chars=250, messages=4)
    trace.record("tool", 3.25, 3.5)
    trace.record("checkpoint", 3.75, 4.25, bytes=99)  # still writing when the next model call starts
    trace.record("model", 4.0, 5.0, chars=400, messages=6)

    rows = tools.measure.step_rows(trace, (0.0, 5.0))

    assert [r["step"] for r in rows] == [1, 2]
    first, second = rows
    assert first["after_model_s"] == pytest.approx(0.5)
    assert first["after_tool_s"] == pytest.approx(0.4)
    assert first["overhead_s"] == pytest.approx(0.9)
    assert (first["checkpoint_writes"], first["checkpoint_bytes"]) == (2, 40)
    assert first["checkpoint_s"] == pytest.approx(0.3)
    assert first["prompt_chars"] == 100
    assert second["overhead_s"] == pytest.approx(0.75)
    assert second["checkpoint_writes"] == 0, "a write that outlasts the step is not charged to it"

    summary = tools.measure.summarise(trace, (0.0, 5.0), rows)
    assert (summary["steps"], summary["model_calls"]) == (2, 3)
    assert summary["turn_start_s"] == 0.0 and summary["turn_end_s"] == 0.0
    assert summary["saving_writes"] == 3 and summary["saved_bytes_total"] == 139
    assert summary["prompt_chars_last"] == 250


def _run(size: int, median: float, last_bytes: int) -> dict:
    spread = {
        "count": 3,
        "total": 3 * median,
        "mean": median,
        "median": median,
        "p95": median * 2,
        "max": median * 2,
    }
    return {
        "config": {"scenario": "run", "steps": 3, "size": size, "policy": False, "saver": "memory"},
        "summary": {
            "steps": 3,
            "overhead": spread,
            "model": spread,
            "overhead_first_mean_s": median,
            "overhead_last_mean_s": median * 2,
            "turn_start_s": 0.004,
            "turn_end_s": 0.006,
            "wall_s": 1.0,
            "prompt_chars_last": 9000,
            "checkpoint_bytes_last": last_bytes,
            "saved_bytes_total": last_bytes * 3,
        },
    }


def test_the_table_shows_the_median_of_the_repeats(tools):
    repeats = [_run(200, 0.005, 1000), _run(200, 0.009, 3000), _run(200, 0.007, 2000)]

    line = tools.measure.aggregate(repeats)
    table = tools.measure.format_table([line, tools.measure.aggregate([_run(4000, 0.02, 50000)])])

    assert line["repeats"] == 3
    assert line["overhead_median_s"] == 0.007
    assert line["saved_bytes_last_step"] == 2000
    assert line["saver_file_bytes"] is None
    rows = table.splitlines()
    assert len(rows) == 4 and rows[0].count("|") == rows[1].count("|") == rows[2].count("|")
    assert rows[2].split("|")[1:6] == [" 200 ", " off ", " memory ", " 3 ", " 7.0 "]
    assert "| 4000 |" in rows[3]


def _approved(median: float) -> dict:
    spread = {
        "count": 3,
        "total": 3 * median,
        "mean": median,
        "median": median,
        "p95": median * 2,
        "max": median * 2,
    }
    return {
        "config": {"scenario": "approve", "steps": 3, "size": 200, "policy": True, "saver": "memory"},
        "cycle_overhead": spread,
        "resume_to_tool": spread,
        "model_to_return": spread,
        "first_pause_s": median * 3,
    }


def test_the_number_of_steps_in_both_tables_is_the_median_of_the_repeats_too(tools):
    """A run can stop before its last step, so the repeats can differ in it. It was the first repeat's."""
    early = _run(200, 0.005, 1000)
    early["summary"]["steps"] = 1
    line = tools.measure.aggregate([early, _run(200, 0.009, 3000), _run(200, 0.007, 2000)])
    assert line["steps"] == 3

    stopped = _approved(0.001)
    stopped["cycle_overhead"] = {**stopped["cycle_overhead"], "count": 1}
    line = tools.measure.aggregate_approval([stopped, _approved(0.009), _approved(0.005)])
    assert line["cycle_overhead"]["count"] == 3


def test_the_approval_table_shows_the_median_of_the_repeats_as_well(tools, monkeypatch, capsys):
    """Every repeat ran, and the table showed the first of them."""
    repeats = iter([_approved(0.001), _approved(0.009), _approved(0.005)])
    monkeypatch.setattr(tools.measure, "run_config", lambda cfg, extra_env: next(repeats))
    asked = ["--scenario", "approve", "--sizes", "200", "--repeat", "3", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["measure_step_loop.py", *asked])

    tools.measure.main()

    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 3 and rows[0].count("|") == rows[1].count("|") == rows[2].count("|")
    assert rows[2].split("|")[1:8] == [" 200 ", " 3 ", " 5.0 ", " 10.0 ", " 5.0 ", " 5.0 ", " 15.0 "]
    assert next(repeats, None) is None, "all three repeats were run"


@pytest.mark.parametrize("kept_in", ["the environment", "a file"])
def test_a_worker_reads_the_key_that_was_named_also_from_openai_api_key(
    tools, tmp_path, monkeypatch, kept_in
):
    """The worker was given a stand-in in that variable after the key, so its model read the stand-in."""
    made_up = "made-up-for-a-test"
    model = {"name": "m", "base_url_env": "THE_BASE", "api_key_env": "OPENAI_API_KEY"}
    monkeypatch.setenv("THE_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("THE_KEY", made_up)
    extra = {}
    if kept_in == "a file":
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        (tmp_path / "env").write_text(f"OPENAI_API_KEY={made_up}\n")
        extra = tools.measure._read_env_file(str(tmp_path / "env"), ["THE_BASE", "OPENAI_API_KEY"])
    else:
        monkeypatch.setenv("OPENAI_API_KEY", made_up)

    env = tools.measure._worker_env({"scenario": "run", "policy": False, "model": model}, tmp_path, extra)
    other = tools.measure._worker_env(
        {"scenario": "run", "policy": False, "model": {**model, "api_key_env": "THE_KEY"}}, tmp_path, {}
    )
    scripted = tools.measure._worker_env({"scenario": "run", "policy": False, "model": None}, tmp_path, {})

    assert (env["OPENAI_API_KEY"], env["THE_BASE"]) == (made_up, "http://127.0.0.1:9/v1")
    # A key under a name of its own, and a run with no model, leave the stand-in where CUGA looks for a key.
    stand_in = scripted["OPENAI_API_KEY"]
    assert stand_in not in ("", made_up)
    assert (other["THE_KEY"], other["OPENAI_API_KEY"]) == (made_up, stand_in)


@pytest.mark.slow
def test_a_two_step_run_against_the_sdk_reports_two_steps(tools):
    """The worker builds a real ``CugaAgent`` in a subprocess. No model provider is contacted."""
    out = tools.measure.run_config(
        {
            "scenario": "run",
            "steps": 2,
            "size": 500,
            "policy": False,
            "warmup_steps": 0,
            "model": None,
            "saver": "memory",
        }
    )

    summary = out["summary"]
    assert out["error"] is None and out["answer_has_code_word"], out["answer"]
    assert (summary["steps"], summary["model_calls"], out["tool_calls_made"]) == (2, 3, 2)
    assert all(row["overhead_s"] > 0 for row in out["rows"])
    assert summary["checkpoint_bytes_last"] > summary["checkpoint_bytes_first"] > 0
    assert summary["prompt_chars_last"] > summary["prompt_chars_first"]
    assert out["largest_channels_last_step"], "the in-memory saver reports which channels it saved"

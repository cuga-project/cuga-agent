"""Traces of the stability tests (src/system_tests/e2e): ``start`` a collector before them, ``check`` the traces after.

The check is a step of its own: the stability tests may fail a few times because of the model, a trace may not.
The job uploads the logs of these tests, for everybody to read. So the traces stay out of that folder: only a report
goes there, with known operations, counts and problems, and no name of a span or value of an attribute.

    python tests/e2e/otel/stability_traces.py start env-file
    set -a; . ./env-file; set +a; pytest src/system_tests/e2e -m stability -n0
    python tests/e2e/otel/stability_traces.py check
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from collector import OtelCollector
from trace_rules import (
    NO_ANSWER,
    REGISTRY,
    Turn,
    check_content,
    check_tools,
    check_turns,
    counts,
    is_step_limit_notice,
    read_spans,
)

LOGS = Path(__file__).resolve().parents[3] / "src" / "system_tests" / "e2e" / "logs"
FOLDER = Path(tempfile.gettempdir()) / "cuga-stability-traces"
# The name in the configuration that each stack of servers sets up (cuga/backend/server/demo_manage_setup.py).
AGENTS = {"crm": "CRM Agent", "digital_sales": "Digital Sales Agent"}
TURNS, CONTAINER = FOLDER / "turns.jsonl", FOLDER / "container"
# The registry prints this before it does anything, with tracing on or off.
TOOL_CALL = re.compile(r"Received request to call function: (\S+) with args")


def start(env_file: str) -> None:
    shutil.rmtree(FOLDER, ignore_errors=True)
    FOLDER.mkdir(parents=True)
    collector = OtelCollector(FOLDER)
    collector.start()
    CONTAINER.write_text(collector.container)
    env = {
        **collector.env(),
        "DYNACONF_OBSERVABILITY__TRACING": "otel",
        "OTEL_BSP_SCHEDULE_DELAY": "500",  # ms; the tests kill a server that does not stop in 5 s
        "CUGA_STABILITY_TURNS_FILE": str(TURNS),
    }
    with open(env_file, "a", encoding="utf-8") as file:
        file.writelines(f"{name}={value}\n" for name, value in env.items())


def _is_no_answer(event: dict) -> bool:
    """The agent can say "Done." itself. Only as plain text, not in JSON, it is the text of the server."""
    answer = str(event["data"])
    return answer in NO_ANSWER and (answer != "Done." or bool(event.get("plain")))


def _failed_code(events: list[dict]) -> int:
    """At most so many code runs failed. The server sends an event with the code, then one with its output, but none
    when the run ended with an exception or a pause: so a code run without an output may have failed."""
    failed, open_run = 0, False
    for data in events:
        if output := str(data.get("execution_output") or ""):
            failed += "error" in output.lower()
            open_run = False
        elif data.get("code"):
            failed += open_run
            open_run = True
    return failed + open_run


def _turns() -> dict[str, list[Turn]]:
    """Test class -> its turns, as the tests wrote them: one line when a turn starts, one when it ends.

    Without the second line, or when its stream broke, code runs can be missing: then nobody knows how many failed.
    """
    found: dict[str, dict] = {}
    for line in TURNS.read_text(encoding="utf-8").splitlines() if TURNS.exists() else ():
        entry = json.loads(line)
        found.setdefault(entry["trace_id"], {"events": []}).update(entry)
    classes: dict[str, list[Turn]] = {}
    for entry in found.values():
        events = [(event.get("event"), event.get("data")) for event in entry["events"]]
        code = [data for name, data in events if name == "CodeAgent" and isinstance(data, dict)]
        answered = [
            event for event in entry["events"] if event.get("event") == "Answer" and event.get("data")
        ]
        answers = [str(event["data"]) for event in answered]
        outputs = [str(data.get("execution_output") or "") for data in code]
        turn = Turn(
            name=entry["test"],
            private=[entry["question"], *answers, *outputs, *(str(data.get("code") or "") for data in code)],
            answered=bool(answers),
            agent=AGENTS[entry["stack"]],
            trace_id=entry["trace_id"],
            parent=entry["span_id"],
            failed_code=_failed_code(code) if entry.get("complete") else None,
            step_limit=any(map(is_step_limit_notice, answers)),
            no_answer=bool(answered) and all(map(_is_no_answer, answered)),
        )
        classes.setdefault(entry["class"], []).append(turn)
    return classes


def check() -> int:
    collector = OtelCollector(FOLDER)
    if CONTAINER.exists():
        collector.container = CONTAINER.read_text()
        collector.settle()
        collector.stop()
    classes, spans = _turns(), read_spans(collector.requests("traces"))
    turns = [turn for some in classes.values() for turn in some]
    report = check_turns(turns, spans)
    lines = []
    for name, some in classes.items():
        logs = "".join(p.read_text(errors="replace") for p in (LOGS / name).glob("*.log"))
        ran = Counter(TOOL_CALL.findall(logs))
        ids = {turn.trace_id for turn in some}
        of_class = [span for span in spans if span["traceId"] in ids]
        report.broken += [f"{name}: {text}" for text in check_tools(ran, of_class)]
        requests = sum(span["name"] == REGISTRY for span in of_class)
        if requests != sum(ran.values()):
            report.broken.append(
                f"{name}: the registry ran {sum(ran.values())} tools, but recorded {requests}"
            )
        lines.append(f"{name}: {len(some)} turns, {len(of_class)} spans, tools of the registry: {dict(ran)}")
        lines += [f"    {n} x {operation}" for operation, n in counts(of_class).items()]
    received = [request for signal in ("traces", "metrics", "logs") for request in collector.requests(signal)]
    report.broken += check_content([text for turn in turns for text in turn.private], received)

    if not spans:
        report.broken.append("no trace arrived")
    if not turns:
        report.broken.append("the stability tests sent no question, or CUGA_STABILITY_TURNS_FILE was not set")
    no_answer = bool(turns) and not any(turn.answered for turn in turns)
    if no_answer:
        report.model.append("no turn got an answer, so the traces of a good turn are not checked")
    lines += [f"NOTE, no broken trace: {text}" for text in report.model]
    lines += [f"BROKEN TRACE: {text}" for text in report.broken]
    print("\n".join(lines))
    LOGS.mkdir(parents=True, exist_ok=True)
    (LOGS / "trace-report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if report.broken or no_answer else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["start"]:
        start(sys.argv[2] if len(sys.argv) > 2 else os.environ["GITHUB_ENV"])
    elif sys.argv[1:] == ["check"]:
        sys.exit(check())
    else:
        sys.exit(__doc__)

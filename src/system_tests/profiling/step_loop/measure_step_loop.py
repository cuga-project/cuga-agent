"""measure_step_loop.py — what one step costs in CUGA's function-calling loop.

One step is one model call followed by one tool call. By default a scripted
model asks for the tool and the tool returns an observation of a chosen size, so
no model provider is contacted: the time between the model's reply and the tool,
and between the tool and the next model call, is CUGA's own cost per step.

Every configuration runs in a fresh subprocess with an empty env file, a
temporary working directory and a temporary database, so a run reads nothing
from the checkout it is started in and leaves nothing behind.

Usage:
    uv run python src/system_tests/profiling/step_loop/measure_step_loop.py
    uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 50 --sizes 200,4000,24000
    uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --scenario approve --steps 10
    uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 8 --sizes 4000 \
        --model MODEL_NAME --base-url-env MY_BASE_URL --api-key-env MY_API_KEY --env-file .env
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import faulthandler
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from steptrace import StepTrace, describe

TOOL_NAME = "read_page"
CODE_WORD = "heron"
RESULTS_DIR = Path(__file__).resolve().parent / "results"


# ── The observation the tool returns ─────────────────────────────────────────


def page_text(page: int, last_page: int, size: int) -> str:
    """A listing of about ``size`` characters. The last line says what to do next."""
    closing = (
        f"This is the last page. The code word is {CODE_WORD}."
        if page >= last_page
        else f"Next: read page {page + 1}."
    )
    lines = [f"Page {page} of {last_page}."]
    used = len(lines[0]) + len(closing) + 2
    row = 0
    while True:
        row += 1
        line = f"[e{row}] row {row}: item {page}-{row}, quantity {(page * 7 + row * 3) % 97}, status open"
        if used + len(line) + 1 > size:
            break
        lines.append(line)
        used += len(line) + 1
    lines.append(closing)
    return "\n".join(lines)


# ── Worker: runs inside the fresh subprocess ─────────────────────────────────


def _chars(messages: List[Any]) -> int:
    return sum(len(m.content) if isinstance(m.content, str) else len(str(m.content)) for m in messages)


class _Bound:
    """What ``bind_tools`` returns: a runnable wrapping the model."""

    def __init__(self, model: "ScriptedModel") -> None:
        self._model = model

    async def ainvoke(self, messages: List[Any], config: Optional[dict] = None, **kwargs: Any) -> Any:
        return await self._model.ainvoke(messages, config=config, **kwargs)


class ScriptedModel:
    """Asks for one tool call per step and then answers. It never contacts a provider."""

    def __init__(self, trace: StepTrace) -> None:
        self._trace = trace
        self._turn = 0
        self._steps = 0
        self._asked = 0

    def start_turn(self, steps: int) -> None:
        self._turn += 1
        self._steps = steps
        self._asked = 0

    def bind_tools(self, tools: List[Any], **kwargs: Any) -> _Bound:
        return _Bound(self)

    async def ainvoke(self, messages: List[Any], config: Optional[dict] = None, **kwargs: Any) -> Any:
        from langchain_core.messages import AIMessage

        start = self._trace.now()
        self._asked += 1
        if self._asked <= self._steps:
            call = {
                "name": TOOL_NAME,
                "args": {"page": self._asked},
                "id": f"call_{self._turn}_{self._asked}",
                "type": "tool_call",
            }
            reply = AIMessage(content="", tool_calls=[call])
        else:
            reply = AIMessage(content=f"Read {self._steps} pages. The code word is {CODE_WORD}.")
        self._trace.record(
            "model", start, self._trace.now(), messages=len(messages), chars=_chars(messages), turn=self._turn
        )
        return reply


def _model_timer(trace: StepTrace) -> Any:
    """A callback handler that records one "model" span per call of a real chat model."""
    from langchain_core.callbacks import BaseCallbackHandler

    class ModelTimer(BaseCallbackHandler):
        def __init__(self) -> None:
            self._open: Dict[Any, Tuple[float, int, int]] = {}

        def on_chat_model_start(
            self, serialized: Any, messages: List[List[Any]], *, run_id: Any, **kwargs: Any
        ) -> None:
            batch = messages[0] if messages else []
            self._open[run_id] = (trace.now(), len(batch), _chars(batch))

        def on_llm_end(self, response: Any, *, run_id: Any, **kwargs: Any) -> None:
            opened = self._open.pop(run_id, None)
            if opened is None:
                return
            start, count, chars = opened
            usage: Dict[str, Any] = {}
            try:
                usage = dict(response.generations[0][0].message.usage_metadata or {})
            except (AttributeError, IndexError, TypeError):
                pass
            details = usage.get("input_token_details") or {}
            trace.record(
                "model",
                start,
                trace.now(),
                messages=count,
                chars=chars,
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
                cached_tokens=details.get("cache_read"),
            )

        def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
            opened = self._open.pop(run_id, None)
            if opened is not None:
                trace.record(
                    "model",
                    opened[0],
                    trace.now(),
                    messages=opened[1],
                    chars=opened[2],
                    error=type(error).__name__,
                )

    return ModelTimer()


def _timing_saver(trace: StepTrace) -> Any:
    """An in-memory saver that records one "checkpoint" span per write, with the bytes it serialized."""
    from langgraph.checkpoint.memory import InMemorySaver

    class TimingSaver(InMemorySaver):
        def put(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
            start = trace.now()
            saved = super().put(config, checkpoint, metadata, new_versions)
            end = trace.now()
            thread_id = config["configurable"]["thread_id"]
            namespace = config["configurable"]["checkpoint_ns"]
            sizes: Dict[str, int] = {}
            for channel, version in new_versions.items():
                blob = self.blobs.get((thread_id, namespace, channel, version))
                if blob is not None:
                    sizes[channel] = len(blob[1])
            trace.record(
                "checkpoint",
                start,
                end,
                kind="state",
                subgraph=bool(namespace),
                bytes=sum(sizes.values()),
                channels=len(new_versions),
                largest=sorted(sizes.items(), key=lambda item: -item[1])[:4],
            )
            return saved

        def put_writes(self, config: Any, writes: Any, task_id: str, task_path: str = "") -> None:
            start = trace.now()
            super().put_writes(config, writes, task_id, task_path)
            end = trace.now()
            cfg = config["configurable"]
            namespace = cfg.get("checkpoint_ns", "")
            stored = self.writes.get((cfg["thread_id"], namespace, cfg["checkpoint_id"]), {})
            size = sum(len(entry[2][1]) for key, entry in stored.items() if key[0] == task_id)
            trace.record(
                "checkpoint",
                start,
                end,
                kind="writes",
                subgraph=bool(namespace),
                bytes=size,
                channels=len(writes),
            )

    return TimingSaver()


def _timing_sqlite_saver(trace: StepTrace, path: str) -> Any:
    """A durable SQLite saver, as an async context manager, that records the time of each write."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    class TimingSqliteSaver(AsyncSqliteSaver):
        async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
            start = trace.now()
            saved = await super().aput(config, checkpoint, metadata, new_versions)
            trace.record("checkpoint", start, trace.now(), kind="state", channels=len(new_versions))
            return saved

        async def aput_writes(self, config: Any, writes: Any, task_id: str, task_path: str = "") -> None:
            start = trace.now()
            await super().aput_writes(config, writes, task_id, task_path)
            trace.record("checkpoint", start, trace.now(), kind="writes", channels=len(writes))

    return TimingSqliteSaver.from_conn_string(path)


def _page_tool(trace: StepTrace, last_page: int, size: int) -> Any:
    from langchain_core.tools import StructuredTool

    async def read_page(page: int) -> str:
        """Read one page of the report."""
        start = trace.now()
        text = page_text(page, last_page, size)
        trace.record("tool", start, trace.now(), page=page, chars=len(text))
        return text

    return StructuredTool.from_function(
        coroutine=read_page,
        name=TOOL_NAME,
        description="Read one page of the report. Pass the page number. Read one page per call.",
    )


def _real_model(spec: Dict[str, str]) -> Any:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=spec["name"],
        base_url=os.environ[spec["base_url_env"]],
        api_key=os.environ[spec["api_key_env"]],
        temperature=0,
        timeout=120,
        max_retries=1,
    )


def step_rows(trace: StepTrace, window: Tuple[float, float]) -> List[Dict[str, Any]]:
    """One row per tool call: the model call before it, the model call after it and what lies between."""
    low, high = window
    models = [s for s in trace.named("model") if s.start >= low and s.end <= high]
    tools = [s for s in trace.named("tool") if s.start >= low and s.end <= high]
    rows: List[Dict[str, Any]] = []
    for index, tool in enumerate(tools, start=1):
        before = [m for m in models if m.end <= tool.start]
        after = [m for m in models if m.start >= tool.end]
        if not before or not after:
            continue
        model, following = before[-1], after[0]
        between = (model.end, following.start)
        rows.append(
            {
                "step": index,
                "window": between,
                "model_s": model.seconds,
                "tool_s": tool.seconds,
                "after_model_s": tool.start - model.end,
                "after_tool_s": following.start - tool.end,
                "overhead_s": (tool.start - model.end) + (following.start - tool.end),
                "checkpoint_s": trace.total("checkpoint", within=between),
                "checkpoint_writes": trace.count("checkpoint", within=between),
                "checkpoint_bytes": trace.sum_attr("checkpoint", "bytes", within=between),
                "prompt_chars": model.attrs.get("chars"),
                "prompt_messages": model.attrs.get("messages"),
                "input_tokens": model.attrs.get("input_tokens"),
                "output_tokens": model.attrs.get("output_tokens"),
                "cached_tokens": model.attrs.get("cached_tokens"),
            }
        )
    return rows


def _largest_channels(trace: StepTrace, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Which state channels the last step saved, largest first. Empty for a saver that reports no sizes."""
    if not rows:
        return []
    low, high = rows[-1]["window"]
    found: List[Dict[str, Any]] = []
    for span in trace.named("checkpoint"):
        if span.start >= low and span.end <= high:
            for channel, size in span.attrs.get("largest", []):
                found.append({"channel": channel, "bytes": size, "subgraph": span.attrs.get("subgraph")})
    return sorted(found, key=lambda item: -item["bytes"])[:8]


def summarise(trace: StepTrace, window: Tuple[float, float], rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    low, high = window
    models = [s for s in trace.named("model") if s.start >= low and s.end <= high]
    overhead = [r["overhead_s"] for r in rows]
    edge = min(5, len(rows))
    summary: Dict[str, Any] = {
        "steps": len(rows),
        "model_calls": len(models),
        "wall_s": high - low,
        "turn_start_s": (models[0].start - low) if models else None,
        "turn_end_s": (high - models[-1].end) if models else None,
        "overhead": describe(overhead),
        "after_model": describe([r["after_model_s"] for r in rows]),
        "after_tool": describe([r["after_tool_s"] for r in rows]),
        "model": describe([m.seconds for m in models]),
        "tool": describe([r["tool_s"] for r in rows]),
        "checkpoint": describe([r["checkpoint_s"] for r in rows]),
        "overhead_first_mean_s": sum(overhead[:edge]) / edge if edge else None,
        "overhead_last_mean_s": sum(overhead[-edge:]) / edge if edge else None,
    }
    saves = [s for s in trace.named("checkpoint") if low <= s.start <= high]
    summary["saving_writes"] = len(saves)
    summary["saving_total_s"] = sum(s.seconds for s in saves)
    summary["saved_bytes_total"] = sum(s.attrs.get("bytes", 0) for s in saves)
    if rows:
        summary["checkpoint_share"] = sum(r["checkpoint_s"] for r in rows) / max(sum(overhead), 1e-12)
        summary["checkpoint_bytes_first"] = rows[0]["checkpoint_bytes"]
        summary["checkpoint_bytes_last"] = rows[-1]["checkpoint_bytes"]
        summary["checkpoint_bytes_total"] = sum(r["checkpoint_bytes"] for r in rows)
        summary["prompt_chars_first"] = rows[0]["prompt_chars"]
        summary["prompt_chars_last"] = rows[-1]["prompt_chars"]
    tokens_in = [m.attrs.get("input_tokens") for m in models if m.attrs.get("input_tokens") is not None]
    tokens_out = [m.attrs.get("output_tokens") for m in models if m.attrs.get("output_tokens") is not None]
    if tokens_in:
        summary["input_tokens_total"] = sum(tokens_in)
        summary["output_tokens_total"] = sum(tokens_out)
        summary["input_tokens_last"] = tokens_in[-1]
    return summary


def _approval(confirmed: bool) -> Any:
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType

    return ActionResponse(
        action_id="tool_approval",
        response_type=ActionType.CONFIRMATION,
        confirmed=confirmed,
        timestamp=datetime.datetime.now().isoformat(),
    )


def _task(steps: int) -> str:
    return (
        f"Read pages 1 to {steps} of the report with the {TOOL_NAME} tool, one page per call and in order. "
        "Then reply with the code word that the last page gives."
    )


async def _run_worker(cfg: Dict[str, Any]) -> Dict[str, Any]:
    trace = StepTrace()
    if cfg.get("saver") == "sqlite":
        database = Path.cwd() / "checkpoints.db"
        async with _timing_sqlite_saver(trace, str(database)) as saver:
            out = await _measure(cfg, trace, saver)
        out["saver_file_bytes"] = sum(f.stat().st_size for f in database.parent.glob("checkpoints.db*"))
        return out
    return await _measure(cfg, trace, _timing_saver(trace))


async def _measure(cfg: Dict[str, Any], trace: StepTrace, saver: Any) -> Dict[str, Any]:
    from cuga.sdk import CugaAgent

    steps, size = int(cfg["steps"]), int(cfg["size"])
    scripted = None if cfg.get("model") else ScriptedModel(trace)
    model = _real_model(cfg["model"]) if cfg.get("model") else scripted
    callbacks = [_model_timer(trace)] if cfg.get("model") else None
    agent = CugaAgent(
        tools=[_page_tool(trace, steps, size)],
        model=model,
        callbacks=callbacks,
        execution_mode="function_calling",
        step_discipline="one_tool_per_step",
        checkpointer=saver,
        cuga_folder=str(Path.cwd() / ".cuga"),
        auto_load_policies=False,
        filesystem_sync=False,
        reset_policy_storage=True,
    )
    if cfg["scenario"] == "approve":
        await agent.policies.add_tool_approval(
            name="Approve every page",
            required_tools=[TOOL_NAME],
            approval_message="Reading a page needs approval.",
        )
    elif cfg.get("policy"):
        await agent.policies.add_tool_approval(
            name="Approve deletions",
            required_tools=["delete_record"],
            approval_message="Deleting needs approval.",
        )
    run_config = {"configurable": {"cuga_lite_max_steps": 2 * steps + 20}}
    out: Dict[str, Any] = {"config": cfg}

    if scripted is not None and cfg.get("warmup_steps"):
        scripted.start_turn(int(cfg["warmup_steps"]))
        started = trace.now()
        await agent.invoke(_task(int(cfg["warmup_steps"])), thread_id="warmup", config=run_config)
        warm_models = [s for s in trace.named("model") if s.start >= started]
        out["cold_turn_start_s"] = warm_models[0].start - started if warm_models else None

    if scripted is not None:
        scripted.start_turn(steps)
    started = trace.now()
    result = await agent.invoke(_task(steps), thread_id="measured", config=run_config)
    cycles: List[Dict[str, Any]] = []
    if cfg["scenario"] == "approve":
        first_return = trace.now()
        out["first_pause_answer"] = (result.answer or "")[:80]
        mark = first_return
        for _ in range(steps):
            resumed_at = trace.now()
            result = await agent.invoke(
                None, thread_id="measured", action_response=_approval(True), config=run_config
            )
            returned_at = trace.now()
            tools = [s for s in trace.named("tool") if s.start >= resumed_at and s.end <= returned_at]
            models = [s for s in trace.named("model") if s.start >= resumed_at and s.end <= returned_at]
            if not tools or not models:
                cycles.append(
                    {
                        "ran_tool": bool(tools),
                        "model_calls": len(models),
                        "answer": (result.answer or "")[:80],
                    }
                )
                break
            cycles.append(
                {
                    "resume_to_tool_s": tools[0].start - resumed_at,
                    "tool_to_model_s": models[-1].start - tools[0].end,
                    "model_to_return_s": returned_at - models[-1].end,
                    "overhead_s": (returned_at - resumed_at)
                    - tools[0].seconds
                    - sum(m.seconds for m in models),
                    "checkpoint_s": trace.total("checkpoint", within=(resumed_at, returned_at)),
                    "checkpoint_writes": trace.count("checkpoint", within=(resumed_at, returned_at)),
                }
            )
            mark = returned_at
        out["first_pause_s"] = first_return - started
        out["cycles"] = cycles
        out["cycle_overhead"] = describe([c["overhead_s"] for c in cycles if "overhead_s" in c])
        out["resume_to_tool"] = describe([c["resume_to_tool_s"] for c in cycles if "overhead_s" in c])
        out["model_to_return"] = describe([c["model_to_return_s"] for c in cycles if "overhead_s" in c])
        finished = mark
    else:
        finished = trace.now()
    window = (started, finished)
    rows = step_rows(trace, window)
    out["answer"] = (result.answer or "")[:160]
    out["answer_has_code_word"] = CODE_WORD in (result.answer or "").lower()
    out["error"] = getattr(result, "error", None)
    out["rows"] = rows
    out["summary"] = summarise(trace, window, rows)
    out["tool_calls_made"] = len([s for s in trace.named("tool") if s.start >= started])
    out["largest_channels_last_step"] = _largest_channels(trace, rows)
    for row in rows:
        row.pop("window", None)
    await agent.aclose()
    return out


def _worker_main(raw: str) -> None:
    cfg = json.loads(raw)
    faulthandler.dump_traceback_later(int(cfg.get("watchdog_seconds", 600)), exit=True)
    out = asyncio.run(_run_worker(cfg))
    faulthandler.cancel_dump_traceback_later()
    print(json.dumps(out))


# ── Parent: one subprocess per configuration ─────────────────────────────────


def _read_env_file(path: str, names: List[str]) -> Dict[str, str]:
    """Read only the named variables from a dotenv file. Values are never printed."""
    found: Dict[str, str] = {}
    for line in Path(path).read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key in names:
            found[key] = value.strip().strip('"').strip("'")
    return found


# What a worker inherits from the process that starts it. Provider keys and CUGA settings are left
# out on purpose: a run must not depend on the model configuration of the shell, of a loaded .env
# file or of a CI job.
_INHERITED = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "APPDATA",
    "LOCALAPPDATA",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "PYTHONUTF8",
    "HF_HOME",
    "XDG_CACHE_HOME",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


def _worker_env(cfg: Dict[str, Any], workdir: Path, extra: Dict[str, str]) -> Dict[str, str]:
    empty_env_file = workdir / "empty.env"
    empty_env_file.write_text("")
    env = {name: os.environ[name] for name in _INHERITED if name in os.environ}
    model = cfg.get("model") or {}
    for name in (model.get("base_url_env"), model.get("api_key_env")):
        if name and name in os.environ:
            env[name] = os.environ[name]
    env.update(extra)
    # A stand-in where CUGA looks for a key of its own. It is not put there when the key of the model that
    # was named is kept under that very name: the worker's model reads its key from the variable.
    env.setdefault("OPENAI_API_KEY", "sk-test-not-used")  # pragma: allowlist secret
    env.update(
        {
            "ENV_FILE": str(empty_env_file),
            "DYNACONF_POLICY__ENABLED": "true"
            if (cfg.get("policy") or cfg["scenario"] == "approve")
            else "false",
            "DYNACONF_EVOLVE__ENABLED": "false",
            "DYNACONF_CONTEXT_SUMMARIZATION__ENABLED": "false",
            "DYNACONF_STORAGE__LOCAL_DB_PATH": str(workdir / "cuga.db"),
            "PYTHONPATH": str(Path(__file__).resolve().parent),
        }
    )
    return env


def run_config(cfg: Dict[str, Any], extra_env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Run one configuration in a fresh subprocess and return what the worker measured."""
    with tempfile.TemporaryDirectory(prefix="step-loop-") as tmp:
        workdir = Path(tmp)
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", json.dumps(cfg)],
            capture_output=True,
            text=True,
            cwd=workdir,
            env=_worker_env(cfg, workdir, extra_env or {}),
        )
    if done.returncode != 0:
        tail = "\n".join(done.stderr.strip().splitlines()[-25:])
        raise RuntimeError(f"worker failed (exit {done.returncode}) for {cfg}:\n{tail}")
    return json.loads(done.stdout.strip().splitlines()[-1])


def _ms(seconds: Optional[float]) -> str:
    return "-" if seconds is None else f"{seconds * 1000:.1f}"


def _kb(count: Optional[float]) -> str:
    return "-" if not count else f"{count / 1000:.1f}"


def _mb(count: Optional[float]) -> str:
    return "-" if not count else f"{count / 1e6:.1f}"


def _middle(values: List[Optional[float]]) -> Optional[float]:
    """The median of the repeats of one figure; None when no repeat has it."""
    present = sorted(v for v in values if v is not None)
    return present[len(present) // 2] if present else None


def aggregate(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One line per configuration: for each figure, the median over the repeats."""
    summaries = [run["summary"] for run in runs]

    def over(pick: Any) -> Optional[float]:
        return _middle([pick(s) for s in summaries])

    return {
        "config": runs[0]["config"],
        "repeats": len(runs),
        "steps": over(lambda s: s["steps"]),
        "overhead_median_s": over(lambda s: s["overhead"]["median"]),
        "overhead_p95_s": over(lambda s: s["overhead"]["p95"]),
        "overhead_first_s": over(lambda s: s.get("overhead_first_mean_s")),
        "overhead_last_s": over(lambda s: s.get("overhead_last_mean_s")),
        "model_median_s": over(lambda s: s["model"]["median"]),
        "turn_start_s": over(lambda s: s.get("turn_start_s")),
        "turn_end_s": over(lambda s: s.get("turn_end_s")),
        "wall_s": over(lambda s: s.get("wall_s")),
        "prompt_chars_last": over(lambda s: s.get("prompt_chars_last")),
        "saved_bytes_last_step": over(lambda s: s.get("checkpoint_bytes_last")),
        "saved_bytes_total": over(lambda s: s.get("saved_bytes_total")),
        "saving_total_s": over(lambda s: s.get("saving_total_s")),
        "saver_file_bytes": _middle([run.get("saver_file_bytes") for run in runs]),
        "cold_turn_start_s": _middle([run.get("cold_turn_start_s") for run in runs]),
        "input_tokens_total": over(lambda s: s.get("input_tokens_total")),
        "output_tokens_total": over(lambda s: s.get("output_tokens_total")),
        "input_tokens_last": over(lambda s: s.get("input_tokens_last")),
    }


def format_table(lines_in: List[Dict[str, Any]]) -> str:
    columns = [
        "screen (chars)",
        "policies",
        "saver",
        "steps",
        "CUGA per step, median (ms)",
        "p95 (ms)",
        "first 5 (ms)",
        "last 5 (ms)",
        "model, median (ms)",
        "prompt at last step (k chars)",
        "saved at last step (kB)",
        "saved over the turn (MB)",
        "saver files (MB)",
        "turn start (ms)",
        "turn end (ms)",
    ]
    lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join(["---"] * len(columns)) + " |"]
    for line in lines_in:
        cfg = line["config"]
        cells = [
            str(cfg["size"]),
            "on" if (cfg.get("policy") or cfg["scenario"] == "approve") else "off",
            cfg.get("saver", "memory"),
            str(line["steps"]),
            _ms(line["overhead_median_s"]),
            _ms(line["overhead_p95_s"]),
            _ms(line["overhead_first_s"]),
            _ms(line["overhead_last_s"]),
            _ms(line["model_median_s"]),
            _kb(line["prompt_chars_last"]),
            _kb(line["saved_bytes_last_step"]),
            _mb(line["saved_bytes_total"]),
            _mb(line["saver_file_bytes"]),
            _ms(line["turn_start_s"]),
            _ms(line["turn_end_s"]),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def aggregate_approval(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One line per configuration of the approve scenario: for each figure, the median over the repeats."""

    def over(spread: str, figure: str) -> Optional[float]:
        return _middle([run[spread][figure] for run in runs])

    return {
        "config": runs[0]["config"],
        "cycle_overhead": {
            "count": over("cycle_overhead", "count"),
            "median": over("cycle_overhead", "median"),
            "p95": over("cycle_overhead", "p95"),
        },
        "resume_to_tool": {"median": over("resume_to_tool", "median")},
        "model_to_return": {"median": over("model_to_return", "median")},
        "first_pause_s": _middle([run.get("first_pause_s") for run in runs]),
    }


def format_approval_table(results: List[Dict[str, Any]]) -> str:
    lines = [
        "| observation (chars) | approved steps | overhead per approved step, median (ms) | p95 (ms) | "
        "resume to tool, median (ms) | model reply to pause, median (ms) | first pause (ms) |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for res in results:
        lines.append(
            f"| {res['config']['size']} | {res['cycle_overhead']['count']} | {_ms(res['cycle_overhead']['median'])} | "
            f"{_ms(res['cycle_overhead']['p95'])} | {_ms(res['resume_to_tool']['median'])} | "
            f"{_ms(res['model_to_return']['median'])} | {_ms(res.get('first_pause_s'))} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Measure what one step costs in CUGA's function-calling loop."
    )
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--steps", type=int, default=30, help="Tool calls in the measured turn (default 30).")
    parser.add_argument(
        "--sizes", default="200,4000,24000", help="Observation sizes in characters, comma-separated."
    )
    parser.add_argument(
        "--scenario", choices=["run", "approve"], default="run", help="approve: every step pauses."
    )
    parser.add_argument(
        "--policy", choices=["off", "on", "both"], default="off", help="Policy system, run scenario."
    )
    parser.add_argument(
        "--saver", choices=["memory", "sqlite"], default="memory", help="Where state is saved."
    )
    parser.add_argument(
        "--warmup-steps", type=int, default=2, help="Steps of an unmeasured first turn (scripted)."
    )
    parser.add_argument("--model", help="A real model name. Without it a scripted model is used.")
    parser.add_argument("--base-url-env", help="Name of the variable that holds the model gateway address.")
    parser.add_argument("--api-key-env", help="Name of the variable that holds the model gateway key.")
    parser.add_argument("--env-file", help="A dotenv file to read those two variables from.")
    parser.add_argument(
        "--repeat", type=int, default=1, help="Runs per configuration; the table shows medians."
    )
    parser.add_argument("--no-save", action="store_true", help="Do not write a results file.")
    args = parser.parse_args()

    if args.worker:
        _worker_main(args.worker)
        return

    model = None
    extra_env: Dict[str, str] = {}
    if args.model:
        if not (args.base_url_env and args.api_key_env):
            parser.error("--model needs --base-url-env and --api-key-env")
        model = {"name": args.model, "base_url_env": args.base_url_env, "api_key_env": args.api_key_env}
        if args.env_file:
            extra_env = _read_env_file(args.env_file, [args.base_url_env, args.api_key_env])
    policies = {"off": [False], "on": [True], "both": [False, True]}[args.policy]
    runs: List[List[Dict[str, Any]]] = []
    for size in [int(s) for s in args.sizes.split(",") if s.strip()]:
        for policy in policies if args.scenario == "run" else [True]:
            cfg = {
                "scenario": args.scenario,
                "steps": args.steps,
                "size": size,
                "policy": policy,
                "warmup_steps": args.warmup_steps,
                "model": model,
                "saver": args.saver,
            }
            print(
                f"running {args.scenario} x{args.repeat}: {args.steps} steps, {size} chars, "
                f"policies {'on' if policy else 'off'}, saver {args.saver}",
                file=sys.stderr,
            )
            runs.append([run_config(cfg, extra_env) for _ in range(max(1, args.repeat))])

    if args.scenario == "approve":
        print(format_approval_table([aggregate_approval(repeats) for repeats in runs]))
    else:
        print(format_table([aggregate(repeats) for repeats in runs]))
    if not args.no_save:
        RESULTS_DIR.mkdir(exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = RESULTS_DIR / f"step-loop-{args.scenario}-{args.saver}-{stamp}.json"
        target.write_text(json.dumps(runs, indent=1))
        print(f"results: {target}", file=sys.stderr)


if __name__ == "__main__":
    main()

"""Creates and ends CUGA's own spans: names, parents, errors, content and tool metrics.

``hooks.py`` imports this module only while native OTel is on. No function here may break the code that it
records: ``safe`` turns a failure into a log line.

A ``Run`` is an open span with what CUGA knows about it. It travels in the OpenTelemetry context, so it follows
the span through tasks, and tells later spans their agent, their conversation and whether a tool is already recorded.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import re
import sys
import time
import traceback
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from opentelemetry import baggage, trace
from opentelemetry import context as otel_context
from opentelemetry.trace import SpanKind, Status, StatusCode

from cuga.backend.observability.otel import bootstrap, semconv
from cuga.backend.observability.otel.facade import get_meter, get_tracer
from cuga.backend.observability.otel.hooks import NO_AGENT_RUN, Cancelled
from cuga.backend.observability.otel.redaction import TextCache, clean, clean_newest

# From the core conventions, which semconv.py does not pin.
ERROR_TYPE = "error.type"
OTHER_ERROR = "_OTHER"

_RUN = otel_context.create_key("cuga-run")
_DELEGATE = "delegate_to_"
_SERVER = "cuga.server"  # the entry of a turn of the server; the SDK has its own ones
SESSION_ID = "session.id"  # the attribute, and the key in the baggage
SESSION_OF_CALLER = otel_context.create_key("cuga-session-of-caller")
_MAX_ID_LENGTH = 256
_MAX_ERROR_LENGTH = 100_000  # a longer JSON result is data, and is not parsed to look for an error
# CUGA's own words for a failure without an exception: a tool that returned an error, a code block that did not end.
_TOOL_ERROR, _AGENT_ERROR = "tool_error", "agent_error"
# The values of cuga.outcome. An agent run always has one. Another span has one of the first three, or the last one.
CANCELLED = "cancelled"  # stopped, or the caller left before the answer
PAUSED = "paused"  # it waits for the user
BLOCKED = "blocked"  # by a policy, a hook, or the user who denied a tool
ANSWERED = "answered"
FAILED = "failed"  # this one and the next are errors, the others are not
STEP_LIMIT = "step_limit"
UNKNOWN = "unknown"  # nobody reported the end: the duration of the span can be wrong
# The names of agents that have none, by entry. A turn of the server and any other agent is DEFAULT_NAME.
DEFAULT_NAME, _DEFAULT_NAMES = "CugaAgent", {"cuga.supervisor": "CugaSupervisor"}
_FAILURES = frozenset({_TOOL_ERROR, _AGENT_ERROR, STEP_LIMIT, "timeout", "budget", "unfinished"})
_DURATION_BUCKETS = [0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92]
_TOKEN_BUCKETS = [4**n for n in range(14)]  # 1, 4, 16 ... 67108864


@dataclass(eq=False)
class Run:
    kind: str  # "agent", "step", "chat", "tool" or "code"
    span: Any
    outer: Any  # the context in which the span was opened
    name: str | None = None
    parent: Run | None = None
    agent_name: str | None = None
    conversation_id: str | None = None  # that of the outermost agent run
    thread_id: str | None = None  # an agent: its own thread
    metric: dict[str, Any] = field(default_factory=dict)
    entry: str | None = None  # an agent: how the run was started
    stored: tuple[str, str | None] | None = None  # an agent of the server: its ID and configuration version
    config_version: str | None = None  # the same version, when that configuration could be read
    has_name_of_supervisor: bool = False  # a sub-agent: its supervisor calls it by this name, so it stays
    failure: BaseException | str | None = None  # reported by the code itself, without raising
    failure_message: Any = None
    started: float = field(default_factory=time.perf_counter)
    ended: bool = False
    answered: bool = False  # an agent: its answer or its error was reported
    # An agent: what its graph reported, as an outcome with the text of the error. The last word has _set_outcome().
    facts: dict[str, Any] = field(default_factory=dict)
    finished: bool = False  # an agent: the last step of its graph is done
    texts: TextCache | None = None  # the outermost agent
    # Opened by the LangChain handler, which cannot detach it: after its end it can still be the current one.
    from_callback: bool = False
    seen_by_langchain: bool = False  # a tool: LangChain already reported the same call
    streaming: bool = False  # a model call: its first chunk arrived
    unfinished: set[Run] = field(default_factory=set)  # callback runs below this one that have not ended


def safe(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except Exception as e:
            logger.warning(
                f"Native OTel: {function.__name__} failed, a span is incomplete: {type(e).__name__}"
            )
            logger.opt(exception=e).debug("Native OTel failure")
            return None

    return wrapped


def live_context() -> Any:
    """The current context, without the ended spans that LangChain callbacks left in it."""
    context = otel_context.get_current()
    while (run := context.get(_RUN)) and run.ended and run.from_callback:
        if trace.get_current_span(context) is not run.span:  # someone else's span is open below it
            break
        context = run.outer
    return context


def run_in(context: Any) -> Run | None:
    return context.get(_RUN)


def current_run() -> Run | None:
    return run_in(live_context())


# --- Start and end


def open_run(
    kind: str,
    span_name: str,
    attributes: dict[str, Any],
    *,
    name: str | None = None,
    span_kind: SpanKind = SpanKind.INTERNAL,
    from_callback: bool = False,
) -> Run:
    """Start a span under the current one. The caller attaches it (``attach``) and ends it (``end_run``)."""
    context = live_context()
    parent = context.get(_RUN)
    run = Run(kind, None, context, name=name, parent=parent, from_callback=from_callback)
    if parent:
        run.agent_name = parent.agent_name
        run.conversation_id = parent.conversation_id
    if run.conversation_id:
        attributes = {**attributes, semconv.GEN_AI_CONVERSATION_ID: run.conversation_id}
    run.span = get_tracer().start_span(span_name, context, kind=span_kind, attributes=attributes)
    if parent and from_callback:
        parent.unfinished.add(run)
    return run


def attach(run: Run) -> Any:
    """Make the span current for the code that runs now. Returns the token for ``detach``."""
    return otel_context.attach(
        otel_context.set_value(_RUN, run, trace.set_span_in_context(run.span, run.outer))
    )


detach = otel_context.detach


def _texts(run: Run) -> TextCache | None:
    """The cleaned texts of the outermost agent run around ``run``. Nothing is kept after its end."""
    top = None
    while run:
        top, run = run if run.kind == "agent" else top, run.parent
    if top is None or top.ended:
        return None
    if top.texts is None:
        top.texts = TextCache()
    return top.texts


@safe
def set_content(
    run: Run, name: str, value: Callable[[], Any], *, schemas: bool = False, newest: bool = False
) -> None:
    """Record prompts, answers, tool data or code: only with ``capture_message_content``, without credentials.

    Checked here and not only at export, because CUGA does not filter the export of a host's own provider.
    ``value`` is a function, so its work is done only when it is needed, and a failure in it cannot lose the span.
    ``newest``: a conversation. When it is too large, its newest messages stay.
    """
    policy = bootstrap.content()
    if policy.capture and run.span.is_recording() and (content := value()) is not None:
        if newest:
            content = clean_newest(content, policy.max_length, cache=_texts(run))
        else:
            content = clean(content, policy.max_length, schemas=schemas, cache=_texts(run))
        run.span.set_attribute(name, content)


@safe
def _error_type(error: BaseException | str) -> str:
    """A word from a small set. Model-written code can invent class names, and they can hold private text."""
    if isinstance(error, str):
        builtin = getattr(sys.modules["builtins"], error, None)
        known = isinstance(builtin, type) and issubclass(builtin, BaseException)
        return error if known or error in _FAILURES else OTHER_ERROR
    cls = type(error)
    module = sys.modules.get(cls.__module__)
    return cls.__name__ if getattr(module, cls.__qualname__, None) is cls else OTHER_ERROR


def error_name(error: BaseException | str) -> str:
    return _error_type(error) or OTHER_ERROR


def _signal(error: Any) -> str | None:
    """The outcome that an exception stands for, when it is not a failure."""
    if (outcome := getattr(type(error), "trace_outcome", None)) in (PAUSED, BLOCKED):
        return outcome
    langgraph = sys.modules.get("langgraph.errors")  # not loaded: it cannot be one of its signals
    return PAUSED if langgraph and isinstance(error, langgraph.GraphBubbleUp) else None


def is_cancelled(error: Any) -> bool:
    return isinstance(error, (asyncio.CancelledError, GeneratorExit))


@safe
def _settle_unfinished(run: Run, error: Any) -> None:
    """LangChain reports no end for some calls, for example a model call that is cancelled.

    When the run around such a call is cancelled, or the agent run ends, its span ends too, with the outcome "unknown":
    without a duration, a status or token counts, and a later report changes nothing. In any other run, hand the
    call to the next run outside, because it may still be working.
    """
    if run.parent:
        run.parent.unfinished.discard(run)
    unfinished, run.unfinished = run.unfinished, set()
    for child in unfinished:
        if is_cancelled(error) or run.kind == "agent":
            child.ended = True
            child.span.set_attribute(semconv.CUGA_OUTCOME, UNKNOWN)
            child.span.end()
            _settle_unfinished(child, asyncio.CancelledError())
        elif run.parent:
            run.parent.unfinished.add(child)


@safe
def end_run(run: Run, error: BaseException | str | None = None, message: Any = None) -> None:
    """End the span once."""
    if run.ended:
        return
    run.ended, run.texts = True, None
    try:
        _set_agent(run)
        _settle_unfinished(run, error)
        failure = _set_outcome(run, error, message)
        _record_duration(run)
        if isinstance(failure, BaseException):
            _record_exception(run, failure)
    finally:
        run.span.end()


@safe
def _set_outcome(run: Run, error: BaseException | str | None, message: Any) -> BaseException | str | None:
    """Set the outcome and the status, and return the failure if there is one."""
    failure = error if run.failure is None else run.failure
    if is_cancelled(error):
        outcome, failure = CANCELLED, None
    elif signal := _signal(error) or _signal(failure):
        outcome, failure = signal, None
    elif run.kind == "agent":
        outcome, failure = _agent_outcome(run, failure, raised=isinstance(error, BaseException))
        message = run.facts.get(outcome, message)
    else:
        outcome = None
    if outcome and (run.kind != "step" or outcome == CANCELLED):  # a pause passes through every step above it
        run.span.set_attribute(semconv.CUGA_OUTCOME, outcome)
    if failure is not None:
        run.metric[ERROR_TYPE] = error_name(failure)
        run.span.set_attribute(ERROR_TYPE, run.metric[ERROR_TYPE])
        if isinstance(failure, BaseException):
            message = failure
        elif message is None:
            message = run.failure_message
        run.span.set_status(Status(StatusCode.ERROR, _error_text(message)))
    return failure


def _agent_outcome(
    run: Run, failure: BaseException | str | None, *, raised: bool
) -> tuple[str, BaseException | str | None]:
    """When several apply, the first one counts."""
    if CANCELLED in run.facts:
        return CANCELLED, None
    if raised:
        return FAILED, failure
    if FAILED in run.facts:
        return FAILED, failure or _AGENT_ERROR
    if STEP_LIMIT in run.facts:  # the caller can report the same as a failure, without the reason
        return STEP_LIMIT, STEP_LIMIT
    if failure is not None:
        return FAILED, failure
    for outcome in (BLOCKED, PAUSED):
        if outcome in run.facts:
            return outcome, None
    return (ANSWERED if run.answered else UNKNOWN), None


@safe
def _error_text(message: Any) -> str | None:
    policy = bootstrap.content()
    return clean(str(message), policy.max_length) or None if policy.capture and message is not None else None


@safe
def _record_exception(run: Run, error: BaseException) -> None:
    attributes = {"exception.type": error_name(error)}
    policy = bootstrap.content()
    if policy.capture:
        text = "".join(traceback.format_exception(error))
        attributes["exception.message"] = _error_text(error) or ""
        attributes["exception.stacktrace"] = clean(text, policy.max_length)
    run.span.add_event("exception", attributes)


# --- Metrics


@functools.lru_cache(maxsize=None)
def _histogram(name: str) -> Any:
    unit, buckets = ("{token}", _TOKEN_BUCKETS) if name.endswith("_tokens") else ("s", _DURATION_BUCKETS)
    return get_meter().create_histogram(name, unit=unit, explicit_bucket_boundaries_advisory=buckets)


def record_metric(run: Run, name: str, value: float) -> None:
    if bootstrap.metrics_enabled():
        _histogram(name).record(value, run.metric)


@safe
def _record_duration(run: Run) -> None:
    if run.kind == "chat":
        name = semconv.GEN_AI_CLIENT_INFERENCE_DURATION
    elif run.kind in ("tool", "code"):
        name = semconv.GEN_AI_EXECUTE_TOOL_DURATION
        if run.agent_name:
            run.metric[semconv.GEN_AI_AGENT_NAME] = run.agent_name
    else:
        return
    record_metric(run, name, time.perf_counter() - run.started)


# --- Tools and code


def named_arguments(call: Callable[..., Any], args: tuple, kwargs: dict[str, Any]) -> dict[str, Any]:
    if not args:
        return kwargs
    try:
        signature = inspect.signature(call)
        bound = signature.bind(*args, **kwargs).arguments
    except (TypeError, ValueError):  # the call itself reports wrong arguments
        return {"args": list(args), **kwargs}
    named: dict[str, Any] = {}
    for name, value in bound.items():
        if signature.parameters[name].kind is inspect.Parameter.VAR_KEYWORD:
            named.update(value)
        else:
            named[name] = value
    return named


@safe
def open_tool(
    name: str,
    arguments: Callable[[], Any],
    *,
    kind: str = "tool",
    tool_type: str | None = None,
    from_callback: bool = False,
) -> Run:
    attributes = {semconv.GEN_AI_OPERATION_NAME: "execute_tool", semconv.GEN_AI_TOOL_NAME: name}
    if tool_type:
        attributes[semconv.GEN_AI_TOOL_TYPE] = tool_type
    metric = {k: v for k, v in attributes.items() if k != semconv.GEN_AI_OPERATION_NAME}
    if name.startswith(_DELEGATE):
        attributes[semconv.GEN_AI_TRANSFER_MODE] = "return_to_caller"
        attributes[semconv.GEN_AI_TRANSFER_TARGET_NAME] = name.removeprefix(_DELEGATE)
    if (parent := current_run()) and parent.agent_name:
        attributes[semconv.GEN_AI_AGENT_NAME] = parent.agent_name
    run = open_run(kind, f"execute_tool {name}", attributes, name=name, from_callback=from_callback)
    run.metric = metric
    set_content(run, semconv.GEN_AI_TOOL_CALL_ARGUMENTS, arguments)
    return run


@safe
def _reported_error(result: Any) -> tuple[bool, Any]:
    """Whether a tool returned an error as data (``{"error": ...}`` or ``{"status": "exception"}``), and its text."""
    if isinstance(result, list) and len(result) == 1:  # MCP: the data is JSON text
        text = getattr(result[0], "text", None)
        if isinstance(text, str) and len(text) < _MAX_ERROR_LENGTH and re.match(r"\s*\{", text):
            try:
                result = json.loads(text)
            except ValueError:
                pass
    if isinstance(result, dict):
        status, error = result.get("status"), result.get("error")
        if isinstance(status, str) and status == "exception":
            return True, result.get("message")
        try:
            return bool(error), error
        except Exception:  # a table, for example: it cannot say whether it is empty
            return True, error
    return False, None


@safe
def end_tool(run: Run, result: Any) -> None:
    if run.kind == "code" and isinstance(result, tuple):
        result = result[0]  # the rest are the new variables
    set_content(run, semconv.GEN_AI_TOOL_CALL_RESULT, lambda: result)
    failed, message = _reported_error(result) or (False, None)
    end_run(run, _TOOL_ERROR if failed else None, message)


async def run_tool(
    name: str,
    call: Callable[[], Any],
    arguments: Callable[[], Any],
    *,
    kind: str = "tool",
    tool_type: str | None = None,
) -> Any:
    run = open_tool(name, arguments, kind=kind, tool_type=tool_type)
    if run is None:
        return await call()
    token = attach(run)
    try:
        result = await call()
    except BaseException as e:
        end_run(run, e)
        raise
    finally:
        detach(token)
    end_tool(run, result)
    return result


@safe
def hands_over(name: str) -> None:
    """LangChain can report the wrapper and then the tool in it. The second report is no second call."""
    if (run := current_run()) and run.kind == "tool" and run.name == name:
        run.seen_by_langchain = False


def _code_run() -> Run | None:
    # Only the innermost run: a fact about a block of a sub-agent must not reach the block that called it.
    run = current_run()
    return run if run and run.kind == "code" else None


@safe
def code_runs_in(sandbox: str) -> None:
    if run := _code_run():
        run.span.set_attribute(semconv.CUGA_SANDBOX_KIND, sandbox)


@safe
def code_failed(error: BaseException | str) -> None:
    if run := _code_run():
        run.failure = error


# --- Agents


@safe
def _set_agent_name(run: Run, name: Any) -> None:
    """The name that the operator gave the agent, or the documented default."""
    given = name.strip() if isinstance(name, str) else None
    run.agent_name = given or _DEFAULT_NAMES.get(run.entry, DEFAULT_NAME)


@safe
def _set_agent(run: Run) -> None:
    """Only at the end of the run: the agent can change until then, and an attribute cannot be removed."""
    if run.kind != "agent":
        return
    if run.agent_name:
        run.span.update_name(f"invoke_agent {run.agent_name}")
        run.span.set_attribute(semconv.GEN_AI_AGENT_NAME, run.agent_name)
    if run.config_version:
        run.span.set_attribute(semconv.GEN_AI_AGENT_VERSION, run.config_version)


def _user_turn(message: Any) -> Any:
    if isinstance(message, (list, tuple)):  # the history: only its last message is the turn
        message = message[-1] if message else None
    return message.get("content") if isinstance(message, dict) else getattr(message, "content", message)


def _text_message(role: str, text: Any, **more: str) -> list[dict[str, Any]]:
    return [{"role": role, "parts": [{"type": "text", "content": text}], **more}]


def _agent_around(run: Run | None) -> Run | None:
    while run and run.kind != "agent":
        run = run.parent
    return run


def agent_of_step(run: Run | None) -> Run | None:
    """The agent whose graph runs now. None below a tool or a code run: a graph there is not the graph of the agent."""
    while run and run.kind == "step":
        run = run.parent
    return run if run and run.kind == "agent" else None


def session_id(context: Any) -> str | None:
    """The session of the caller: from the request to the server, or from the baggage of the host application."""
    value = otel_context.get_value(SESSION_OF_CALLER, context) or baggage.get_baggage(SESSION_ID, context)
    # A longer text is not an ID, and a cut one would be the ID of another session.
    return value if isinstance(value, str) and 0 < len(value) <= _MAX_ID_LENGTH else None


def note_outcome(outcome: str, text: Any = None) -> None:
    """Fact from the graph of the agent that runs now. An agent inside it has its own: its pause does not pause this one."""
    if agent := agent_of_step(current_run()):
        agent.facts[outcome] = text


@safe
def graph_failed(text: Any) -> None:
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import STEP_LIMIT_MESSAGE_PREFIX

    note_outcome(STEP_LIMIT if str(text).startswith(STEP_LIMIT_MESSAGE_PREFIX) else FAILED, text)


@safe
def policy_decided(outcome: str) -> None:
    if outcome in ("blocked", "denied"):
        note_outcome(BLOCKED)


def _set_thread(run: Run, thread_id: str) -> None:
    """The thread of the outermost agent is the conversation. An agent inside it stays in that conversation."""
    run.thread_id = thread_id
    if _agent_around(run.parent):
        run.span.set_attribute(semconv.CUGA_THREAD_ID, thread_id)
    else:
        run.conversation_id = thread_id
        run.span.set_attribute(semconv.GEN_AI_CONVERSATION_ID, thread_id)


def note_conversation(agent: Run, thread_id: Any) -> None:
    """Complete an agent run that began without a thread ID; the graph always has one."""
    if not agent.thread_id and isinstance(thread_id, str):
        _set_thread(agent, thread_id)


class AgentRun:
    """One ``invoke_agent`` span. ``close`` works from any context: it does not touch the current span."""

    def __init__(self, run: Run) -> None:
        self._run = run

    @property
    def complete(self) -> bool:
        """The caller has what it asked for: an answer, an error or a question."""
        return self._run.answered or PAUSED in self._run.facts

    async def identify(self, name: str | None, stored: tuple[str, str] | None) -> None:
        """The agent's own name, or the ID and version of its stored configuration, which has the name.

        A sub-agent keeps the name that its supervisor uses.
        """
        if stored:
            await _identify(self._run, *stored)
        elif not self._run.has_name_of_supervisor:
            _set_agent_name(self._run, name)

    def end(self, output: Any = None, error: str | None = None) -> None:
        """What the run returned; the span stays open until ``close``.

        Of several calls, the last one says whether the run failed, and an answer replaces the one before.
        """
        if self._run.ended:
            return
        self._run.answered = True
        if output and isinstance(output, str):
            answer = _text_message("assistant", output, finish_reason="stop")
            set_content(self._run, semconv.GEN_AI_OUTPUT_MESSAGES, lambda: answer)
        if isinstance(error, Cancelled):  # ends the span now: ``close`` does not know why the run ended
            self.close(asyncio.CancelledError())
        else:
            self._run.failure, self._run.failure_message = (_AGENT_ERROR, error) if error else (None, None)

    def left(self) -> None:
        """The caller stopped reading. When the graph is already done, or waits for the user, nothing was cancelled."""
        if not (self._run.finished or self.complete):
            self._run.facts[CANCELLED] = None

    def close(self, error: BaseException | None = None) -> None:
        if self._run.finished and self.complete and is_cancelled(error):
            error = None  # a stream whose reader stopped after the last step
        end_run(self._run, error)


@safe
def start_agent(entry: str, message: Any, thread_id: str | None) -> AgentRun | None:
    """Open the span of an agent run, and record its graph. Changes the current context.

    None when this call is already part of a run: ``invoke`` calls itself again when a hook sends an answer back.
    """
    from cuga.backend.observability.otel.langchain_handler import CugaTracingHandler, active_handler

    parent = current_run()
    if (
        parent
        and not parent.ended
        and parent.entry == entry
        and (not thread_id or parent.thread_id in (None, thread_id))
    ):
        parent.facts, parent.finished = {}, False  # the graph runs again: only its last run counts
        return None
    run = open_run("agent", "invoke_agent", {semconv.GEN_AI_OPERATION_NAME: "invoke_agent"})
    run.entry = entry
    delegate = parent.name if parent and parent.kind == "tool" and parent.name else ""
    run.has_name_of_supervisor = delegate.startswith(_DELEGATE)
    _set_agent_name(run, delegate.removeprefix(_DELEGATE) if run.has_name_of_supervisor else None)
    if thread_id:
        _set_thread(run, thread_id)
    if session := session_id(otel_context.get_current()):
        run.span.set_attribute(SESSION_ID, session)

    def question() -> Any:
        turn = _user_turn(message)
        return _text_message("user", turn) if turn is not None else None

    set_content(run, semconv.GEN_AI_INPUT_MESSAGES, question)
    attach(run)
    if active_handler.get() is None:  # a sub-agent inherits the handler: a second one would record all twice
        active_handler.set(CugaTracingHandler())
    return AgentRun(run)


@contextmanager
def agent_run(entry: str, message: Any, thread_id: str | None) -> Iterator[Any]:
    """An ``invoke_agent`` span around the block. After it, the caller has its own context again."""
    from cuga.backend.observability.otel.langchain_handler import active_handler

    context, handler = otel_context.get_current(), active_handler.get()
    token = otel_context.attach(context)
    run = start_agent(entry, message, thread_id)
    try:
        yield run or NO_AGENT_RUN
    except BaseException as e:
        if run:
            run.close(e)
        raise
    finally:
        if run:
            run.close()
        active_handler.set(handler)
        otel_context.detach(token)


def _server_turn() -> Run | None:
    run = current_run()
    while run and run.entry != _SERVER:  # an SDK agent inside the turn is not the turn
        run = run.parent
    return run


def _set_agent_id(run: Run, agent_id: str) -> None:
    # The name and version of a graph that was replaced must not stay.
    run.stored = run.config_version = None
    if not run.has_name_of_supervisor:
        _set_agent_name(run, None)
    run.span.set_attribute(semconv.CUGA_AGENT_ID, agent_id.removesuffix("--draft"))


async def _identify(run: Run, agent_id: str, version: str | None) -> None:
    """The ID of an agent of the server, and the name and version in its stored configuration.

    The only place that reads these values. ``version``: the one that the running agent was built from, also while a
    newer one is published. None: a draft. Whatever the configuration holds, the turn goes on.
    """
    agent_id = agent_id.removesuffix("--draft")
    if run.stored == (agent_id, version):
        return
    _set_agent_id(run, agent_id)
    run.stored = agent_id, version
    if run.has_name_of_supervisor:  # nothing else to read
        run.config_version = version or "draft"
        return
    try:
        from cuga.backend.server.config_store import load_config, load_draft

        config = await load_draft(agent_id) if version is None else None
        if not config:  # a draft that is not saved yet runs the published configuration
            config, _ = await load_config(version, agent_id)
        if config:
            _set_agent_name(run, (config.get("agent") or {}).get("name"))
            run.config_version = version or "draft"
    except Exception as e:
        logger.warning(f"Native OTel: the configuration of the agent is not known: {type(e).__name__}")


async def server_agent(agent_id: str, graph: Any, thread_id: str | None) -> None:
    """Which agent answers the current turn. ``graph`` knows its version; a draft graph has none."""
    run = _server_turn()
    if run and thread_id:
        _set_thread(run, thread_id)
    if run and graph is None:
        _set_agent_id(run, agent_id)
    elif run:
        await _identify(run, agent_id, getattr(graph, "_checkpoint_config_version", None))


@safe
def server_event(name: str, data: str) -> None:
    """The server sends an event to its client: how the turn ended, for the run that ``trace_stream`` opened."""
    run = _server_turn()
    if run is None:
        return
    if name == "Stopped":
        end_run(run, asyncio.CancelledError())
        return
    if name == "Error":
        AgentRun(run).end(error=data)
        return
    try:
        answer = json.loads(data)
    except ValueError:
        answer = None
    AgentRun(run).end(answer["data"] if isinstance(answer, dict) and "data" in answer else data)


@types.coroutine
def _in_context(context: contextvars.Context, awaitable: Any) -> Any:
    """Await in the caller's task, but with ``context`` as the current one."""
    iterator = awaitable.__await__()
    step, value = iterator.send, None
    while True:
        try:
            waiting = context.run(step, value)
        except StopIteration as done:
            return done.value
        try:
            step, value = iterator.send, (yield waiting)
        except BaseException as e:
            step, value = iterator.throw, e


async def trace_stream(stream: Any, message: Any) -> Any:
    """The events of ``stream``, recorded as one agent run.

    A generator has no context of its own: it runs in that of whoever asks for the next event, and an early close
    can come from another task. So all its steps run in one saved context.
    """
    context = contextvars.copy_context()
    run = context.run(start_agent, _SERVER, message, None)  # server_agent() has the conversation
    error = None
    try:
        while True:
            try:
                event = await _in_context(context, stream.__anext__())
            except StopAsyncIteration:
                return
            yield event
    except BaseException as e:
        # Some callers stop reading at the answer, the error or a question: then the turn is complete, not cancelled.
        error = None if run and run.complete and is_cancelled(e) else e
        raise
    finally:
        try:
            await _in_context(context, stream.aclose())
        except BaseException as e:
            if error is None or is_cancelled(error):
                error = e
            raise
        finally:
            if run:
                run.close(error)


def in_this_context(function: Callable[..., Any]) -> Callable[..., Any]:
    from cuga.backend.observability.otel import langchain_handler

    context, handler = otel_context.get_current(), langchain_handler.active_handler.get()

    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        token = otel_context.attach(context)
        handler_token = langchain_handler.active_handler.set(handler)
        try:
            return function(*args, **kwargs)
        finally:
            langchain_handler.active_handler.reset(handler_token)
            otel_context.detach(token)

    return wrapped

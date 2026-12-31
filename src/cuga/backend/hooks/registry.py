"""AgentHooks base class, the registry that runs them, and the SDK glue (gated tools, LLM callback)."""

from __future__ import annotations

import asyncio
import dis
import functools
import inspect
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Coroutine,
    Dict,
    Iterator,
    List,
    Optional,
    Set,
    Tuple,
    Union,
)
from uuid import uuid4

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.tools import BaseTool, StructuredTool
from loguru import logger

from cuga.backend.observability.langfuse_sdk import hook_observation, tool_observation

HOOK_NAMES = (
    "session_start",
    "on_user_message",
    "before_llm_call",
    "after_llm_call",
    "after_plan",
    "before_tool_call",
    "after_tool_call",
    "before_reply",
    "on_task_end",
)


@dataclass
class AskUser:
    """``before_tool_call`` returns this to ask the user before the call runs. See the package docstring."""

    text: str  # what the user reads on the card
    # comes back in ``on_user_answer``. The user's page gets it too
    data: Dict[str, Any] = field(default_factory=dict)
    # For a question with several answers: each value with the text of its button. Without it, it is a yes/no question.
    choices: Dict[str, str] = field(default_factory=dict)
    yes: str = "Yes"  # the text of the button, not used with ``choices``
    no: str = "No"  # the text of the button that does not run the call


@dataclass
class HookResult:
    message: Optional[str] = None  # meaning depends on the hook (see the package docstring)
    details: List[Dict[str, Any]] = field(default_factory=list)  # free-form, for observers
    answer: Optional[str] = (
        None  # on_user_message: answer without running the agent; before_reply: new answer
    )
    # before_llm_call: text sent as a user message at the end of this one model call, after the history.
    # It is sent for that call only and is never saved in the conversation.
    ephemeral_user_message: Optional[str] = None
    ask: Optional[AskUser] = None  # before_tool_call: ask the user first


@dataclass
class HookEvent:
    hook: str
    thread_id: Optional[str]
    summary: str
    outcome: str  # observe | inject | block | ask | followup | answer | rewrite
    message: Optional[str] = None
    details: List[Dict[str, Any]] = field(default_factory=list)
    answer: Optional[str] = None
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class HookBlocked(Exception):
    """Raised by a hooked tool when a before_tool_call hook blocks the call. The message reaches the model."""

    trace_outcome = "blocked"  # not an error


class AsyncHookInSyncCall(RuntimeError):
    """An ``async def`` hook was reached from a synchronous call, where nothing can wait for it."""


class AgentHooks:
    """Override any of these, as a normal method or as ``async def``. Returning None means: continue unchanged."""

    # What happens when ``before_tool_call`` or ``after_plan`` of this hook raises an error, for example a timeout:
    # "continue" runs the call or the code block, "block" does not. A hook that guards calls sets "block".
    on_error: str = "continue"
    # Set this to True to return ``AskUser``. The tool calls of a code block then run one after the other, so that no
    # other call runs while the user is asked.
    asks_user: bool = False

    def session_start(self, thread_id: Optional[str]) -> Any:
        return None

    def on_user_message(self, message: str, thread_id: Optional[str]) -> Any:
        return None

    def before_llm_call(self, thread_id: Optional[str]) -> Any:
        return None

    def after_llm_call(self, text: str) -> Any:
        return None

    def after_plan(self, code: str) -> Any:
        return None

    def before_tool_call(self, tool: str, args: Dict[str, Any]) -> Any:
        return None

    def after_tool_call(self, tool: str, args: Dict[str, Any], result: Any) -> Any:
        return None

    def before_reply(self, answer: str) -> Any:
        return None

    def on_task_end(self, answer: str) -> Any:
        return None

    def on_user_answer(self, data: Dict[str, Any], answer: Union[bool, str]) -> Any:
        """The user answered an ``AskUser``. ``data`` is what the hook gave. A returned message goes to the model.

        ``answer`` is True for yes, the value of the chosen ``choices``, or False for the button ``no``.
        """
        return None

    def tool_blocked(self, tool: str, args: Dict[str, Any], message: str) -> None:
        """Observe only: a hook stopped this tool call. A hook's own ``before_tool_call`` cannot know what the others said."""
        return None


OUTCOME_WHEN_MESSAGE = {
    "before_llm_call": "inject",
    "after_tool_call": "note",
    "after_plan": "block",
    "before_tool_call": "block",
    "before_reply": "followup",
}


# The argument names of each hook, for the input of its trace observation.
HOOK_ARGS = {
    "session_start": ("thread_id",),
    "on_user_message": ("message", "thread_id"),
    "before_llm_call": ("thread_id",),
    "after_llm_call": ("text",),
    "after_plan": ("code",),
    "before_tool_call": ("tool", "args"),
    "after_tool_call": ("tool", "args", "result"),
    "before_reply": ("answer",),
    "on_task_end": ("answer",),
    "on_user_answer": ("data", "answer"),
}


def _blocks_on_error(hook: Any, name: str, exc: Exception) -> bool:
    """A hook that failed stops the call when it asks for this, or when it is async and could not run at all."""
    if OUTCOME_WHEN_MESSAGE.get(name) != "block":
        return False
    return isinstance(exc, AsyncHookInSyncCall) or getattr(hook, "on_error", "continue") == "block"


def _now(call: Coroutine[Any, Any, Any]) -> Any:
    """The result of a registry method that was called with ``wait=False``, so it never waits."""
    try:
        call.send(None)
    except StopIteration as done:
        return done.value
    call.close()
    raise RuntimeError("a hook waited in a synchronous call")


def _outcome(name: str, message: Optional[str], answer: Optional[str]) -> str:
    if message:
        return OUTCOME_WHEN_MESSAGE.get(name, "observe")
    if answer is not None:
        return "answer" if name == "on_user_message" else "rewrite"
    return "observe"


_RETURNS_NONE_OPS = frozenset({"RESUME", "NOP", "LOAD_CONST", "RETURN_CONST", "RETURN_VALUE"})


@functools.lru_cache(maxsize=1024)
def _does_nothing(function: Any) -> bool:
    """The function's body only returns None (``return None``, ``pass``, a docstring): the default of a base class.
    Read from the code, so it holds for ``AgentHooks`` and for a host library's own base class alike, whatever the
    class is called."""
    try:
        return all(
            ins.opname in _RETURNS_NONE_OPS
            and (ins.opname not in ("LOAD_CONST", "RETURN_CONST") or ins.argval is None)
            for ins in dis.get_instructions(function)
        )
    except Exception:
        return False


def _implements(hook: Any, name: str) -> bool:
    """The hook has a ``name`` method that does something: not the default of a base class, which only returns None."""
    method = getattr(type(hook), name, None)
    if method is None:
        return callable(getattr(hook, name, None))
    return not (inspect.isfunction(method) and _does_nothing(method))


@contextmanager
def _traced(hook: Any, name: str, args: tuple) -> Iterator[Any]:
    """One trace observation for one hook call, current while the hook runs: what the hook records is nested under
    it. A hook that does not implement ``name`` gets none."""
    if not _implements(hook, name):
        yield None
        return
    with hook_observation(name, hook, dict(zip(HOOK_ARGS.get(name, ()), args))) as span:
        yield span


def _trace_result(span: Any, name: str, res: HookResult) -> None:
    if not span:
        return
    answer = res.answer if name in ("on_user_message", "before_reply") else None
    ephemeral_user_message = res.ephemeral_user_message if name == "before_llm_call" else None
    output = {"outcome": _outcome(name, res.message or ephemeral_user_message, answer)}
    if res.message:
        output["message"] = res.message
    if res.ask:
        output.update(outcome="ask", message=res.ask.text)
    if ephemeral_user_message:
        # said as well, in another place of the model call
        output["ephemeral_user_message"] = ephemeral_user_message
    if answer is not None:
        output["answer"] = answer
    if res.details:
        output["details"] = res.details
    span.update(output=output)


def _norm(value: Union[None, str, AskUser, HookResult]) -> HookResult:
    if value is None:
        return HookResult()
    if isinstance(value, AskUser):
        return HookResult(ask=value)
    if isinstance(value, str):
        return HookResult(message=value or None)
    return value


def _report_failure(hook: Any, name: str, args: tuple, exc: Exception) -> None:
    """A hook that failed says so to whoever watches it: an optional attribute, which only an audit sets. The run goes on as
    it would without this, and a failure here changes nothing."""
    report = getattr(hook, "_report_failure", None)
    if report is None:
        return
    try:
        report(name, args, exc)
    except Exception as second:
        logger.warning("hook {}.{} failure not reported: {}", type(hook).__name__, name, second)


@dataclass
class _Run:
    """The hook state of one invoke() or stream(). It lives in a context variable, so concurrent invocations of one
    agent each have their own, and it is dropped when the invocation ends."""

    registry: "HookRegistry"
    thread_id: Optional[str]
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    id: str = field(default_factory=lambda: uuid4().hex)
    events: List[HookEvent] = field(default_factory=list)
    carried: List[str] = field(default_factory=list)  # tool notes that could not be attached


_RUN: ContextVar[Optional[_Run]] = ContextVar("cuga_hooks_run", default=None)


@dataclass(frozen=True)
class RunInfo:
    """Who and what a hook call belongs to. ``user_id`` is the user who signed in to the CUGA server. It is None in
    the SDK, and when login is off. It never comes from the chat. ``id`` is new for each message of the user."""

    thread_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    id: Optional[str] = None


def current_run() -> RunInfo:
    """For a hook: the conversation, user and agent of the call that it sees."""
    run = _RUN.get()
    return RunInfo(run.thread_id, run.user_id, run.agent_id, run.id) if run else RunInfo()


async def _finished(value: Any, wait: bool) -> Any:
    """The return value of a hook. For an ``async def`` hook it is awaited, or refused when ``wait`` is off."""
    if not inspect.isawaitable(value):
        return value
    if wait:
        return await value
    if inspect.iscoroutine(value):
        value.close()  # it never starts
    raise AsyncHookInSyncCall("this async hook needs an asynchronous call of the tool")


class HookRegistry:
    """Calls every hook in order and records one HookEvent per hook call.

    Each hook has two methods here: ``abefore_tool_call`` awaits hooks that are ``async def``, and
    ``before_tool_call`` is for callers that cannot wait. An async hook does not run there and counts as failed;
    before a tool call or a code block it then stops the call. CUGA itself uses the first kind wherever it can.
    """

    # What this registry offers beyond the nine hooks, for hosts that need to know (a hook that must hear about a call
    # that another hook stopped, or about a hook that raised, or one whose text is a user message of one call).
    FEATURES = frozenset(
        {"tool_blocked", "failure_report", "ephemeral_user_message", "async_hooks", "on_error", "ask_user"}
    )

    def __init__(self, hooks: Optional[List[AgentHooks]] = None):
        self.hooks: List[AgentHooks] = list(hooks or [])
        self.listeners: List[Callable[[HookEvent], None]] = []
        self._started_threads: Set[str] = set()
        self._idle = _Run(self, None)  # outside a run: events only go to listeners

    def __bool__(self) -> bool:
        return bool(self.hooks)

    @property
    def asks_user(self) -> bool:
        return any(getattr(hook, "asks_user", False) for hook in self.hooks)

    def add(self, hook: AgentHooks) -> None:
        self.hooks.append(hook)

    def add_listener(self, fn: Callable[[HookEvent], None]) -> None:
        self.listeners.append(fn)

    @contextmanager
    def run(self, thread_id: Optional[str]) -> Iterator[None]:
        """One invoke(): its events, thread id and carried notes stay inside this block (and its asyncio tasks).
        Not for a block that spans a ``yield``: a stream uses ``run_stream``."""
        token = _RUN.set(_Run(self, thread_id))
        try:
            yield
        finally:
            _RUN.reset(token)

    async def run_stream(
        self,
        updates: AsyncGenerator[Any, None],
        thread_id: Optional[str],
        *,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> AsyncIterator[Any]:
        """One stream(): ``updates`` is read inside a run of its own, as ``run()`` gives invoke() one.

        An async generator runs in the context of the code that reads it, so the run is set only while the next
        update is computed and is reset before the update is yielded. The reading code is never inside the run,
        even when it stops reading early."""
        run = _Run(self, thread_id, user_id, agent_id)
        try:
            while True:
                token = _RUN.set(run)
                try:
                    update = await updates.__anext__()
                except StopAsyncIteration:
                    return
                finally:
                    _RUN.reset(token)
                yield update
        finally:
            await updates.aclose()

    def in_run(self) -> bool:
        run = _RUN.get()
        return run is not None and run.registry is self

    def _run(self) -> _Run:
        return _RUN.get() if self.in_run() else self._idle

    @property
    def thread_id(self) -> Optional[str]:
        return self._run().thread_id

    def set_thread(self, thread_id: Optional[str]) -> None:
        """The thread of the current run (invoke() may create it); a later message on it is not a new session."""
        self._run().thread_id = thread_id
        if thread_id is not None:
            self._started_threads.add(thread_id)

    def thread_started(self, thread_id: Optional[str]) -> bool:
        return thread_id is not None and thread_id in self._started_threads

    def run_events(self) -> List[Dict[str, Any]]:
        return [e.to_dict() for e in self._run().events]

    def _emit(self, event: HookEvent) -> None:
        run = self._run()
        if run is not self._idle:
            run.events.append(event)
        for fn in self.listeners:
            try:
                fn(event)
            except Exception as exc:
                logger.warning("hook listener failed: {}", exc)

    async def _call(self, name: str, summary: str, *args: Any, wait: bool = True) -> HookResult:
        messages: List[str] = []
        later: List[str] = []  # before_llm_call: what the hooks want sent after the history
        details: List[Dict[str, Any]] = []
        answer: Optional[str] = None
        ask: Optional[AskUser] = None
        for hook in self.hooks:
            call_args = (answer, *args[1:]) if name == "before_reply" and answer is not None else args
            with _traced(hook, name, call_args) as span:
                try:
                    res = _norm(await _finished(getattr(hook, name)(*call_args), wait))
                except Exception as exc:  # a broken hook must not break the agent
                    if isinstance(exc, HookBlocked) and name == "before_tool_call":
                        # a before_tool_call hook may also block the call by raising HookBlocked: the block is an
                        # event too
                        block = "\n\n".join(messages + [str(exc)]) or None
                        self._emit(HookEvent(name, self._run().thread_id, summary, "block", block, details))
                        _trace_result(span, name, HookResult(message=str(exc) or "blocked"))
                        raise
                    logger.warning("hook {}.{} failed: {}", type(hook).__name__, name, exc)
                    if span:
                        span.update(error=f"{type(exc).__name__}: {exc}")
                    _report_failure(hook, name, call_args, exc)
                    if not _blocks_on_error(hook, name, exc):
                        continue
                    # the error text stays in the log: it can hold addresses that the model must not see
                    res = HookResult(message=f"Not run: the check of {type(hook).__name__} failed.")
                if res.ask and name == "before_tool_call":
                    if getattr(hook, "asks_user", False):
                        ask = (
                            ask or res.ask
                        )  # one question at a time: the call is checked again after the answer
                    else:
                        logger.error("hook {} returned AskUser without asks_user = True", type(hook).__name__)
                        res = HookResult(
                            message="Not run: it needs a yes of the user, who cannot be asked here."
                        )
                _trace_result(span, name, res)
            if res.message:
                messages.append(res.message)
            if res.ephemeral_user_message and name == "before_llm_call":
                later.append(res.ephemeral_user_message)
            details.extend(res.details)
            if res.answer is not None and name in ("on_user_message", "before_reply"):
                answer = res.answer  # before_reply: the next hook sees the rewritten answer
        message = "\n\n".join(messages) if messages else None
        ephemeral_user_message = "\n\n".join(later) if later else None
        # The event tells all that the hooks said, wherever the model is given it.
        said = "\n\n".join(messages + later) or None
        ask = None if message else ask  # a call that another hook blocks needs no question
        outcome = "ask" if ask else _outcome(name, said, answer)
        said = ask.text if ask else said
        self._emit(HookEvent(name, self._run().thread_id, summary, outcome, said, details, answer=answer))
        return HookResult(
            message=message,
            details=details,
            answer=answer,
            ephemeral_user_message=ephemeral_user_message,
            ask=ask,
        )

    # -- the nine hooks: ``a...`` awaits async hooks, the other is for synchronous callers ------------------------
    async def asession_start(self, thread_id: Optional[str], *, wait: bool = True) -> None:
        self.set_thread(thread_id)
        await self._call("session_start", f"thread {thread_id}", thread_id, wait=wait)

    def session_start(self, thread_id: Optional[str]) -> None:
        _now(self.asession_start(thread_id, wait=False))

    async def aon_user_message(
        self, message: str, thread_id: Optional[str], *, wait: bool = True
    ) -> HookResult:
        return await self._call("on_user_message", message[:120], message, thread_id, wait=wait)

    def on_user_message(self, message: str, thread_id: Optional[str]) -> HookResult:
        return _now(self.aon_user_message(message, thread_id, wait=False))

    def before_llm_call(self, thread_id: Optional[str] = None) -> Optional[str]:
        """All that the hooks say before this model call, as one text for the system prompt. A caller that can
        send text after the history asks ``before_llm_call_parts`` instead."""
        system, ephemeral_user_message = self.before_llm_call_parts(thread_id)
        return "\n\n".join(part for part in (system, ephemeral_user_message) if part) or None

    async def abefore_llm_call_parts(
        self, thread_id: Optional[str] = None, *, wait: bool = True
    ) -> Tuple[Optional[str], Optional[str]]:
        """What the hooks say before this model call, in two parts: the text for the end of the system prompt,
        and the text that a hook wants sent as a user message after the history
        (``HookResult(ephemeral_user_message=...)``). The second part is for this call only: the caller sends
        it as the last message and does not save it."""
        result = await self._call("before_llm_call", "model call", thread_id, wait=wait)
        run = self._run()
        carried, run.carried = run.carried, []
        system = "\n\n".join(carried + ([result.message] if result.message else [])) or None
        return system, result.ephemeral_user_message

    def before_llm_call_parts(self, thread_id: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
        return _now(self.abefore_llm_call_parts(thread_id, wait=False))

    async def aafter_llm_call(self, text: str, *, wait: bool = True) -> None:
        await self._call("after_llm_call", text[:120], text, wait=wait)

    def after_llm_call(self, text: str) -> None:
        _now(self.aafter_llm_call(text, wait=False))

    async def aafter_plan(self, code: str, *, wait: bool = True) -> Optional[str]:
        summary = code.strip().splitlines()[0][:120] if code.strip() else ""
        return (await self._call("after_plan", summary, code, wait=wait)).message

    def after_plan(self, code: str) -> Optional[str]:
        return _now(self.aafter_plan(code, wait=False))

    async def abefore_tool_call(self, tool: str, args: Dict[str, Any], *, wait: bool = True) -> Optional[str]:
        """The message that blocks the call, or None. Raises the pause of the run when a hook asks the user."""
        try:
            result = await self._call("before_tool_call", _fmt_call(tool, args), tool, args, wait=wait)
        except HookBlocked as exc:  # a hook raised to block: every hook is told, then the block goes on
            await self._tool_blocked(tool, args, str(exc), wait)
            raise
        if result.message:
            await self._tool_blocked(tool, args, result.message, wait)
        elif result.ask:
            from cuga.backend.cuga_graph.nodes.human_in_the_loop.hook_question import pause_for

            raise pause_for(result.ask, tool, args)
        return result.message

    def before_tool_call(self, tool: str, args: Dict[str, Any]) -> Optional[str]:
        return _now(self.abefore_tool_call(tool, args, wait=False))

    async def aon_user_answer(self, data: Dict[str, Any], answer: Union[bool, str]) -> Optional[str]:
        summary = answer if isinstance(answer, str) else "yes" if answer else "no"
        return (await self._call("on_user_answer", summary, data, answer)).message

    async def _tool_blocked(self, tool: str, args: Dict[str, Any], message: str, wait: bool) -> None:
        """Tell every hook, to observe only, that a call was stopped. A broken observer does not change the block."""
        for hook in self.hooks:
            observe = getattr(hook, "tool_blocked", None)
            if not callable(observe):
                continue
            try:
                await _finished(observe(tool, args, message), wait)
            except Exception as exc:
                logger.warning("hook {}.tool_blocked failed: {}", type(hook).__name__, exc)
                _report_failure(hook, "tool_blocked", (tool, args, message), exc)

    async def aafter_tool_call(
        self, tool: str, args: Dict[str, Any], result: Any, *, wait: bool = True
    ) -> Optional[str]:
        """A message is a note about this call: the tool wrapper attaches it to the result the agent sees. When the
        tool raised, ``result`` is the exception and the note goes to the next model call."""
        return (
            await self._call("after_tool_call", _fmt_call(tool, args), tool, args, result, wait=wait)
        ).message

    def after_tool_call(self, tool: str, args: Dict[str, Any], result: Any) -> Optional[str]:
        return _now(self.aafter_tool_call(tool, args, result, wait=False))

    def carry_note(self, note: str) -> None:
        """A note for the next model call of this run. Outside invoke() or stream() there is no run to carry it in,
        so it is dropped (a shared store would hand it to another thread)."""
        run = self._run()
        if run is self._idle:
            logger.warning("hook note dropped (tool called outside invoke() or stream()): {}", note[:200])
            return
        run.carried.append(note)

    def attach_note(self, result: Any, note: str) -> Any:
        """Put a hook note into the tool result, so it stays in the conversation next to the call it is about.
        Text results get the note appended; dict results get a ``hook_note`` field. Other results (lists,
        objects code may index) are left unchanged and the note goes to the next model call instead."""
        if isinstance(result, str):
            return f"{result}\n\n{note}"
        if isinstance(result, dict):
            prev = result.get("hook_note")
            return {**result, "hook_note": f"{prev}\n{note}" if prev else note}
        self.carry_note(note)
        return result

    async def abefore_reply(self, answer: str, *, wait: bool = True) -> HookResult:
        return await self._call("before_reply", answer[:120], answer, wait=wait)

    def before_reply(self, answer: str) -> HookResult:
        return _now(self.abefore_reply(answer, wait=False))

    async def aon_task_end(self, answer: str, *, wait: bool = True) -> None:
        await self._call("on_task_end", answer[:120], answer, wait=wait)

    def on_task_end(self, answer: str) -> None:
        _now(self.aon_task_end(answer, wait=False))


def _fmt_call(tool: str, args: Dict[str, Any]) -> str:
    return f"{tool}({', '.join(f'{k}={v!r}' for k, v in args.items())})"[:200]


def _copy_tool_metadata(source: BaseTool, wrapped: BaseTool) -> None:
    """Keep the attributes providers put on a tool, its function or its coroutine (app name, operation id, response
    schemas, parameter constraints): tracking, the shortlister, ToolGuard and the tool docs read them. The list is
    ToolGuard's, so both wrappers keep the same metadata."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import _METADATA_ATTRS

    holders = [
        h
        for h in (getattr(source, "func", None), getattr(source, "coroutine", None), source)
        if h is not None
    ]
    for attr in _METADATA_ATTRS:
        holder = next((h for h in holders if hasattr(h, attr)), None)
        if holder is None:
            continue
        value = getattr(holder, attr)
        for target in (wrapped.func, wrapped.coroutine, wrapped):
            if target is None:
                continue
            try:
                setattr(target, attr, value)
            except Exception:
                logger.debug("hooks: could not copy {} to {}", attr, type(target).__name__)


def wrap_tools_with_hooks(
    tools: List[BaseTool], registry: HookRegistry, record: bool = False
) -> List[BaseTool]:
    """before_tool_call / after_tool_call around each tool. A block raises HookBlocked with the hook's message.
    A tool that raises still reaches after_tool_call (with the exception as the result), then the error is re-raised.

    ``record``: record each call with ``ToolCallTracker`` (tracked tool calls, Langfuse). Only for tools nothing else
    records: direct LangChain tools of a hooked tool provider (``wrap_provider_with_hooks`` decides).
    """

    def wrap(tool: BaseTool) -> BaseTool:
        schema = tool.args_schema
        order = list(getattr(schema, "model_fields", {}) or {}) if isinstance(schema, type) else []

        app_name = (tool.metadata or {}).get("app_name")

        def _bind(pos: tuple, kwargs: Dict[str, Any]) -> tuple:
            # CodeAct calls the coroutine directly, so positional arguments arrive here; map them to
            # the schema fields in signature order (an unwrapped tool accepts them the same way).
            if len(pos) > len(order):
                raise TypeError(
                    f"{tool.name}() takes at most {len(order)} positional arguments ({len(pos)} given)"
                )
            kwargs = {**dict(zip(order, pos)), **kwargs}
            # Hooks see the call without None values (mostly schema defaults); the tool gets the call as made,
            # so an explicit None for a required or non-None-default field still reaches it.
            return kwargs, {k: v for k, v in kwargs.items() if v is not None}

        async def _before(args: Dict[str, Any], wait: bool = True) -> None:
            blocked = await registry.abefore_tool_call(tool.name, args, wait=wait)
            if blocked:
                raise HookBlocked(blocked)

        def _record(args: Dict[str, Any], started: float, result: Any, error: Optional[str]) -> None:
            if not record:
                return
            from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import ToolCallTracker
            from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import (
                UserInteraction,
                starts_user_interactions,
            )

            # A marked tool that returns UserInteraction pauses the run: the prepare node's wrapper, outside
            # this one, raises the pause. The call has not finished, so it is recorded as paused, not as a success.
            paused = error is None and isinstance(result, UserInteraction) and starts_user_interactions(tool)
            ToolCallTracker.record_call(
                tool_name=tool.name,
                arguments=args,
                result=None if paused else result,
                app_name=app_name,
                operation_id=tool.name,
                duration_ms=(time.time() - started) * 1000,
                error=error,
                param_names=order,
                paused=paused,
            )

        async def _failed(args: Dict[str, Any], exc: BaseException, wait: bool = True) -> str:
            if isinstance(exc, asyncio.CancelledError):
                return "cancelled"  # a cancelled call is not a tool failure: no after_tool_call
            if isinstance(exc, Exception):
                note = await registry.aafter_tool_call(tool.name, args, exc, wait=wait)
                if note:  # the error reaches the agent unchanged; the note goes to the next model call
                    registry.carry_note(note)
            return str(exc)

        async def _done(args: Dict[str, Any], result: Any, wait: bool = True) -> Any:
            note = await registry.aafter_tool_call(tool.name, args, result, wait=wait)
            return registry.attach_note(result, note) if note else result

        def _traced_result(span: Any, result: Any) -> None:
            if span and not span.recorded:  # nothing recorded this call yet: the wrapper knows its result
                span.update(output=result)

        # The tool observation of this call. With ``record`` the wrapper records the call itself, so a record with
        # this name from inside the tool is another call. Without it the tool inside records itself, or the recorder
        # outside (a direct tool) does and its observation is taken (``same_call``).
        def _observed(args: Dict[str, Any]) -> Any:
            return tool_observation(
                tool.name, args, app_name=app_name, accepts_record=not record, same_call=True
            )

        def _record_own(span: Any, args: Dict[str, Any], started: float, result: Any, error: Any) -> None:
            if record and span:
                span.accepts_record = True  # the record that follows is this call's own
            _record(args, started, result, error)

        # The tool observation of the trace is opened before the hooks and closed after them, so the hooks'
        # observations and what the hooks record are nested under the call they are about.
        async def _hooked(*pos: Any, **kwargs: Any) -> Any:
            kwargs, args = _bind(pos, kwargs)
            with _observed(args) as span:
                await _before(args)
                started, result, error = time.time(), None, None
                try:
                    result = await tool.ainvoke(kwargs)
                except BaseException as exc:
                    error = await _failed(args, exc)
                    raise
                finally:
                    _record_own(span, args, started, result, error)
                _traced_result(span, result)
                return await _done(args, result)

        func = None
        if getattr(tool, "func", None) is not None:  # keep sync calls possible, and hooked

            def _hooked_sync(*pos: Any, **kwargs: Any) -> Any:
                kwargs, args = _bind(pos, kwargs)
                with _observed(args) as span:
                    _now(_before(args, wait=False))
                    started, result, error = time.time(), None, None
                    try:
                        result = tool.invoke(kwargs)
                    except BaseException as exc:
                        error = _now(_failed(args, exc, wait=False))
                        raise
                    finally:
                        _record_own(span, args, started, result, error)
                    _traced_result(span, result)
                    return _now(_done(args, result, wait=False))

            func = _hooked_sync

        wrapped = StructuredTool.from_function(
            func=func,
            coroutine=_hooked,
            name=tool.name,
            description=tool.description,
            args_schema=tool.args_schema,
            metadata={**(tool.metadata or {}), "cuga_hooks": True},
        )
        _copy_tool_metadata(tool, wrapped)
        return wrapped

    return [wrap(t) for t in tools]


def _records_itself(tool: BaseTool) -> bool:
    """A ``@tracked_tool`` async function records its own calls (the same test as the prepare node)."""
    fn = getattr(tool, "coroutine", None) or getattr(tool, "func", None)
    return bool(getattr(fn, "_cuga_tracked", False)) and asyncio.iscoroutinefunction(fn)


def hook_wrapper_records(provider: Any, tool: BaseTool) -> bool:
    """Whether the hooks wrapper of ``tool``, a tool of ``provider``, records its calls with ``ToolCallTracker``.
    The provider wrapper, ``add_tool()`` and knowledge injection all ask this.

    The prepare node records the tools of a direct LangChain provider that it reaches through ToolGuard layers. A
    hooks layer hides that provider from it, so behind one the wrapper records them instead, except a tool that
    records itself. Registry and combined provider tools always record themselves."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider

    return (
        has_hooks_layer(provider)
        and isinstance(base_tool_provider(provider), DirectLangChainToolsProvider)
        and not _records_itself(tool)
    )


def wrap_provider_with_hooks(provider: Any, registry: HookRegistry) -> Any:
    """The same before/after_tool_call wrapping for tools that come from a tool provider
    (``CugaAgent(tool_provider=...)``), which ``wrap_tools_with_hooks`` on ``tools=`` never sees.
    ``hook_wrapper_records`` decides which wrapped tools record their calls."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.base import ToolProviderInterface

    class HookedToolProvider(ToolProviderInterface):
        _cuga_hooks = True  # a class attribute: an instance attribute lookup would reach the inner provider

        def __init__(self, inner: Any):
            self._inner = inner
            self._wrapped: Dict[int, BaseTool] = {}

        def __getattr__(self, name: str) -> Any:  # initialized, add_tools, ... of the inner provider
            return getattr(self._inner, name)

        def _wrap(self, tools: List[BaseTool]) -> List[BaseTool]:
            out = []
            for t in tools:
                if (t.metadata or {}).get("cuga_hooks"):
                    out.append(t)
                    continue
                if id(t) not in self._wrapped:
                    record = hook_wrapper_records(self, t)
                    self._wrapped[id(t)] = wrap_tools_with_hooks([t], registry, record=record)[0]
                out.append(self._wrapped[id(t)])
            return out

        async def initialize(self):
            return await self._inner.initialize()

        async def get_apps(self):
            return await self._inner.get_apps()

        async def get_tools(self, app_name: str):
            return self._wrap(await self._inner.get_tools(app_name))

        async def get_all_tools(self):
            return self._wrap(await self._inner.get_all_tools())

    return HookedToolProvider(provider)


def unwrap_hooked_provider(provider: Any) -> Any:
    """The provider inside ``wrap_provider_with_hooks``, for type checks (ToolGuard's ``unwrap_tool_provider``
    stops at the hooks wrapper). Any other provider is returned as is."""
    return provider._inner if getattr(type(provider), "_cuga_hooks", False) else provider


def has_hooks_layer(provider: Any) -> bool:
    """Whether ``wrap_provider_with_hooks`` is one of the layers around the base provider."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import unwrap_tool_provider

    for _ in range(16):
        if getattr(type(provider), "_cuga_hooks", False):
            return True
        inner = unwrap_tool_provider(provider)
        if inner is provider:
            return False
        provider = inner
    return False


def base_tool_provider(provider: Any) -> Any:
    """The provider under every ToolGuard and hooks layer. A caller's ToolGuard provider ends up as
    ToolGuard(hooks(ToolGuard(base))), which one unwrap of each kind does not reach."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import unwrap_tool_provider

    for _ in range(16):
        inner = unwrap_hooked_provider(unwrap_tool_provider(provider))
        if inner is provider:
            break
        provider = inner
    return provider


class HooksCallback(AsyncCallbackHandler):
    """Reports each model output to after_llm_call (observe only)."""

    def __init__(self, registry: HookRegistry):
        self.registry = registry

    async def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        try:
            gen = response.generations[0][0]
            text = getattr(getattr(gen, "message", None), "content", None) or getattr(gen, "text", "")
        except Exception:
            return
        if isinstance(text, str) and text.strip():
            await self.registry.aafter_llm_call(text)

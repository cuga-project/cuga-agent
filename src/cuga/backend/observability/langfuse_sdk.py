"""Langfuse tracing for the CUGA SDK.

With ``advanced_features.langfuse_tracing = true`` and the Langfuse keys in the environment (``LANGFUSE_PUBLIC_KEY``,
``LANGFUSE_SECRET_KEY``, ``LANGFUSE_HOST`` or ``LANGFUSE_BASE_URL``), each ``CugaAgent.invoke`` / ``stream`` is one
Langfuse trace:

- a root ``agent`` observation ``cuga.invoke`` / ``cuga.stream`` with the user message as input and the answer as output;
- the LLM calls as ``generation`` observations (the LangChain ``CallbackHandler`` added to the run's callbacks, which the
  nested calls already share through ``langfuse_tracing``);
- one ``tool`` observation per tool call, with arguments, result, app, duration and error. A call that CUGA wraps
  (a direct tool, a tool with lifecycle hooks) opens it before the call and its ``before_tool_call`` hooks
  (``tool_observation``) and keeps it current until the call and its ``after_tool_call`` hooks end;
  ``record_tool_call`` (called where ``ToolCallTracker`` records a call) then fills it in. Any other call is recorded
  by ``record_tool_call`` when it ends;
- one ``span`` observation per lifecycle hook call (``hook.before_tool_call (MyHooks)``, ...), with the hook's arguments as
  input and its decision as output. It is current while the hook runs, so what the hook records (events, model
  calls, ``observation(...)`` steps, tool calls) is nested under it.

Tool and hook observations are children of the graph step that ran them (the ``sandbox`` chain), when the run uses
the SDK's handler or ``create_sdk_tool_handler()``; else of the current observation.

The trace gets ``session_id`` = the thread id, and the user id, tags and metadata that the caller passes under
``config["configurable"]["langfuse"]`` (``{"user_id", "session_id", "tags", "metadata", "trace_name"}``).

A caller that brings its own Langfuse handler or ``langfuse_trace_id`` (an eval harness) keeps that trace: no root
observation is made, and tool observations go to the caller's trace id.

Tracing never changes the run: every Langfuse error is logged at debug level and dropped.
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, AsyncIterator, Dict, Iterator, Optional

from loguru import logger

from cuga.backend.observability.otel.hooks import NO_AGENT_RUN, agent_run, is_enabled, run_hook

_owned_trace: ContextVar[bool] = ContextVar('cuga_owned_langfuse_trace', default=False)

_UNSET = object()

MAX_FIELD_CHARS = 20000  # longer inputs and outputs are cut, so one tool result cannot fill the trace


def setting_on() -> bool:
    """``advanced_features.langfuse_tracing`` is true. Does not check the keys: a host can create its client in code."""
    try:
        from cuga.config import settings

        return bool(getattr(getattr(settings, "advanced_features", None), "langfuse_tracing", False))
    except Exception:
        return False


def enabled() -> bool:
    """Tracing is on: the setting is true and the Langfuse keys are set."""
    return (
        setting_on()
        and bool(os.environ.get("LANGFUSE_PUBLIC_KEY"))
        and bool(os.environ.get("LANGFUSE_SECRET_KEY"))
    )


def _client() -> Any:
    from langfuse import get_client

    return get_client()


def _cut(value: Any) -> Any:
    """Make a value JSON-friendly and cut long text."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return (
            value if len(value) <= MAX_FIELD_CHARS else value[:MAX_FIELD_CHARS] + f"... [{len(value)} chars]"
        )
    if isinstance(value, dict):
        return {str(k): _cut(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cut(v) for v in value[:200]]
    try:
        import json

        return _cut(json.dumps(value, default=str))
    except Exception:
        return _cut(str(value))


def _message_text(message: Any) -> Any:
    """The user message as text (a list of LangChain messages becomes role/content pairs)."""
    if message is None or isinstance(message, str):
        return message
    if isinstance(message, list):
        return [
            {"role": getattr(m, "type", "?"), "content": _cut(getattr(m, "content", str(m)))} for m in message
        ]
    return _cut(message)


def caller_has_trace(config: Optional[Dict[str, Any]], default_callbacks: Any = None) -> bool:
    """The caller already traces this run (its own handler or a trace id)."""
    configurable = (config or {}).get("configurable") or {}
    if configurable.get("langfuse_trace_id"):
        return True
    from cuga.backend.cuga_graph.utils.langfuse_tracing import collect_langfuse_callbacks_from_config

    return bool(
        collect_langfuse_callbacks_from_config(config)
        or (default_callbacks and collect_langfuse_callbacks_from_config({"callbacks": default_callbacks}))
    )


def cuga_owns_trace(config: Optional[Dict[str, Any]], default_callbacks: Any = None) -> bool:
    """CUGA opens a span for this run: with native OpenTelemetry, or with Langfuse unless the caller traces it."""
    return is_enabled() or (enabled() and not caller_has_trace(config, default_callbacks))


def _has_current_span() -> bool:
    """Probe OTel without Langfuse's warning for an absent active observation."""
    from opentelemetry.trace import get_current_span

    return get_current_span().get_span_context().is_valid


def caller_handler_records_tool(tool: Any) -> bool:
    """A caller's stock Langfuse handler receives this LangChain tool's callbacks when CUGA calls ``tool.ainvoke``.

    Checks the two callback sources that ``BaseTool.ainvoke`` uses: the inherited run config and ``tool.callbacks``.
    The SDK's own handler and ``create_sdk_tool_handler()`` skip tool callbacks, so they do not count.
    """
    if not enabled():
        return False
    from langchain_core.runnables.config import ensure_config

    from cuga.backend.cuga_graph.utils.langfuse_tracing import collect_langfuse_callbacks_from_config

    handlers = collect_langfuse_callbacks_from_config(
        {
            "callbacks": ensure_config().get("callbacks"),
            "configurable": {"callbacks": getattr(tool, "callbacks", None)},
        }
    )
    return any(
        not getattr(handler, "_cuga_skips_tool_observations", False)
        and not getattr(handler, "ignore_agent", False)
        for handler in handlers
    )


def inner_tool_config(tool_name: str) -> Optional[Dict[str, Any]]:
    """The ``config`` for a LangChain tool that CUGA calls inside a tool call that is already recorded.

    A ToolGuard-wrapped tool reaches the real tool through a second ``tool.ainvoke``. When the caller's handler
    already received the outer call, the inner call must not reach a Langfuse handler again, or one call becomes two
    observations. Returns ``None`` (keep LangChain's inherited callbacks) in every other case.
    """
    if not enabled():
        return None
    from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import outer_callback_records

    if not outer_callback_records(tool_name):
        return None
    from langchain_core.callbacks import BaseCallbackManager
    from langchain_core.runnables.config import ensure_config

    from cuga.backend.cuga_graph.utils.langfuse_tracing import is_langfuse_callback_handler

    callbacks = ensure_config().get("callbacks")
    if isinstance(callbacks, BaseCallbackManager):
        manager = callbacks.copy()
        for handler in list(manager.handlers) + list(manager.inheritable_handlers):
            if is_langfuse_callback_handler(handler):
                manager.remove_handler(handler)
        return {"callbacks": manager}
    if isinstance(callbacks, (list, tuple)):
        return {"callbacks": [cb for cb in callbacks if not is_langfuse_callback_handler(cb)]}
    return None


def check_tool_ownership(config: Optional[Dict[str, Any]], default_callbacks: Any = None) -> None:
    """Warn about handler setups that cannot give one tool observation per call in one trace.

    Called at the start of ``invoke``, ``stream`` and the supervisor, in SDK-owned and caller-owned runs alike.
    """
    if not enabled():
        return
    try:
        from cuga.backend.cuga_graph.utils.langfuse_tracing import collect_langfuse_callbacks_from_config

        config = config or {}
        handlers = collect_langfuse_callbacks_from_config(config)
        handlers += collect_langfuse_callbacks_from_config({"callbacks": default_callbacks})
        managed = [h for h in handlers if getattr(h, "_cuga_skips_tool_observations", False)]
        managed = [h for h in managed if not getattr(h, "_cuga_sdk_owned", False)]
        stock = [h for h in handlers if not getattr(h, "_cuga_skips_tool_observations", False)]
        if managed and stock:
            logger.warning(
                "CUGA tool ownership mixed: stock and managed Langfuse handlers; "
                "strict single-writer guarantee unavailable"
            )
        if not managed:
            return
        trace_id = (config.get("configurable") or {}).get("langfuse_trace_id")
        if not trace_id and not _has_current_span():
            logger.warning(
                "CUGA managed tool observations require an active span or an explicit langfuse_trace_id; "
                "tool observations are not recorded for this run"
            )
            return
        if trace_id:
            for handler in managed:
                if getattr(handler, "_cuga_trace_id", None) != str(trace_id):
                    logger.warning(
                        "CUGA managed handler trace id does not match configurable.langfuse_trace_id; "
                        "tool observations and chain/model observations go to different traces. "
                        "Create the handler with create_sdk_tool_handler(trace_id=<the same id>)"
                    )
                    return
    except Exception as e:
        logger.debug(f"Langfuse: tool ownership check failed: {e}")


class RunTrace:
    """The root observation of one SDK run; ``end`` sets its output."""

    def __init__(self, span: Any = None, nested: bool = False):
        self.span = span
        self.nested = nested
        self.closed = False
        self.agent_run = NO_AGENT_RUN

    def end(
        self, output: Any = _UNSET, *, error: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        self.agent_run.end(None if output is _UNSET else output, error)
        if self.span is None or self.closed:
            return
        try:
            fields = {}
            if output is not _UNSET:
                fields["output"] = _cut(output)
            if metadata is not None:
                fields["metadata"] = _cut(metadata)
            if error is not None:
                fields.update(level="ERROR", status_message=_cut(error))
            self.span.update(**fields)
            if not self.nested and output is not _UNSET:
                self.span.set_trace_io(output=_cut(output))
        except Exception as e:
            logger.debug(f"Langfuse: run output not recorded: {e}")

    def close(self) -> None:
        """End the root observation once. Later ``end`` and ``close`` calls do nothing.

        ``run_trace`` calls this when the run leaves its context. A stream calls it earlier when its cleanup
        outlives the grace period, so the root observation does not stay open until the detached work finishes.
        """
        self.agent_run.close()
        if self.span is None or self.closed:
            return
        self.closed = True
        try:
            self.span.end()
        except Exception as e:
            logger.debug(f"Langfuse: run observation not ended: {e}")


@asynccontextmanager
async def run_trace(
    name: str,
    message: Any,
    thread_id: Optional[str],
    config: Dict[str, Any],
    *,
    default_callbacks: Any = None,
    reply: Any = None,
) -> AsyncIterator[RunTrace]:
    """Preserve caller ancestry and diagnose incompatible tool observation ownership.

    ``reply``: the user's answer that resumes a paused run. Only native OTel records it.
    """
    check_tool_ownership(config, default_callbacks)
    with agent_run(name, message, thread_id, reply) as run:
        async with _run_trace(name, message, thread_id, config, default_callbacks=default_callbacks) as trace:
            trace.agent_run = run
            yield trace


@asynccontextmanager
async def _run_trace(
    name: str,
    message: Any,
    thread_id: Optional[str],
    config: Dict[str, Any],
    *,
    default_callbacks: Any = None,
) -> AsyncIterator[RunTrace]:
    """Open the root observation of an SDK run and add a Langfuse callback handler to ``config["callbacks"]``.

    No-op (yields an empty ``RunTrace``) when tracing is off or the caller traces the run itself.
    """
    if not enabled() or caller_has_trace(config, default_callbacks):
        yield RunTrace()
        return
    stack = ExitStack()
    try:
        opts = dict((config.get("configurable") or {}).get("langfuse") or {})
        from langfuse import propagate_attributes
        from langfuse.langchain import CallbackHandler

        client = _client()
        owned_parent = _owned_trace.get()
        nested = owned_parent or _has_current_span()
        attrs = (
            nullcontext()
            if nested
            else propagate_attributes(
                session_id=str(opts.get("session_id") or thread_id or "") or None,
                user_id=opts.get("user_id"),
                tags=list(opts.get("tags") or []) or None,
                metadata={str(k): str(v)[:200] for k, v in (opts.get("metadata") or {}).items()} or None,
                trace_name=opts.get("trace_name") or name,
            )
        )
        stack.enter_context(attrs)
        span = stack.enter_context(
            client.start_as_current_observation(
                name=name, as_type="agent", input=_message_text(message), end_on_exit=False
            )
        )
    except Exception as e:
        try:
            stack.close()
        except Exception as cleanup_error:
            logger.debug(f"Langfuse: failed trace startup cleanup: {cleanup_error}")
        logger.debug(f"Langfuse: trace not started: {e}")
        yield RunTrace()
        return

    token = _owned_trace.set(True)
    trace = RunTrace(span, nested=nested)
    try:
        try:
            if not nested:
                span.set_trace_io(input=_message_text(message))
            callbacks = config.get("callbacks")
            callbacks = (
                list(callbacks)
                if isinstance(callbacks, (list, tuple))
                else ([callbacks] if callbacks else [])
            )
            sdk_handler = _handler_class(CallbackHandler)()
            sdk_handler._cuga_sdk_owned = True
            config["callbacks"] = callbacks + [sdk_handler]
        except Exception as e:
            logger.debug(f"Langfuse: callback handler not added: {e}")
        try:
            yield trace
        except asyncio.CancelledError:
            trace.end(error="cancelled")
            raise
        except Exception as e:
            trace.end(error=f"{type(e).__name__}: {e}")
            raise
    finally:
        _owned_trace.reset(token)
        try:
            stack.close()
        except Exception as e:
            logger.debug(f"Langfuse: trace cleanup failed: {e}")
        trace.close()
        # The client's batch processor exports completed observations. Do not await or
        # schedule an exporter here: even to_thread delays asyncio.run() shutdown.
        # Short-lived applications explicitly call flush() after their runs close.


MAX_RUN_SPANS = 4096  # runs that never report their end (a cancelled step) are dropped oldest first


def _handler_class(base: type) -> type:
    """The LangChain handler without its tool runs: ``record_tool_call`` records every tool call once, for every tool
    provider (registry, MCP, direct LangChain tools), with the app and the duration.

    It also remembers the span of each running chain by LangChain run id (``_cuga_run_spans``), so a tool or hook
    observation can be made a child of the step that runs it. LangChain calls a handler in a task of its own, so
    the span that the handler makes current is not current in the code of the step."""

    class CugaLangfuseHandler(base):  # type: ignore[misc,valid-type]
        _cuga_skips_tool_observations = True

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._cuga_run_spans: Dict[Any, Any] = {}

        def _cuga_remember(self, run_id: Any, span: Any) -> None:
            if run_id is None or span is None:
                return
            self._cuga_run_spans[run_id] = span
            while len(self._cuga_run_spans) > MAX_RUN_SPANS:
                self._cuga_run_spans.pop(next(iter(self._cuga_run_spans)))

        # The chain methods forward every argument unchanged, so the base handler behaves as without this class.
        def on_chain_start(self, *args: Any, **kwargs: Any) -> Any:
            from opentelemetry.trace import get_current_span

            before = get_current_span()
            result = super().on_chain_start(*args, **kwargs)
            try:
                span = get_current_span()  # the base handler made the chain's span current in this call
                if span is not before and span.get_span_context().is_valid:
                    self._cuga_remember(kwargs.get("run_id"), span)
            except Exception as e:
                logger.debug(f"Langfuse: chain span not remembered: {e}")
            return result

        def on_chain_end(self, *args: Any, **kwargs: Any) -> Any:
            self._cuga_run_spans.pop(kwargs.get("run_id"), None)
            return super().on_chain_end(*args, **kwargs)

        def on_chain_error(self, *args: Any, **kwargs: Any) -> Any:
            self._cuga_run_spans.pop(kwargs.get("run_id"), None)
            return super().on_chain_error(*args, **kwargs)

        def on_tool_start(
            self,
            serialized: Any = None,
            input_str: Any = None,
            *,
            run_id: Any = None,
            parent_run_id: Any = None,
            **kwargs: Any,
        ) -> None:
            # No observation for the LangChain tool run; code inside it still finds the step that runs it.
            self._cuga_remember(run_id, self._cuga_run_spans.get(parent_run_id))
            return None

        def on_tool_end(self, output: Any = None, *, run_id: Any = None, **kwargs: Any) -> None:
            self._cuga_run_spans.pop(run_id, None)
            return None

        def on_tool_error(self, error: Any = None, *, run_id: Any = None, **kwargs: Any) -> None:
            self._cuga_run_spans.pop(run_id, None)
            return None

    return CugaLangfuseHandler


def create_sdk_tool_handler(
    *, trace_id: Optional[str] = None, public_key: Optional[str] = None, trace_context: Any = None
) -> Any:
    """Create an explicitly opted-in handler: Langfuse owns chains/LLMs, CUGA tools.

    Pass this *new* handler instead of a stock Langfuse handler. Never automatically
    convert or mutate an existing supplied instance. Requires SDK tracing enabled
    and active span or explicit trace ID for CUGA tool observations.

    ``trace_id`` must be the same id as ``configurable.langfuse_trace_id``. Without it, the
    handler writes chain and model observations to a new trace while CUGA writes tool
    observations to the configured one, so one run is split into two traces.
    ``trace_id`` is a shortcut for ``trace_context={"trace_id": trace_id}``.
    """
    from langfuse.langchain import CallbackHandler

    if trace_id is not None:
        if trace_context is not None and dict(trace_context).get("trace_id") != trace_id:
            raise ValueError("create_sdk_tool_handler: trace_id and trace_context['trace_id'] differ")
        trace_context = {**dict(trace_context or {}), "trace_id": trace_id}
    handler = _handler_class(CallbackHandler)(public_key=public_key, trace_context=trace_context)
    handler_trace_id = dict(trace_context or {}).get("trace_id")
    # Kept on the CUGA subclass so check_tool_ownership never reads the handler's private state.
    handler._cuga_trace_id = str(handler_trace_id) if handler_trace_id else None
    return handler


def final_answer(state: Any) -> Any:
    """The ``final_answer`` in a streamed state (a dict, or a tuple of namespace and update), else the state."""
    stack = [state]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if "final_answer" in item:
                return item["final_answer"]
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return state


_PAUSED_STATUS = "paused: the tool started a user interaction; its result comes when the host resumes"


class Observation:
    """An open observation; without a trace (tracing off, no run) every method does nothing."""

    def __init__(
        self, obs: Any = None, stack: Optional[ExitStack] = None, kind: str = "step", name: str = ""
    ):
        self._obs = obs
        self._stack = stack
        self.kind = kind  # "tool": record_tool_call fills it in; "hook" and "step" are filled by their owner
        self.name = name
        self.recorded = False  # a tool observation that record_tool_call filled in
        # A tool observation: whether a record_tool_call for this tool name from inside the call is this call's own
        # record (a tool that records itself) and fills it in. False while only the owner's record may: a record
        # from inside is then another call of a tool with the same name.
        self.accepts_record = True
        self.claimed = False  # an inner wrapper of the same call already took this observation
        self.failed = False
        self._closed = False

    def __bool__(self) -> bool:
        return self._obs is not None

    def update(
        self,
        *,
        input: Any = _UNSET,
        output: Any = _UNSET,
        metadata: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        status_message: Optional[str] = None,
    ) -> None:
        """``status_message`` without ``error``: a status that is not an error (a paused call)."""
        if self._obs is None or self._closed:
            return
        try:
            fields: Dict[str, Any] = {}
            if input is not _UNSET:
                fields["input"] = _cut(input)
            if output is not _UNSET:
                fields["output"] = _cut(output)
            if metadata is not None:
                fields["metadata"] = _cut(metadata)
            if error is not None:
                fields.update(level="ERROR", status_message=_cut(error))
                self.failed = True
            elif status_message is not None:
                fields["status_message"] = _cut(status_message)
            if fields:
                self._obs.update(**fields)
        except Exception as e:
            logger.debug(f"Langfuse: observation {self.name} not updated: {e}")

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._stack is not None:
                self._stack.close()
        except Exception as e:
            logger.debug(f"Langfuse: observation {self.name} not ended: {e}")


_open: ContextVar[Optional[Observation]] = ContextVar("cuga_open_observation", default=None)


def _run_handlers() -> tuple:
    """The Langfuse handlers of the LangChain run that this code is part of, and the id of that run."""
    from langchain_core.runnables.config import ensure_config

    from cuga.backend.cuga_graph.utils.langfuse_tracing import collect_langfuse_callbacks_from_config

    callbacks = ensure_config().get("callbacks")
    return collect_langfuse_callbacks_from_config({"callbacks": callbacks}), getattr(
        callbacks, "parent_run_id", None
    )


def _step_span() -> Any:
    """The span of the graph step that runs this code, when a CUGA handler traces the run; else ``None``."""
    try:
        handlers, run_id = _run_handlers()
        for handler in handlers if run_id is not None else []:
            span = (getattr(handler, "_cuga_run_spans", None) or {}).get(run_id)
            if span is not None and span.is_recording():
                return span
    except Exception as e:
        logger.debug(f"Langfuse: step span not found: {e}")
    return None


def _stock_handler_in_run() -> bool:
    """A caller's stock Langfuse handler is on this run: it writes the tool observations of LangChain tools."""
    try:
        return any(not getattr(h, "_cuga_skips_tool_observations", False) for h in _run_handlers()[0])
    except Exception:
        return False


def _parent(stack: ExitStack) -> Any:
    """Decide the parent of a new observation. Returns ``(found, trace_context)``.

    The trace is the one of the current observation, else the caller's trace id, as before. Inside an observation
    that CUGA opened (a tool, a hook) the parent is that observation. Else it is the graph step when the step is in
    that trace; the step is made current on ``stack`` for as long as the new observation is open. A handler that
    writes its chains to another trace does not move tool observations there."""
    from opentelemetry.trace import get_current_span, use_span

    from cuga.backend.cuga_graph.utils.langfuse_tracing import _langfuse_trace_id

    has_current = _has_current_span()
    tid = None if has_current else _langfuse_trace_id.get()
    if not has_current and not tid:
        return False, None
    if _open.get() is None:
        step = _step_span()
        if step is not None:
            trace_id = get_current_span().get_span_context().trace_id if has_current else int(str(tid), 16)
            if step.get_span_context().trace_id == trace_id:
                stack.enter_context(
                    use_span(step, end_on_exit=False, record_exception=False, set_status_on_exception=False)
                )
                return True, None
    return True, (None if has_current else {"trace_id": tid})


def _start(name: str, as_type: str, kind: str, input: Any, metadata: Optional[Dict[str, Any]]) -> Observation:
    if not enabled():
        return Observation(name=name)
    stack = ExitStack()
    try:
        client = _client()
        found, trace_context = _parent(stack)
        if not found:
            stack.close()
            return Observation(name=name)  # no trace to attach to: outside a traced run
        obs = stack.enter_context(
            client.start_as_current_observation(
                trace_context=trace_context,
                name=name,
                as_type=as_type,
                input=_cut(input),
                metadata=_cut(metadata) if metadata is not None else None,
            )
        )
        return Observation(obs, stack, kind=kind, name=name)
    except Exception as e:
        try:
            stack.close()
        except Exception as cleanup_error:
            logger.debug(f"Langfuse: failed observation startup cleanup: {cleanup_error}")
        logger.debug(f"Langfuse: observation {name} not started: {e}")
        return Observation(name=name)


def _is_pause(exc: BaseException) -> bool:
    """A tool paused the run for a user interaction (``BlockPause``): the call has not finished, it did not fail."""
    # Lazy import: the executors package imports the tracker, which imports this module.
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.base_executor import BlockPause

    return isinstance(exc, BlockPause)


@contextmanager
def _opened(observation: Observation) -> Iterator[Observation]:
    token = _open.set(observation) if observation else None
    try:
        yield observation
    except asyncio.CancelledError:
        if not observation.failed:
            observation.update(error="cancelled")
        raise
    except BaseException as e:
        if not observation.failed and not _is_pause(e):
            observation.update(error=f"{type(e).__name__}: {e}")
        raise
    finally:
        if token is not None:
            _open.reset(token)
        observation._close()


@contextmanager
def observation(
    name: str,
    *,
    as_type: str = "span",
    input: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Iterator[Observation]:
    """Open an observation that is current inside the ``with`` block, so what the block records is nested under it.

    For a step of your own in the trace, for example a check that a lifecycle hook makes without a model
    (``as_type="tool"`` for a tool that the hook calls, ``"span"`` for other work)::

        with observation("lookup_account", as_type="tool", input={"id": account_id}) as obs:
            account = lookup(account_id)
            obs.update(output=account)

    An exception that leaves the block marks the observation as an error. Does nothing when tracing is off or no
    traced run is active. Use it in one task: do not ``yield`` to a caller inside the block.
    """
    with _opened(_start(name, as_type, "step", input, metadata)) as opened:
        yield opened


@contextmanager
def hook_observation(hook_name: str, hook: Any, input: Any) -> Iterator[Observation]:
    """The observation of one lifecycle hook call: ``hook.<hook_name> (<hook class>)``. The caller sets the output
    (the hook's decision) or the error."""
    owner = type(hook).__name__
    if (
        recorded := run_hook(hook_name, owner, input)
    ) is not None:  # native OTel, never on together with Langfuse
        with recorded as opened:
            yield opened
        return
    started = _start(
        f"hook.{hook_name} ({owner})", "span", "hook", input, {"hook": hook_name, "hook_class": owner}
    )
    with _opened(started) as opened:
        yield opened


@contextmanager
def tool_observation(
    tool_name: str,
    arguments: Any,
    *,
    app_name: Optional[str] = None,
    accepts_record: bool = True,
    same_call: bool = False,
) -> Iterator[Observation]:
    """Open the ``tool`` observation of a call before the call and its hooks run, and close it after them.

    ``record_tool_call`` for the same tool inside the block fills this observation in and makes no second one. The
    block may set the output itself when nothing recorded the call (a call that a hook blocked has none).

    Observations are matched to calls by ownership, not by name alone:

    - ``accepts_record=False``: the tool inside does not record itself, so a ``record_tool_call`` with this name from
      inside the call is another call (a tool that calls a tool of the same name) and gets an observation of its
      own. The owner sets ``accepts_record`` to true before it records the call itself.
    - ``same_call=True``: the caller is a wrapper around the same call as the wrapper outside it (lifecycle hooks
      inside the recorder of a direct tool) and takes the observation that is already open. Only the first such
      wrapper does; a later one is a new call.

    With a caller's stock Langfuse handler on the run nothing is opened: that handler owns the tool observations,
    and ``record_tool_call`` covers the calls it does not see.
    """
    current = _open.get()
    if (
        same_call
        and current is not None
        and current.kind == "tool"
        and current.name == tool_name
        and not current.recorded
        and not current.claimed
    ):
        current.claimed = True
        yield current
        return
    if not enabled() or _stock_handler_in_run():
        yield Observation(name=tool_name)
        return
    started = _start(tool_name, "tool", "tool", arguments, {"app": app_name})
    started.accepts_record = accepts_record
    with _opened(started) as opened:
        yield opened


def traced_tool(awaitable_func: Any, tool_name: str, param_names: Optional[list] = None) -> Any:
    """Wrap an awaitable tool that nothing records (``find_tools``) so each call is one ``tool`` observation.
    Only the trace changes: the call is not added to the tracked tool calls.

    When no observation could be opened before the call (a caller's stock Langfuse handler is on the run, and it
    does not see this call either), the call is recorded when it ends, with its result, error or cancellation."""
    import functools

    @functools.wraps(awaitable_func)
    async def _traced(*args: Any, **kwargs: Any) -> Any:
        if not enabled():
            return await awaitable_func(*args, **kwargs)
        arguments = {**dict(zip(param_names or [], args)), **kwargs}
        started, result, error = time.time(), None, None
        with tool_observation(tool_name, arguments, accepts_record=False) as opened:
            try:
                result = await awaitable_func(*args, **kwargs)
            except asyncio.CancelledError:
                error = "cancelled"
                raise
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                raise
            finally:
                if not opened:
                    record_tool_call(
                        tool_name, arguments, result, duration_ms=(time.time() - started) * 1000, error=error
                    )
            opened.update(output=result)
            return result

    return _traced


def record_tool_call(
    tool_name: str,
    arguments: Any,
    result: Any = None,
    *,
    app_name: Optional[str] = None,
    duration_ms: Optional[float] = None,
    error: Optional[str] = None,
    langchain_tool: bool = False,
    paused: bool = False,
) -> None:
    """Record a finished tool call: fill in the observation that ``tool_observation`` opened for it, or else make
    one ``tool`` observation now, timed from ``duration_ms`` back to now.

    ``langchain_tool`` means a caller-provided Langfuse handler received this tool's
    callbacks. That handler owns the observation; the SDK's silent handler does not.
    ``paused``: the call paused the run for a user interaction, so it has no result yet.
    """
    if not enabled() or langchain_tool:
        return
    metadata = {
        "app": app_name,
        "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        **({"paused": True} if paused else {}),
    }
    current = _open.get()
    if (
        current is not None
        and current.kind == "tool"
        and current.name == tool_name
        and not current.recorded
        and current.accepts_record
    ):
        current.update(
            input=arguments,
            output=result,
            metadata=metadata,
            error=error,
            status_message=_PAUSED_STATUS if paused and error is None else None,
        )
        current.recorded = True
        return
    stack = ExitStack()
    try:
        client = _client()
        found, trace_context = _parent(stack)
        if not found:
            return  # no trace to attach to: a tool call outside a traced run
        obs = client.start_observation(
            trace_context=trace_context,
            name=tool_name,
            as_type="tool",
            input=_cut(arguments),
            output=_cut(result),
            metadata=metadata,
            level="ERROR" if error is not None else None,
            status_message=_cut(error) if error is not None else (_PAUSED_STATUS if paused else None),
        )
        _backdate(obs, duration_ms)
        obs.end()
    except Exception as e:
        logger.debug(f"Langfuse: tool call {tool_name} not recorded: {e}")
    finally:
        try:
            stack.close()
        except Exception as e:
            logger.debug(f"Langfuse: tool call {tool_name} cleanup failed: {e}")


def record_event(
    name: str,
    *,
    input: Any = None,
    output: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
    level: Optional[str] = None,
) -> None:
    """A point-in-time event in the current trace (a hook decision, a policy verdict)."""
    if not enabled():
        return
    try:
        client = _client()
        if not _has_current_span():
            return
        client.create_event(
            name=name, input=_cut(input), output=_cut(output), metadata=_cut(metadata), level=level
        )
    except Exception as e:
        logger.debug(f"Langfuse: event {name} not recorded: {e}")


def _backdate(obs: Any, duration_ms: Optional[float]) -> None:
    """Move the start of the observation's span back by the call's duration (the call is recorded after it ends)."""
    if not duration_ms:
        return
    span = getattr(obs, "_otel_span", None)
    if span is not None and hasattr(span, "_start_time"):
        try:
            span._start_time = time.time_ns() - int(duration_ms * 1e6)
        except Exception:
            pass


def flush() -> None:
    """Flush completed observations once at application shutdown, not per run.

    Close streams and leave caller-owned trace contexts first. This is a blocking
    exporter operation; async applications can explicitly await asyncio.to_thread(flush)
    at their shutdown boundary. Long-lived applications rely on batch export.
    """
    try:
        if enabled():
            _client().flush()
    except Exception as e:
        logger.debug(f"Langfuse: flush failed: {e}")

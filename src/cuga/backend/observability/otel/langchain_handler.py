"""Spans for what LangChain and LangGraph report: model calls, graph steps, and tools called through LangChain.

LangChain adds the handler to every run while ``active_handler`` is set, through its public
``register_configure_hook``. CUGA sets it only for its own agent runs, so model calls of a host application outside
them are not recorded.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage, ToolMessage
from langchain_core.tracers.context import register_configure_hook
from opentelemetry.trace import SpanKind

from cuga.backend.observability.otel import semconv
from cuga.backend.observability.otel.spans import (
    Run,
    attach,
    current_run,
    end_run,
    end_tool,
    note_conversation,
    open_run,
    open_tool,
    record_metric,
    safe,
    set_content,
)

# The graph steps that are agents, with the name that their span gets. Every other step is a ``cuga.node`` span.
# In an SDK run these steps are nodes too, because the run itself is the agent.
AGENT_STEPS = {
    "ChatAgent": "ChatAgent",
    "CugaLiteSubgraph": "CugaLite",
    "CugaSupervisor": "CugaSupervisor",
}

# The names of LangChain -> the names of the conventions. Any other name is recorded as it is; "litellm" and
# "openrouter" mean that CUGA calls a gateway and does not know the provider behind it.
_PROVIDERS = {
    "amazon_bedrock": "aws.bedrock",
    "azure": "azure.ai.openai",
    "google_genai": "gcp.gemini",
    "google_vertexai": "gcp.vertex_ai",
    "ibm": "ibm.watsonx.ai",
    "mistralai": "mistral",
    "xai": "x_ai",
}
_REQUEST = {
    "temperature": semconv.GEN_AI_REQUEST_TEMPERATURE,
    "top_p": semconv.GEN_AI_REQUEST_TOP_P,
    "max_tokens": semconv.GEN_AI_REQUEST_MAX_TOKENS,
    "max_completion_tokens": semconv.GEN_AI_REQUEST_MAX_TOKENS,
    "seed": semconv.GEN_AI_REQUEST_SEED,
    "reasoning_effort": semconv.GEN_AI_REQUEST_REASONING_LEVEL,
}
_ROLES = {"human": "user", "ai": "assistant"}
_HIDDEN = "langsmith:hidden"


def _first(source: dict[str, Any], *names: str) -> Any:
    return next((source[name] for name in names if source.get(name)), None)


# --- Messages, in the form of the conventions


def _text_part(text: Any) -> dict[str, Any]:
    return {"type": "text", "content": text}


def _parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [_text_part(content)] if content else []
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(_text_part(block))
        elif isinstance(block, dict):
            kind = block.get("type")
            if "text" in block:
                parts.append(_text_part(block["text"]))
            elif kind in ("thinking", "reasoning"):
                parts.append({"type": "reasoning", "content": block.get(kind)})
            elif kind not in ("tool_use", "tool_call"):  # those are in message.tool_calls
                parts.append({"type": str(kind)})  # an image or a file: only that it was there
    return parts


def message(item: BaseMessage, finish_reason: str | None = None) -> dict[str, Any]:
    if item.type == "tool":
        parts = [{"type": "tool_call_response", "id": item.tool_call_id, "response": item.content}]
    else:
        parts = _parts(item.content)
        parts += [
            {
                "type": "tool_call",
                "id": call.get("id"),
                "name": call.get("name"),
                "arguments": call.get("args"),
            }
            for call in getattr(item, "tool_calls", None) or []
        ]
    found = {"role": _ROLES.get(item.type, item.type), "parts": parts}
    return {**found, "finish_reason": finish_reason} if finish_reason else found


# --- Model calls


def _server(serialized: dict[str, Any] | None) -> tuple[str | None, int | None]:
    """The address of the model service, if the model object shows it. Never a login that is part of the URL."""
    settings = (serialized or {}).get("kwargs") or {}
    url = _first(
        settings, "azure_endpoint", "openai_api_base", "base_url", "api_base", "groq_api_base", "url"
    )
    try:
        parts = urlsplit(url if isinstance(url, str) else "")
        return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None, None


def _request_attributes(
    operation: str, serialized: Any, metadata: dict[str, Any], params: dict[str, Any]
) -> dict[str, Any]:
    host, port = _server(serialized)
    provider = str(metadata.get("ls_provider") or "unknown")
    if host and (host == "openrouter.ai" or host.endswith(".openrouter.ai")):
        provider = "openrouter"
    attributes = {
        semconv.GEN_AI_OPERATION_NAME: operation,
        semconv.GEN_AI_PROVIDER_NAME: _PROVIDERS.get(provider, provider),
    }
    if model := metadata.get("ls_model_name") or _first(params, "model", "model_name", "model_id"):
        attributes[semconv.GEN_AI_REQUEST_MODEL] = str(model)
    if host:
        attributes |= {"server.address": host, "server.port": port}
    return attributes


def _usage(message: Any, llm_output: dict[str, Any]) -> dict[str, int]:
    """Token counts. LangChain's ``input_tokens`` already includes the cached ones."""
    usage = getattr(message, "usage_metadata", None) or {}
    old = llm_output.get("token_usage") or {}
    read = usage.get("input_token_details") or {}
    written = usage.get("output_token_details") or {}
    counts = {
        semconv.GEN_AI_USAGE_INPUT_TOKENS: usage.get("input_tokens", old.get("prompt_tokens")),
        semconv.GEN_AI_USAGE_OUTPUT_TOKENS: usage.get("output_tokens", old.get("completion_tokens")),
        semconv.GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS: read.get("cache_read") or None,
        semconv.GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS: read.get("cache_creation") or None,
        semconv.GEN_AI_USAGE_REASONING_OUTPUT_TOKENS: written.get("reasoning") or None,
    }
    return {name: count for name, count in counts.items() if isinstance(count, int)}


@safe
def _answered(run: Run, response: Any) -> None:
    generation = response.generations[0][0] if response.generations and response.generations[0] else None
    answer = getattr(generation, "message", None)
    details = {
        **(getattr(generation, "generation_info", None) or {}),
        **getattr(answer, "response_metadata", {}),
    }
    llm_output = response.llm_output or {}
    reason = _first(details, "finish_reason", "stop_reason", "done_reason")
    attributes = {
        semconv.GEN_AI_RESPONSE_ID: _first(details, "id") or llm_output.get("id"),
        semconv.GEN_AI_RESPONSE_MODEL: _first(details, "model_name", "model", "model_id")
        or llm_output.get("model_name"),
        semconv.GEN_AI_RESPONSE_FINISH_REASONS: [str(reason)] if reason else None,
        **(counts := _usage(answer, llm_output)),
    }
    run.span.set_attributes({k: v for k, v in attributes.items() if isinstance(v, (str, int, list))})
    if isinstance(model := attributes[semconv.GEN_AI_RESPONSE_MODEL], str):
        run.metric[semconv.GEN_AI_RESPONSE_MODEL] = model
    for count, metric in (
        (semconv.GEN_AI_USAGE_INPUT_TOKENS, semconv.GEN_AI_CLIENT_INFERENCE_INPUT_TOKENS),
        (semconv.GEN_AI_USAGE_OUTPUT_TOKENS, semconv.GEN_AI_CLIENT_INFERENCE_OUTPUT_TOKENS),
    ):
        if count in counts:
            record_metric(run, metric, counts[count])
    if answer is not None:
        set_content(run, semconv.GEN_AI_OUTPUT_MESSAGES, lambda: [message(answer, str(reason or "stop"))])


# --- The handler


class CugaTracingHandler(BaseCallbackHandler):
    # Called in the task of the code that runs, so a step span can be the current one inside the step.
    run_inline = True

    def __init__(self) -> None:
        self._runs: dict[UUID, Run] = {}

    def _open(self, run_id: UUID, run: Run | None) -> Run | None:
        if run is not None:
            self._runs[run_id] = run
        return run

    # Graph steps

    def on_chain_start(
        self,
        serialized: Any,
        inputs: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        # Chains inside a step inherit its metadata, but not this tag.
        node = (metadata or {}).get("langgraph_node")
        if not node or _HIDDEN in (tags or []) or not any(t.startswith("graph:step:") for t in tags or []):
            return
        parent = current_run()
        if parent:
            note_conversation(parent, metadata.get("thread_id"))
        agent = AGENT_STEPS.get(node) if parent and parent.agent_steps else None
        attributes = {semconv.CUGA_NODE_NAME: node}
        if agent:
            attributes |= {semconv.GEN_AI_OPERATION_NAME: "invoke_agent", semconv.GEN_AI_AGENT_NAME: agent}
        name = f"invoke_agent {agent}" if agent else f"cuga.node {node}"
        run = self._open(run_id, open_run("step", name, attributes, name=node, from_callback=True))
        run.agent_name = agent or run.agent_name
        attach(run)

    def on_chain_end(self, outputs: Any, *, run_id: UUID, **kwargs: Any) -> None:
        if run := self._runs.pop(run_id, None):
            end_run(run)

    def on_chain_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if run := self._runs.pop(run_id, None):
            end_run(run, error)

    # Model calls

    def on_chat_model_start(
        self,
        serialized: Any,
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        invocation_params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        run = self._open_model_call("chat", serialized, run_id, metadata or {}, invocation_params or {})
        sent = messages[0] if messages else []

        def instructions() -> list[dict[str, Any]] | None:
            return [part for item in sent if item.type == "system" for part in _parts(item.content)] or None

        set_content(run, semconv.GEN_AI_SYSTEM_INSTRUCTIONS, instructions)
        set_content(
            run,
            semconv.GEN_AI_INPUT_MESSAGES,
            lambda: [message(item) for item in sent if item.type != "system"],
        )

    def on_llm_start(
        self,
        serialized: Any,
        prompts: list[str],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        invocation_params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        run = self._open_model_call(
            "text_completion", serialized, run_id, metadata or {}, invocation_params or {}
        )
        set_content(
            run,
            semconv.GEN_AI_INPUT_MESSAGES,
            lambda: [{"role": "user", "parts": [_text_part(p)]} for p in prompts],
        )

    def _open_model_call(
        self, operation: str, serialized: Any, run_id: UUID, metadata: dict[str, Any], params: dict[str, Any]
    ) -> Run:
        attributes = _request_attributes(operation, serialized, metadata, params)
        name = f"{operation} {attributes.get(semconv.GEN_AI_REQUEST_MODEL, '')}".strip()
        run = open_run("chat", name, attributes, span_kind=SpanKind.CLIENT, from_callback=True)
        run.metric = attributes
        self._open(run_id, run)
        # Not the current span: nothing would remove it, and later tools of the step are not part of the call.
        extra = {
            _REQUEST[k]: v for k, v in params.items() if k in _REQUEST and isinstance(v, (str, int, float))
        }
        run.span.set_attributes(extra)
        if tools := params.get("tools"):
            run.span.set_attribute(semconv.CUGA_TOOLS_BOUND_COUNT, len(tools))
            set_content(run, semconv.GEN_AI_TOOL_DEFINITIONS, lambda: tools, schemas=True)
        return run

    def on_llm_new_token(self, token: Any, *, run_id: UUID, **kwargs: Any) -> None:
        run = self._runs.get(run_id)
        if run and not run.ended and not run.streaming:
            run.streaming = True  # only the first chunk counts
            run.span.set_attribute(semconv.GEN_AI_REQUEST_STREAM, True)
            run.span.set_attribute(
                semconv.GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK, time.perf_counter() - run.started
            )

    def on_llm_end(self, response: Any, *, run_id: UUID, **kwargs: Any) -> None:
        run = self._runs.pop(run_id, None)
        if run and not run.ended:
            _answered(run, response)
            end_run(run)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if run := self._runs.pop(run_id, None):
            end_run(run, error)

    # Tools that code calls through LangChain, for example ``tool.ainvoke(...)``

    def on_tool_start(
        self,
        serialized: Any,
        input_str: str,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        name: str | None = None,
        **kwargs: Any,
    ) -> None:
        tool = name or (serialized or {}).get("name") or "unknown"
        outer = current_run()
        if outer and outer.kind == "tool" and outer.name == tool and not outer.seen_by_langchain:
            outer.seen_by_langchain = True  # CUGA's wrapper already recorded this call
            return
        arguments = inputs if inputs is not None else input_str
        if run := self._open(run_id, open_tool(tool, lambda: arguments, from_callback=True)):
            run.seen_by_langchain = True
            attach(run)

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        if run := self._runs.pop(run_id, None):
            if isinstance(output, ToolMessage):
                output = {"error": output.content} if output.status == "error" else output.content
            end_tool(run, output)

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if run := self._runs.pop(run_id, None):
            end_run(run, error)


active_handler: ContextVar[CugaTracingHandler | None] = ContextVar("cuga_tracing_handler", default=None)
register_configure_hook(active_handler, inheritable=True)

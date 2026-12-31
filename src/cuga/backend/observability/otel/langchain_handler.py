"""Spans for what LangChain and LangGraph report: model calls, some graph steps, and tools called through LangChain.

LangChain adds the handler to every run while ``active_handler`` is set, through its public
``register_configure_hook``. CUGA sets it only for its own agent runs, so model calls of a host application outside
them are not recorded.
"""

from __future__ import annotations

import functools
import os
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
from cuga.backend.observability.otel.hooks import MODEL_URL
from cuga.backend.observability.otel.spans import (
    PAUSED,
    TOOLS,
    Run,
    agent_of_step,
    attach,
    current_run,
    end_run,
    end_tool,
    note_conversation,
    note_judged,
    note_outcome,
    open_run,
    open_tool,
    record_metric,
    safe,
    set_content,
    set_value,
)

# The names of LangChain -> the names of the conventions. Any other name is recorded as it is; "litellm" and
# "openrouter" mean that CUGA calls a gateway and does not know the provider behind it.
_PROVIDERS = {
    "amazon_bedrock": "aws.bedrock",
    "azure": "azure.ai.openai",
    "google_genai": "gcp.gemini",
    "google_vertexai": "gcp.vertex_ai",
    "ibm": "ibm.watsonx.ai",
    "mistralai": "mistral",
    "reasoningchatlitellm": "litellm",  # a class of CUGA
    "xai": "x_ai",
}
# These clients call their provider when neither the model nor a variable names another address. LangChain does not
# say so. Its own variables, such as OPENAI_API_BASE, are in the settings of the model.
_DEFAULT_ADDRESS = {
    "openai": ("OPENAI_BASE_URL", "https://api.openai.com"),
    "groq": ("GROQ_BASE_URL", "https://api.groq.com"),
}
_REQUEST = {
    "temperature": semconv.GEN_AI_REQUEST_TEMPERATURE,
    "top_p": semconv.GEN_AI_REQUEST_TOP_P,
    "max_tokens": semconv.GEN_AI_REQUEST_MAX_TOKENS,
    "max_completion_tokens": semconv.GEN_AI_REQUEST_MAX_TOKENS,
    "seed": semconv.GEN_AI_REQUEST_SEED,
    "reasoning_effort": semconv.GEN_AI_REQUEST_REASONING_LEVEL,
}
# The graph steps that are recorded. A step is listed when it can change the behavior, the information, the context or
# the flow of the agent, and its result can differ between runs. All others give no span: they wrap a model call or a
# code run that has a span of its own, or hand a result over.
_OPERATIONS = {  # node -> gen_ai.operation.name
    "prepare": "prepare_context",
    "EntryRouter": "route",
    "ChatAgent": "route",
    "FinalAnswerAgent": "prepare_final_answer",
    "BrowserPlannerAgent": "plan",
}
_LOOPS = {  # node -> the agent loop that it runs, a "cuga.node" span
    "CugaLiteSubgraph": "CugaLite",
    "CugaSupervisor": "CugaSupervisor",
    "CugaSupervisorSubgraph": "CugaSupervisor",
    "SupervisorSubgraph": "CugaSupervisor",
}
_BEFORE_EVERY_PAUSE = "SuggestHumanActions"  # the graph stops after it, without an exception
_LAST = "FinalAnswerAgent"
# The senders that leave their answer in ``final_answer``: see final_answer.py.
_HAVE_FINAL_ANSWER = ("ChatAgent", "CugaLite", "CugaSupervisor", "EntryRouter")
_SOURCE = ("n", "filename", "page", "snippet", "support", "support_quote")  # of a citation: "n" is its [n]
_ROLES = {"human": "user", "ai": "assistant"}
_HIDDEN = "langsmith:hidden"
_LANGCHAIN_IDS = ("lc_", "run-")  # a message without an ID of the provider gets the run ID of LangChain


def _first(source: dict[str, Any], *names: str) -> Any:
    return next((source[name] for name in names if source.get(name)), None)


def _field(source: Any, name: str) -> Any:
    return source.get(name) if isinstance(source, dict) else getattr(source, name, None)


def _step_input(node: str, state: Any) -> Any:
    """Never the whole state: it is large, and would bury what matters."""
    if _OPERATIONS[node] == "prepare_final_answer":
        # The same choice as in the step: the other field can hold the answer of an earlier turn.
        sender = _field(state, "sender")
        answer = _field(state, "final_answer")
        if sender not in _HAVE_FINAL_ANSWER or (sender == "CugaSupervisor" and not answer):
            answer = _field(state, "last_planner_answer")
        return answer or None
    from cuga.backend.cuga_graph.policy.configurable import PolicyConfigurable

    return PolicyConfigurable.get_user_input(state)


def _step_output(run: Run, result: Any) -> Any:
    operation = _OPERATIONS.get(run.name)
    if operation == "route":
        return getattr(result, "goto", None) or None
    update = getattr(result, "update", result)  # of a Command
    if operation == "prepare_final_answer":
        answer = _field(update, "final_answer")
        if not (sources := _field(update, "sources")):
            return answer
        return {"answer": answer, "sources": [{k: s[k] for k in _SOURCE if k in s} for s in sources]}
    if operation == "prepare_context":
        if (prompt := _field(update, "prepared_prompt")) is not None:
            return {"tools": run.facts.get(TOOLS), "prompt": prompt}
        if answer := _field(update, "final_answer"):  # a policy answered in place of the agent
            return {"final_answer": answer}
    return None


def _open_step(node: str, agent: Run, state: Any) -> Run | None:
    attributes, given = {semconv.CUGA_NODE_NAME: node}, None
    if loop := _LOOPS.get(node):
        name = f"cuga.node {loop}"
    elif name := _OPERATIONS.get(node):
        if node == "ChatAgent" and not _chat_is_on():
            return None
        attributes[semconv.GEN_AI_OPERATION_NAME] = name
        if name != "plan":
            given = functools.partial(_step_input, node, state)
        if (
            name == "plan" and agent.agent_name
        ):  # the conventions have this operation, with this name of the span
            name = f"plan {agent.agent_name}"
    else:
        return None
    return open_run("step", name, attributes, name=node, from_callback=True, given=given)


def _chat_is_on() -> bool:
    """Without this feature, ChatAgent only passes the turn on."""
    from cuga.config import settings

    return bool(settings.features.chat)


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
            elif kind in ("thinking", "reasoning", "reasoning_content"):
                found = block.get(kind) or _summary(block)
                if isinstance(found, dict):  # Bedrock Converse
                    found = found.get("text")
                parts.append({"type": "reasoning", "content": found})
            elif kind == "refusal":
                parts.append({"type": kind, "content": block.get(kind)})
            elif kind not in ("tool_use", "tool_call"):  # those are in message.tool_calls
                parts.append({"type": str(kind)})  # an image or a file: only that it was there
    return parts


def _summary(reasoning: dict[str, Any]) -> str | None:
    """OpenAI gives a summary of the reasoning, in parts."""
    texts = [part.get("text") for part in reasoning.get("summary") or [] if isinstance(part, dict)]
    return "\n\n".join(text for text in texts if text) or None


def message(item: BaseMessage) -> dict[str, Any]:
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
    return {"role": _ROLES.get(item.type, item.type), "parts": parts}


def _thinking(extra: dict[str, Any]) -> str | None:
    """The reasoning of the model, from the fields that CUGA and LangChain have for it beside the content."""
    if found := extra.get("reasoning_content") or extra.get("reasoning"):
        return _summary(found) if isinstance(found, dict) else found
    blocks = [block for block in extra.get("thinking_blocks") or [] if isinstance(block, dict)]
    return "\n\n".join(block["thinking"] for block in blocks if block.get("thinking")) or None


def answer_message(item: BaseMessage, finish_reason: Any) -> dict[str, Any]:
    """The answer of a model, also with what is not in its content. Not used for a history, which would repeat it."""
    found, extra = message(item), item.additional_kwargs
    parts = found["parts"]
    has = {part["type"] for part in parts if part.get("content")}
    if "reasoning" not in has and (text := _thinking(extra)):
        parts[:] = [{"type": "reasoning", "content": text}, *(p for p in parts if p["type"] != "reasoning")]
    if "refusal" not in has and (text := extra.get("refusal")):
        parts.append({"type": "refusal", "content": text})
    for call in getattr(item, "invalid_tool_calls", None) or []:
        # The arguments are the text of the model, which is not valid JSON.
        part = {"type": "tool_call", "id": call.get("id"), "name": call.get("name") or "unknown"}
        part["arguments"] = call.get("args")
        parts.append({**part, "error": call["error"]} if call.get("error") else part)
    # Optional in the conventions. "stop" would hide that the provider gave none.
    return {**found, "finish_reason": str(finish_reason)} if finish_reason else found


# --- Model calls


def _server(serialized: dict[str, Any] | None, metadata: dict[str, Any]) -> tuple[str | None, int | None]:
    """The address of the model service, if it is known. Never a login that is part of the URL."""
    settings = (serialized or {}).get("kwargs") or {}
    url = metadata.get(MODEL_URL) or _first(
        settings, "azure_endpoint", "openai_api_base", "base_url", "api_base", "groq_api_base", "url"
    )
    # Without any setting, LangChain hides them, and the address can be another one.
    if not url and settings and (default := _DEFAULT_ADDRESS.get(metadata.get("ls_provider"))):
        url = os.environ.get(default[0]) or default[1]
    try:
        parts = urlsplit(url if isinstance(url, str) else "")
        return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None, None


def _request_attributes(serialized: Any, metadata: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    host, port = _server(serialized, metadata)
    provider = str(metadata.get("ls_provider") or "unknown")
    if host and (host == "openrouter.ai" or host.endswith(".openrouter.ai")):
        provider = "openrouter"
    elif host == "api.minimax.io":
        provider = "minimax"
    attributes = {
        semconv.GEN_AI_OPERATION_NAME: "chat",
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


def _provider_id(answer: Any) -> str | None:
    """The ID of the message: for a streamed answer, some libraries put the ID of the response only there.

    For a streamed chat completion, ``langchain-openai`` puts it nowhere: then the span has none.
    """
    found = getattr(answer, "id", None)
    return found if isinstance(found, str) and not found.startswith(_LANGCHAIN_IDS) else None


def _is_of_the_loop(run: Run) -> bool:
    """A model call of the agent itself, not one of a review or a policy."""
    return bool(run.parent and run.parent.name in _LOOPS)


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
        semconv.GEN_AI_RESPONSE_ID: _first(details, "id") or llm_output.get("id") or _provider_id(answer),
        semconv.GEN_AI_RESPONSE_MODEL: _first(details, "model_name", "model", "model_id")
        or llm_output.get("model_name"),
        semconv.GEN_AI_RESPONSE_FINISH_REASONS: [str(reason)] if reason else None,
        **(counts := _usage(answer, llm_output)),
    }
    run.span.set_attributes({k: v for k, v in attributes.items() if isinstance(v, (str, int, list))})
    if _is_of_the_loop(run):
        response_id = attributes[semconv.GEN_AI_RESPONSE_ID]
        note_judged(run, response_id if isinstance(response_id, str) else None)
    if isinstance(model := attributes[semconv.GEN_AI_RESPONSE_MODEL], str):
        run.metric[semconv.GEN_AI_RESPONSE_MODEL] = model
    for count, metric in (
        (semconv.GEN_AI_USAGE_INPUT_TOKENS, semconv.GEN_AI_CLIENT_INFERENCE_INPUT_TOKENS),
        (semconv.GEN_AI_USAGE_OUTPUT_TOKENS, semconv.GEN_AI_CLIENT_INFERENCE_OUTPUT_TOKENS),
    ):
        if count in counts:
            record_metric(run, metric, counts[count])
    if answer is not None:
        set_content(run, semconv.GEN_AI_OUTPUT_MESSAGES, lambda: [answer_message(answer, reason)])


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
        agent = agent_of_step(current_run())
        if agent is None:
            return
        note_conversation(agent, metadata.get("thread_id"))
        if node == _BEFORE_EVERY_PAUSE:
            note_outcome(PAUSED)
        if run := self._open(run_id, _open_step(node, agent, inputs)):
            attach(run)

    def on_chain_end(self, outputs: Any, *, run_id: UUID, **kwargs: Any) -> None:
        if run := self._runs.pop(run_id, None):
            set_value(run, semconv.OUTPUT_VALUE, lambda: _step_output(run, outputs))
            end_run(run)
            if run.name == _LAST and (agent := agent_of_step(run)):
                agent.finished = True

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
        run = self._open_model_call(serialized, run_id, metadata or {}, invocation_params or {})
        sent = messages[0] if messages else []

        def instructions() -> list[dict[str, Any]] | None:
            return [part for item in sent if item.type == "system" for part in _parts(item.content)] or None

        set_content(run, semconv.GEN_AI_SYSTEM_INSTRUCTIONS, instructions)
        set_content(
            run,
            semconv.GEN_AI_INPUT_MESSAGES,
            lambda: [message(item) for item in sent if item.type != "system"],
            newest=True,
        )

    def _open_model_call(
        self, serialized: Any, run_id: UUID, metadata: dict[str, Any], params: dict[str, Any]
    ) -> Run:
        attributes = _request_attributes(serialized, metadata, params)
        name = f"chat {attributes.get(semconv.GEN_AI_REQUEST_MODEL, '')}".strip()
        run = open_run("chat", name, attributes, span_kind=SpanKind.CLIENT, from_callback=True)
        run.metric = attributes
        self._open(run_id, run)
        if _is_of_the_loop(run):  # already now: CUGA can go on with the code in the error of a failed call
            note_judged(run)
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
        # Agent hooks put a tool in another one with the same name: LangChain reports both, for one call.
        is_the_tool = not (metadata or {}).get("cuga_hooks")
        outer = current_run()
        if outer and outer.kind == "tool" and outer.name == tool and not outer.seen_by_langchain:
            outer.seen_by_langchain = is_the_tool  # CUGA's wrapper already recorded this call
            return
        arguments = inputs if inputs is not None else input_str
        if run := self._open(run_id, open_tool(tool, lambda: arguments, from_callback=True)):
            run.seen_by_langchain = is_the_tool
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

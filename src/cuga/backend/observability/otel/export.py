"""What may leave the process through the span exporter that CUGA creates.

CUGA's tracer provider is global, so spans of other libraries go through it too: FastMCP, litellm, and
the tracing products LangSmith and Langfuse when they use the global provider. Every span is exported.
Private text (prompts, answers, tool data, exception text and user data) is exported only with
``capture_message_content``, cut to ``max_content_length``. litellm and Langfuse also write such text onto
spans of others. FastMCP, the MCP SDK and the A2A SDK write spans as soon as there is a provider, without a
switch that the application turned on: without ``capture_message_content``, their spans keep only the attributes
of an allowed list. The filter works at export, on copies: other span processors still see the original
spans.

CUGA is responsible for its own spans only: with ``capture_message_content``, spans of libraries leave
as the library wrote them, apart from the cut. What a library adds to CUGA's own spans is different: litellm
writes the response headers of the model provider there, and the messages under the names that CUGA uses. So these
spans keep private text only under the names of ``_OWN_CONTENT``, and it is cleaned of credentials here once more.

The policy covers spans only. CUGA's meter provider is global too, and metrics of other libraries leave as
the library wrote them, also without ``capture_message_content``. litellm's, when the application turns
them on, hold response headers of the model provider and can hold user data and tool data.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from loguru import logger

from cuga.backend.observability.otel import semconv
from cuga.backend.observability.otel.content import ContentPolicy, truncate
from cuga.backend.observability.otel.facade import INSTRUMENTATION_SCOPE
from cuga.backend.observability.otel.redaction import clean_again

# The private text that CUGA itself writes on its spans, or will write.
_OWN_CONTENT = frozenset(
    {
        "exception.message",
        "exception.stacktrace",
        semconv.GEN_AI_INPUT_MESSAGES,
        semconv.GEN_AI_OUTPUT_MESSAGES,
        semconv.GEN_AI_SYSTEM_INSTRUCTIONS,
        semconv.GEN_AI_TOOL_DEFINITIONS,
        semconv.GEN_AI_TOOL_CALL_ARGUMENTS,
        semconv.GEN_AI_TOOL_CALL_RESULT,
        semconv.GEN_AI_RETRIEVAL_QUERY_TEXT,
        semconv.GEN_AI_RETRIEVAL_DOCUMENTS,
        semconv.GEN_AI_MEMORY_QUERY_TEXT,
        semconv.GEN_AI_MEMORY_RECORDS,
        # The release does not mark this one as sensitive, but it is free text about the answer.
        semconv.GEN_AI_EVALUATION_EXPLANATION,
        semconv.INPUT_VALUE,
        semconv.OUTPUT_VALUE,
    }
)
_STEP_VALUES = (semconv.INPUT_VALUE, semconv.INPUT_MIME_TYPE, semconv.OUTPUT_VALUE, semconv.OUTPUT_MIME_TYPE)
# Attributes that hold prompts, answers, tool data, exception text or user data, on spans and on events.
_CONTENT = _OWN_CONTENT | frozenset(
    {
        # litellm's exceptions
        "error",
        "exception",
        "error.message",
        "error.stack_trace",
        # Older GenAI names
        "gen_ai.prompt",
        "gen_ai.completion",
        # LangSmith
        "gen_ai.request.extra_body",
        "gen_ai.request.extra_query",
        "gen_ai.serialized.doc",
        "gen_ai.serialized.signature",
        # litellm; hidden_params includes the response headers of the model provider
        "guardrail_response",
        "hidden_params",
        # Older names of CUGA
        "cuga.hook.input",
        "cuga.hook.output",
        # litellm's callbacks for Arize and Weave; they also write input.value and output.value
        "metadata",
        "weave.output",
        # The same callbacks: the session ID (litellm uses it as trace ID too) and a name, both from the caller
        "litellm.trace_id",
        "wandb.display_name",
        "wandb.thread_id",
    }
)
_CONTENT_PREFIXES = (
    "gen_ai.prompt.",  # older names, one attribute per message; also prompt variables
    "gen_ai.completion.",
    "metadata.",  # litellm: MCP tool arguments and results, vector store queries, prompt variables, user data
    "image.url.",  # litellm's Arize callback, this and all below; can hold the image itself, as base64
    "audio.url.",
    "audio.transcript.",
    "embedding.text.",
    "embedding.vector.",
)
# These match a prefix above, but they name a prompt template and hold no text.
_NOT_CONTENT = frozenset({semconv.GEN_AI_PROMPT_NAME, semconv.GEN_AI_PROMPT_VERSION})

# Namespaces of other tracing products. Their keys are open-ended: litellm writes every field of the raw
# request and response as llm.<provider>.<field>, headers included. So only the names below pass.
# thread_id is the conversation ID: it stays because it links the turns of a conversation.
_PRODUCT_NAMESPACES = ("langfuse.", "langsmith.", "llm.")
_PRODUCT_SAFE = frozenset(
    {
        "langfuse.environment",
        "langfuse.internal.as_root",
        "langfuse.observation.completion_start_time",
        "langfuse.observation.cost_details",
        "langfuse.observation.level",
        "langfuse.observation.metadata.langgraph_node",
        "langfuse.observation.metadata.thread_id",
        "langfuse.observation.model.name",
        "langfuse.observation.prompt.name",
        "langfuse.observation.prompt.version",
        "langfuse.observation.type",
        "langfuse.observation.usage_details",
        "langfuse.release",
        "langfuse.trace.metadata.langgraph_node",
        "langfuse.trace.metadata.thread_id",
        "langfuse.version",
        "langsmith.metadata.langgraph_node",
        "langsmith.metadata.thread_id",
        "langsmith.span.kind",
        "langsmith.trace.name",
        "langsmith.trace.session_id",
        "langsmith.trace.session_name",
        "llm.cost.total",
        "llm.frequency_penalty",
        "llm.is_streaming",
        "llm.max_tokens",
        "llm.model",
        "llm.model_name",
        "llm.presence_penalty",
        "llm.provider",
        "llm.request.max_tokens",
        "llm.request.repetition_penalty",
        "llm.request.temperature",
        "llm.request.top_p",
        "llm.request.type",
        "llm.response.cost",
        "llm.response.finish_reason",
        "llm.response.id",
        "llm.response.model",
        "llm.stream",
        "llm.system",
        "llm.temperature",
        "llm.top_k",
        "llm.top_p",
        "llm.usage.token_type",
        "llm.usage.total_tokens",
    }
)
_PRODUCT_SAFE_PREFIXES = ("llm.token_count.", "llm.token.counts.")
# Names of offered and called tools, from litellm and its Arize and Weave callbacks. They match the rules above.
_TOOL_NAME = re.compile(
    r"llm\.(request\.functions|tools)\.\d+\.name"
    r"|gen_ai\.completion\.\d+\.function_call\.name"
    r"|llm\.output_messages\.\d+\.message\.tool_calls\.\d+\.tool_call\.function\.name"
)

# Content under these names stays on a span of CUGA that goes through the provider of a host application, because the
# application itself can have set it there, for example with the SDK of Langfuse.
_OF_THE_HOST = ("langfuse.", "langsmith.", "metadata", "error", "exception", "wandb.", "litellm.trace_id")

# Spans of these scopes keep only the attributes of _ALLOWED, also on events and links, unless content is
# captured. A new attribute of these libraries is held back until it is added here.
_ALLOWED_LIST_SCOPES = frozenset({"fastmcp", "mcp-python-sdk", "a2a-python-sdk"})
_ALLOWED = frozenset(
    {
        "error.type",
        "exception.escaped",
        "exception.type",
        "fastmcp.component.type",
        "fastmcp.delegate.original_name",  # of a tool or a prompt
        "fastmcp.delegate.original_uri_template",  # the pattern users://{name}/file, without a value
        "fastmcp.provider.type",
        "fastmcp.proxy.backend_name",  # of a tool or a prompt
        "fastmcp.proxy.backend_uri_template",
        "fastmcp.server.name",
        "fastmcp.span.seam",  # always true
        "gen_ai.operation.name",
        "gen_ai.tool.name",
        "mcp.method.name",
        "mcp.protocol.version",
        "mcp.session.id",
        "rpc.response.status_code",
        semconv.GEN_AI_PROMPT_NAME,
    }
)


class _View:
    """``target`` with some attributes replaced; the target itself is not changed."""

    def __init__(self, target: Any, **replaced: Any) -> None:
        self.__dict__.update(replaced, _target=target)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _is_content(key: str) -> bool:
    if _TOOL_NAME.fullmatch(key):
        return False
    if key.startswith(_PRODUCT_NAMESPACES):
        return key not in _PRODUCT_SAFE and not key.startswith(_PRODUCT_SAFE_PREFIXES)
    return key in _CONTENT or (key.startswith(_CONTENT_PREFIXES) and key not in _NOT_CONTENT)


def is_own_name(key: str) -> bool:
    """On a span of CUGA, only CUGA itself records content under this name: see ``_keep_values`` in ``spans.py``."""
    return key in _STEP_VALUES or (_is_content(key) and not key.startswith(_OF_THE_HOST))


def _cut(value: Any, max_length: int) -> Any:
    """Cut every text in the value. Messages and tool data can be nested lists and mappings; they keep their form."""
    if not max_length:
        return value
    if isinstance(value, str):
        return truncate(value, max_length)
    if isinstance(value, bytes):
        return value[:max_length]  # no marker: it would change the data
    if isinstance(value, Mapping):
        return {key: _cut(item, max_length) for key, item in value.items()}
    if isinstance(value, Sequence):
        return [_cut(item, max_length) for item in value]
    return value


def _exportable(attributes: Any, policy: ContentPolicy, scope: str) -> dict[str, Any]:
    attributes = attributes or {}
    of_product = any(key.startswith(_PRODUCT_NAMESPACES) for key in attributes)
    if scope == INSTRUMENTATION_SCOPE:
        # An empty plain text is in place of what a library wrote. CUGA's own is Cleaned.
        attributes = {k: v for k, v in attributes.items() if v or type(v) is not str or not is_own_name(k)}
    if scope in _ALLOWED_LIST_SCOPES and not policy.capture:
        return {key: value for key, value in attributes.items() if key in _ALLOWED}
    content = {key for key in attributes if _is_content(key)}
    if of_product:
        # Langfuse and litellm write these two next to their own. A host's own value on such a span counts as
        # content too, because the writer cannot be told apart. On other spans, both always stay.
        content |= {"user.id", "session.id"}
    if policy.capture:
        if scope == INSTRUMENTATION_SCOPE:
            return {
                k: clean_again(v, policy.max_length, schemas=k == semconv.GEN_AI_TOOL_DEFINITIONS)
                if k in content
                else v
                for k, v in attributes.items()
                if k not in content or k in _OWN_CONTENT
            }
        return {k: _cut(v, policy.max_length) if k in content else v for k, v in attributes.items()}
    return {k: v for k, v in attributes.items() if k not in content}


def _filtered(span: Any, policy: ContentPolicy) -> Any:
    """Apply the content policy to the attributes, the events, the links and the status description (exception text).

    Names, token counts, the exception type and the status code always stay.
    """
    from opentelemetry.trace import Status

    scope = getattr(span.instrumentation_scope, "name", "")
    code, description = span.status.status_code, span.status.description
    if policy.capture and description:
        # A character that UTF-8 cannot encode (a lone surrogate) would make the encoder drop the whole batch.
        description = truncate(description, policy.max_length).encode("utf-8", "replace").decode("utf-8")
    else:
        description = None
    return _View(
        span,
        attributes=_exportable(span.attributes, policy, scope),
        events=[
            _View(event, attributes=_exportable(event.attributes, policy, scope)) for event in span.events
        ],
        links=[_View(link, attributes=_exportable(link.attributes, policy, scope)) for link in span.links],
        status=Status(code, description),
    )


class SafeSpanExporter:
    """Filters spans, then passes them to ``exporter``. Says when it cannot send them."""

    def __init__(self, exporter: Any, policy: ContentPolicy = ContentPolicy()) -> None:
        self._exporter = exporter
        self._policy = policy
        self._failing = False

    def export(self, spans: Sequence[Any]) -> Any:
        result = self._exporter.export([_filtered(span, self._policy) for span in spans])
        self._report(failed=getattr(result, "name", None) == "FAILURE")
        return result

    def _report(self, *, failed: bool) -> None:
        """Say it once, not for every batch, and without the address: it can hold a login."""
        if failed and not self._failing:
            logger.error(
                "Native OTel could not send spans, so trace data is lost. CUGA continues without it. Check that the "
                "collector runs, and that OTEL_EXPORTER_OTLP_ENDPOINT is its address."
            )
        elif self._failing and not failed:
            logger.info("Native OTel sends spans again. What it could not send before is lost.")
        self._failing = failed

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)

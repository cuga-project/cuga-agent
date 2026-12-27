"""Names from the OpenTelemetry GenAI semantic conventions that CUGA uses, pinned to one release.

The conventions are in development and can rename anything, so the names are plain strings here and
not imports from the private ``opentelemetry.semconv._incubating``. ``tests/unit/otel/test_semconv.py``
checks every name against the names of that release. Add a name when code uses it. CUGA's own names
start with ``cuga.``.
"""

# https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0
GENAI_SEMCONV_VERSION = "v0.1.0"

# Content: exported only with capture_message_content
GEN_AI_INPUT_MESSAGES = "gen_ai.input.messages"
GEN_AI_OUTPUT_MESSAGES = "gen_ai.output.messages"
GEN_AI_SYSTEM_INSTRUCTIONS = "gen_ai.system_instructions"
GEN_AI_TOOL_DEFINITIONS = "gen_ai.tool.definitions"
GEN_AI_TOOL_CALL_ARGUMENTS = "gen_ai.tool.call.arguments"
GEN_AI_TOOL_CALL_RESULT = "gen_ai.tool.call.result"
GEN_AI_RETRIEVAL_QUERY_TEXT = "gen_ai.retrieval.query.text"
GEN_AI_RETRIEVAL_DOCUMENTS = "gen_ai.retrieval.documents"
GEN_AI_MEMORY_QUERY_TEXT = "gen_ai.memory.query.text"
GEN_AI_MEMORY_RECORDS = "gen_ai.memory.records"
GEN_AI_EVALUATION_EXPLANATION = "gen_ai.evaluation.explanation"

# Prompt templates
GEN_AI_PROMPT_NAME = "gen_ai.prompt.name"
GEN_AI_PROMPT_VERSION = "gen_ai.prompt.version"

# Spans of agents, tools and model calls
GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_CONVERSATION_ID = "gen_ai.conversation.id"
GEN_AI_AGENT_NAME = "gen_ai.agent.name"
GEN_AI_TOOL_NAME = "gen_ai.tool.name"
GEN_AI_TOOL_TYPE = "gen_ai.tool.type"
GEN_AI_TRANSFER_MODE = "gen_ai.transfer.mode"
GEN_AI_TRANSFER_TARGET_NAME = "gen_ai.transfer.target.name"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_REQUEST_STREAM = "gen_ai.request.stream"
GEN_AI_REQUEST_TEMPERATURE = "gen_ai.request.temperature"
GEN_AI_REQUEST_TOP_P = "gen_ai.request.top_p"
GEN_AI_REQUEST_MAX_TOKENS = "gen_ai.request.max_tokens"
GEN_AI_REQUEST_SEED = "gen_ai.request.seed"
GEN_AI_REQUEST_REASONING_LEVEL = "gen_ai.request.reasoning.level"
GEN_AI_RESPONSE_ID = "gen_ai.response.id"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_RESPONSE_FINISH_REASONS = "gen_ai.response.finish_reasons"
GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK = "gen_ai.response.time_to_first_chunk"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS = "gen_ai.usage.cache_read.input_tokens"
GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS = "gen_ai.usage.cache_write.input_tokens"
GEN_AI_USAGE_REASONING_OUTPUT_TOKENS = "gen_ai.usage.reasoning.output_tokens"

# Metrics
GEN_AI_EXECUTE_TOOL_DURATION = "gen_ai.execute_tool.duration"
GEN_AI_CLIENT_INFERENCE_DURATION = "gen_ai.client.inference.duration"
GEN_AI_CLIENT_INFERENCE_INPUT_TOKENS = "gen_ai.client.inference.operation.input_tokens"
GEN_AI_CLIENT_INFERENCE_OUTPUT_TOKENS = "gen_ai.client.inference.operation.output_tokens"

# CUGA's own names, for what the conventions do not cover
CUGA_SANDBOX_KIND = "cuga.sandbox.kind"  # where a code block ran: local, e2b or execd
CUGA_AGENT_ID = "cuga.agent.id"  # an agent of the server: its ID in the stored configuration
CUGA_AGENT_CONFIG_VERSION = (
    "cuga.agent.config.version"  # the stored configuration that ran; "draft" for a draft
)
CUGA_THREAD_ID = "cuga.thread.id"  # the own thread of an agent inside another agent
CUGA_CANCELLED = "cuga.cancelled"
CUGA_END_UNKNOWN = (
    "cuga.end_unknown"  # nobody reported the end: the duration of the span is not that of the call
)
CUGA_TOOL_PAUSED = "cuga.tool.paused"  # the tool waits for the user: not an error
CUGA_NODE_NAME = "cuga.node.name"
CUGA_TOOLS_BOUND_COUNT = "cuga.tools.bound_count"  # tools offered to the model in this call

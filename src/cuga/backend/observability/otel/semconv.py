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

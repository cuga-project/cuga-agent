"""Deprecated env var names and where their values live now; applied by :mod:`cuga.config_refs`.

Pure data with no imports: :mod:`cuga.config` loads it at import time.
"""

from __future__ import annotations

# OLD_ENV -> dotted settings key. Within one key, the name listed first wins.
SETTING_ALIASES: dict[str, str] = {
    # Model choice
    "AGENT_SETTING_CONFIG": "llm.model_file",
    "MODEL_NAME": "llm.model_name",
    "REASONING_EFFORT": "llm.reasoning_effort",
    "CUGA_LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "STORAGE_EMBEDDING_PROVIDER": "storage.embedding.provider",
    "POLICY_EMBEDDING_PROVIDER": "storage.embedding.provider",
    "STORAGE_EMBEDDING_MODEL": "storage.embedding.model",
    "POLICY_EMBEDDING_MODEL": "storage.embedding.model",
    # Knowledge infrastructure
    "CUGA_MAX_INGEST_WORKERS": "knowledge.engine.max_ingest_workers",
    "CUGA_KNOWLEDGE_PORT": "knowledge.mcp.port",
    "CUGA_KNOWLEDGE_TRANSPORT": "knowledge.mcp.transport",
    # Server infrastructure
    "CUGA_HOST": "server.host",
    "CUGA_PORT": "server_ports.demo",
    "CUGA_FOLDER": "policy.cuga_folder",
    # Behavior switches
    "USE_LEGACY_EXECUTION": "advanced_features.use_legacy_execution",
    "CUGA_EVOLVE_INHERIT_LLM": "evolve.inherit_llm",
    "CUGA_EVENTS_ENABLED": "events.enabled",
    # CUGA_LOAD_POLICIES is not an alias: it gated CUGA_POLICIES_CONTENT, not auto_load_policies.
    "CUGA_SUPERVISOR_ROSTER": "supervisor.config_path",
    "INSTRUCTIONS_INSTRUCTION_SET": "final_answer.instruction_set",
    "INSTRUCTIONS_BASE_PATH": "final_answer.instructions_base_path",
}

# OLD_ENV -> NEW_ENV, for env names that are renamed but stay in env.
ENV_NAME_ALIASES: dict[str, str] = {
    "POLICY_EMBEDDING_API_KEY": "STORAGE_EMBEDDING_API_KEY",
    "POLICY_EMBEDDING_BASE_URL": "STORAGE_EMBEDDING_BASE_URL",
    "CUGA_THREAD_WORKSPACE_SEED": "CUGA_INTERNAL_THREAD_WORKSPACE_SEED",
}

# OLD_ENV -> what to use instead, for env vars that are removed and ignored.
REMOVED_ENV_NAMES: dict[str, str] = {
    # Env never carries config content (config rule 2).
    "CUGA_POLICIES_CONTENT": "put policies in the policies folder (.cuga, policy.cuga_folder)",
    "CUGA_LOAD_POLICIES": (
        "put policies in the policies folder (.cuga, policy.cuga_folder); "
        "policy.auto_load_policies loads them at startup"
    ),
    "CUGA_MANAGER_MODE": "nothing to set by hand: `cuga start manager` sets manager mode itself",
    "CUGA_AGENT_NAME": "nothing replaces it; the agent name is no longer used",
    "CUGA_AGENT_DESCRIPTION": "nothing replaces it; the agent description is no longer used",
}

# Full-match regex -> what to use instead. Names in SETTING_ALIASES never match.
REMOVED_ENV_PATTERNS: dict[str, str] = {
    # Per-section overrides of the removed instructions.toml.
    r"INSTRUCTIONS_(?i:[a-z0-9_]+__instructions)": (
        "the answer instructions file is <final_answer.instructions_base_path>/"
        "<final_answer.instruction_set>/answer.md (DYNACONF_FINAL_ANSWER__INSTRUCTION_SET, "
        "DYNACONF_FINAL_ANSWER__INSTRUCTIONS_BASE_PATH); composer guidance is "
        "final_answer.instructions (DYNACONF_FINAL_ANSWER__INSTRUCTIONS)"
    ),
}

# Values cut at "#" and unquoted (Windows users often quote AGENT_SETTING_CONFIG).
HASH_COMMENT_AND_QUOTES_STRIPPED: frozenset[str] = frozenset({"AGENT_SETTING_CONFIG"})

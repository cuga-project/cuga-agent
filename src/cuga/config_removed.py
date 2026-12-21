"""Removed env var names and what to use instead. Their values are ignored; each set name logs a warning.

Pure data with no imports: :mod:`cuga.config` loads it at import time.
"""

from __future__ import annotations

# OLD_ENV -> settings key that replaced it (settings.local.toml, or its DYNACONF_* env var).
_MOVED_TO_SETTINGS: dict[str, str] = {
    "AGENT_SETTING_CONFIG": "llm.model_file",
    "MODEL_NAME": "llm.model_name",
    "REASONING_EFFORT": "llm.reasoning_effort",
    "CUGA_LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "STORAGE_EMBEDDING_PROVIDER": "storage.embedding.provider",
    "POLICY_EMBEDDING_PROVIDER": "storage.embedding.provider",
    "STORAGE_EMBEDDING_MODEL": "storage.embedding.model",
    "POLICY_EMBEDDING_MODEL": "storage.embedding.model",
    "CUGA_MAX_INGEST_WORKERS": "knowledge.engine.max_ingest_workers",
    "CUGA_KNOWLEDGE_PORT": "knowledge.mcp.port",
    "CUGA_HOST": "server.host",
    "CUGA_FOLDER": "policy.cuga_folder",
    "USE_LEGACY_EXECUTION": "advanced_features.use_legacy_execution",
    "CUGA_EVOLVE_INHERIT_LLM": "evolve.inherit_llm",
    "CUGA_EVENTS_ENABLED": "events.enabled",
    "CUGA_SUPERVISOR_ROSTER": "supervisor.roster_path",
    "INSTRUCTIONS_INSTRUCTION_SET": "final_answer.instruction_set",
    "INSTRUCTIONS_BASE_PATH": "final_answer.instructions_base_path",
}

# OLD_ENV -> what to use instead.
REMOVED_ENV_NAMES: dict[str, str] = {
    **{
        old: f"{key} in settings.local.toml or DYNACONF_{key.upper().replace('.', '__')}"
        for old, key in _MOVED_TO_SETTINGS.items()
    },
    "POLICY_EMBEDDING_API_KEY": "STORAGE_EMBEDDING_API_KEY",  # pragma: allowlist secret
    "POLICY_EMBEDDING_BASE_URL": "STORAGE_EMBEDDING_BASE_URL",
    "CUGA_THREAD_WORKSPACE_SEED": "CUGA_INTERNAL_THREAD_WORKSPACE_SEED",
    "CUGA_KNOWLEDGE_TRANSPORT": "--transport on the knowledge MCP server",
    "DOCSEARCH_LARGE_PAGE_CHARS": "--large-page-chars on the docs MCP server",
    "DOCSEARCH_TIMEOUT": "--timeout on the docs MCP server",
    "CUGA_POLICIES_CONTENT": "the policies folder (.cuga, policy.cuga_folder)",
    "CUGA_LOAD_POLICIES": "the policies folder (.cuga, policy.cuga_folder) with policy.auto_load_policies",
    "CUGA_MANAGER_MODE": "`cuga start manager`, which sets manager mode itself",
    "CUGA_AGENT_NAME": "nothing; the agent name is no longer used",
    "CUGA_AGENT_DESCRIPTION": "nothing; the agent description is no longer used",
}

# Full-match regex -> what to use instead: per-section overrides of the removed instructions.toml.
REMOVED_ENV_PATTERNS: dict[str, str] = {
    r"INSTRUCTIONS_(?i:[a-z0-9_]+__instructions)": (
        "<final_answer.instructions_base_path>/<final_answer.instruction_set>/answer.md, "
        "or final_answer.instructions (DYNACONF_FINAL_ANSWER__INSTRUCTIONS)"
    ),
}

# Removed names that stop startup instead of warning: ignoring them silently drops what the
# operator configured (CUGA_FOLDER: the agent would run without the operator's policies).
FATAL_REMOVED_ENV_NAMES: frozenset[str] = frozenset({"CUGA_FOLDER"})

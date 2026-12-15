"""Deprecated env var names and where their values live now. Pure data.

Applied at every settings load by :mod:`cuga.config_refs`:

* ``SETTING_ALIASES``: an old env var whose value is now a setting. When the old
  name is set and the setting's ``DYNACONF_<SECTION>__<KEY>`` env var is not, the
  old value is applied to the setting (parsed to the type of its current value) and
  a deprecation warning names the replacement. When both are set, the
  ``DYNACONF_*`` value wins and the conflict is logged. When several old names map
  to the same setting, the one listed first wins (this keeps today's precedence).
* ``ENV_NAME_ALIASES``: an old env var name that is renamed but stays in env. An
  ``env://NEW`` reference (and ``cuga.config_refs.lookup_env``) falls back to the old
  name when ``NEW`` is unset.
* ``REMOVED_ENV_NAMES``: an old env var that no longer does anything. When it is set,
  a warning names what to use instead; its value is ignored.

The bundle design (config-bundles.md, D16) reuses these tables as its rename table.
Keep this module free of imports: :mod:`cuga.config` loads it at import time.
"""

from __future__ import annotations

# OLD_ENV -> "section.key" (dotted settings key). Order matters within one key.
SETTING_ALIASES: dict[str, str] = {
    # Model choice
    "AGENT_SETTING_CONFIG": "llm.model_file",
    "MODEL_NAME": "llm.model_name",
    "REASONING_EFFORT": "llm.reasoning_effort",
    # LLM HTTP timeout: CUGA_LLM_HTTP_TIMEOUT wins over LLM_HTTP_TIMEOUT, as before.
    "CUGA_LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    # Policy embedder: the STORAGE_ names win over the POLICY_ names, as before.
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
    # CUGA_PORT is the port of CUGA's main server (events/cuga_door.py falls back to 7860).
    "CUGA_PORT": "server_ports.demo",
    "CUGA_FOLDER": "policy.cuga_folder",
    # Behavior switches
    "USE_LEGACY_EXECUTION": "advanced_features.use_legacy_execution",
    "CUGA_EVOLVE_INHERIT_LLM": "evolve.inherit_llm",
    "CUGA_EVENTS_ENABLED": "events.enabled",
    # Agent content duplicates. CUGA_LOAD_POLICIES is not an alias: it gated loading
    # CUGA_POLICIES_CONTENT, not policy.auto_load_policies, and is removed with it.
    "CUGA_SUPERVISOR_ROSTER": "supervisor.config_path",
    # Answer instruction set (old INSTRUCTIONS_ env prefix of the removed instructions file)
    "INSTRUCTIONS_INSTRUCTION_SET": "final_answer.instruction_set",
    "INSTRUCTIONS_BASE_PATH": "final_answer.instructions_base_path",
}

# OLD_ENV -> NEW_ENV, for env names that are renamed but stay in env.
ENV_NAME_ALIASES: dict[str, str] = {
    "POLICY_EMBEDDING_API_KEY": "STORAGE_EMBEDDING_API_KEY",
    "POLICY_EMBEDDING_BASE_URL": "STORAGE_EMBEDDING_BASE_URL",
    # CUGA's own plumbing moved to the reserved CUGA_INTERNAL_ prefix; CI set the old name.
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
}

# Old env values that are cleaned like AGENT_SETTING_CONFIG always was: everything
# after "#" is dropped and surrounding quotes are removed (Windows users often quote it).
HASH_COMMENT_AND_QUOTES_STRIPPED: frozenset[str] = frozenset({"AGENT_SETTING_CONFIG"})

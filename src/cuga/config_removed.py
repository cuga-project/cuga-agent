"""Removed env var names and settings keys, and what to use instead.

Their values are ignored; each one an operator sets logs a warning.

Pure data with no imports: :mod:`cuga.config` loads it at import time.
"""

from __future__ import annotations

# OLD_ENV -> settings key that replaced it (settings.local.toml, or its DYNACONF_* env var).
_MOVED_TO_SETTINGS: dict[str, str] = {
    "AGENT_SETTING_CONFIG": "llm.model_file",
    "MODEL_NAME": "llm.model_name",
    "REASONING_EFFORT": "llm.thinking.effort",
    "CUGA_LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "LLM_HTTP_TIMEOUT": "connections.llm_http_timeout",
    "STORAGE_EMBEDDING_PROVIDER": "storage.embedding.provider",
    "POLICY_EMBEDDING_PROVIDER": "storage.embedding.provider",
    "STORAGE_EMBEDDING_MODEL": "storage.embedding.model",
    "POLICY_EMBEDDING_MODEL": "storage.embedding.model",
    "CUGA_MAX_INGEST_WORKERS": "knowledge.engine.max_ingest_workers",
    "CUGA_KNOWLEDGE_PORT": "knowledge.mcp.port",
    "CUGA_HOST": "server.host",
    "CUGA_FOLDER": "workspace.cuga_folder",
    "USE_LEGACY_EXECUTION": "advanced_features.use_legacy_execution",
    "CUGA_EVOLVE_INHERIT_LLM": "evolve.inherit_llm",
    "CUGA_EVENTS_ENABLED": "events.enabled",
    "CUGA_SUPERVISOR_ROSTER": "supervisor.roster_path",
    "INSTRUCTIONS_INSTRUCTION_SET": "final_answer.instructions_file",
    "INSTRUCTIONS_BASE_PATH": "final_answer.instructions_file",
}

# OLD_ENV -> what to use instead.
REMOVED_ENV_NAMES: dict[str, str] = {
    **{
        old: f"{key} in settings.local.toml or DYNACONF_{key.upper().replace('.', '__')}"
        for old, key in _MOVED_TO_SETTINGS.items()
    },
    "POLICY_EMBEDDING_API_KEY": "STORAGE_EMBEDDING_API_KEY",
    "POLICY_EMBEDDING_BASE_URL": "STORAGE_EMBEDDING_BASE_URL",
    "CUGA_THREAD_WORKSPACE_SEED": "CUGA_INTERNAL_THREAD_WORKSPACE_SEED",
    "CUGA_KNOWLEDGE_TRANSPORT": "--transport on the knowledge MCP server",
    "DOCSEARCH_LARGE_PAGE_CHARS": "--large-page-chars on the docs MCP server",
    "DOCSEARCH_TIMEOUT": "--timeout on the docs MCP server",
    "CUGA_POLICIES_CONTENT": "the policies folder (.cuga, workspace.cuga_folder)",
    "CUGA_LOAD_POLICIES": "the policies folder (.cuga, workspace.cuga_folder) with policy.auto_load_policies",
    "CUGA_MANAGER_MODE": "`cuga start manager`, which sets manager mode itself",
    "CUGA_AGENT_NAME": "nothing; the agent name is no longer used",
    "CUGA_AGENT_DESCRIPTION": "nothing; the agent description is no longer used",
}

# Full-match regex -> what to use instead: per-section overrides of the removed instructions.toml.
REMOVED_ENV_PATTERNS: dict[str, str] = {
    r"INSTRUCTIONS_(?i:[a-z0-9_]+__instructions)": (
        "final_answer.instructions_file (a path to an answer.md), "
        "or final_answer.instructions (DYNACONF_FINAL_ANSWER__INSTRUCTIONS)"
    ),
}

# old.dotted.key -> what to use instead. Warns when settings.local.toml (or a non-packaged
# settings.toml) or its DYNACONF_* env var sets the key. Shipped TOMLs must not use these keys.
REMOVED_SETTINGS: dict[str, str] = {
    # Removed dead settings and hardcoded unused knobs.
    "page_understanding.demo_nocodeui_pu": "nothing; the setting is gone",
    "advanced_features.web_arena_eval": "nothing; the setting is gone",
    "advanced_features.e2b_cleanup_on_create": "nothing; hardcode true",
    "advanced_features.e2b_cleanup_frequency": "nothing; hardcode 0",
    "advanced_features.code_executor_keep_last_n": "nothing; hardcode -1 (keep all)",
    "advanced_features.cuga_lite_warn_suspect_args": "nothing; hardcode true",
    "advanced_features.cuga_lite_blocked_claim_retry": "nothing; hardcode true",
    "supervisor.agent_approval": "nothing; the setting is gone",
    "secrets.vault_write_enabled": "nothing; the setting is gone",
    "server_ports.demo_server_startup_max_retries": "nothing; hardcode 420 (the TOML value)",
    "server_ports.mcp_server": "nothing; the setting is gone",
    "server_ports.graph_visualization": "nothing; hardcode 8080 in the dev script",
    "a2a.auto_approve": "nothing; the setting is gone",
    # Moved the agent-loop settings to [cuga_lite] and [cuga_lite.bind_tools].
    "advanced_features.cuga_lite_enable_few_shots": "cuga_lite.few_shots",
    "advanced_features.cuga_lite_max_steps": "cuga_lite.max_steps",
    "advanced_features.cuga_lite_find_tools_compact": "cuga_lite.find_tools_compact",
    "advanced_features.cuga_lite_execution_mode": "cuga_lite.execution_mode",
    "advanced_features.cuga_lite_step_discipline": "cuga_lite.step_discipline",
    "advanced_features.cuga_lite_fc_prompt_fragments": "cuga_lite.fc_prompt_fragments",
    "advanced_features.cuga_lite_nl_auto_continue": "cuga_lite.nl_auto_continue",
    "advanced_features.force_autonomous_mode": "cuga_lite.force_autonomous_mode",
    "advanced_features.cuga_lite_bind_tools_mode": "cuga_lite.bind_tools.mode",
    "advanced_features.cuga_lite_bind_tools_apps": "cuga_lite.bind_tools.apps",
    "advanced_features.cuga_lite_bind_tools_tool_names": "cuga_lite.bind_tools.tool_names",
    "advanced_features.cuga_lite_bind_tools_include_find_tools": "cuga_lite.bind_tools.include_find_tools",
    "advanced_features.cuga_lite_bind_tools_max_count": "cuga_lite.bind_tools.max_count",
    "advanced_features.cuga_lite_bind_tools_pad_to_cap": "cuga_lite.bind_tools.pad_to_cap",
    # Moved the tool-call budgets and guards to [tool_calls].
    "advanced_features.tool_call_timeout": "tool_calls.timeout",
    "advanced_features.max_tool_calls_per_run": "tool_calls.max_per_run",
    "advanced_features.max_tool_calls_per_block": "tool_calls.max_per_block",
    "advanced_features.max_tool_calls_per_thread": "tool_calls.max_per_thread",
    "advanced_features.rejected_call_escalate_after": "tool_calls.rejected_escalate_after",
    "advanced_features.rejected_call_block_after": "tool_calls.rejected_block_after",
    "advanced_features.pagination_audit_enabled": "tool_calls.pagination_audit",
    # Moved reflection and VERIFY to [reflection].
    "advanced_features.reflection_enabled": "reflection.enabled",
    "advanced_features.pre_execute_verify_enabled": "reflection.verify",
    "advanced_features.reflection_context_fraction": "reflection.context_fraction",
    "advanced_features.pre_execute_verify_context_fraction": "reflection.verify_context_fraction",
    "advanced_features.pre_execute_verify_timeout": "reflection.verify_timeout",
    # Moved the benchmark settings to [evaluation].
    "advanced_features.benchmark": "evaluation.benchmark",
    "advanced_features.appworld_final_answer_plain": "evaluation.appworld_final_answer_plain",
    # Moved the browser settings to [browser], cuga_folder to [workspace] and the LiteLLM cost map to [llm].
    "demo_mode.start_url": "browser.start_url",
    "advanced_features.use_vision": "browser.use_vision",
    "advanced_features.use_extension": "browser.use_extension",
    "policy.cuga_folder": "workspace.cuga_folder",
    "observability.litellm_local_model_cost_map": "llm.litellm_local_model_cost_map",
    # Merged the sandbox choice into execution.sandbox.
    "advanced_features.sandbox_mode": "execution.sandbox (same value)",
    "advanced_features.e2b_sandbox": 'execution.python_backend = "e2b" (true) or nothing (false)',
    # It only mattered with sandbox_mode = "opensandbox"; the shipped true with native did nothing.
    "advanced_features.opensandbox_sandbox": 'nothing; execution.sandbox = "opensandbox" picks OpenSandbox',
    # Moved the sandbox backend settings to [execution], [execution.execd], [execution.e2b]
    # and [execution.opensandbox].
    "advanced_features.execd_url": "execution.execd.url",
    "advanced_features.execd_api_key": "execution.execd.api_key",
    "advanced_features.sandbox_secret_dir": "execution.execd.secret_dir",
    "advanced_features.execd_verify_ssl": "execution.execd.verify_ssl",
    "advanced_features.execd_package_index": "execution.execd.package_index",
    "advanced_features.sandbox_callback_url": "execution.execd.callback_url",
    "advanced_features.execd_execution_timeout": "execution.execd.execution_timeout",
    "advanced_features.e2b_sandbox_mode": "execution.e2b.lifecycle",
    "advanced_features.e2b_sandbox_idle_ttl": "execution.e2b.idle_ttl",
    "advanced_features.e2b_sandbox_max_age": "execution.e2b.max_age",
    "advanced_features.e2b_sandbox_ttl_buffer": "execution.e2b.ttl_buffer",
    "advanced_features.sandbox_execution_timeout": "execution.sandbox_timeout",
    "skills.opensandbox_image": "execution.opensandbox.image",
    "skills.opensandbox_entrypoint": "execution.opensandbox.entrypoint",
    "skills.opensandbox_python_version": "execution.opensandbox.python_version",
    "skills.opensandbox_domain": "execution.opensandbox.domain",
    "skills.opensandbox_timeout_seconds": "execution.opensandbox.timeout_seconds",
    # Shell tools are picked with execution.shell_backend.
    "advanced_features.enable_shell_tool": 'execution.shell_backend = "sandbox" (true) or "none" (false)',
    # Where secrets come from is one secrets.mode; the key and the token are env:// references.
    "secrets.force_env": 'secrets.mode = "env" (true); secrets.mode = "local", or your old mode (false)',
    "secrets.db_encryption_key_env": "secrets.db_encryption_key",
    "secrets.vault_token_env": "secrets.vault_token",
    # One tracing backend at a time: observability.tracing = off | openlit | langfuse.
    "advanced_features.langfuse_tracing": 'observability.tracing = "langfuse"',
    "observability.openlit": 'observability.tracing = "openlit"',
    # Reasoning effort is one setting, llm.thinking.effort, for LiteLLM and RITS.
    "llm.reasoning_effort": "llm.thinking.effort (same value)",
    # Final-answer instructions come from one file, final_answer.instructions_file.
    "final_answer.instruction_set": "final_answer.instructions_file = <instructions_base_path>/<instruction_set>/answer.md",
    "final_answer.instructions_base_path": (
        "final_answer.instructions_file = <instructions_base_path>/<instruction_set>/answer.md"
    ),
    # The server TLS files are server settings, read from env through env:// references.
    "auth.ssl_keyfile": "server.ssl_keyfile",
    "auth.ssl_certfile": "server.ssl_certfile",
    # Small fixes: a declared key that nothing read; the live setting is features.local_sandbox.
    "advanced_features.local_sandbox": "features.local_sandbox",
}

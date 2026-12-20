# Release note: settings.toml clean-up (#1288)

This release renames, merges and removes many settings in `settings.toml`. Old names are not read any more. When `settings.local.toml`, your own `settings.toml` or a `DYNACONF_*` env var sets an old name, CUGA logs one warning that names the setting to use instead, and ignores the value. Check your startup log for these warnings after you upgrade.

The full list of removed names is at the end of this note. Read the data note and the behaviour changes first.

One exception to "warn and ignore": if `settings.local.toml`, your own `settings.toml` or a `DYNACONF_*` env var still sets `advanced_features.sandbox_mode` to a sandbox (anything but `""`, `native` or `local`), or sets `advanced_features.e2b_sandbox = true`, CUGA does not start. Ignoring these keys would run model code on the host. The error names the setting to use instead: `execution.sandbox = "<the same value>"`, or `execution.python_backend = "e2b"`. Set it and remove the old key.

## Data note: the encryption key

`secrets.db_encryption_key = "env://CUGA_SECRET_KEY"` replaces `secrets.db_encryption_key_env`.

- If you kept the default (`CUGA_SECRET_KEY`), you do not need to do anything.
- If you set `db_encryption_key_env` to another env var name, set `secrets.db_encryption_key = "env://THAT_NAME"`. If you do not, CUGA cannot decrypt the secrets in the DB secrets store.
- Such a deployment used two keys: the DB secrets store used its own env var, and the events layer's OAuth app secrets used `CUGA_SECRET_KEY`. Now the DB secrets store, the OAuth app secrets, the IdP token cookie and the secrets seed all use one key. The data written with the other key cannot be decrypted, so enter those secrets again (usually the OAuth app secrets).
- `secrets.vault_token_env = "NAME"` becomes `secrets.vault_token = "env://NAME"`. The default is `env://VAULT_TOKEN`.

No database table, column or stored value changes. Per-agent settings saved in Manage keep working (see "Data migration" below).

## Behaviour changes

### Secrets: `secrets.mode = env | local | vault`

- `secrets.mode` alone picks where secrets come from. `secrets.force_env` is gone. The default is now `env`.
- `force_env = true` (the old default) is now `mode = "env"`. `force_env = false` is now `mode = "local"` (the old default mode), or your old `mode` if you set one.
- `secrets.mode` accepts only `env`, `local` or `vault`. Any other value stops startup. `aws` is not a mode; use `local`, which reads AWS when it is configured.
- If you set `secrets.mode = "local"` or `"vault"` in `settings.local.toml` or your own `settings.toml`, or with `DYNACONF_SECRETS__MODE`, but did not set `force_env = false`, CUGA used env vars only, because the shipped `force_env = true` overrode the mode. Now that mode takes effect. CUGA logs one startup line that names the mode and where secrets come from. Set `mode = "env"` to keep the old behaviour.
- With the old `mode = "vault"` and `force_env = true`, CUGA used env vars only, but personal API keys were on. After the upgrade the same config keeps `mode = "vault"` (`force_env` is ignored), so CUGA now resolves secrets from Vault, then env vars, and personal API keys stay on as before. Personal API keys need `secrets.mode = "vault"` and `secrets.personal_keys_enabled = true`. Set `mode = "env"` for env vars only; personal API keys are then off.
- Helm, `deploy-openshift.sh` and `openshift.example.env` now set `DYNACONF_SECRETS__MODE=local`. This is what they did before. `deploy-openshift.sh` warns when your env still sets `DYNACONF_SECRETS__FORCE_ENV` or `DYNACONF_SECRETS__VAULT_TOKEN_ENV`. With `DYNACONF_SECRETS__FORCE_ENV=true` and no `DYNACONF_SECRETS__MODE`, it passes `DYNACONF_SECRETS__MODE=env`.
- `/api/secrets/config` still returns `force_env`. It is now computed from the mode.

### Sandbox: one `execution.sandbox` setting

- `execution.sandbox` (`native | local | opensandbox | e2b | execd`) replaces `advanced_features.sandbox_mode`, `e2b_sandbox` and `opensandbox_sandbox`. It picks where shell tools, filesystem tools and the workspace run.
- `execution.sandbox = "opensandbox"` moves the workspace to OpenSandbox. It does not turn shell tools on: `execution.shell_backend` is `none` by default. With `shell_backend = "sandbox"`, shell tools run in OpenSandbox too. `opensandbox_sandbox` is gone; before, it only mattered with `sandbox_mode = "opensandbox"`.
- `execution.sandbox = "e2b"` keeps the workspace on the host. Before, it got an OpenSandbox workspace when `opensandbox_sandbox` was `true` (the default). That was a bug.
- `execution.sandbox = "e2b"` has no shell tools, even with `execution.shell_backend = "sandbox"`. Set `shell_backend` to another backend to get them.
- `e2b_sandbox = true` is now `execution.python_backend = "e2b"`.
- With no execution plan, an explicit `execution.python_backend` now wins over the Manage execd switch. It already did with a plan.
- `execution.python_backend`, `filesystem_backend` and `workspace_root` are now declared. An empty value (`""`) means not set.
- One resolver (`ExecutionRouter`) now decides every backend. Before, shell tools and the code executor could disagree. For example, `sandbox_mode = "e2b"` turned shell tools off in one place and picked E2B in the other.
- `cuga start` now writes `DYNACONF_EXECUTION__SANDBOX` and `DYNACONF_EXECUTION__SHELL_BACKEND`.

### Shell and filesystem tools: `execution.shell_backend`

- `execution.shell_backend` (`none | sandbox | local | native | opensandbox | e2b | execd`, default `none`) replaces `advanced_features.enable_shell_tool`.
- `none` means no shell tools (the old `false`). `sandbox` follows `execution.sandbox` (the old `true`). An explicit backend wins.
- There is no E2B shell backend. With `execution.sandbox = "e2b"`, `shell_backend = "sandbox"` gives no shell tools.
- The agent's stored `enable_shell_tool` from Manage still applies to the tools list (`/api/tools/list`) and the execution router: `true` means `sandbox`; `false` turns shell tools off. The agent run path does not pass the stored flag (as before this release), so runs follow `execution.shell_backend`.
- An explicit `execution.filesystem_backend` picks where filesystem tools run. It no longer turns them on. The agent's or the global `enable_filesystem_tools` does that.
- The prompt offers shell tools only when the chosen backend has them.

### Tracing: `observability.tracing = off | openlit | langfuse`

- One tracing backend at a time. OpenLit and Langfuse can no longer both trace every LLM call.
- The default is `off`. An unknown value stops startup. If it comes in through a settings reload, it is logged and tracing is off.
- OpenLit is still imported only when `tracing = "openlit"`.

### Other changes

- **Invalid values stop startup.** CUGA now rejects unknown values for `execution.sandbox`, `execution.shell_backend`, `observability.tracing`, `advanced_features.mode`, `execution.e2b.lifecycle`, `execution.python_backend`, `execution.filesystem_backend`, `strip_harmony_control_tokens` and `supervisor.sub_agent_memory_scope`, and needs a bool (or `1`/`0`) for `supervisor.pass_variables_a2a`. Before, an invalid value set through an env var was ignored.
- **E2B lifecycle.** `execution.e2b.lifecycle = "ephemeral"` is rejected. It never worked; use `per-call`.
- **A2A version.** `a2a.agent_version = "0.0.0"` or `""` now reports the installed cuga version in the agent card.
- **A2A auth.** `a2a.auth_required` and the agent card now say that a gateway in front of CUGA checks the bearer token. CUGA does not check it.
- **Code defaults match `settings.toml`.** When a key is missing, these now use the shipped value: `evolve.enabled` (`true`), `message_window_limit` (`500`), `max_input_length` (`20000`), `execution_output_max_length` (`70000`), `cuga_lite.nl_auto_continue` (`false`), `cuga_lite.max_steps` (`70`), `cuga_lite.force_autonomous_mode` (`false`) and `evaluation.appworld_final_answer_plain` (`true`). This only matters if your `settings.toml` leaves them out.
- **Tool-call settings.** The `[tool_calls]` settings now have defaults in code, so a `settings.toml` without the table still loads.
- **Benchmark.** `resolved_benchmark` reads `evaluation.benchmark` through settings, not `os.environ`. A `DYNACONF_*BENCHMARK` env var set after `cuga.config` is imported is no longer seen. Set it before startup.
- **Reasoning effort.** RITS now sends `llm.thinking.effort` as `reasoning_effort`. As before, it sends it even when `llm.thinking.enabled` is `false`.
- **Final-answer instructions.** `final_answer.instructions_file` is a path to an `answer.md` file. It is empty by default, which means no file. The empty packaged `configurations/instructions/default/answer.md` is gone. The path resolves against the cuga package and must stay inside it.
- **Server TLS.** `server.ssl_keyfile = "env://SSL_KEYFILE"` and `server.ssl_certfile = "env://SSL_CERTFILE"` replace `auth.ssl_keyfile` and `auth.ssl_certfile`. The `SSL_KEYFILE` and `SSL_CERTFILE` env vars still work. HTTPS is used only when both are set.
- **Reflection.** `reflection.verify_timeout = 60` is now declared. It was read before, but only named in a comment.
- **Hardcoded knobs.** E2B cleanup on create is always on with frequency 0. The code executor keeps all variables. The suspect-args warning and the blocked-claim retry are always on. The demo server waits for 420 startup retries. The graph visualization dev script uses port 8080.

## Data migration

- Schema change: none. No table, column, index, stored value format or data location changes. Only settings names change.
- Existing rows after upgrade: unchanged. Per-agent settings saved in Manage keep their flat names under `advanced_features` (`enable_todos`, `reflection_enabled`/`reflection`, `enable_filesystem_tools`, `shortlisting_tool_threshold`, `cuga_lite_max_steps`/`max_steps`, `enable_shell_tool`) and still apply; only the fallback to the global setting uses the new key. A stored `enable_shell_tool = true` means `execution.shell_backend = "sandbox"` in the tools list (`/api/tools/list`) and the router; agent runs do not read the stored flag (as before). Policy storage (`policy.collection_name`, `policy.policy_db_path`) is unchanged.
- Upgrade path: none needed, because no schema changes. One manual step for encrypted secrets: a deployment that set `secrets.db_encryption_key_env` to a name other than `CUGA_SECRET_KEY` must set `secrets.db_encryption_key = "env://THAT_NAME"`, and enter again the secrets that were encrypted with the other key.
- Old and new version on the same database: works. Neither version changes the schema or the stored agent config keys.
- Downgrade: the previous release still starts on the same database. Its settings files must use the old names again.
- Data loss: none for stored data. Only for a deployment with a non-default `db_encryption_key_env`: the secrets encrypted with the other of its two keys (usually OAuth app secrets) cannot be decrypted and must be entered again. The #1288 development plan (section 4.3) names this case; the reviewer confirms it.
- Tested: `tests/unit/server/test_stored_agent_feature_flags.py` (`test_stored_per_agent_keys_still_apply`). It loads an agent config saved with the per-agent keys of the release before this change, checks that the flags still apply, and checks that without them the new global keys apply.

## Removed settings keys

Set the new key in `settings.local.toml`, or with its `DYNACONF_*` env var (for example `cuga_lite.max_steps` is `DYNACONF_CUGA_LITE__MAX_STEPS`).

### Dead settings and hardcoded knobs

| Old key | Use instead |
|---|---|
| `page_understanding.demo_nocodeui_pu` | nothing; the setting is gone |
| `advanced_features.web_arena_eval` | nothing; the setting is gone |
| `advanced_features.e2b_cleanup_on_create` | nothing; hardcoded to true |
| `advanced_features.e2b_cleanup_frequency` | nothing; hardcoded to 0 |
| `advanced_features.code_executor_keep_last_n` | nothing; hardcoded to -1 (keep all) |
| `advanced_features.cuga_lite_warn_suspect_args` | nothing; hardcoded to true |
| `advanced_features.cuga_lite_blocked_claim_retry` | nothing; hardcoded to true |
| `supervisor.agent_approval` | nothing; the setting is gone |
| `secrets.vault_write_enabled` | nothing; the setting is gone |
| `server_ports.demo_server_startup_max_retries` | nothing; hardcoded to 420 (the TOML value) |
| `server_ports.mcp_server` | nothing; the setting is gone |
| `server_ports.graph_visualization` | nothing; hardcoded to 8080 in the dev script |
| `a2a.auto_approve` | nothing; the setting is gone |

### Agent loop: `[cuga_lite]` and `[cuga_lite.bind_tools]`

| Old key | Use instead |
|---|---|
| `advanced_features.cuga_lite_enable_few_shots` | `cuga_lite.few_shots` |
| `advanced_features.cuga_lite_max_steps` | `cuga_lite.max_steps` |
| `advanced_features.cuga_lite_find_tools_compact` | `cuga_lite.find_tools_compact` |
| `advanced_features.cuga_lite_execution_mode` | `cuga_lite.execution_mode` |
| `advanced_features.cuga_lite_step_discipline` | `cuga_lite.step_discipline` |
| `advanced_features.cuga_lite_fc_prompt_fragments` | `cuga_lite.fc_prompt_fragments` |
| `advanced_features.cuga_lite_nl_auto_continue` | `cuga_lite.nl_auto_continue` |
| `advanced_features.force_autonomous_mode` | `cuga_lite.force_autonomous_mode` |
| `advanced_features.cuga_lite_bind_tools_mode` | `cuga_lite.bind_tools.mode` |
| `advanced_features.cuga_lite_bind_tools_apps` | `cuga_lite.bind_tools.apps` |
| `advanced_features.cuga_lite_bind_tools_tool_names` | `cuga_lite.bind_tools.tool_names` |
| `advanced_features.cuga_lite_bind_tools_include_find_tools` | `cuga_lite.bind_tools.include_find_tools` |
| `advanced_features.cuga_lite_bind_tools_max_count` | `cuga_lite.bind_tools.max_count` |
| `advanced_features.cuga_lite_bind_tools_pad_to_cap` | `cuga_lite.bind_tools.pad_to_cap` |

### Tool-call budgets and guards: `[tool_calls]`

| Old key | Use instead |
|---|---|
| `advanced_features.tool_call_timeout` | `tool_calls.timeout` |
| `advanced_features.max_tool_calls_per_run` | `tool_calls.max_per_run` |
| `advanced_features.max_tool_calls_per_block` | `tool_calls.max_per_block` |
| `advanced_features.max_tool_calls_per_thread` | `tool_calls.max_per_thread` |
| `advanced_features.rejected_call_escalate_after` | `tool_calls.rejected_escalate_after` |
| `advanced_features.rejected_call_block_after` | `tool_calls.rejected_block_after` |
| `advanced_features.pagination_audit_enabled` | `tool_calls.pagination_audit` |

### Reflection and VERIFY: `[reflection]`

| Old key | Use instead |
|---|---|
| `advanced_features.reflection_enabled` | `reflection.enabled` |
| `advanced_features.pre_execute_verify_enabled` | `reflection.verify` |
| `advanced_features.reflection_context_fraction` | `reflection.context_fraction` |
| `advanced_features.pre_execute_verify_context_fraction` | `reflection.verify_context_fraction` |
| `advanced_features.pre_execute_verify_timeout` | `reflection.verify_timeout` |

### Benchmarks: `[evaluation]`

| Old key | Use instead |
|---|---|
| `advanced_features.benchmark` | `evaluation.benchmark` |
| `advanced_features.appworld_final_answer_plain` | `evaluation.appworld_final_answer_plain` |

### Browser, workspace folder and LiteLLM cost map

| Old key | Use instead |
|---|---|
| `demo_mode.start_url` | `browser.start_url` |
| `advanced_features.use_vision` | `browser.use_vision` |
| `advanced_features.use_extension` | `browser.use_extension` |
| `policy.cuga_folder` | `workspace.cuga_folder` |
| `observability.litellm_local_model_cost_map` | `llm.litellm_local_model_cost_map` |

### Sandbox choice: `execution.sandbox`

| Old key | Use instead |
|---|---|
| `advanced_features.sandbox_mode` | `execution.sandbox` (same value) |
| `advanced_features.e2b_sandbox` | `execution.python_backend = "e2b"` (true) or nothing (false) |
| `advanced_features.opensandbox_sandbox` | nothing; `execution.sandbox = "opensandbox"` picks OpenSandbox |

### Sandbox backends: `[execution]`, `[execution.execd]`, `[execution.e2b]`, `[execution.opensandbox]`

| Old key | Use instead |
|---|---|
| `advanced_features.execd_url` | `execution.execd.url` |
| `advanced_features.execd_api_key` | `execution.execd.api_key` |
| `advanced_features.sandbox_secret_dir` | `execution.execd.secret_dir` |
| `advanced_features.execd_verify_ssl` | `execution.execd.verify_ssl` |
| `advanced_features.execd_package_index` | `execution.execd.package_index` |
| `advanced_features.sandbox_callback_url` | `execution.execd.callback_url` |
| `advanced_features.execd_execution_timeout` | `execution.execd.execution_timeout` |
| `advanced_features.e2b_sandbox_mode` | `execution.e2b.lifecycle` |
| `advanced_features.e2b_sandbox_idle_ttl` | `execution.e2b.idle_ttl` |
| `advanced_features.e2b_sandbox_max_age` | `execution.e2b.max_age` |
| `advanced_features.e2b_sandbox_ttl_buffer` | `execution.e2b.ttl_buffer` |
| `advanced_features.sandbox_execution_timeout` | `execution.sandbox_timeout` |
| `skills.opensandbox_image` | `execution.opensandbox.image` |
| `skills.opensandbox_entrypoint` | `execution.opensandbox.entrypoint` |
| `skills.opensandbox_python_version` | `execution.opensandbox.python_version` |
| `skills.opensandbox_domain` | `execution.opensandbox.domain` |
| `skills.opensandbox_timeout_seconds` | `execution.opensandbox.timeout_seconds` |

### Shell tools: `execution.shell_backend`

| Old key | Use instead |
|---|---|
| `advanced_features.enable_shell_tool` | `execution.shell_backend = "sandbox"` (true) or `"none"` (false) |

### Secrets: `secrets.mode` and env references

| Old key | Use instead |
|---|---|
| `secrets.force_env` | `secrets.mode = "env"` (true); `secrets.mode = "local"`, or your old mode (false) |
| `secrets.db_encryption_key_env` | `secrets.db_encryption_key` (`env://NAME`) |
| `secrets.vault_token_env` | `secrets.vault_token` (`env://NAME`) |

### Tracing: `observability.tracing`

| Old key | Use instead |
|---|---|
| `advanced_features.langfuse_tracing` | `observability.tracing = "langfuse"` |
| `observability.openlit` | `observability.tracing = "openlit"` |

### Reasoning effort, final-answer instructions, server TLS and other fixes

| Old key | Use instead |
|---|---|
| `llm.reasoning_effort` | `llm.thinking.effort` (same value) |
| `final_answer.instruction_set` | `final_answer.instructions_file = "<instructions_base_path>/<instruction_set>/answer.md"` |
| `final_answer.instructions_base_path` | `final_answer.instructions_file = "<instructions_base_path>/<instruction_set>/answer.md"` |
| `auth.ssl_keyfile` | `server.ssl_keyfile` |
| `auth.ssl_certfile` | `server.ssl_certfile` |
| `advanced_features.local_sandbox` | `features.local_sandbox` (the old key was declared but nothing read it) |

## Removed env var names

These env vars are not read. Setting one logs a warning. Most were removed in an earlier release. This release changes the replacement for `REASONING_EFFORT`, `CUGA_FOLDER`, `INSTRUCTIONS_INSTRUCTION_SET`, `INSTRUCTIONS_BASE_PATH`, `CUGA_POLICIES_CONTENT`, `CUGA_LOAD_POLICIES` and the `INSTRUCTIONS_<SECTION>__INSTRUCTIONS` pattern.

### Env vars that moved to a setting

Set the setting in `settings.local.toml`, or with the `DYNACONF_*` env var shown.

| Old env var | Setting | `DYNACONF_*` env var |
|---|---|---|
| `AGENT_SETTING_CONFIG` | `llm.model_file` | `DYNACONF_LLM__MODEL_FILE` |
| `MODEL_NAME` | `llm.model_name` | `DYNACONF_LLM__MODEL_NAME` |
| `REASONING_EFFORT` | `llm.thinking.effort` | `DYNACONF_LLM__THINKING__EFFORT` |
| `CUGA_LLM_HTTP_TIMEOUT` | `connections.llm_http_timeout` | `DYNACONF_CONNECTIONS__LLM_HTTP_TIMEOUT` |
| `LLM_HTTP_TIMEOUT` | `connections.llm_http_timeout` | `DYNACONF_CONNECTIONS__LLM_HTTP_TIMEOUT` |
| `STORAGE_EMBEDDING_PROVIDER` | `storage.embedding.provider` | `DYNACONF_STORAGE__EMBEDDING__PROVIDER` |
| `POLICY_EMBEDDING_PROVIDER` | `storage.embedding.provider` | `DYNACONF_STORAGE__EMBEDDING__PROVIDER` |
| `STORAGE_EMBEDDING_MODEL` | `storage.embedding.model` | `DYNACONF_STORAGE__EMBEDDING__MODEL` |
| `POLICY_EMBEDDING_MODEL` | `storage.embedding.model` | `DYNACONF_STORAGE__EMBEDDING__MODEL` |
| `CUGA_MAX_INGEST_WORKERS` | `knowledge.engine.max_ingest_workers` | `DYNACONF_KNOWLEDGE__ENGINE__MAX_INGEST_WORKERS` |
| `CUGA_KNOWLEDGE_PORT` | `knowledge.mcp.port` | `DYNACONF_KNOWLEDGE__MCP__PORT` |
| `CUGA_HOST` | `server.host` | `DYNACONF_SERVER__HOST` |
| `CUGA_FOLDER` | `workspace.cuga_folder` | `DYNACONF_WORKSPACE__CUGA_FOLDER` |
| `USE_LEGACY_EXECUTION` | `advanced_features.use_legacy_execution` | `DYNACONF_ADVANCED_FEATURES__USE_LEGACY_EXECUTION` |
| `CUGA_EVOLVE_INHERIT_LLM` | `evolve.inherit_llm` | `DYNACONF_EVOLVE__INHERIT_LLM` |
| `CUGA_EVENTS_ENABLED` | `events.enabled` | `DYNACONF_EVENTS__ENABLED` |
| `CUGA_SUPERVISOR_ROSTER` | `supervisor.roster_path` | `DYNACONF_SUPERVISOR__ROSTER_PATH` |
| `INSTRUCTIONS_INSTRUCTION_SET` | `final_answer.instructions_file` | `DYNACONF_FINAL_ANSWER__INSTRUCTIONS_FILE` |
| `INSTRUCTIONS_BASE_PATH` | `final_answer.instructions_file` | `DYNACONF_FINAL_ANSWER__INSTRUCTIONS_FILE` |

### Other removed env vars

| Old env var | Use instead |
|---|---|
| `POLICY_EMBEDDING_API_KEY` | `STORAGE_EMBEDDING_API_KEY` |
| `POLICY_EMBEDDING_BASE_URL` | `STORAGE_EMBEDDING_BASE_URL` |
| `CUGA_THREAD_WORKSPACE_SEED` | `CUGA_INTERNAL_THREAD_WORKSPACE_SEED` |
| `CUGA_KNOWLEDGE_TRANSPORT` | `--transport` on the knowledge MCP server |
| `DOCSEARCH_LARGE_PAGE_CHARS` | `--large-page-chars` on the docs MCP server |
| `DOCSEARCH_TIMEOUT` | `--timeout` on the docs MCP server |
| `CUGA_POLICIES_CONTENT` | the policies folder (`.cuga`, `workspace.cuga_folder`) |
| `CUGA_LOAD_POLICIES` | the policies folder (`.cuga`, `workspace.cuga_folder`) with `policy.auto_load_policies` |
| `CUGA_MANAGER_MODE` | `cuga start manager`, which sets manager mode itself |
| `CUGA_AGENT_NAME` | nothing; the agent name is no longer used |
| `CUGA_AGENT_DESCRIPTION` | nothing; the agent description is no longer used |
| `INSTRUCTIONS_<SECTION>__INSTRUCTIONS` (any section, for example `INSTRUCTIONS_ANSWER__INSTRUCTIONS`) | `final_answer.instructions_file` (a path to an `answer.md`), or `final_answer.instructions` (`DYNACONF_FINAL_ANSWER__INSTRUCTIONS`) |

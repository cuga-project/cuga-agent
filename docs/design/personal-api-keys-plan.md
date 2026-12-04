# Personal API keys for MCP gateway tools — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Users save their own API keys in Vault, bind each key to an MCP gateway server, and CUGA sends the key as `X-Upstream-Authorization` only on calls to that server for that user.

**Architecture:** Values in Vault under `<cluster>/<tenant>/users/<user-segment>/keys/<key-id>`; key metadata and bindings in two new tenant-level tables. The registry tells the agent when a call needs a personal key (401 `personal_key_required`); the agent process, which knows the user, reads the key and retries; the registry adds the header in a per-call transport only for the bound Forge server.

**Tech Stack:** Python 3.12, FastAPI, hvac, asyncpg/SQLite store (`cuga.backend.storage`), FastMCP `StreamableHttpTransport`, React + IBM Carbon (webpack), pytest.

**Spec:** `docs/design/personal-api-keys.md` (read it first; section numbers below refer to it).

**Follow-up:** personal keys in any header (`header_name`) and the Forge registration rule are in `docs/design/personal-api-keys-header-plan.md`. Where the two plans differ on headers, that plan wins.

## Global Constraints

- Feature flag `secrets.personal_keys_enabled` defaults to `false`; with it off, no route, table, header or behavior changes (spec §4, §7.6).
- Settings: `personal_keys_vault_base = ""`, `personal_keys_cache_seconds = 60`, `personal_keys_owner_claim = "sub"`.
- Owner id never comes from a request; only from the validated token claim named by `personal_keys_owner_claim`.
- User segment: `"u_" + sha256(owner_id).hexdigest()[:32]`. Key id: server-made `uuid4`. No path part comes from the client.
- Values never appear in responses, logs, traces, agent config, or the admin secrets list.
- Value max 8192 bytes; name regex `^[A-Za-z0-9._-]{1,64}$`; description max 256 characters.
- New tables have no `instance_id` column (the cleanup job must not delete them).
- Follow `AGENTS.md`: pytest markers on every test (`@pytest.mark.unit`), new tests under `tests/unit/`, lazy imports in `main.py`, no new dependencies, schema-change rules, Conventional Commits with `git commit -s`, no attribution lines.
- Frontend: follow `src/frontend_workspaces/AGENTS.md` (Carbon components, masked inputs, autocomplete off).

## Review Focus

1. A user with no binding calls a `personal` tool: the call must end with the "key required" result, not hang or loop (Task 4 test `test_personal_required_without_key_returns_key_required`).
2. A user-mode gateway tool that needs both the instance token and a personal key: both retries must happen in one call (Task 4 test `test_post_registry_call_handles_token_then_key`).
3. Two servers in one gateway instance: the header goes only to the bound one (Task 4 test `test_header_only_for_bound_server`).
4. A user passes another user's key id to update, delete, or bind: must get 404 (Task 2 test `test_cannot_touch_other_users_key`).
5. A client sends `X-Upstream-Authorization` or `personal_key` to the `/functions/call` proxy: both are dropped (Task 2 test `test_proxy_strips_personal_key`).

---

### Task 1: Settings, Vault key store, and tables

**Files:**
- Modify: `src/cuga/settings.toml` (`[secrets]` section), `src/cuga/config.py` (validators next to `secrets.vault_write_enabled`)
- Create: `src/cuga/backend/secrets/personal_keys.py`
- Create: `src/cuga/backend/storage/personal_keys_store.py`
- Test: `tests/unit/secrets/test_personal_keys.py`, `tests/unit/storage/test_personal_keys_store.py`

**Interfaces — Produces:**
- `personal_keys.enabled() -> bool` — flag on and `secrets.mode == "vault"`.
- `personal_keys.owner_id(user: UserInfo | None) -> str | None` — `user.sub` for claim `sub`, else `user.raw_claims.get(claim)`; `None` when missing or empty.
- `personal_keys.user_segment(owner_id: str) -> str`
- `personal_keys.tenant_base() -> str | None` — override, else `vault_secret_path` without its last `/` segment; `None` if fewer than 2 segments.
- `personal_keys.vault_key_path(owner_id: str, key_id: str) -> str` — raises `ValueError` if `key_id` is not a UUID or base is `None`.
- `class PersonalKeyVault` with `write(owner_id, key_id, value) -> None`, `read(owner_id, key_id) -> str | None` (cached `personal_keys_cache_seconds` per `(owner_id, key_id)`), `delete(owner_id, key_id) -> None` (`delete_metadata_and_all_versions`, clears cache). One module-level hvac client from `vault_backend._get_client()`, rebuilt once on `hvac.exceptions.Forbidden`. Mount from `secrets.vault_mount`.
- `personal_keys_store` (async, uses `get_storage()`, `_is_prod`, placeholder helpers like `secrets_store.py`):
  - `ensure_schema(store) -> None` creates `user_keys` and `user_key_targets` (spec §7.1)
  - `list_keys(tenant_id, owner) -> list[dict]` (`key_id, name, description, created_at, updated_at`)
  - `get_key(tenant_id, owner, key_id) -> dict | None`
  - `create_key(tenant_id, owner, key_id, name, description) -> None` (raises `KeyNameTaken`)
  - `update_key(tenant_id, owner, key_id, name: str | None, description: str | None) -> bool`
  - `delete_key(tenant_id, owner, key_id) -> bool` (also deletes its targets)
  - `list_targets(tenant_id, owner) -> list[dict]` (`gateway_instance_id, server, key_id`)
  - `bind_target(tenant_id, owner, gateway_instance_id, server, key_id) -> None` (upsert)
  - `unbind_target(tenant_id, owner, gateway_instance_id, server) -> bool`
  - `get_bound_key_id(tenant_id, owner, gateway_instance_id, server) -> str | None`

- [ ] **Step 1: Write failing tests**
  - `test_user_segment_is_hash_not_raw`: `user_segment("alice@x")` starts with `u_`, length 34, does not contain `alice`, stable across calls.
  - `test_tenant_base_drops_instance`: with `vault_secret_path="c1/t1/i1"` → `"c1/t1"`; with override `"x/y"` → `"x/y"`; with `"single"` → `None`.
  - `test_vault_key_path_rejects_non_uuid`: `vault_key_path("a", "../b")` raises `ValueError`; a uuid4 gives `"c1/t1/users/<seg>/keys/<uuid>"`.
  - `test_owner_id_uses_configured_claim`: claim `sub` → `user.sub`; claim `iam_id` → `raw_claims["iam_id"]`; missing → `None`.
  - `test_enabled_requires_flag_and_vault_mode`.
  - `test_vault_write_read_delete_paths` with a fake hvac client object recording `create_or_update_secret(path=..., secret={"value": v}, mount_point=...)`, `read_secret_version`, `delete_metadata_and_all_versions`; second `read` within TTL does not call the client. <!-- pragma: allowlist secret -->
  - Store (SQLite temp DB): `test_create_list_get_update_delete`, `test_name_unique_per_owner` (same name for another owner is allowed), `test_delete_key_removes_targets`, `test_owner_isolation` (owner B lists nothing of A), `test_tables_have_no_instance_id_column`, `test_ensure_schema_on_existing_db` (DB with an unrelated old table → both tables created, old table untouched).
- [ ] **Step 2: Run** `uv run pytest tests/unit/secrets/test_personal_keys.py tests/unit/storage/test_personal_keys_store.py -q` → FAIL (module missing).
- [ ] **Step 3: Implement** settings, validators, `personal_keys.py`, `personal_keys_store.py`.
- [ ] **Step 4: Run** same command → PASS.
- [ ] **Step 5: Commit** `feat(secrets): add personal key store in Vault with tenant tables`

### Task 2: API routes, auth config flag, proxy stripping

**Files:**
- Create: `src/cuga/backend/server/personal_keys_routes.py` (router prefix `/api/me`, every route `Depends(require_chat_access)`)
- Modify: `src/cuga/backend/server/main.py` — include the router (lazy import pattern used for other routers); `/api/auth/config` (line ~2864) adds `"personal_keys_enabled": personal_keys.enabled()`; `/functions/call` proxy (~5617-5660) drops request headers `x-upstream-authorization`, and body fields `personal_key`, `personal_key_absent`.
- Modify: `src/cuga/backend/secrets/personal_keys.py` — add `async def available_targets() -> list[dict]`.
- Test: `tests/unit/server/test_personal_keys_routes.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: HTTP API in spec §7.4. Response item for keys: `{id, name, description, created_at, updated_at, targets: [{gateway_instance_id, server}]}`. `GET /api/me/key-targets` item: `{gateway_instance_id, gateway_host, server, credential, agents: [agent_id], key_id: str | null}`. Errors: 404 when feature off or key not owned; 409 name taken; 422 validation; 503 Vault write failed (message without value).
- `available_targets()` reads the published config of every agent of this instance (via `config_store`) and returns one entry per `(gateway_instance_id, server)` whose `credential` is `personal` or `personal_or_shared` (uses Task 3's `mcp_gateway.gateway_servers`).

- [ ] **Step 1: Write failing tests** (override `require_chat_access` to return `UserInfo(sub="alice")` / `"bob"`; fake `PersonalKeyVault`):
  - `test_routes_404_when_disabled`
  - `test_create_then_list_never_returns_value` (value string absent from every response body)
  - `test_value_too_long_rejected` (8193 bytes → 422), `test_bad_name_rejected` (`"a/b"` → 422)
  - `test_cannot_touch_other_users_key` (bob's PUT, DELETE, bind with alice's key id → 404)
  - `test_delete_removes_vault_entry_and_targets`
  - `test_bind_and_unbind_target`
  - `test_vault_failure_returns_503_without_value`
  - `test_auth_config_reports_flag`
  - `test_proxy_strips_personal_key` (call the proxy with header `X-Upstream-Authorization` and body `personal_key`; the forwarded request has neither)
- [ ] **Step 2: Run** `uv run pytest tests/unit/server/test_personal_keys_routes.py -q` → FAIL.
- [ ] **Step 3: Implement.** Create order: Vault write first, then DB row; if the DB insert fails, delete the Vault entry. Delete order: DB rows, then Vault.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(server): add /api/me/keys routes for personal API keys`

### Task 3: Gateway config fields and server resolution

**Files:**
- Modify: `src/cuga/backend/tools_env/registry/config/config_loader.py` (`_gateway_block`, ~214-243)
- Modify: `src/cuga/backend/tools_env/registry/mcp_gateway.py` (`stored_tools`, ~148-166; new helpers)
- Test: `tests/unit/tools_env/test_gateway_personal_config.py`

**Interfaces — Produces (in `mcp_gateway.py`):**
- `_gateway_block` keeps `tools[].server: str` and `servers: [{name: str, credential: "gateway"|"personal"|"personal_or_shared", shared_ref: str | None, header_format: "bearer"|"raw"}]`. Unknown `credential` → `"gateway"`; unknown `header_format` → `"bearer"`; `shared_ref` kept only for `personal_or_shared`.
- `stored_tools(...)` keeps `server`.
- `gateway_servers(gateway: dict | None) -> list[dict]` — normalized `servers`.
- `forge_server_for_tool(gateway: dict | None, tool_name: str) -> str | None` — the stored tool's `server` if present; else the longest `servers[].name` such that `tool_name` starts with `name + sep` for `sep` in `("-", "_", ".")`.
- `personal_key_need(config: ServiceConfig | None, tool_name: str) -> dict | None` — `{gateway_instance_id, server, credential, shared_ref, header_format}` when the tool's server has a personal credential, else `None`.
- `upstream_auth_value(header_format: str, value: str) -> str` — `"Bearer " + value` or `value`.
- `CALL_UPSTREAM_AUTH: ContextVar[tuple[str, str, str] | None]` — `(gateway_instance_id, server, header_value)`. <!-- pragma: allowlist secret -->

- [ ] **Step 1: Write failing tests**: `test_gateway_block_keeps_server_fields`, `test_gateway_block_defaults_unknown_values`, `test_stored_tools_keep_server`, `test_forge_server_longest_prefix` (`servers` `git`, `github`; tool `github-create_issue` → `github`), `test_forge_server_prefers_stored_field`, `test_personal_key_need_none_for_gateway_credential`, `test_upstream_auth_value_formats`.
- [ ] **Step 2: Run** `uv run pytest tests/unit/tools_env/test_gateway_personal_config.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; also `uv run pytest tests/unit -q -k "gateway"` → no new failures.
- [ ] **Step 5: Commit** `feat(gateway): keep per-server credential mode and tool server in config`

### Task 4: Runtime — registry, transport, agent retry

**Files:**
- Modify: `src/cuga/backend/tools_env/registry/registry/api_registry_server.py` (`FunctionCallRequest` ~44; `/functions/call` handler ~401-432)
- Modify: `src/cuga/backend/tools_env/registry/mcp_manager/mcp_manager.py` (`_call_transport` ~1189 gains `tool_name: str`; callers pass the original Forge tool name)
- Modify: `src/cuga/backend/tools_env/registry/utils/api_utils.py` (`post_registry_call` ~109-136)
- Modify: `src/cuga/backend/secrets/personal_keys.py` (ContextVar and resolver)
- Modify: `src/cuga/backend/server/main.py` (`event_stream`, next to `set_provider(gateway_tokens)` ~2016)
- Test: `tests/unit/tools_env/test_personal_key_runtime.py`

**Interfaces:**
- Consumes: Tasks 1 and 3.
- Produces:
  - `FunctionCallRequest.personal_key: Optional[str] = Field(default=None, exclude=True, repr=False)` and `personal_key_absent: bool = False`.
  - Registry 401 body: `{"error": "personal_key_required", "gateway_instance_id": str, "server": str, "message": "This tool needs your personal key for {server}."}`.
  - Key-required tool result (status 200, same shape as other short-circuit tool errors in the handler) with text: `"This tool needs your personal key for {server}. Add it in My keys and try again."`
  - `personal_keys.CURRENT_OWNER: ContextVar[str | None]`, `personal_keys.set_current_owner(owner: str | None) -> Token`.
  - `async personal_keys.resolve_for_call(gateway_instance_id: str, server: str) -> str | None` — current owner + tenant → bound key id → Vault value; `None` if disabled, no owner, no binding, or no value.
- Behavior:
  - Registry: after the existing user-token check, `need = personal_key_need(config, function_name)`. If `need` and no `personal_key` and not `personal_key_absent` → 401 body above. With `personal_key` → set `CALL_UPSTREAM_AUTH` to `(id, server, upstream_auth_value(fmt, key))`. With `personal_key_absent`: `personal_or_shared` → resolve `shared_ref` with `resolve_secret(ref, agent_id=config.secret_agent_id)` and set it the same way; `personal` → key-required tool result. Reset the ContextVar in `finally`.
  - `_call_transport(server_name, tool_name)`: when `CALL_UPSTREAM_AUTH` is set and its instance equals the config's gateway instance and its server equals `forge_server_for_tool(config.gateway, tool_name)`, return a new `StreamableHttpTransport` for this call with the existing auth (user token header for `run_as: user`, `auth=mcp_gateway.auth_for(...)` for `run_as: service`) plus header `X-Upstream-Authorization`. Otherwise unchanged behavior.
  - `post_registry_call`: up to 3 attempts. After each 401, apply `gateway_tokens.retry_headers` (existing) or, for `personal_key_required`, call `resolve_for_call` and add `personal_key` or `personal_key_absent: True` to the payload. Stop when a response needs nothing new. Never log the payload.
  - `event_stream`: `set_current_owner(personal_keys.owner_id(user))` next to `set_provider`.
  - `resolve_for_call` logs one info line per use with the key id, gateway instance id and server, never the value (spec §8).

- [ ] **Step 1: Write failing tests**
  - `test_registry_asks_for_personal_key` (401 body fields exact)
  - `test_personal_required_without_key_returns_key_required` (`personal_key_absent` → 200 with the exact text)
  - `test_personal_or_shared_uses_shared_ref` (fake resolver returns `"shared"`; header value `"Bearer shared"`)
  - `test_header_only_for_bound_server` (bound `github`; call tool on `jira` in same instance → transport without the header; call on `github` → header present)
  - `test_transport_unchanged_without_binding`
  - `test_post_registry_call_retries_with_key` (fake session: 401 personal_key_required, then 200; second payload has `personal_key`)
  - `test_post_registry_call_handles_token_then_key` (401 gateway token → 401 personal key → 200, three posts)
  - `test_post_registry_call_sends_absent_when_no_binding`
  - `test_request_repr_hides_personal_key` (`"secret-val" not in repr(req)` and not in `req.model_dump()`)
- [ ] **Step 2: Run** `uv run pytest tests/unit/tools_env/test_personal_key_runtime.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS; then `uv run pytest tests/unit -q -x -k "registry or gateway or mcp"` → no new failures.
- [ ] **Step 5: Commit** `feat(registry): send personal keys to the bound gateway server per call`

### Task 5: Frontend — My keys

**Files:**
- Create: `src/frontend_workspaces/frontend/src/MyKeysModal.tsx`, `src/frontend_workspaces/frontend/src/types/personalKeys.ts`
- Modify: `src/frontend_workspaces/frontend/src/api.ts` (next to the secrets functions ~564-605), `src/frontend_workspaces/frontend/src/CugaHeader.tsx` (user panel ~286-340), `src/frontend_workspaces/frontend/src/AuthContext.tsx` (read `personal_keys_enabled` from `/api/auth/config`)

**Interfaces:**
- Consumes: Task 2 API.
- Produces: `api.getMyKeys()`, `api.createMyKey({name, value, description?, targets?})`, `api.updateMyKey(id, {name?, value?, description?})`, `api.deleteMyKey(id)`, `api.getMyKeyTargets()`, `api.bindMyKeyTarget({gateway_instance_id, server, key_id})`, `api.unbindMyKeyTarget({gateway_instance_id, server})`. Component `<MyKeysModal open onClose initialTarget?: {gateway_instance_id, server} />`. Context field `personalKeysEnabled: boolean`.
- UI per spec §7.3: table (Name, Used for, Updated), Add key form (name, masked value with `autoComplete="off"`, description, target multi-select from `getMyKeyTargets()` showing `server · gateway host`), Edit (replace value is optional), Delete with confirm. Header menu item "My keys" for every signed-in user when `personalKeysEnabled`.

- [ ] **Step 1:** Implement types and API functions; run `pnpm -C src/frontend_workspaces/frontend exec tsc --noEmit` → no new errors.
- [ ] **Step 2:** Implement `MyKeysModal` and the header item; run the same type check → PASS.
- [ ] **Step 3: Commit** `feat(frontend): add My keys dialog for personal API keys`

### Task 6: Frontend — gateway credential choice and chat Tools status

**Files:**
- Modify: `src/frontend_workspaces/frontend/src/types/tools.ts` (`GatewayToolDef` ~25-29 gets `server?: string`; new `GatewayServerCredential` type), `src/frontend_workspaces/frontend/src/AddToolModal.tsx` (gateway section ~816-832 and save ~323-334), `src/frontend_workspaces/frontend/src/ManagePage.tsx` (gateway normalizer ~685-692), `src/frontend_workspaces/frontend/src/ChatLanding.tsx` (Tools tab ~1817-1860)

**Interfaces:**
- Consumes: Task 3 config shape, Task 5 `MyKeysModal` and API.
- Produces: saved gateway entries carry `tools[].server` (the discovery group name) and `servers[]`; per-group "Credential" select with the three options from spec §7.2 and a saved-secret picker for `personal_or_shared`; the Tools tab shows, for each target from `getMyKeyTargets()` used by the current agent, "Your key: <name>" with Change, or "Needs your key" with "Choose key" and "Add new", both opening `MyKeysModal` with `initialTarget`.

- [ ] **Step 1:** Types and normalizer keep the new fields; type check → PASS.
- [ ] **Step 2:** AddToolModal credential select and save; type check → PASS.
- [ ] **Step 3:** ChatLanding Tools tab status; type check → PASS.
- [ ] **Step 4: Commit** `feat(frontend): choose personal key mode per gateway server and show key status in chat`

### Task 7: Build, lint, full check

- [ ] **Step 1:** `uv run ruff check src tests && uv run ruff format --check src tests` → clean (fix and re-run if not).
- [ ] **Step 2:** `uv run pytest tests/unit -q` → no failures that also fail on `main` (compare with a run on `main` if any fail).
- [ ] **Step 3:** `bash scripts/frontend_build.sh` → bundle written to `src/cuga/frontend/dist`.
- [ ] **Step 4:** `git status` shows only intended files; `git diff --cached | grep -iE "ghp_|vault_token|password|BEGIN .*PRIVATE"` → no output.
- [ ] **Step 5: Commit** `build(frontend): rebuild bundle with personal keys UI`

# Personal keys in any header, and no token leak to "none" servers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A user's personal key can reach an MCP server in `Authorization`, `X-API-Key` or a custom header, and Forge never forwards the caller's own gateway token to a server registered with auth type "none".

**Architecture:** CUGA keeps sending `Authorization` keys as `X-Upstream-Authorization` (Forge renames it). For any other header, CUGA sends the header under its own name on the call to the bound server only, and Forge forwards it because the header is in Forge's passthrough list. A Forge patch in `mcpgw-service` stops the default forwarding of the caller's `Authorization` to "none" servers; the mcpgw-operator turns header passthrough on with `X-API-Key` as the default.

**Tech Stack:** Python 3.12 (CUGA backend, Forge), React + Carbon (CUGA UI), Go (mcpgw-operator), pytest, `go test`.

**Spec:** `docs/design/personal-api-keys.md` (§7.7 changes in Task 5). Decisions from the 2026-12-04/05 thread with Jun: `PASSTHROUGH_HEADERS_SOURCE=env`, `DEFAULT_PASSTHROUGH_HEADERS=["X-API-Key"]`, custom headers per server in Forge's "Passthrough Headers" field.

## Global Constraints

- Repos and bases: `cuga-project/cuga-agent` branch `feat/personal-api-keys` (worktree `~/dev/cuga-agent-personal-keys`); `Sovereign-Core/mcpgw-service` (patch queue on Forge `v1.0.11`, sha `077071bbb43599dd5ab9372ebdbb9a8e686a9816`); `Sovereign-Core/mcpgw-operator` `main`. Fetch the latest `main` of both mcpgw repos first (VPN); the local clones are from 2026-10-11/12.
- Exact names: header `X-Upstream-Authorization`; default header `Authorization`; preset `X-API-Key`; Forge env `ENABLE_HEADER_PASSTHROUGH`, `PASSTHROUGH_HEADERS_SOURCE`, `DEFAULT_PASSTHROUGH_HEADERS`, `ENABLE_OVERWRITE_BASE_HEADERS`; new Forge setting `FORWARD_CLIENT_AUTHORIZATION_TO_NO_AUTH_SERVERS` (field `forward_client_authorization_to_no_auth_servers`, default `False`).
- A key value is never logged, returned or put in an error. Header values still pass `valid_header_value`.
- A key goes only to the Forge server it is bound to, in the bound instance (unchanged rule).
- Commits: Conventional Commits, `git commit -s`, no attribution lines, no secrets. Push to the open mcpgw PR branches without asking; ask before pushing `feat/personal-api-keys` and before posting anything upstream.
- Comments and docs in plain, simple English (house style of these repos).

## Review Focus

1. Header names in any case (`authorization`, `x-api-key`): `Authorization` in any case always goes as `X-Upstream-Authorization`; other names keep the configured spelling. Tests in Task 3.
2. Saved configs without `header_name`: behave exactly as today (`Authorization`). Test in Task 3.
3. A bad or blocked header name in a config file (not from the UI): no key is sent, a warning names the server but not the value. Test in Task 3.
4. A custom-header key never reaches another server of the same instance. Test in Task 3.
5. Forge, "none" server, call carries only `X-API-Key`: upstream gets no `Authorization`. Test in Task 1.
6. Custom header missing from Forge's passthrough list: Forge drops it and the server answers 401. CUGA cannot detect this; UI hint (Task 4), docs (Task 5), live check (Task 6).

---

### Task 1: Forge patch (p) — no default forwarding of the caller's Authorization

**Repo:** `mcpgw-service`.

**Files:**
- Modify (in the `build/forge` work tree from `make source`): `mcpgateway/config.py` (new field next to `enable_header_passthrough`, ~line 3920), `mcpgateway/utils/passthrough_headers.py` (the `elif ... auth_type == "none"` branch in `get_passthrough_headers` ~line 263 and in `compute_passthrough_headers_cached` ~line 409)
- Test: `tests/unit/mcpgateway/utils/test_passthrough_headers_fixed.py`, `tests/unit/mcpgateway/utils/test_passthrough_headers.py`
- Then: `patches/0013-…patch`, `patches/series` (comment line "Sovereign patch (p). Upstream: not filed yet."), `README.md` patch table row (p), `VERSION` to `1.0.11-sov.2`

**Interfaces:**
- Produces: setting `forward_client_authorization_to_no_auth_servers: bool = False` (env `FORWARD_CLIENT_AUTHORIZATION_TO_NO_AUTH_SERVERS`). When false, the "none" branch adds nothing. An explicit `Authorization` in the server's or the global passthrough list still forwards it (needs `ENABLE_HEADER_PASSTHROUGH=true`).

- [ ] **Step 1: Write the failing tests** (in `test_passthrough_headers_fixed.py`, settings mocked as the neighbouring tests do)

```python
def test_cached_no_auth_gateway_does_not_forward_client_authorization_by_default(self, mock_settings):
    mock_settings.max_header_value_length = 4096
    mock_settings.enable_header_passthrough = False
    mock_settings.enable_overwrite_base_headers = False
    mock_settings.forward_client_authorization_to_no_auth_servers = False
    result = compute_passthrough_headers_cached(
        request_headers={"Authorization": "Bearer client", "X-API-Key": "k"},
        base_headers={}, allowed_headers=[], gateway_auth_type="none",
    )
    assert "Authorization" not in result

def test_cached_no_auth_gateway_forwards_authorization_when_listed(self, mock_settings):
    # enable_header_passthrough True, flag False, allowed_headers=["Authorization"]
    ...
    assert result["Authorization"] == "Bearer client"

def test_no_auth_gateway_does_not_forward_client_authorization_by_default(self, mock_settings):
    # same as the first test, for get_passthrough_headers with a gateway of auth_type "none"
    ...
    assert "Authorization" not in result
```

- [ ] **Step 2: Set the flag in the existing forwarding tests** — `test_cached_no_auth_gateway_passes_client_authorization`, `test_no_auth_gateway_passes_authorization_when_feature_disabled`, the two `..._sanitize_error_is_logged` and the two `..._sanitizes_to_empty_is_skipped` tests set `forward_client_authorization_to_no_auth_servers = True`.
- [ ] **Step 3: Run, expect the new tests to FAIL**: `make test PYTEST_ARGS="-k passthrough"` (or `cd build/forge && uv run pytest tests/unit/mcpgateway/utils/ -k passthrough`).
- [ ] **Step 4: Implement** — add the field; in both functions add `and settings.forward_client_authorization_to_no_auth_servers` to the "none" branch condition. Comment: the caller's `Authorization` is its gateway credential, so it is sent upstream only when an admin lists it.
- [ ] **Step 5: Run `make test`**, expect PASS (full queue, `uv.lock` unchanged).
- [ ] **Step 6: Commit in the work tree, then `make refresh`**, edit the `series` comment, README row (p) and `VERSION`; commit in `mcpgw-service`: `fix(passthrough): do not forward the caller's Authorization to servers with auth type none`.

---

### Task 2: mcpgw-operator — header passthrough on, X-API-Key by default

**Repo:** `mcpgw-operator`.

**Files:**
- Modify: `channels/packages/mcpgateway/1.0.0/manifest.yaml` (ConfigMap `mcpgw-forge-config`, after `SSRF_ALLOWED_NETWORKS`)
- Test: `internal/controller/manifest_test.go` (`TestManifestForgeSettings`)
- Modify: `README.md` (one paragraph under the Forge settings it documents)

**Interfaces:**
- Produces: ConfigMap keys `ENABLE_HEADER_PASSTHROUGH: "true"`, `PASSTHROUGH_HEADERS_SOURCE: "env"`, `DEFAULT_PASSTHROUGH_HEADERS: '["X-API-Key"]'`, `ENABLE_OVERWRITE_BASE_HEADERS: "false"`, `FORWARD_CLIENT_AUTHORIZATION_TO_NO_AUTH_SERVERS: "false"`.

- [ ] **Step 1: Add the 5 keys to the `want` map in `TestManifestForgeSettings`.**
- [ ] **Step 2: Run** `go test ./internal/controller/ -run TestManifestForgeSettings`, expect FAIL.
- [ ] **Step 3: Add the keys to the manifest** with a comment: `X-API-Key` passes to every server by default; an admin adds other headers per server in Forge's "Passthrough Headers" field (that list replaces the default for the server); a credential stored in Forge wins over a caller's header; the caller's `Authorization` is never forwarded to "none" servers unless listed (needs mcpgw-service `1.0.11-sov.2`; older images ignore the key).
- [ ] **Step 4: Run** `go test ./...`, expect PASS.
- [ ] **Step 5: Commit** `feat(forge): pass X-API-Key to MCP servers and never forward the caller's Authorization by default`.

---

### Task 3: CUGA backend — `header_name` per gateway server

**Repo:** `cuga-agent`, branch `feat/personal-api-keys`.

**Files:**
- Modify: `src/cuga/backend/tools_env/registry/mcp_gateway.py` (`normalize_servers`, `personal_key_need`, `CALL_UPSTREAM_AUTH`, new helpers)
- Modify: `src/cuga/backend/tools_env/registry/registry/api_registry_server.py` (`personal_key_decision`, lines ~418 and ~436)
- Modify: `src/cuga/backend/tools_env/registry/mcp_manager/mcp_manager.py` (`_upstream_auth`, `_call_transport`)
- Test: `tests/unit/tools_env/test_gateway_personal_config.py`, `tests/unit/tools_env/test_personal_key_runtime.py`

**Interfaces:**
- Produces in `mcp_gateway`:
  - `HEADER_AUTHORIZATION = "Authorization"`
  - `valid_header_name(name: Any) -> str | None` — RFC 7230 token, 1–64 chars, not in the blocked set `{"cookie", "set-cookie", "host", "content-type", "content-length", "connection", "transfer-encoding", "te", "trailer", "upgrade", "keep-alive", "proxy-authorization", "proxy-connection", "x-upstream-authorization", "mcp-session-id", "x-mcp-session-id", "mcp-protocol-version", "accept"}` (compared in lower case). Returns `"Authorization"` for any case of `authorization`, else the name as given.
  - `wire_header(header_name: str) -> str` — `UPSTREAM_AUTH_HEADER` for `Authorization`, else `header_name`.
  - `normalize_servers` entries gain `"header_name": str | None` (missing → `"Authorization"`; invalid → `None` plus a warning naming the server).
  - `personal_key_need` returns `None` when `header_name` is `None` (fail closed, a warning says the key is not sent), else adds `"header_name"`.
  - `CALL_UPSTREAM_AUTH: ContextVar[tuple[str, str, str, str] | None]` — `(instance_id, server, wire header, value)`. <!-- pragma: allowlist secret -->
- `MCPManager._upstream_auth(...) -> tuple[str, str] | None` — `(wire header, value)`; `_call_transport` puts that header on the per-call transport in both service and user mode.
- `upstream_auth_value(header_format, value)` keeps its behaviour and applies to any header.

- [ ] **Step 1: Write the failing config tests** (`test_gateway_personal_config.py`)

```python
@pytest.mark.parametrize("given, expected", [
    (None, "Authorization"), ("authorization", "Authorization"),
    ("X-API-Key", "X-API-Key"), ("x-api-key", "x-api-key"), ("X-Custom-Token", "X-Custom-Token"),
])
def test_header_name_is_kept_or_defaults(given, expected): ...  # normalize_servers([...])[0]["header_name"] == expected

@pytest.mark.parametrize("bad", ["", "Cookie", "X-Upstream-Authorization", "Bad Header", "a" * 65, 7])
def test_bad_header_name_sends_no_key(bad, caplog): ...
    # normalize → header_name None; personal_key_need(...) is None; warning names the server

def test_wire_header():
    assert mcp_gateway.wire_header("Authorization") == "X-Upstream-Authorization"
    assert mcp_gateway.wire_header("X-API-Key") == "X-API-Key"
```

- [ ] **Step 2: Write the failing runtime tests** (`test_personal_key_runtime.py`): extend `test_registry_sets_the_key_for_the_call_only` with a `header_name="X-API-Key", header_format="raw"` case expecting `CALL_UPSTREAM_AUTH == (INSTANCE, "github", "X-API-Key", "k")`; add `test_custom_header_only_for_bound_server` (service and user mode: `jira` transport has no `X-API-Key`, `github` transport has `X-API-Key: k` and no `X-Upstream-Authorization`); update existing 3-tuples to 4-tuples with `"X-Upstream-Authorization"`. <!-- pragma: allowlist secret -->
- [ ] **Step 3: Run** `uv run pytest tests/unit/tools_env/ -q`, expect the new tests to FAIL.
- [ ] **Step 4: Implement** the interfaces above.
- [ ] **Step 5: Run** `uv run pytest tests/unit/tools_env/ tests/unit -q -m unit`, expect PASS; run the repo's lint (`ruff`).
- [ ] **Step 6: Commit** `feat(gateway): send a personal key in Authorization, X-API-Key or a custom header`.

---

### Task 4: CUGA UI — choose the header

**Files:**
- Modify: `src/frontend_workspaces/frontend/src/types/tools.ts` (`GatewayServerCredential.header_name?: string`)
- Modify: `src/frontend_workspaces/frontend/src/AddToolModal.tsx` (the "Key is sent as" select ~line 630; the save mapping ~line 382; Save blocking next to `sharedRefMissing`)
- Rebuild: `src/cuga/frontend/dist` (the branch's existing bundle commit pattern)

**Interfaces:**
- Consumes: `header_name` from Task 3 (missing = `Authorization`).
- "Key is sent as" options: `Authorization: Bearer <key>` (`Authorization`, `bearer`), `Authorization: <key>` (`Authorization`, `raw`), `X-API-Key: <key>` (`X-API-Key`, `raw`), `Custom header` (shows a `TextInput` "Header name"; format `raw`). A saved name other than those maps to Custom with the name filled in. <!-- pragma: allowlist secret -->
- Client check mirrors `valid_header_name`; invalid name → `invalid` state, text "Use letters, digits and - only; some headers are not allowed", Save disabled.
- Helper text for `X-API-Key` and Custom: "The gateway sends this header only if it is in the server's Passthrough Headers in the gateway (X-API-Key is there by default)."

- [ ] **Step 1: Implement** types, select, text input, mapping and Save check.
- [ ] **Step 2: Run** the frontend typecheck and build (`pnpm -C src/frontend_workspaces/frontend build` or the workspace's script), expect PASS.
- [ ] **Step 3: Check in the browser** (local dev server): each option saves the expected `header_name`/`header_format`; reopening shows the saved choice; a blocked name disables Save.
- [ ] **Step 4: Rebuild the bundle and commit** `feat(ui): choose the header for a personal key`, then `build(frontend): rebuild bundle`.

---

### Task 5: Docs

**Files:**
- Modify: `docs/design/personal-api-keys.md` (§7.7 and the config field table)
- Modify: `docs/design/personal-api-keys-plan.md` (pointer to this plan)

- [ ] **Step 1: Update §7.7**: `header_name`; `Authorization` → `X-Upstream-Authorization` rename; other headers need Forge passthrough (`X-API-Key` by default from the operator; others per server); Forge 1.1.x blocks the rename for servers with a stored credential; register personal-key servers with **one-time auth**; a "none" server gets the caller's `Authorization` only with Forge patch (p) off or when listed.
- [ ] **Step 2: Commit** `docs: personal keys in any header and the Forge registration rule`.

---

### Task 6: Live check on cugaagent3 (after the cluster has memory again)

Not code. Needs: mcpgw-service image `1.0.11-sov.2` on the gateway, the operator change (or the same ConfigMap keys set by hand, with a before-state backup), CUGA image `ghcr.io/cuga-project/cuga:test-vault-3` pinned by digest.

- [ ] **Step 1:** add an `X-API-Key` mode to `notes/mcp-echo/server.py` (sov-core notes, not committed): 401 unless `X-API-Key` starts with `test-key-`; `whoami_key` also reports whether `Authorization` arrived and its last 4 characters only.
- [ ] **Step 2:** register `echo-c` (X-API-Key mode) in Forge with one-time auth; bind a personal key with "X-API-Key: <key>" in CUGA; the user types all key values. <!-- pragma: allowlist secret -->
- [ ] **Step 3:** from chat, call `whoami_key` on `echo-a` (Authorization) and `echo-c` (X-API-Key). Expected: each server sees only its own header with the right last 4; `echo-c` reports `authorization: none`.
- [ ] **Step 4:** register `echo-d` with auth type "none" and call it: expected `authorization: none` (patch (p) works).
- [ ] **Step 5:** roll back the hand-set ConfigMap keys if Task 2 is not deployed.

### After the plan (needs your OK to post)

- Upstream: issue and PR to IBM/mcp-context-forge with patch (p) (flag default open for discussion), then mark (p) "filed" in `patches/series` and README.
- Reply to Jun with the registration rule and the operator PR link.

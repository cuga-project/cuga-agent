# Personal API keys for MCP gateway tools — design

Status: draft for review, 2026-12-03. Branch `feat/personal-api-keys`, based on `main` 518aba079.

## 1. Intent

Sovereign Core 1.4 needs "personal keys": each user brings their own credential for an
upstream service (for example a GitHub personal access token), and the agent uses that
credential when it calls a tool for that user. The agreed direction (thread with Jun,
Chunlong and Bharath) is a passthrough token: CUGA stores the user's key in Vault and
sends it to the MCP gateway (Context Forge) on each tool call. Forge then sends it to the
upstream MCP server.

Today every secret in CUGA belongs to an agent and only ServiceOwner and ServiceAdmin can
manage secrets. This design adds a second, separate kind of secret that belongs to one
user.

## 2. Goals

1. Every signed-in user with a chat role (ServiceUser, ServiceAdmin, ServiceOwner) can add,
   update, delete and list their own keys, and can see only their own keys.
2. A key is stored once per user per workspace. One key can be used by many agents and
   by many CUGA pods of the same workspace.
3. The user assigns a key to a target. In this version a target is one MCP server in one
   MCP gateway instance. CUGA sends the key only to that target.
4. An admin marks, per MCP server in an agent's tool configuration, whether the server
   needs a personal key.
5. In chat, when a tool needs a key that the user has not set, the user can add or choose
   the key in place, without leaving the chat.
6. Agent-level secrets (LLM keys, service ID keys, tool secrets) keep working exactly as
   today, and stay admin-only.

## 3. Non-goals (this version)

- Personal keys for tools that are not MCP gateway tools (OpenAPI apps, direct MCP servers
  with header or bearer auth). The target model in section 6.2 leaves room for them.
- Per-user OAuth flows. Forge handles OAuth `authorization_code` servers itself.
- Isolation enforced by Vault (a Vault login per user). All CUGA pods share one Vault role;
  isolation is enforced by CUGA code, as for agent secrets today.
- The Forge Vault token backend (`OAUTH_TOKEN_BACKEND=vault`).
- Restricting a key to some agents only. A key bound to a target is used by every agent
  that calls that target for this user.
- Fixing unrelated gaps found during the research (section 12), including the Vault path
  escape for agent secret ids.
- Removing personal keys when a workspace is deleted or a user loses access. Nothing in
  CUGA removes them in this version; a broker deprovision hook is a follow-up.

## 4. Anti-goals (failure even if the feature "works")

- A user can see, use, or overwrite another user's key.
- An admin can list, read, or reassign a user's key through any CUGA API.
- A key is sent to any server other than its target, including other servers of the same
  gateway instance.
- A key value appears in agent configuration, draft or publish payloads, API responses,
  logs, traces, or the admin "Manage secrets" list.
- Behavior changes for deployments where the feature is off (the OpenShift path and local
  development must stay as they are).

## 5. Facts this design depends on

| Fact | Where it comes from |
|---|---|
| CUGA logs in to Vault with Kubernetes auth: mount `kubernetes-<cluster>`, role `<cluster>-eso-role`, bound to service account `default` in `tenant-*` namespaces | mcsp `acm-vault-aas/templates/platform/policy-configure-vault.yaml` | <!-- pragma: allowlist secret -->
| That role's policy allows create, read, update, delete on `secret/data/<cluster>/*` and list on `secret/metadata/<cluster>/*` | same file |
| The operator sets `DYNACONF_SECRETS__VAULT_SECRET_PATH=<cluster>/<tenant>/<instance>`, `MODE=vault`, `FORCE_ENV=false` | cuga-operator `cugaagent_controller.go:209`, `cmd/main.go:171,187` |
| Each tenant namespace has one CNPG Postgres, shared by all CUGA pods of the tenant | cuga-operator `channels/packages/cugaagent/1.0.0/manifest.yaml` |
| On agent delete, the cleanup job deletes rows from every table that has an `instance_id` column | `backend/storage/service_instance_cleanup.py` |
| A secret id that contains `/` escapes the agent path in vault mode | `backend/secrets/backends/vault_backend.py` `_merge_vault_secret_base` (tested) |
| CUGA calls one Forge endpoint, `<gateway>/mcp/?instance=<id>`, for all servers of a gateway instance | `backend/tools_env/registry/mcp_gateway.py` |
| Forge 1.0.11 renames `X-Upstream-Authorization` to `Authorization` for the upstream server of the called tool. Forge 1.1.x blocks this when the server has a stored credential (`oauth`, `bearer`, `basic`, `authheaders`, `sigv4`) | Forge `utils/passthrough_headers.py` |
| A Forge server registered with `one_time_auth` stores no credential, passes health checks, and accepts the header in 1.0.11 and 1.1.x | Forge `services/gateway_service.py` |
| Gateway discovery groups tools by Forge `gatewaySlug`, but the saved tool list drops it | `mcp_gateway.py` (discover, `stored_tools`), `config_loader._gateway_block`, ManagePage normalizer |
| The registry process has no user identity. The agent process knows the user (`sub`) | `api_registry_server.py`, `main.py` `/stream` |
| Docker and E2B executors call the registry directly and skip `post_registry_call` | `executors/common/call_api_helper.py` |
| In Sovereign the session token is an IAM token exchanged per CUGA instance; `get_current_user` takes `sub` from it. Whether `sub` is the same across instances of a workspace is not yet verified | `main.py` (`exchange_service_token`) |
| On gori3, broker auto-upgrade is on (`CUGA_AGENT_IMAGE_TAG=0.4.6`); it skips digest-pinned images | hub `agent-service-broker-deployment` |

## 6. Approaches considered

### 6.1 Where the key lives (scope)

| Option | Path | Result |
|---|---|---|
| Per agent | `.../<instance>/users/<u>/<agent>/...` | User repeats the key per agent. Rejected. |
| Per CUGA pod | `.../<instance>/users/<u>/...` | Simplest, but repeated per pod and deleted with the pod. Rejected. |
| **Per user, per workspace** | `<cluster>/<tenant>/users/<u>/...` | Set once, used by all agents and pods of the workspace, survives agent delete. **Chosen.** |
| Across workspaces | `<cluster>/users/<u>/...` | Crosses tenant boundaries; `sub` may differ per workspace in `iam_proxy` mode. Rejected. |
| Forge Vault backend | Forge path `{team}/{server}/{email}` | Needs a static Vault token in Forge and an outside writer. Rejected for now. |

### 6.2 Where the assignment (key to target) lives

| Option | Result |
|---|---|
| Agent configuration | Owned by admins and goes through draft/publish; a ServiceUser cannot edit it. Rejected. |
| Vault only | Works, but listing "my keys with their targets" needs one Vault read per key. Rejected. |
| **Tenant Postgres** | Shared by all pods of the workspace, cheap to list, no values stored. **Chosen.** |

### 6.3 How the key reaches the upstream server

| Option | Result |
|---|---|
| **CUGA sends `X-Upstream-Authorization` per call** | Works on Forge 1.0.11 today; CUGA already logs in to Vault. **Chosen.** |
| Forge Vault token backend | Static Vault token only, no write API, off in our deployment. Rejected for now. |
| Forge Vault plugin (`X-Vault-Tokens`) | Disabled in our Forge build; sends all tokens on every call. Rejected. |

## 7. Design

### 7.1 Data model

**Vault (values only).**

```
secret/<cluster>/<tenant>/users/<user-segment>/keys/<key-id>
  data: { value: "<the key>" }
```

- `<cluster>/<tenant>` is `vault_secret_path` without its last segment. A new setting
  `secrets.personal_keys_vault_base` overrides it (needed when the path does not have the
  operator's three-part shape).
- `<user-segment>` is `u_` + the first 32 hex characters of SHA-256 of the user's `sub`.
  Vault audit logs show paths in plain text, so the path must not contain an email or the
  raw `sub`.
- `<key-id>` is a UUID created by the server. No part of the path comes from the client.
- Delete uses `delete_metadata_and_all_versions`.

**Postgres / SQLite (metadata and assignments, never values).** Both tables are new and
have no `instance_id` column on purpose, so the cleanup job never deletes them.

```
user_keys
  tenant_id, user_sub, key_id, name, description, created_at, updated_at
  PRIMARY KEY (tenant_id, user_sub, key_id)
  UNIQUE (tenant_id, user_sub, name)

user_key_targets
  tenant_id, user_sub, gateway_instance_id, server, key_id, updated_at
  PRIMARY KEY (tenant_id, user_sub, gateway_instance_id, server)
```

- One target has at most one key per user. One key can serve many targets.
- Deleting a key deletes its `user_key_targets` rows and its Vault entry.
- Data migration: both tables are created with `CREATE TABLE IF NOT EXISTS` at startup.
  Existing tables and data are not touched. A test creates an old database without these
  tables and starts the store on it.

### 7.2 Admin configuration (agent config, draft and publish as today)

The gateway block of a tool entry gains two fields. Both are optional; a missing field
means today's behavior.

```yaml
gateway:
  instance_url: https://<gateway>/?instance=<id>
  run_as: user            # or service, unchanged
  tools:
    - name: create_issue
      description: ...
      inputSchema: {...}
      server: github       # NEW: Forge gatewaySlug of the tool's server
  servers:                 # NEW
    - name: github
      credential: personal          # gateway | personal | personal_or_shared
      shared_ref: vault://...       # only for personal_or_shared; an agent secret
      header_format: bearer         # bearer (default) -> "Bearer <value>"; raw -> "<value>"
      header_name: Authorization    # header that carries the key (default Authorization), see 7.7
```

- `credential: gateway` (default) means the gateway handles the upstream credential, as
  today.
- `personal`: each user must have a key for this target, otherwise the call fails with a
  "key required" result.
- `personal_or_shared`: the user's key if set, otherwise the agent secret `shared_ref`.
- Fields of a `servers` entry:

| Field | Values | Default | Meaning |
|---|---|---|---|
| `name` | Forge `gatewaySlug` | none | The Forge server the entry describes. |
| `credential` | `gateway`, `personal`, `personal_or_shared` | `gateway` | Where the upstream credential comes from. |
| `shared_ref` | agent secret id | none | Used only with `personal_or_shared`. |
| `header_format` | `bearer`, `raw` | `bearer` | `bearer` sends `Bearer <value>`; `raw` sends `<value>`. |
| `header_name` | a header name: letters, digits and -, 1-64 characters | `Authorization` | The header that carries the key. A missing field means `Authorization`. An explicit `null`, an empty value, an invalid name or a blocked name (for example `Cookie`, `Host`, `Content-Type`, `X-Upstream-Authorization`, `X-Context-Forge-Gateway-Id`) means no key is sent to that server, and a warning is logged. The warning names the server and never the value. Forge drops any other header name without a message, so CUGA does not accept one. |

- `config_loader._gateway_block`, `stored_tools` and the ManagePage normalizer must keep
  `server` and `servers`.
- Gateway discovery already returns servers grouped by `gatewaySlug`; the Add tool modal
  saves the slug on each tool.

**Admin UI** (Manage, Add tool / edit gateway entry). After discovery, each server group
shows a "Credential" choice:

```
GitHub (12 tools)          Credential: [ Gateway handles it      ▾ ]
                                       [ Each user's personal key ]
                                       [ Personal key, else agent secret: <secret picker> ]
```

Each personal server also shows "Key is sent as", with these choices:

| Choice | `header_name` | `header_format` |
|---|---|---|
| `Authorization: Bearer <key>` (default) | `Authorization` | `bearer` |
| `Authorization: <key>` | `Authorization` | `raw` |
| `X-API-Key: <key>` | `X-API-Key` | `raw` | <!-- pragma: allowlist secret -->
| Custom header | the name the admin types | `raw` |

For a header other than `Authorization`, the UI shows a hint that the gateway sends the
header only if it is in the server's Passthrough Headers.

### 7.3 User experience

**My keys** — a modal opened from the user menu in the header, for every chat role, on
the chat page and on the manage pages. It is separate from "Manage secrets" (admin, agent
secrets).

```
My keys
 Name         Used for                         Updated
 github-pat   GitHub · gateway "dev-tools"     3 Dec    [Edit] [Delete]
 jira-token   (not used yet)                   3 Dec    [Edit] [Delete]
 [+ Add key]
```

- Add key: name, value (masked, autocomplete off), optional description, optional
  targets. No gateway is needed to add a key.
- Edit: change the name, the description, the targets, or replace the value. The value is
  never shown again.
- "Used for" lists the targets that need a personal key in the agents of this CUGA
  instance that the user can chat with. A target binding works in every pod of the
  workspace, because it is keyed by gateway instance and server, not by agent.

**In chat** — the right panel's Tools tab shows, per server that needs a personal key:

```
GitHub   ● Your key: github-pat            [Change]
Jira     ○ Needs your key   [Choose key ▾] [Add new]
```

When a tool call fails because the user has no key, the chat shows a short message with
the same two buttons. Choosing or adding a key saves the binding; the user then repeats
the request.

Admins see their own keys in "My keys" like any user. Draft chats run as the admin and use
the admin's keys.

### 7.4 Backend API (chat role; the user is always taken from the token)

| Method and path | Purpose |
|---|---|
| `GET /api/me/keys` | List own keys with targets. Never returns values. |
| `POST /api/me/keys` | Create: `{name, value, description?, targets?}`. Returns the key id. |
| `PUT /api/me/keys/{key_id}` | Update name, description, or value. |
| `DELETE /api/me/keys/{key_id}` | Delete the key, its targets, and the Vault entry. |
| `GET /api/me/key-targets` | Targets that need a personal key in this instance's agents, with this user's status (bound key or missing). |
| `PUT /api/me/key-targets` | Bind: `{gateway_instance_id, server, key_id}`. |
| `DELETE /api/me/key-targets` | Unbind: `{gateway_instance_id, server}`. |

Rules:
- No route accepts a user id. `sub` comes from the validated token.
- Value size limit (8 KiB) and name rules (1–64 characters, letters, digits, `-`, `_`, `.`).
- The routes return 404 when the feature is off.
- `main.py` `/functions/call` proxy strips any client-sent personal key field and
  `X-Upstream-Authorization` header.

### 7.5 Runtime: from chat to the upstream server

1. `/stream` sets a new ContextVar with the user's `sub`, next to `set_provider`, so the
   key lookup works also when the IdP cookie is missing.
2. The registry decides whether a call needs a personal key, because it holds the tool
   configuration. When the call is for a tool whose server has `credential: personal` or
   `personal_or_shared` and the request has no key, it answers `401` with
   `{"error": "personal_key_required", "gateway_instance_id": ..., "server": ...}`.
   This mirrors today's `gateway_user_token_required` retry.
3. The agent process (`post_registry_call`, next to `retry_headers`) looks up the binding
   for `(tenant, sub, gateway_instance_id, server)`, reads the value from Vault, and
   retries with the key in a request field that is excluded from logs and traces, as
   `knowledge_run_token` is today. If there is no binding, it retries with
   `personal_key_absent: true`.
4. The registry sets a ContextVar `(gateway_instance_id, server, wire header, value)` for the call.
   `MCPManager._call_transport` builds a per-call transport that adds the key header only
   when the called tool's server equals the bound server. The header is
   `X-Upstream-Authorization` when `header_name` is `Authorization` (any case), and
   `header_name` itself otherwise. The value follows `header_format`. This applies to `run_as: user` and `run_as: service`
   entries.
5. With `personal_key_absent` the registry uses `shared_ref` for `personal_or_shared`, and
   returns a "key required" tool result for `personal`. The agent shows it to the user;
   the UI offers the key dialog (section 7.3).
6. Forge renames `X-Upstream-Authorization` to `Authorization` for the upstream server. A
   header with another name reaches the server only if Forge passes it through (section 7.7).

The agent may remember, per tool, that a key is needed and send it on the first call to
save the extra round trip. This is left to the builder.

Caching: the agent process caches the Vault client (one login until the token is near
expiry, re-login on 403) and caches key values for 60 seconds per `(sub, key_id)`. Update
and delete clear the cache entry in the pod that served the change; other pods see the
change after at most 60 seconds.

Not supported in this version: `/run`, A2A and scheduled runs (no signed-in user), and the
Docker and E2B executors. These return the "key required" result for `personal` servers
and use `shared_ref` for `personal_or_shared`.

### 7.6 Settings

| Setting | Default | Meaning |
|---|---|---|
| `secrets.personal_keys_enabled` | `false` | Turns the feature on. Requires `secrets.mode = vault`. |
| `secrets.personal_keys_vault_base` | empty | Overrides the derived `<cluster>/<tenant>` base. |
| `secrets.personal_keys_cache_seconds` | `60` | Value cache time in the agent process. |
| `secrets.personal_keys_owner_claim` | `sub` | Token claim that identifies the key owner. Lets a deployment switch to another stable claim if `sub` differs per instance. |

With the feature off, no route, table use, or header changes behavior.

### 7.7 Forge requirements (operations, not code)

**Register the server with one-time auth.**

- Register every personal-key server in Forge with auth type **one-time auth**. Forge uses
  the token once to discover the tools and does not store it. Forge records the auth type
  as `one_time_auth`.
- Do not use auth type "none". With "none", when a call has no `X-Upstream-Authorization`
  (the `X-API-Key` case), Forge forwards the caller's own `Authorization` header to the MCP
  server. That header is the CUGA user's gateway token, so the server would receive a token
  that is not meant for it. Health checks also fail with 401.
- The mcpgw-service Forge patch (p) stops this. It adds the setting
  `FORWARD_CLIENT_AUTHORIZATION_TO_NO_AUTH_SERVERS` (default `false`). It is planned for
  mcpgw-service `1.0.11-sov.2`. With it off, Forge sends the caller's `Authorization` to a
  "none" server only if an admin lists `Authorization` in that server's Passthrough
  Headers. One-time auth is still the rule, because it does not depend on the patch.

**How the key reaches the server, by header.**

| `header_name` | What CUGA sends to Forge | What Forge needs |
|---|---|---|
| `Authorization` (any case) | `X-Upstream-Authorization` | Nothing. The rename to `Authorization` is always on. |
| `X-API-Key` | `X-API-Key` <!-- pragma: allowlist secret --> | `ENABLE_HEADER_PASSTHROUGH=true` and the header in the passthrough list. The mcpgw-operator sets this up (below). |
| any other name | that name, on the call to the bound server only | The same, and an admin adds the name to the server's "Passthrough Headers" field in Forge. |

- Forge 1.0.11 always renames `X-Upstream-Authorization` to `Authorization`
  (`mcpgateway/utils/passthrough_headers.py`).
- From Forge 1.1.x, the rename is blocked when the server has a credential stored in Forge:
  auth type `oauth`, `bearer`, `basic`, `authheaders` or `sigv4`. One-time auth keeps
  working.
- The mcpgw-operator is planned to set `ENABLE_HEADER_PASSTHROUGH=true`,
  `PASSTHROUGH_HEADERS_SOURCE=env`, `DEFAULT_PASSTHROUGH_HEADERS=["X-API-Key"]` and
  `ENABLE_OVERWRITE_BASE_HEADERS=false`. This is in the mcpgw-operator branch
  `feat/forge-header-passthrough` and is not merged yet. After it is merged, `X-API-Key`
  works with no per-server setup.
- A per-server "Passthrough Headers" list replaces the default list for that server. If the
  server also uses `X-API-Key`, list it again.
- If a custom header is not allowed, Forge drops it without an error and the MCP server
  answers 401. CUGA cannot detect this. The Add tool modal shows a hint, and the check is
  part of the live test.

## 8. Security

- Ownership comes only from the validated token. Paths are built only on the server, from
  a hash of `sub` and a server-made UUID.
- Values are never returned, logged, traced, or stored outside Vault.
- The header is added per call and only for the bound server, so other servers of the
  same gateway instance never see it.
- Admin routes cannot reach the `users/` subtree; the admin secrets list reads only the
  agent path, which does not contain it.
- Known limit: every CUGA pod on the cluster can read the whole cluster path in Vault.
  This is the same as for agent secrets today.
- Trust model in this version: workspace Owners and Admins are trusted. They write the
  tool-to-server map in the agent config, and in the gateway they can change a Forge
  server's upstream URL. Either can redirect a user's key to another upstream. A later
  version can check the server against Forge at call time and bind keys to the upstream
  URL; that change needs no data migration. The "My keys" dialog shows the server name and
  gateway host so the user sees where the key goes.
- Audit log lines name the key id and target, never the value.

## 9. Vault path code

The personal key store builds its own paths and does not use `_resolve_vault_path`. The
path escape for agent secret ids (section 12) is not fixed in this branch: absolute
`vault://` references are a supported format, and changing the shared path code would
change behavior for deployments with the feature off. It is tracked separately.

## 10. Testing

- Unit tests (`tests/unit/`, `@pytest.mark.unit`): path building and escape rejection,
  user segment hashing, store CRUD on SQLite, registry 401 and retry flow, header added
  only for the bound server, proxy strips the header, routes reject other users' key ids.
- Upgrade test: start the store on a database created without the new tables.
- Frontend: My keys modal, Tools tab status, gateway credential choice; browser check as
  required by `src/frontend_workspaces/AGENTS.md`.
- End to end on gori3 (real cluster, no mocks), section 11.

## 11. Build and test on gori3

1. Build the image with `deploy-image-ghcr.yml` (`workflow_dispatch` on this branch) and
   always pass `image_tag` (for example `personal-keys-<short sha>`). Without `image_tag`
   the workflow publishes `latest`.
2. Copy the image to the hub Quay (`registry-quay-quay-enterprise.apps.gori-agent-hub3...`)
   with `skopeo copy`. The user runs this, because it needs the Quay admin password.
3. Patch one test `CugaAgent` on the hub to the image **by digest**, so the broker
   auto-upgrade does not reset it. Keep the previous image for rollback.
4. Set `DYNACONF_SECRETS__PERSONAL_KEYS_ENABLED=true` on that agent.
5. On cugaagent3, register a GitHub MCP server in the Forge instance with `one_time_auth`.
6. As admin: add the gateway entry, set GitHub to "Each user's personal key", publish.
7. As a ServiceUser: add a PAT in My keys, bind it to GitHub, run a GitHub tool in chat.
8. Check: the upstream received the user's token (Forge log or upstream result), a second
   server in the same instance did not, a second user without a key gets "key required",
   and the user's `sub` is the same across sessions and pods.

## 12. Gaps found during research (not fixed here)

- In vault mode, a secret id or `vault://` reference that contains `/` resolves outside the
  agent path. Because the Vault policy covers the whole cluster, an agent Owner or Admin
  can write, delete or read another tenant's secret this way.

- `POST /api/config/policies` lets any signed-in user change live agent policies
  (`main.py`).
- `/functions/call` forwards all client headers and checks only sign-in.
- Vault mode has no ownership checks on agent secrets.
- Agent-scoped `db://` secrets: update and delete send no `agent_id`.
- `force_env = true` in `settings.toml` makes the resolver ignore Vault (the operator sets
  it to `false`).

## 13. Left to the builder

- Module layout and names (for example `backend/secrets/personal_keys.py`,
  `backend/server/personal_keys_routes.py`).
- Whether the agent sends the key proactively after the first `personal_key_required`.
- Exact UI component structure, following the Carbon rules in
  `src/frontend_workspaces/AGENTS.md`, and a shared secret picker if it helps.
- Vault client cache details within the limits in section 7.5.

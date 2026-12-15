#!/bin/bash
# ============================================================
# Step 2 — Deploy CUGA + the eventing service. TWO apps, ONE image.
#
#   cuga-core     CUGA itself. Serves /stream, /run and the UI. It hosts NO events layer — no
#                 triggers, no scheduler, no channel loops, and deliberately no channel secrets.
#                 It does set events.enabled (DYNACONF_EVENTS__ENABLED), which is a different
#                 question: not "host the events layer" but "take part in eventing", i.e. expose
#                 /run to the service that does. Without it there is no /run and no roster.
#   cuga-events   the eventing service. Owns triggers, the native scheduler, channels, the
#                 concierge and /invoke; executes agents by calling cuga-core's /run over HTTP.
#
# ONE IMAGE, two commands — the split is a different entrypoint, not a different build, so this
# reuses whatever ./1_build_push_image.sh already pushed. Nothing to rebuild.
#
# This is THE deployment. The old "combined" mode (events mounted onto CUGA's FastAPI app) is
# gone: the eventing layer is always its own service.
#
#   ./2_deploy.sh                 # deploy both
#   CUGA_CE_ADMIN=1 YES=1 ./2_deploy.sh
#
# Known limits: single instance each (the scheduler and channel loops are process-wide singletons,
# so min=max=1).
#
# DURABLE STATE. The container filesystem is ephemeral, and it is worse than "survives a restart
# but not a revision replace" — the platform can replace the instance at any time (node drain,
# reschedule) with NO restart recorded, and the new pod starts with an empty disk. On 2026-08-05 a
# cron armed from Slack at 11:12 was gone when a new pod started at 11:24.
#
# The fix: set EVENTS_STATE_STORE to a Code Engine persistent data store (see 3_state_store.sh,
# which provisions one idempotently). This script then mounts it and points EVENTS_DB_BACKUP at it.
# The live SQLite DB deliberately stays on LOCAL disk — CE data stores are COS-backed, and SQLite
# on object storage corrupts — so the service snapshots to the mount instead (db_persist.py).
# Leave EVENTS_STATE_STORE unset and you get the old ephemeral behaviour, with a loud warning.
# ============================================================
set -euo pipefail
SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
source "${SCRIPT_DIR}/config.sh"
admin_guard "${1:-}"
require_login
ce_target

CORE_APP="${CORE_APP:-cuga-core}"
EVENTS_APP="${EVENTS_APP:-cuga-events-svc}"
EVENTS_SVC_PORT="${EVENTS_SVC_PORT:-8100}"

if [[ ! -f "$ENV_CE_FILE" ]]; then
  echo "Missing $ENV_CE_FILE — generate it from your local .env first:  ./make_env_ce.sh"
  exit 1
fi

# ---- preflight: is .env.ce complete enough to deploy from? ------------------
# This runs BEFORE the secret is touched, because the failure it catches is invisible afterwards.
# `secret update` merges, so on an existing project a missing key is quietly supplied by whatever
# is already in the live secret and nothing looks wrong. The same .env.ce in a FRESH project takes
# the `secret create` branch, which writes only what the file contains — and every one of these
# gates fails closed, so the result is a deployment that starts, reports healthy, and refuses or
# loses work. That combination shipped once; hence a check that runs every time.
echo "== preflight: $ENV_CE_FILE =="
has_env_key() { grep -qE "^$1=." "$ENV_CE_FILE"; }
_fatal=0
# Fatal — each of these produces a deployment that comes up and does not work.
for _k in GATEWAY_TOKEN; do
  has_env_key "$_k" || { echo "  ✗ $_k missing — required"; _fatal=1; }
done
# The model file: DYNACONF_LLM__MODEL_FILE, or its deprecated name AGENT_SETTING_CONFIG.
has_env_key DYNACONF_LLM__MODEL_FILE || has_env_key AGENT_SETTING_CONFIG || {
  echo "  ✗ DYNACONF_LLM__MODEL_FILE missing — required"; _fatal=1; }
case "$(grep -E '^EVENTS_DB=' "$ENV_CE_FILE" | tail -1)" in
  *verify-full*)
    # verify-full means libpq MUST have the CA. Not having it is not a downgrade to a weaker
    # connection, it is no connection at all.
    has_env_key EVENTS_DB_CA_B64 || {
      echo "  ✗ EVENTS_DB is sslmode=verify-full but EVENTS_DB_CA_B64 is missing —"
      echo "    the database will refuse to connect. Fix: CUGA_CE_ADMIN=1 YES=1 ./4_postgres.sh"
      _fatal=1; }
    ;;
  "") if [[ -z "${EVENTS_STATE_STORE:-}" ]]; then
        echo "  ⚠ EVENTS_DB missing — falling back to EPHEMERAL SQLite. Armed flows will be lost"
        echo "    on the next pod replace. Fix: CUGA_CE_ADMIN=1 YES=1 ./4_postgres.sh"
      fi ;;
esac
# Warn — the deployment works, but a feature is off in a way nothing else reports.
has_env_key EVENTS_WEBHOOK_KEY || \
  echo "  ⚠ EVENTS_WEBHOOK_KEY missing — POST /api/events/hook/<name> will 401 every request"
has_env_key CUGA_SECRET_KEY || \
  echo "  ⚠ CUGA_SECRET_KEY missing — admin-entered OAuth secrets get stored in PLAINTEXT"
if [[ "$_fatal" == "1" ]]; then
  echo
  echo "Refusing to deploy. Regenerate with ./make_env_ce.sh (it carries the provisioned keys"
  echo "forward) and re-run."
  exit 1
fi
echo "  ✓ required keys present"
unset _fatal _k

# ---- secrets: ONE PER APP --------------------------------------------------
# The two apps no longer share a secret. cuga-core never talks to Slack/Discord/Telegram/WhatsApp
# — the adapters own those sockets and live in the events service — so it has no business holding
# their tokens. It used to anyway, and that was not merely untidy: server/main.py runs
# seed_secrets_from_env() at boot, which copies every env var matching KEY|SECRET|TOKEN|PASSWORD
# into the `secrets` table, encrypted. cuga-core was persisting bot tokens it never reads into the
# database, as write-only rows.
#
# make_env_ce.sh emits both files: .env.ce (events, everything) and .env.ce.core (the same minus
# the ten channel/webhook keys). Core keeps the LLM creds, GATEWAY_TOKEN, CUGA_SECRET_KEY and the
# database keys, because it genuinely needs all four.
CORE_SECRET_NAME="${CORE_SECRET_NAME:-cuga-core-secrets}"
CORE_ENV_FILE="${CORE_ENV_FILE:-$CE_DIR/.env.ce.core}"
if [[ ! -f "$CORE_ENV_FILE" ]]; then
  echo "Missing $CORE_ENV_FILE — regenerate both files:  ./make_env_ce.sh"
  exit 1
fi
sync_secret() {  # name, env-file
  if ibmcloud ce secret get -n "$1" >/dev/null 2>&1; then
    ibmcloud ce secret update --name "$1" --from-env-file "$2" >/dev/null
  else
    ibmcloud ce secret create --name "$1" --from-env-file "$2" >/dev/null
  fi
}
echo "== syncing secret '$SECRET_NAME' (events — all credentials) =="
sync_secret "$SECRET_NAME" "$ENV_CE_FILE"

# Guard against a stale STATIC Box token shadowing CCG. box_direct uses a static token
# (BOX_DEV_TOKEN / EVENTS_BOX_TOKEN) OVER a minted CCG token, and `secret update` MERGES — so a dev
# token left in the secret from earlier testing (make_env_ce.sh omits keys absent from .env, and the
# merge keeps them) makes the DEPLOYED watcher use an EXPIRED token → every Box poll 401s while the
# CCG creds sit right there unused. When the env-file configures CCG and carries no static token,
# actively remove any lingering one from the secret.
if grep -q '^BOX_CLIENT_ID=' "$ENV_CE_FILE" && ! grep -q '^BOX_DEV_TOKEN=.\+' "$ENV_CE_FILE"; then
  for k in BOX_DEV_TOKEN EVENTS_BOX_TOKEN; do
    ibmcloud ce secret update --name "$SECRET_NAME" --rm "$k" >/dev/null 2>&1 || true
  done
fi
echo "== syncing secret '$CORE_SECRET_NAME' (core — no channel tokens) =="
sync_secret "$CORE_SECRET_NAME" "$CORE_ENV_FILE"

DEPLOY_REV="$(date +%s)"

# ---- 1. cuga-core — vanilla CUGA, no events --------------------------------
core_args=(
  --image "$IMAGE_REF"
  --registry-secret "$REGISTRY_SECRET_NAME"
  --port "$APP_PORT"
  --min-scale 1 --max-scale "${CORE_MAX_SCALE:-1}"
  --cpu "$CPU" --memory "$MEMORY" --ephemeral-storage "$EPHEMERAL"
  --request-timeout "$REQUEST_TIMEOUT"
  --env-from-secret "$CORE_SECRET_NAME"
  --env "MCP_SERVERS_FILE=$MCP_SERVERS_FILE_IN_IMAGE"
  --env "DEPLOY_REV=$DEPLOY_REV"
  # THE MASTER SWITCH. Required, and required HERE at create time rather than by a later
  # `app update`: whether /run mounts is decided when main.py is imported, so a switch that
  # arrives on a later revision is a switch that was absent for the first boot.
  #
  # It gates all four of core's events seams — /run + /run/agents mounting, the roster import,
  # /automate forwarding, and the events_api_url the SPA reads. Omit it and cuga-core comes up
  # with no /run and no roster, and the post-deploy check reports "roster: 0 agent(s)" — which
  # reads as "the roster vanished", not "a flag is missing".
  #
  # NOT the old EVENTS_ENABLED. That one asked "should this process host the events layer?" and
  # went away with combined mode; the answer here is still no. This asks "does this instance take
  # part in eventing at all?", and for cuga-core in the split the answer is yes: it is the worker
  # the events service calls. /run additionally requires a credential — GATEWAY_TOKEN, which
  # rides in via the secret — so both must be present before the endpoint exists.
  --env "DYNACONF_EVENTS__ENABLED=true"
  # Routed through the image entrypoint, which installs the managed database CA before the
  # process starts. `--command` REPLACES the image ENTRYPOINT (Knative semantics), so naming
  # `uv` directly here silently skipped it and the config store could not verify TLS.
  --command "/usr/local/bin/entrypoint.sh"
  --argument "uv" --argument "run" --argument "cuga" --argument "start" --argument "demo"
)
# THE ROSTER LIVES WHERE EXECUTION LIVES. In the split, /run on THIS app is what actually runs the
# agent, so the supervisor and its sub-agents must be loaded HERE. Putting them on the events app
# (as the first cut did) does nothing: that app's runtime only forwards over HTTP, so every fire
# ran as cuga-core's bare default agent — answers came back "no tools available".
# The events layer never selects a sub-agent; it always targets the one agent, "cuga", and the
# supervisor routes internally. One agent or twenty-seven — the events side is unchanged.
if [[ "$CE_EVENTS_SUPERVISOR" == "1" ]]; then
  # supervisor.config_path (DYNACONF_SUPERVISOR__CONFIG_PATH; formerly CUGA_SUPERVISOR_ROSTER) makes
  # THIS server run as the supervisor: /run builds a CugaSupervisor from the roster and routes
  # internally. EVENTS_SUPERVISOR would be inert here — that flag is read by the events layer's
  # runtime, which this app deliberately does not have.
  core_args+=( --env "DYNACONF_SUPERVISOR__CONFIG_PATH=$CE_ROSTER" )
  # The roster is IMPORTED into the agent config store at startup (supervisor_utils/roster_seed)
  # and /run reads the store, so the Manage UI and /run cannot disagree about what is loaded.
  # The registry flag makes those seeded agents visible and editable there; without it
  # `list_agents` short-circuits to cuga-default and the roster is invisible in the UI.
  #
  # Set HERE rather than by changing settings.toml: flipping that default would turn the
  # registry on for every CUGA user and expose create/delete-agent to anyone with manage access.
  core_args+=( --env "DYNACONF_SUPERVISOR__REGISTRY_ENABLED=true" )
  # PERSISTENCE for anything composed in the UI. The roster self-heals from the file on every
  # boot, but an agent added in the Studio exists only in the config store — which defaults to
  # SQLite on the container's ephemeral disk, so an instance replace would drop it.
  # storage.mode=prod moves the store to the same managed Postgres the events layer uses.
  #
  # It also moves the embedding and policy backends, and the embedding one needs pgvector:
  # ProdEmbeddingStore runs CREATE EXTENSION IF NOT EXISTS vector. Verified installed (0.8.2)
  # on this database — if you point this at a fresh Postgres, install it there first or
  # knowledge queries fail while everything else looks healthy.
  # Guarded, because mode=prod with no URL is a HARD FAILURE: get_relational_store raises
  # "storage.postgres_url is required when storage.mode=prod" and the server never starts. The URL
  # travels IN the secret (EVENTS_DB is not a shell var here — it arrives via --env-from-secret),
  # so if it is absent we stay on the local store rather than deploying something that cannot boot.
  # Check the CORE secret — that is the one cuga-core actually reads. Checking the events secret
  # here would test a variable this app never receives.
  if secret_has_key "$CORE_SECRET_NAME" DYNACONF_STORAGE__POSTGRES_URL; then
    core_args+=( --env "DYNACONF_STORAGE__MODE=prod" )
    echo "   agent config store: PostgreSQL (UI-created agents survive an instance replace)"
  else
    echo "   ⚠ agent config store: local SQLite — add DYNACONF_STORAGE__POSTGRES_URL to $SECRET_NAME"
    echo "     for agents composed in the Studio to survive a restart. The roster itself re-seeds"
    echo "     from the file either way."
  fi
  echo "   roster on cuga-core (preloaded supervisor): $CE_ROSTER"
fi
# ---- OIDC login for humans -------------------------------------------------
# GATED ON THE SECRET, for the same reason storage.mode=prod is above: turning authentication on
# without the four OIDC keys is a HARD BRICK, not a degraded mode. get_oidc_client() returns None
# unless all four are present, so /auth/login answers 503 while every require_auth route answers
# 401 — an app nobody, including you, can log in to. So we check the credential is actually there
# and otherwise deploy open, loudly.
#
# WHY THIS MATTERS BEYOND THE STUDIO LOGIN: with auth OFF, require_manage_access is a pass-through
# (it returns None and the role check accepts it), so core's /api/events/admin/* proxy attaches
# GATEWAY_TOKEN on behalf of ANY anonymous caller. The events service is correctly refusing
# strangers; core was vouching for them. Turning authentication on is what makes that gate real.
#
# AUTHORIZATION (role checks) stays OFF deliberately. jwt_validator._extract_roles reads a
# top-level `roles` claim or `realm_access.roles`; IBM App ID emits neither by default, so
# flipping it on would authenticate everyone and then 403 them out of every Manage route.
# Turn it on together with a claim mapping, not before.
if secret_has_key "$CORE_SECRET_NAME" OIDC_CLIENT_ID; then
  core_args+=( --env "DYNACONF_AUTH__ENABLED=true" )
  # Required on CE: the session cookie is set Secure only when this is true, and /auth/login sets
  # the state cookie SameSite=None, which browsers reject without Secure.
  core_args+=( --env "DYNACONF_AUTH__REQUIRE_HTTPS=true" )
  echo "   auth: OIDC login ENABLED (authorization/roles off — see the note above)"
else
  echo "   ⚠ auth: DISABLED — no OIDC_CLIENT_ID in $CORE_SECRET_NAME."
  echo "     The Studio and /api/events/admin/* are reachable WITHOUT credentials."
  echo "     Fix: put the four OIDC_* keys in .env, re-run ./make_env_ce.sh, redeploy."
fi

if ibmcloud ce app get -n "$CORE_APP" >/dev/null 2>&1; then
  echo "Deleting existing app '$CORE_APP' for a clean redeploy ..."
  ibmcloud ce app delete --name "$CORE_APP" --force --wait --ignore-not-found
fi
echo "== creating app '$CORE_APP' (vanilla CUGA) =="
ibmcloud ce app create --name "$CORE_APP" "${core_args[@]}"
CORE_URL=$(ibmcloud ce app get --name "$CORE_APP" --output url)
echo "   cuga-core: $CORE_URL"

# ---- 2. cuga-events-svc — the eventing service -----------------------------
ev_args=(
  --image "$IMAGE_REF"
  --registry-secret "$REGISTRY_SECRET_NAME"
  --port "$EVENTS_SVC_PORT"
  --min-scale 1 --max-scale 1          # singleton: scheduler + channel loops are process-wide
  --cpu "${EVENTS_CPU:-1}" --memory "${EVENTS_MEMORY:-4G}" --ephemeral-storage "$EPHEMERAL"
  --request-timeout "$REQUEST_TIMEOUT"
  --env-from-secret "$SECRET_NAME"
  --env "EVENTS_SERVICE_PORT=$EVENTS_SVC_PORT"
  --env "EVENTS_HOST=0.0.0.0"
  --env "CUGA_URL=$CORE_URL"           # where the worker runs — resolved BEFORE this app exists
  --env "EVENTS_SCHEDULER=$EVENTS_SCHEDULER"
  --env "EVENTS_TELEGRAM_BACKEND=$EVENTS_TELEGRAM_BACKEND"
  --env "EVENTS_DISCORD_BACKEND=$EVENTS_DISCORD_BACKEND"
  --env "EVENTS_SLACK_BACKEND=$EVENTS_SLACK_BACKEND"
  --env "EVENTS_BOX_BACKEND=$EVENTS_BOX_BACKEND"
  --env "EVENTS_DISCORD_MEMBERS_INTENT=1"
  --env "DEPLOY_REV=$DEPLOY_REV"
  # The Studio UI is served by cuga-core and calls this service cross-origin — allow it.
  --env "EVENTS_CORS_ORIGINS=$CORE_URL"
  --command "/usr/local/bin/entrypoint.sh"
  --argument "uv" --argument "run" --argument "python" --argument "-m"
  --argument "cuga.backend.events.service"
)

# ---- THE EVENTS DATABASE ----------------------------------------------------
# PREFERRED: PostgreSQL, the same engine local dev runs (`make pg`). Durability is then a property
# of the database — no mount, no snapshot loop, and a pod replace is a non-event. The DSN carries a
# password, so it lives in the Code Engine SECRET ($SECRET_NAME), not in a literal --env. Provision
# with ./4_postgres.sh, which creates the instance, reads the credentials and writes them there.
#
# FALLBACK: SQLite on the local disk plus COS snapshots (EVENTS_STATE_STORE). Kept because it needs
# no paid database, but it is single-writer and the snapshot is whole-file, so it does not scale.
STATE_MOUNT="${EVENTS_STATE_MOUNT:-/mnt/state}"
if secret_has_key "$SECRET_NAME" EVENTS_DB; then
  echo "== events DB: PostgreSQL (DSN from secret '$SECRET_NAME') — no mount, no snapshots =="
  # EVENTS_DB arrives via --env-from-secret; setting a literal here would shadow it.
elif [[ -n "${EVENTS_STATE_STORE:-}" ]]; then
  ev_args+=( --env "EVENTS_DB=/app/.cuga/events.db" )
  if ibmcloud ce pds get --name "$EVENTS_STATE_STORE" >/dev/null 2>&1; then
    ev_args+=(
      --mount-data-store "${STATE_MOUNT}=${EVENTS_STATE_STORE}"
      --env "EVENTS_DB_BACKUP=${STATE_MOUNT}/events.db"
    )
    echo "== durable state: ON — snapshots to ${STATE_MOUNT}/events.db (store '$EVENTS_STATE_STORE') =="
  else
    echo "!! EVENTS_STATE_STORE='$EVENTS_STATE_STORE' does not exist in this project."
    echo "!! Create it with ./3_state_store.sh, or unset it to deploy without durable state."
    exit 1
  fi
else
  ev_args+=( --env "EVENTS_DB=/app/.cuga/events.db" )
  echo "!! WARNING: no events database configured — armed flows will be LOST when Code Engine"
  echo "!!          replaces the instance (which happens with NO restart recorded)."
  echo "!!          Preferred fix:  ./4_postgres.sh          (managed PostgreSQL, same as local)"
  echo "!!          Cheap fallback: ./3_state_store.sh && EVENTS_STATE_STORE=cuga-events-state ./2_deploy.sh"
fi

# NB: no EVENTS_SUPERVISOR here — see the note on core_args. The roster belongs to cuga-core.
if ibmcloud ce app get -n "$EVENTS_APP" >/dev/null 2>&1; then
  echo "Deleting existing app '$EVENTS_APP' for a clean redeploy ..."
  ibmcloud ce app delete --name "$EVENTS_APP" --force --wait --ignore-not-found
fi
echo "== creating app '$EVENTS_APP' (eventing service → $CORE_URL) =="
ibmcloud ce app create --name "$EVENTS_APP" "${ev_args[@]}"
EVENTS_URL=$(ibmcloud ce app get --name "$EVENTS_APP" --output url)

# Self-URL for Slack callbacks / OAuth redirects belongs to the EVENTS app (it serves those routes).
echo "== setting EVENTS_PUBLIC_URL=$EVENTS_URL =="
ibmcloud ce app update --name "$EVENTS_APP" --env "EVENTS_PUBLIC_URL=$EVENTS_URL" >/dev/null

# Close the loop for the UI: cuga-core serves the SPA, so it must tell the SPA where the eventing
# API lives (it is read by /api/ui/config → api.ts getEventsBaseUrl). Done as a second revision
# because the events URL only exists once that app is created.
echo "== pointing the UI on $CORE_APP at the events API =="
ibmcloud ce app update --name "$CORE_APP" --env "EVENTS_API_URL=$EVENTS_URL" >/dev/null

{
  echo "# Generated by events/deploy/2_deploy.sh"
  echo "export CUGA_CE_CORE_URL=\"$CORE_URL\""
  echo "export CUGA_CE_URL=\"$EVENTS_URL\""      # the events front door — what the harness targets
} > "${SCRIPT_DIR}/.ce_urls.env"

# ---- POST-DEPLOY ASSERTIONS -------------------------------------------------
# Both of these have shipped broken before, and neither raises an error at runtime — they just make
# every answer quietly worse. Check them here, while the operator is still watching.
echo
echo "== post-deploy checks =="
_gw=$(grep -E '^GATEWAY_TOKEN=' "${SCRIPT_DIR}/.env.ce" 2>/dev/null | cut -d= -f2- | cut -d' ' -f1)

# 1. The roster. /run/agents is the authority (the roster belongs to whoever EXECUTES). One agent
#    means DYNACONF_SUPERVISOR__CONFIG_PATH never reached cuga-core and every fire runs the bare default.
_n=$(curl -s -m 90 -H "X-Gateway-Token: ${_gw}" "$CORE_URL/run/agents" 2>/dev/null \
     | python3 -c 'import sys,json;print(len((json.load(sys.stdin) or {}).get("agents",[])))' 2>/dev/null || echo 0)
if [[ "${_n:-0}" -gt 1 ]]; then
  echo "  ✓ roster: $_n agents on cuga-core"
else
  echo "  ✗ roster: $_n agent(s) — the supervisor roster did NOT load."
  echo "    Every fired flow will run as the bare default agent with no sub-agents or scoped tools."
  echo "    Fix: CE_EVENTS_SUPERVISOR=1 CE_ROSTER=events/examples/rosters/default.yaml ./2_deploy.sh"
fi

# 2. Durability. "durable: false" means an instance replace silently deletes every armed flow.
#    RETRY: the app was created seconds ago and may still be booting. A one-shot check reported
#    "?|?" — indistinguishable from a real failure — and a check that cries wolf gets ignored,
#    which defeats the point of having it.
_d="?|?"
for _i in $(seq 1 12); do
  _d=$(curl -s -m 30 -H "X-Gateway-Token: ${_gw}" "$EVENTS_URL/api/events/status" 2>/dev/null \
       | python3 -c 'import sys,json;d=(json.load(sys.stdin) or {}).get("durability",{});print(f"{d.get(\"durable\")}|{d.get(\"backend\",\"?\")}")' 2>/dev/null || echo "?|?")
  [[ "$_d" != "?|?" ]] && break
  sleep 10
done
[[ "$_d" == "?|?" ]] && echo "  · events service did not answer /status within 2 min — check below"
case "$_d" in
  True\|postgres) echo "  ✓ durability: PostgreSQL — an instance replace is a non-event" ;;
  True\|sqlite)   echo "  ✓ durability: SQLite + snapshots (consider ./4_postgres.sh)" ;;
  *)              echo "  ✗ durability: $_d — ARMED FLOWS WILL BE LOST on an instance replace."
                  echo "    Fix: ./4_postgres.sh   (or ./3_state_store.sh for the COS fallback)" ;;
esac
unset _gw _n _d

cat <<EOF

===================================================
 SPLIT topology is live:
   cuga-core   (vanilla CUGA, /stream + /run + UI):  $CORE_URL
   cuga-events (triggers · scheduler · channels):    $EVENTS_URL

 Point the harness at the EVENTS front door — the wire contract is unchanged:
   make test-e2e-ce CE_URL=$EVENTS_URL
   curl -s $EVENTS_URL/health

 Slack Event Subscriptions Request URL:
   $EVENTS_URL/api/events/slack/events
===================================================
EOF

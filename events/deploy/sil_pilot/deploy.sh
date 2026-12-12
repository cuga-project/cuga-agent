#!/bin/bash
# ============================================================
# SIL highlights pilot → IBM Code Engine project ce-cugaplusplus (eu-gb). Three apps:
#   cuga-workplace-mcp  the Slack/Box MCP server (from cuga-apps, branch sil-highlights-pilot)
#   cuga-core           CUGA, running the sil_highlights roster
#   cuga-events-svc     the eventing service (scheduler, Box watcher, /automate)
#
# Every step is idempotent and can be run alone:
#   ./deploy.sh env        # 1. write the three secret env files (make_env.py)
#   ./deploy.sh images     # 2. cloud-build both images (~15 min; built in the routing project,
#                          #    which has registry PUSH rights; ce-cugaplusplus only pulls)
#   ./deploy.sh mcp        # 3. create/update cuga-workplace-mcp
#   ./deploy.sh apps       # 4. create cuga-core + cuga-events-svc (../2_deploy.sh with overrides)
#   ./deploy.sh all        # 1-4 in order
#
# Needs: ibmcloud login --sso (account RIS3), the code-engine plugin, and the cuga-apps checkout
# at $CUGA_APPS (default: ../../../../cuga-apps/cuga-apps, i.e. a sibling of this repo).
# ============================================================
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)
DEPLOY_DIR=$(cd -- "$HERE/.." && pwd)
REPO=$(cd -- "$DEPLOY_DIR/../.." && pwd)
CUGA_APPS="${CUGA_APPS:-$(cd -- "$REPO/../cuga-apps/cuga-apps" 2>/dev/null && pwd || echo "")}"

TAG="${TAG:-sil-pilot}"
EVENTS_IMAGE="icr.io/routing_namespace/cuga-events:$TAG"
MCP_IMAGE="icr.io/routing_namespace/cuga-workplace-mcp:$TAG"
PULL_SECRET="icr-routing-pull"           # already in ce-cugaplusplus
MCP_APP="cuga-workplace-mcp"

target_routing() { ibmcloud target -r us-east -g routing >/dev/null; ibmcloud ce project select -n ce-project-routing >/dev/null; }
target_pilot()   { ibmcloud target -r eu-gb -g cugaplusplus >/dev/null; ibmcloud ce project select -n ce-cugaplusplus >/dev/null; }

step_env() { python3 "$HERE/make_env.py"; }

step_images() {
  [[ -d "$CUGA_APPS/mcp_servers/workplace" ]] || { echo "CUGA_APPS=$CUGA_APPS has no mcp_servers/workplace"; exit 1; }
  target_routing
  # a minimal context: the workplace server plus the two shared modules it imports
  ctx=$(mktemp -d -t wp-ctx-XXXX); trap 'rm -rf "$ctx"' RETURN
  mkdir -p "$ctx/apps" "$ctx/mcp_servers"
  cp "$CUGA_APPS/apps/__init__.py" "$CUGA_APPS/apps/_ports.py" "$ctx/apps/"
  cp "$CUGA_APPS/mcp_servers/__init__.py" "$ctx/mcp_servers/"
  rsync -a --exclude __pycache__ --exclude 'test_*.py' "$CUGA_APPS/mcp_servers/_core" "$CUGA_APPS/mcp_servers/workplace" "$ctx/mcp_servers/"
  echo "== building $MCP_IMAGE =="
  ibmcloud ce buildrun submit --name "cuga-workplace-mcp-build-$(date +%s)" --source "$ctx" \
    --strategy dockerfile --dockerfile mcp_servers/workplace/Dockerfile --image "$MCP_IMAGE" \
    --registry-secret icr-secret-1 --size medium --timeout 1200 --wait
  echo "== building $EVENTS_IMAGE (10-20 min) =="
  CUGA_CE_ADMIN=1 YES=1 IMAGE_REF="$EVENTS_IMAGE" "$DEPLOY_DIR/1_build_push_image.sh"
}

step_mcp() {
  target_pilot
  local envf="$DEPLOY_DIR/.env.ce.sil.workplace"
  if ibmcloud ce secret get -n sil-workplace-mcp-secrets >/dev/null 2>&1; then
    ibmcloud ce secret update --name sil-workplace-mcp-secrets --from-env-file "$envf" >/dev/null
  else
    ibmcloud ce secret create --name sil-workplace-mcp-secrets --from-env-file "$envf" >/dev/null
  fi
  local args=(--image "$MCP_IMAGE" --registry-secret "$PULL_SECRET" --port 29108
              --min-scale 1 --max-scale 1 --cpu 0.25 --memory 0.5G --env-from-secret sil-workplace-mcp-secrets)
  if ibmcloud ce app get -n "$MCP_APP" >/dev/null 2>&1; then
    ibmcloud ce app update --name "$MCP_APP" "${args[@]}" --env "DEPLOY_REV=$(date +%s)"
  else
    ibmcloud ce app create --name "$MCP_APP" "${args[@]}"
  fi
  local url; url=$(ibmcloud ce app get -n "$MCP_APP" --output url)
  echo "   $MCP_APP: $url   (health $(curl -s -o /dev/null -w '%{http_code}' "$url/health"), no-token $(curl -s -o /dev/null -w '%{http_code}' -X POST "$url/mcp"))"
}

step_apps() {
  CUGA_CE_ADMIN=1 YES=1 \
  REGION=eu-gb RESOURCE_GROUP_NAME=cugaplusplus CE_PROJECT_NAME=ce-cugaplusplus \
  REGISTRY_SECRET_NAME="$PULL_SECRET" IMAGE_REF="$EVENTS_IMAGE" \
  SECRET_NAME=sil-events-secrets CORE_SECRET_NAME=sil-core-secrets \
  ENV_CE_FILE="$DEPLOY_DIR/.env.ce.sil" CORE_ENV_FILE="$DEPLOY_DIR/.env.ce.sil.core" \
  URLS_ENV_FILE="$DEPLOY_DIR/.env.ce.sil.urls" \
  CE_ROSTER=events/examples/rosters/sil_highlights.yaml \
  MCP_SERVERS_FILE_IN_IMAGE=/app/src/cuga/backend/tools_env/registry/config/mcp_servers_sil_highlights.yaml \
    "$DEPLOY_DIR/2_deploy.sh"
  target_pilot
  # demo pacing: the Box watcher checks the folder every minute instead of every 5
  # "the Box folder" / "there" in /automate means the SIL folder unless a folder id is given
  ibmcloud ce app update -n cuga-events-svc --env EVENTS_BOX_POLL_MINUTES=1 --env BOX_FOLDER_ID=429994516382 >/dev/null
  echo "   cuga-events-svc: EVENTS_BOX_POLL_MINUTES=1, BOX_FOLDER_ID=429994516382"
}

case "${1:-}" in
  env) step_env ;;
  images) step_images ;;
  mcp) step_mcp ;;
  apps) step_apps ;;
  all) step_env; step_images; step_mcp; step_apps ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac

#!/usr/bin/env python3
"""Write the three secret env files for the SIL highlights pilot (ce-cugaplusplus).

Source: the routing deployment's `cuga-events-secrets` (project ce-project-routing, us-east), which
already holds the watsonx, Slack (eda-test bot) and Box (developer account) keys. Copied:
LLM + Slack + Box only. NOT copied: the routing Postgres DSN (two schedulers on one database would
fire each other's flows) and the Telegram/Discord/WhatsApp/GitHub tokens (two services long-polling
one bot fight over it). Generated fresh: GATEWAY_TOKEN, CUGA_SECRET_KEY, EVENTS_WEBHOOK_KEY,
WORKPLACE_MCP_TOKEN.

Output (all chmod 600, all matched by the repo's `events/deploy/.env.ce.*` gitignore rule):
  events/deploy/.env.ce.sil            → CE secret sil-events-secrets   (cuga-events-svc)
  events/deploy/.env.ce.sil.core       → CE secret sil-core-secrets     (cuga-core)
  events/deploy/.env.ce.sil.workplace  → CE secret sil-workplace-mcp-secrets (cuga-workplace-mcp)

Prints key NAMES only. Re-running mints NEW random keys; redeploy all three apps afterwards.
Needs: `ibmcloud login --sso` (the routing account).
"""
import base64
import json
import os
import secrets
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.dirname(HERE)  # events/deploy

NICK_EMAIL = os.environ.get("SIL_NICK_EMAIL", "anupama.murthi+vp@gmail.com")  # Demo VP, the lead
CHANNEL = os.environ.get("SIL_CHANNEL", "automation-strategy-test")


def _routing_secret() -> dict:
    subprocess.run(["ibmcloud", "target", "-r", "us-east", "-g", "routing"], check=True, capture_output=True)
    subprocess.run(["ibmcloud", "ce", "project", "select", "-n", "ce-project-routing"], check=True, capture_output=True)
    out = subprocess.check_output(["ibmcloud", "ce", "secret", "get", "-n", "cuga-events-secrets", "--output", "json"])
    raw = json.loads(out)["data"]

    def val(k):  # the CLI returns values base64-encoded in some versions and plain in others
        x = raw.get(k, "")
        try:
            y = base64.b64decode(x, validate=True).decode()
            return y if y.isprintable() else x
        except Exception:  # noqa: BLE001
            return x

    return {k: val(k) for k in raw}


def _write(name: str, pairs: list) -> None:
    path = os.path.join(OUT, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        for k, v in pairs:
            if not v or "\n" in v:
                sys.exit(f"{name}: {k} is empty or multi-line — fix the source secret first")
            f.write(f"{k}={v}\n")
    print(f"{path}\n   {' '.join(k for k, _ in pairs)}")


def _existing() -> dict:
    out = {}
    for name in (".env.ce.sil", ".env.ce.sil.core"):
        path = os.path.join(OUT, name)
        if os.path.exists(path):
            for line in open(path):
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    out.setdefault(k, v)
    return out


def main() -> None:
    src = _routing_secret()
    llm = ["AGENT_SETTING_CONFIG", "LLM_MODEL", "LLM_PROVIDER",
           "WATSONX_APIKEY", "WATSONX_PROJECT_ID", "WATSONX_SPACE_ID", "WATSONX_URL"]
    box = ["BOX_CLIENT_ID", "BOX_CLIENT_SECRET", "BOX_ENTERPRISE_ID"]
    # Reuse the tokens from earlier files: a rerun must not leave the running apps on old ones
    # (only the MCP app re-reads its secret on `deploy.sh mcp`). SIL_NEW_TOKENS=1 rotates them.
    old = {} if os.environ.get("SIL_NEW_TOKENS") else _existing()
    fresh = {
        "GATEWAY_TOKEN": old.get("GATEWAY_TOKEN") or secrets.token_urlsafe(32),
        "CUGA_SECRET_KEY": old.get("CUGA_SECRET_KEY") or base64.urlsafe_b64encode(os.urandom(32)).decode(),
        "EVENTS_WEBHOOK_KEY": old.get("EVENTS_WEBHOOK_KEY") or secrets.token_urlsafe(32),
        "WORKPLACE_MCP_TOKEN": old.get("WORKPLACE_MCP_TOKEN") or secrets.token_urlsafe(32),
    }
    _write(".env.ce.sil",
           [(k, src.get(k, "")) for k in llm + box + ["SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET"]]
           + [(k, fresh[k]) for k in ("GATEWAY_TOKEN", "CUGA_SECRET_KEY", "EVENTS_WEBHOOK_KEY")])
    _write(".env.ce.sil.core",
           [(k, src.get(k, "")) for k in llm]
           + [(k, fresh[k]) for k in ("GATEWAY_TOKEN", "CUGA_SECRET_KEY", "WORKPLACE_MCP_TOKEN")])
    _write(".env.ce.sil.workplace",
           [("WORKPLACE_MCP_TOKEN", fresh["WORKPLACE_MCP_TOKEN"]), ("SLACK_BOT_TOKEN", src.get("SLACK_BOT_TOKEN", ""))]
           + [(k, src.get(k, "")) for k in box]
           # guard rails: the bot may post only here and DM only the lead
           + [("WORKPLACE_SLACK_CHANNELS", CHANNEL), ("WORKPLACE_SLACK_DM_USERS", NICK_EMAIL)])


if __name__ == "__main__":
    main()

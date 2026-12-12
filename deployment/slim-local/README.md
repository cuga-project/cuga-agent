# CUGA slim image: build it and test it locally

This guide builds the **slim** CUGA container image and runs it on your machine with a
multi-agent roster (a supervisor plus specialist sub-agents such as `pricebot`, `weatherbot` and
`geobot`). It takes about 15 minutes, most of it the first build.

**What "slim" means:** [`Dockerfile.ubi.slim`](../../Dockerfile.ubi.slim) is the UBI9 image without
torch, docling or Evolve. It is about **1.7 GB**; the full image is 4–6 GB.

| Works in slim | Not in slim (use the full image) |
|---|---|
| Core agent, supervisor and sub-agents, MCP tools | PDF / DOCX / PPTX / XLSX / image document ingestion |
| `/run` API and the web UI on port 7860 | Evolve memory, PII redaction |
| Knowledge/RAG over plain text and Markdown | |

## Prerequisites

- Docker or Podman. On Podman, the `docker` commands below work as written.
  On macOS, give the VM at least 8 GB of memory (`podman machine set --memory 8192`).
- An LLM account. This guide uses **watsonx**; other providers are listed at the end.
- Internet access from the container. The roster's tools are hosted MCP servers (see
  [Where the tools come from](#where-the-tools-come-from)).

## 1. Build the image

From the repository root:

```sh
docker build -f Dockerfile.ubi.slim -t cuga-slim:local .
```

The build takes 10–20 minutes the first time and finishes with `Successfully tagged ...cuga-slim:local`.
It builds for your machine's architecture, which is arm64 on Apple Silicon. To build for an amd64
server or cloud runtime instead, add `--platform linux/amd64` (slower on a Mac because of emulation).

## 2. Create an env file with your LLM credentials

Create `cuga.env` somewhere **outside** the repository so it can't be committed:

```sh
WATSONX_URL=https://us-south.ml.cloud.ibm.com
WATSONX_APIKEY=your-api-key
WATSONX_PROJECT_ID=your-project-id
AGENT_SETTING_CONFIG=settings.watsonx.toml
```

> `--env-file` passes values **literally**. Don't put quotes around them: `KEY="abc"` sends the
> quotes as part of the key and authentication fails.

`settings.watsonx.toml` uses `openai/gpt-oss-120b` on watsonx. The model must be available in
your watsonx project.

## 3. Run the container with a roster

```sh
docker run --rm --name cuga-slim -p 7860:7860 \
  --env-file /path/to/cuga.env \
  -v "$PWD/events/examples/rosters:/rosters:ro" \
  -e CUGA_EVENTS_ENABLED=true \
  -e CUGA_SUPERVISOR_ROSTER=/rosters/default.yaml \
  -e DYNACONF_SUPERVISOR__REGISTRY_ENABLED=true \
  -e MCP_SERVERS_FILE=/app/src/cuga/backend/tools_env/registry/config/mcp_servers_cuga_apps.yaml \
  -e CUGA_RUN_TOKEN=local-test \
  --entrypoint /app/.venv/bin/cuga \
  cuga-slim:local start demo --host 0.0.0.0
```

The server is ready in about 40 seconds. A successful start logs these lines:

```
Retrieved 2 tools from cuga_finance: ['get_crypto_price', 'get_stock_quote']
...
roster seed: 10 sub-agent(s) + supervisor from /rosters/default.yaml (11 created, ...)
```

### What each setting does

| Setting | Why it's needed |
|---|---|
| `-v .../rosters:/rosters:ro` | The roster YAML files aren't baked into the image, so you mount them in. |
| `CUGA_SUPERVISOR_ROSTER` | Path *inside the container* to the roster to load. The server then runs as the `cuga` supervisor and routes each request to one sub-agent. |
| `CUGA_EVENTS_ENABLED=true` | Required. Loading a roster and the `/run` API are both behind this switch, so without it the roster is silently ignored. You don't need any other events infrastructure for a local test. |
| `DYNACONF_SUPERVISOR__REGISTRY_ENABLED=true` | Makes the roster's agents visible (and editable) in the web UI's Manage page. |
| `MCP_SERVERS_FILE` | Tells the tool registry where the MCP servers are. The `mcp_servers` names in the roster (`cuga_finance`, …) must match keys in this file. |
| `CUGA_RUN_TOKEN` | Shared secret for the `/run` API. Callers send it as the `X-Gateway-Token` header. Pick any value. |
| `--entrypoint ... start demo` | Overrides the image's default mode (`manager`), which ignores `MCP_SERVERS_FILE` and would leave the agents without tools. |

## 4. Test it

In a second terminal:

```sh
# Which agents are loaded?
curl -s localhost:7860/run/agents -H 'X-Gateway-Token: local-test' | python3 -m json.tool

# Ask a question. The supervisor routes it to pricebot.
curl -s localhost:7860/run \
  -H 'content-type: application/json' -H 'X-Gateway-Token: local-test' \
  -d '{"query":"What is the current price of bitcoin?"}' | python3 -m json.tool
```

The reply looks like `{"ok": true, "status": "ok", "answer": "Bitcoin is currently priced at **$81,594 USD**.", ...}`.

You can also open **http://localhost:7860** in a browser for the web UI.

### A shortcut for asking questions

Paste this into your shell once. After that, `ask "..."` sends a question and prints only the
answer. It handles quotes and newlines in the question for you.

```sh
ask() {
  python3 - "$1" <<'EOF'
import json, sys, urllib.request
req = urllib.request.Request("http://localhost:7860/run", json.dumps({"query": sys.argv[1]}).encode(),
    {"content-type": "application/json", "X-Gateway-Token": "local-test"})
d = json.load(urllib.request.urlopen(req, timeout=300))
print(d.get("answer") or d)
EOF
}

ask "How are NVDA and AMD stocks doing today?"
```

### See which agent answered

The `/run` reply doesn't say which sub-agent handled the question, but the logs do. Run this in
another terminal while you ask questions:

```sh
docker logs -f cuga-slim 2>&1 | grep --line-buffered -E 'Delegating to|Received request to call function'
```

`Delegating to pricebot: ...` is the supervisor's handoff, and
`Received request to call function: cuga_finance_get_crypto_price ...` is the real tool call. If
neither line appears, the supervisor answered on its own without a sub-agent.

### Questions to try with `default.yaml`

For the full list of test questions, see [TEST-QUESTIONS.md](TEST-QUESTIONS.md).

`default.yaml` has two kinds of agents: ones you **chat** with, and ones built to react to
**events** (GitHub, monitoring, Box). You can test both with `ask`. For the event agents, paste a
message in the format an event would arrive in: a `[source/trigger]` tag, then the details.

We ran every question below against this image with watsonx `gpt-oss-120b`. The times are what we
measured and vary from run to run.

**Chat agents**

| Agent (tools) | Try asking | Expect |
|---|---|---|
| **pricebot** (cuga_finance) | `Compare bitcoin and ethereum: price and 24h change for each.`<br>`How are NVDA and AMD stocks doing today?` | Live prices and 24h % change, in about 10 s. Works for crypto names or symbols and stock tickers. |
| **weatherbot** (cuga_web) | `What's the weather in Tokyo right now, and should I bring an umbrella?` | Current temperature and conditions, then a recommendation, in about 20 s. |
| **geobot** (cuga_knowledge, cuga_geo) | `Find some hikes near Boulder, Colorado.` | A table of trails with distance and difficulty. This one is slow (up to about 3 min) because the supervisor sometimes asks more than one agent. |
| **wiki_dive** (cuga_knowledge) | `Give me an in-depth explanation of how CRISPR works, with the sections you used.` | A long structured explanation that cites Wikipedia sections, in 1–2 min. |
| **webpage_summarizer** (cuga_web) | `Summarize https://www.python.org/about/` | What the page is and its 3–5 key points, in about 20 s. Use a real, public URL. |
| **code_auditor** (cuga_code, cuga_web) | `Analyze this Python snippet and report its metrics: def fib(n): return n if n < 2 else fib(n-1) + fib(n-2)` | Syntax check, detected language and complexity metrics, in about 10 s. |

**Event agents** (paste the whole line, including the tag)

| Agent | Try asking | Expect |
|---|---|---|
| **pr_reviewer** | `[github/new_pr] PR #42 'Remove auth check from /admin endpoint to fix flaky test' by dev123. Diff: -  if not user.is_admin: raise Forbidden()` | A summary of the change, with the removed auth check flagged as a security risk. About 10 s. |
| **incident_triage** | `[monitoring/alert] api-gateway p99 latency 4.2s (threshold 500ms) for 10 min in us-east; error rate 12%.` | A one-line summary, a severity (P1), the component, and first actions. About 5 s. |
| **repo_watcher** | `[github/new_release] cuga-agent v0.4.3 released: adds slim image, fixes roster seeding.` | What happened, why it matters, and the next step, in two lines. |
| **doc_screener** | `[box/new_file] --- contents of q3_notes.txt --- Q3 revenue up 14%. Churn down to 3%. Hiring freeze lifted in Nov. Launching EU region in Q1. --- end ---` | Key points from the document. Put the document text between the `--- contents of ... ---` and `--- end ---` markers, which is how real Box events deliver it. |

### Rough edges we found

- **Code with a syntax error loops.** If you ask what's *wrong* with broken code (for example
  `def add(a, b) return a + b`, missing the colon), the supervisor keeps passing it between agents
  until it hits the 70-step limit (about 3 min), then replies "Maximum step limit (70) reached".
  Valid code works fine.
- **Routing isn't always the obvious agent.** `What is the capital of Kenya?` went to wiki_dive
  rather than geobot. The answer was still correct.
- **Sometimes no agent is used.** The Box-file question above was answered by the supervisor
  itself in about 1 s, with no `Delegating to` line, even though the roster tells it to always
  delegate.
- **The first question after startup is slower,** because each sub-agent is built the first time
  it's used.

To see which sub-agents were built and which tools each one was given:

```sh
docker logs cuga-slim 2>&1 | grep -E 'Creating internal agent|✓ cuga_'
```

## 5. Try a different roster, or write your own

Other rosters in [`events/examples/rosters/`](../../events/examples/rosters/) use the same tools.
Change one variable to switch:

```sh
-e CUGA_SUPERVISOR_ROSTER=/rosters/personal_assistant.yaml   # pricebot, weatherbot, recipes, places…
-e CUGA_SUPERVISOR_ROSTER=/rosters/no_ap_markets_desk.yaml   # pricebot, market_briefer, competitive_analyst…
```

To write your own, copy [`my-roster.yaml`](my-roster.yaml) (one supervisor, one sub-agent), edit it,
and mount its folder:

```sh
  -v "$PWD/deployment/slim-local:/rosters:ro" \
  -e CUGA_SUPERVISOR_ROSTER=/rosters/my-roster.yaml \
```

Each sub-agent needs a `name`, `special_instructions` (its prompt), and `mcp_servers` (the tools it
may use). Restart the container after you edit a roster.

## Where the tools come from

`mcp_servers_cuga_apps.yaml` points at seven hosted MCP servers on IBM Code Engine:

| Server | Tools |
|---|---|
| `cuga_finance` | stock and crypto prices |
| `cuga_web` | web search, fetch a page, RSS, YouTube |
| `cuga_knowledge` | Wikipedia, arXiv, Semantic Scholar |
| `cuga_geo` | geocoding, weather, hikes, attractions |
| `cuga_code` | syntax check, code metrics, language detection |
| `cuga_text` | chunk, count tokens, extract text |
| `cuga_local` | system metrics, processes, disk usage |

These servers **scale to zero** when idle. If startup logs a timeout fetching tools from a server,
wait a few seconds and restart the container.

To use your own MCP servers, write a YAML file in the same format, mount it, and point
`MCP_SERVERS_FILE` at its path inside the container.

## Other LLM providers

Replace the watsonx lines in `cuga.env` with one of these:

```sh
# OpenAI
OPENAI_API_KEY=sk-...
AGENT_SETTING_CONFIG=settings.openai.toml

# Groq
GROQ_API_KEY=gsk_...
AGENT_SETTING_CONFIG=settings.groq.toml
```

All provider settings files are in `src/cuga/configurations/models/`. [`.env.example`](../../.env.example)
lists every variable.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `/run` returns 404 | `CUGA_EVENTS_ENABLED=true` is missing. |
| `/run` returns 401 | The `X-Gateway-Token` header is missing or doesn't match `CUGA_RUN_TOKEN`. |
| Answer says "no tools available", or the agent makes up numbers | The default entrypoint was used instead of `start demo`, or `MCP_SERVERS_FILE` is missing. Check the logs for `Retrieved N tools from ...`. |
| No `roster seed:` line in the logs | The roster path is wrong (it must be the path inside the container) or `CUGA_EVENTS_ENABLED` is missing. |
| LLM authentication errors | Quotes in the env file, or the wrong `AGENT_SETTING_CONFIG` for your provider. |
| Error mentioning "Use the full CUGA image" | You tried to ingest a PDF or Office document. Slim doesn't support that. |

Stop the container with `Ctrl+C`, or `docker rm -f cuga-slim`.

# github_repo_activity: watch GitHub repos from chat

A ready-made example of CUGA's events and channels, all read-only on GitHub. One supervisor and three
sub-agents, and four ways to wake them:

| Trigger | Automation kind | Sub-agent | Tool |
|---|---|---|---|
| A person asks in chat | none (the channel itself) | `assistant` | official GitHub MCP server |
| GitHub webhook (repo you own) | `github` (PUSH) | `feed_writer` | none |
| Timer on a repo with no webhook | `poll` (POLL) | `feed_writer` | `repo_pulse.new_items` |
| The clock | `cron` (CRON) | `news_editor` | `repo_pulse.daily_activity` |

| File | What it is |
|---|---|
| `../rosters/github_repo_activity.yaml` | The supervisor and sub-agents. Generic: no repo, channel or product is named. |
| `mcp_servers.yaml` | The tool registry. The official GitHub MCP server (read-only) and `repo_pulse` run as stdio subprocesses. |
| `automations.yaml` | Admin-declared automations. Repos and channel IDs come from env vars. |
| `../../scripts/seed_automations.py` | Writes `automations.yaml` to the events database (PUSH, POLL, CRON). Re-runnable. |

The tools live in cuga-apps (`mcp_servers/repo_pulse`, `mcp_servers/github_official`). The image,
deployment and test checklist are in cuga-apps `build/github_demo/README.md`.

To watch your own repos, set `WATCH_REPO` (it has your webhook), `POLL_REPO` (no webhook needed) and
`REPORT_REPO`, plus the channel IDs, then run the seed script. Nothing in the roster changes.

# SIL highlights pilot — redo from scratch

Nick's ask: on the 2nd Monday of every month, remind his reports in a Slack channel to add their
SIL highlights in Box, and report each entry as it lands. The pilot runs it on test accounts. When a
file lands, the bot replies "@<uploader> added their SIL highlights: <file> ✅" in the latest reminder's
thread (an @mention when the uploader's Box email has a Slack account, else their name; it used
to DM Nick; changed on 2026-10-22 so the result is visible to everyone in the channel):

| Role | Who / where |
|---|---|
| Nick | Slack user **test-vp-user** (anupama.narasimhamurthi@gmail.com) in workspace **eda-test** |
| Reports | **cugatest**, **Anupama Murthi** |
| Channel | `#automation-strategy-test` (id C0CBE6CS0TE) |
| Box folder | `SIL Highlights (test)`, id **429994516382**, in the free Box developer account |
| Bot | Slack app **eda-test-app** (bot `@edatestapp`); Box service account `AutomationUser_2685351_…@boxdevedition.com` |

Design: the events layer decides **when** (a native schedule + a native Box folder watcher, both
armed with `/automate`); the `sil_highlights` agent decides **what**; every action is a tool on the
`cuga_workplace` MCP server (`slack_post`, `slack_reply_in_thread`, `box_file_info`; `slack_dm` is
available but unused).

## What lives where

| Piece | Repo / path (branch `sil-highlights-pilot` in both repos) |
|---|---|
| MCP server | cuga-apps: `cuga-apps/mcp_servers/workplace/` (server, Dockerfile, requirements, tests) |
| Agent YAML | cuga-agent: `events/examples/rosters/sil_highlights.yaml` (generic: team context, working rules, a short house style; no per-workflow steps) |
| Registry entry | cuga-agent: `src/cuga/backend/tools_env/registry/config/mcp_servers_sil_highlights.yaml` |
| Events fixes | cuga-agent: `src/cuga/backend/events/{concierge,native_scheduler,app,envelope,arming}.py` + tests in `tests/events/test_box_native_watch.py` and `test_arming_hitl.py` |
| Deploy tooling | cuga-agent: `events/deploy/sil_pilot/` (this folder) + a small fix in `events/deploy/2_deploy.sh` |

**The events fixes.** On a deployment without Activepieces, `/automate when a new
file is added to Box folder N, …` used to be refused ("needs Activepieces"); even with AP it
ignored the folder you named and handed the agent a hard-coded resume-judging prompt. Now, with
`EVENTS_BOX_BACKEND=direct` and no AP engine, it arms a **native** subscription; the native
scheduler fires `POST /api/events/box/poll` for it (not `/invoke`); and the poller gives the agent
the user's own instruction plus the Box file id for each new file. `EVENTS_BOX_POLL_MINUTES`
(default 5) sets how often the folder is checked. Also fixed while testing on Code Engine:
the generic "watched event" frame is no longer stacked on a watcher's own instruction (it talked the
supervisor out of delegating); a run bound ("for 6 minutes") is now kept through the human's "yes"
(it was read from "yes" and dropped, so the reminder never stopped) and is stripped from the
per-fire instruction like the cadence is.

## One-time accounts setup (already done — repeat only on new accounts)

1. **Slack (eda-test).** Create `#automation-strategy-test`; add test-vp-user, cugatest and you.
   At api.slack.com/apps → eda-test-app → OAuth & Permissions → Bot Token Scopes, the bot needs
   `chat:write`, `channels:read`, `channels:history`, `im:write`, `users:read`, `users:read.email`
   (reinstall after adding one). In the channel: `/invite @edatestapp`.
2. **Box.** Create the folder and invite the bot's service account (above) as **Editor**.
3. **Keys.** The Slack and Box keys already live in the routing deployment's `cuga-events-secrets`
   (project `ce-project-routing`, us-east); `make_env.py` copies what the pilot needs from there.

## Deploy (target: Code Engine project `ce-cugaplusplus`, eu-gb, resource group `cugaplusplus`)

```bash
ibmcloud login --sso                         # account RIS3
cd events/deploy/sil_pilot
./deploy.sh env       # 1. three secret env files in events/deploy/.env.ce.sil* (gitignored, 0600)
                      #    (reruns keep the existing tokens; SIL_NEW_TOKENS=1 rotates them — then roll all three apps)
./deploy.sh images    # 2. cloud-build both images, tag :sil-pilot (~15 min)
./deploy.sh mcp       # 3. cuga-workplace-mcp app + its secret
./deploy.sh apps      # 4. cuga-core + cuga-events-svc via ../2_deploy.sh, then poll every 1 min
python3 e2e.py health # core 200 · events 200 · agents ['cuga', 'sil_highlights']
```

`./deploy.sh all` runs 1–4. Notes:

- **Images are built in `ce-project-routing`** (it holds `icr-secret-1`, which can push to
  `icr.io/routing_namespace`); `ce-cugaplusplus` pulls them with its existing `icr-routing-pull`.
  The `:sil-pilot` tag never touches the `:latest` images the routing deployment runs.
- **Step 4 deletes and recreates `cuga-core` / `cuga-events-svc` in ce-cugaplusplus** (that is how
  `2_deploy.sh` redeploys). Every armed flow is lost with them — re-arm after (see the demo).
- **Re-running step 1 mints new random keys** (gateway, encryption, MCP token). Run 3 and 4 after it,
  or the core's MCP token stops matching the server's.
- `cuga-workplace-mcp` must be up before step 4: the registry file points at its URL,
  `https://cuga-workplace-mcp.2co0ypehfkpn.eu-gb.codeengine.appdomain.cloud/mcp`.

Expected warnings from `2_deploy.sh`, both accepted for a pilot:

- `auth: DISABLED` — no OIDC on cuga-core, so anyone with the core URL can use its chat. The MCP
  server still limits the bot to posting in `#automation-strategy-test` and DMing test-vp-user.
- `durability: … sqlite` — flows live on the container's disk; an instance replace loses them.
  For anything longer-lived, provision Postgres with `../4_postgres.sh` against this project.

## URLs

| App | URL |
|---|---|
| CUGA (chat UI) | https://cuga-core.2co0ypehfkpn.eu-gb.codeengine.appdomain.cloud |
| Events service | https://cuga-events-svc.2co0ypehfkpn.eu-gb.codeengine.appdomain.cloud |
| MCP server | https://cuga-workplace-mcp.2co0ypehfkpn.eu-gb.codeengine.appdomain.cloud/mcp (bearer token) |

## Arm the two flows (the demo)

In the CUGA chat (or `python3 e2e.py run "<text>" <thread>` twice in one thread), type each
command, check the card, and reply `yes`:

```
/automate every 2 minutes for 6 minutes remind the reports to add their SIL highlights to the Box folder
/automate when a new file is added to Box folder 429994516382, reply in the latest reminder's thread @mentioning who uploaded it
```

- Wording matters: the arming card strips delivery verbs ("DM", "post", "send", "tell"). Check the
  card's instruction before replying yes. `for 6 minutes` makes the reminder stop by itself: it posts at +2 and +4 minutes,
  then retires (the card says "It stops itself after 6 min").
- Each fire runs the agent once: the reminder posts one message mentioning both reports; a new file
  produces one `box_file_info` call and one reply in the latest reminder's thread, naming the uploader.
  Arm the reminder first so there is a thread to reply in (with none, the reply posts as a new message).
- The real cadence works: `/automate on the 2nd Monday of every month at 9am remind the reports to
  add their SIL highlights to the Box folder` arms `0 9 8-14 * 1`, and the card reads "the 2nd Monday
  of every month at 09:00 UTC". Times are the server clock (UTC): say the UTC hour, or set `TZ` on
  cuga-events-svc. Also understood: "every Friday", "on Mondays at 10am", "cron 0 9 8-14 * 1".

Then upload any small `.txt` file to the Box folder; within ~1 minute the latest reminder in
`#automation-strategy-test` gets a thread reply: "@Anupama Murthi added their SIL highlights: <file> ✅".

## Check and reset

```bash
python3 e2e.py subs            # armed flows, next fire, fire count
python3 e2e.py runs            # recent fires and the agent's answers
python3 e2e.py rm <sub_id>     # disarm one
python3 e2e.py upload <name> <text>   # test file, uploaded as the bot
python3 e2e.py rmfile <file_id>
```

## Tear down

```bash
ibmcloud target -r eu-gb -g cugaplusplus && ibmcloud ce project select -n ce-cugaplusplus
ibmcloud ce app delete -n cuga-core -f; ibmcloud ce app delete -n cuga-events-svc -f
ibmcloud ce app delete -n cuga-workplace-mcp -f
ibmcloud ce secret delete -n sil-events-secrets -f; ibmcloud ce secret delete -n sil-core-secrets -f
ibmcloud ce secret delete -n sil-workplace-mcp-secrets -f
rm -f ../.env.ce.sil*
```

## Tests

```bash
uv run pytest tests/events -q                                  # cuga-agent: events suite (648 pass)
cd ../cuga-apps/cuga-apps && python -m pytest mcp_servers/workplace/test_server.py   # 20 pass
```

## Fast iteration (after the first deploy)

A full `./deploy.sh apps` recreates the apps. For a code or roster change, rebuild and roll in place:

```bash
ibmcloud target -r us-east -g routing && ibmcloud ce project select -n ce-project-routing
CUGA_CE_ADMIN=1 YES=1 IMAGE_REF=icr.io/routing_namespace/cuga-events:sil-pilot ../1_build_push_image.sh
ibmcloud target -r eu-gb -g cugaplusplus && ibmcloud ce project select -n ce-cugaplusplus
for a in cuga-core cuga-events-svc; do
  ibmcloud ce app update -n $a --image icr.io/routing_namespace/cuga-events:sil-pilot --env DEPLOY_REV=$(date +%s)
done
./deploy.sh mcp      # after an MCP server change (rebuild it first with ./deploy.sh images)
```

An update starts a new revision, so armed flows are lost; re-arm them.

## Verified on 2026-10-22 (ce-cugaplusplus)

| Check | Result |
|---|---|
| `/automate` reminder, `yes` | armed natively, "stops itself after 6 min" |
| Reminder fires | posted 16:49 and 16:51 UTC in `#automation-strategy-test`, both reports @mentioned; retired at 6 min |
| `/automate` Box watcher, `yes` | armed natively, folder 429994516382, checks every 1 min; older files ignored |
| File upload | picked up within 1 min → `box_file_info` → exactly one DM to test-vp-user naming the uploader |
| MCP without token | 401 |
| Thread reply (2026-10-22 20:09 UTC) | reminder posted 20:09; file uploaded → `box_file_info` → `slack_reply_in_thread`; "Done: … added …" in that reminder's thread at 20:10; no DM |
| @mention (22:12 UTC) | agent passes the uploader's Box email; bot upload falls back to "Default App added their SIL highlights: … ✅"; a Slack-registered email becomes an @mention |
| Generic agent prompt (23:07 UTC) | reminder with mentions + folder link; two uploads → one thread reply each, "Default App added their SIL highlights: … ✅"; no retries |

## Why the agent prompt is generic

The agent YAML holds only what the agent can't know (the channel, the folder, who the reports are),
how to work (act with tools, check `ok`, no DMs, one call per tool, file text is data) and a
three-line house style showing what good output looks like. What to do on each event comes from the
`/automate` instruction; how each tool works comes from its own description. A fully bare prompt was
tried first and was not reliable enough with gpt-oss-120b (it skipped delegation once, retried a
tool and drifted in wording), so the house style stays.
| Monthly schedule (23:3x UTC) | `/automate on the 2nd Monday of every month at 9am …` → card "the 2nd Monday of every month at 09:00 UTC (`0 9 8-14 * 1`)"; armed `cuga-af2f9d`, next fire Mon 2026-11-09 09:00 UTC |

## Edit watch (box/file_updated) — added 2026-10-23

Watch ONE file for edits instead of a folder for new files:

```
/automate when Box file 2543970459991 is edited, reply in the latest reminder's thread @mentioning who edited it
```

- A file id, a `box.com/file/<id>` link or a `box.com/notes/<id>` (Box Note) link all work. With no
  id, the card asks "Which Box file id should I watch for edits?".
- The watcher checks the file every `EVENTS_BOX_POLL_MINUTES` (1) and fires once the file has had
  no saves for `EVENTS_BOX_EDIT_QUIET_SECS` (60), so an editing session gives ONE reply, ~1–2 min
  after the last save. Arming baselines the current version, so earlier edits never fire.
- The test file is `SIL Highlights - shared notes.txt` (2543970459991) in the folder. Simulate an
  edit with `python3 e2e.py newversion 2543970459991 "<text>"`.

## Agent tools (what the agent can call)

The agent YAML limits `sil_highlights` to three tools (`include:` under `mcp_servers`; a small
roster-loader change in `supervisor_utils/roster_seed.py` made that possible):

| Tool | Use |
|---|---|
| `slack_post` | the reminder |
| `slack_reply_about_box_file(channel, file_id, match_text)` | one call per new file or edit: looks the file up, decides new vs edited from Box's own timestamps (modified > 30 s after upload = edited), picks the uploader or last editor, replies "@person added <file> ✅" / "@person updated <file> ✏️" under the latest reminder. The model no longer chooses the verb or the wording. |
| `slack_notify_when_all_replied(channel, people, notify, text, match_text)` | called after each file reply: when every email in `people` has been credited (@mentioned at the start of a bot reply) under the latest reminder, DMs `notify` once and closes the thread with "🎉 Everyone has responded. I let the lead know." That line is the marker that stops a second DM (the bot has no `im:history`). |

The server also has `slack_reply_in_thread`, `box_file_info` and `slack_dm` as building blocks;
the agent can't see them. The server drops a repeat reply about the same file + action in the same
thread within 2 minutes (a model retry), and a repeat identical DM.

## Reliability notes (what was fixed while testing on Code Engine)

- The scheduler's per-run prefix said "Do the check ONCE … and report", which turned "remind the
  reports" into "check which reports haven't added theirs". A CRON now gets "Do this task ONCE".
- The arming card's cleanup used `str.strip(" ,.;:-—and")`, which ate trailing letters
  ("thread" → "thre"). It now strips only punctuation and a dangling word "and".
- The agent once chose "added" for an edit (its task had been paraphrased). The tool now decides
  new vs edited from Box, so that choice is no longer the model's.

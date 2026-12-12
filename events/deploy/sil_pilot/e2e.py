"""End-to-end check of the SIL highlights pilot on ce-cugaplusplus.

  python e2e.py health                 # both apps up, roster loaded, MCP reachable
  python e2e.py run "<text>" [thread]  # one /run turn on cuga-core (prints the answer)
  python e2e.py subs                   # armed flows on the events service
  python e2e.py runs                   # recent fired runs
  python e2e.py rm <sub_id>            # disarm one flow
  python e2e.py upload <name> <text>   # put a file in the Box folder as the bot (test only)
  python e2e.py rmfile <file_id>       # delete that file again
  python e2e.py newversion <file_id> <text>   # "edit" a file: upload a new version as the bot

Reads GATEWAY_TOKEN from events/deploy/.env.ce.sil and the Box keys from .env.ce.sil.workplace (both
written by make_env.py). URLs default to the ce-cugaplusplus routes; override with env CORE / EVENTS.
Never prints secrets.
"""
import json, os, secrets, sys, time, urllib.parse, urllib.request

DEPLOY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVENTS_ENV = os.environ.get("SIL_EVENTS_ENV", os.path.join(DEPLOY, ".env.ce.sil"))
WORKPLACE_ENV = os.environ.get("SIL_WORKPLACE_ENV", os.path.join(DEPLOY, ".env.ce.sil.workplace"))
ENV = dict(l.rstrip("\n").split("=", 1) for l in open(EVENTS_ENV) if "=" in l)
GW = ENV["GATEWAY_TOKEN"]
CORE = os.environ.get("CORE", "https://cuga-core.2co0ypehfkpn.eu-gb.codeengine.appdomain.cloud").rstrip("/")
EVENTS = os.environ.get("EVENTS", "https://cuga-events-svc.2co0ypehfkpn.eu-gb.codeengine.appdomain.cloud").rstrip("/")
FOLDER = "429994516382"


def call(method, url, body=None, headers=None, timeout=300):
    h = {"X-Gateway-Token": GW, "Content-Type": "application/json", **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode()
            return r.status, (json.loads(txt) if txt.strip().startswith(("{", "[")) else txt)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:400]


def box_token():
    env = dict(l.rstrip("\n").split("=", 1) for l in open(WORKPLACE_ENV) if "=" in l)
    form = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": env["BOX_CLIENT_ID"],
                                   "client_secret": env["BOX_CLIENT_SECRET"], "box_subject_type": "enterprise",
                                   "box_subject_id": env["BOX_ENTERPRISE_ID"]}).encode()
    return json.load(urllib.request.urlopen(urllib.request.Request("https://api.box.com/oauth2/token", data=form)))["access_token"]


cmd = sys.argv[1]
if cmd == "health":
    for name, url in (("core", f"{CORE}/health"), ("events", f"{EVENTS}/health")):
        print(name, call("GET", url, timeout=60)[0])
    st, j = call("GET", f"{CORE}/run/agents", timeout=120)
    print("agents:", st, [a.get("name") for a in (j.get("agents") or [])] if isinstance(j, dict) else j)
    st, j = call("GET", f"{EVENTS}/api/events/status", timeout=60)
    print("events status:", st, json.dumps(j.get("durability") if isinstance(j, dict) else j))
elif cmd == "run":
    thread = sys.argv[3] if len(sys.argv) > 3 else f"e2e-{int(time.time())}"
    t0 = time.time()
    st, j = call("POST", f"{CORE}/run", {"query": sys.argv[2], "thread_id": thread}, timeout=600)
    print(f"[{st} in {time.time()-t0:.0f}s thread={thread}]")
    print(j.get("answer") if isinstance(j, dict) else j)
elif cmd == "subs":
    st, j = call("GET", f"{EVENTS}/api/events/subscriptions")
    for s in (j.get("subscriptions") or j.get("items") or []) if isinstance(j, dict) else []:
        print(s.get("id"), s.get("mode"), s.get("backend"), s.get("source_connector"), s.get("interval_seconds"),
              "next_in=%ss" % int((s.get("next_fire") or 0) - time.time()), "fires=", s.get("fire_count"),
              "| prompt:", (s.get("prompt") or "")[:90])
    if st != 200 or not isinstance(j, dict):
        print(st, j)
elif cmd == "runs":
    st, j = call("GET", f"{EVENTS}/api/events/runs?limit=10")
    for r in (j.get("runs") or j.get("items") or []) if isinstance(j, dict) else []:
        print(str(r.get("started_at") or "")[11:19], r.get("status"), r.get("mode"), r.get("event_kind") or r.get("kind"),
              "|", (r.get("utterance") or "")[:60].replace("\n", " "), "=>", (r.get("answer") or "")[:200].replace("\n", " "))
    if st != 200 or not isinstance(j, dict):
        print(st, j)
elif cmd == "rm":
    print(call("DELETE", f"{EVENTS}/api/events/subscriptions/{sys.argv[2]}"))
elif cmd == "upload":
    tok, name, text = box_token(), sys.argv[2], sys.argv[3]
    b = "----e2e" + secrets.token_hex(6)
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"attributes\"\r\n\r\n"
            + json.dumps({"name": name, "parent": {"id": FOLDER}})
            + f"\r\n--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: text/plain\r\n\r\n{text}\r\n--{b}--\r\n").encode()
    up = json.load(urllib.request.urlopen(urllib.request.Request(
        "https://upload.box.com/api/2.0/files/content", data=body,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": f"multipart/form-data; boundary={b}"})))
    print("uploaded", up["entries"][0]["id"], name)
elif cmd == "newversion":
    tok, fid, text = box_token(), sys.argv[2], sys.argv[3]
    b = "----e2e" + secrets.token_hex(6)
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"attributes\"\r\n\r\n{{}}"
            f"\r\n--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"v.txt\"\r\n"
            f"Content-Type: text/plain\r\n\r\n{text}\r\n--{b}--\r\n").encode()
    up = json.load(urllib.request.urlopen(urllib.request.Request(
        f"https://upload.box.com/api/2.0/files/{fid}/content", data=body,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": f"multipart/form-data; boundary={b}"})))
    e = up["entries"][0]
    print("new version of", e["id"], e["name"], "modified_at", e.get("modified_at"))
elif cmd == "rmfile":
    tok = box_token()
    urllib.request.urlopen(urllib.request.Request(f"https://api.box.com/2.0/files/{sys.argv[2]}", method="DELETE",
                                                  headers={"Authorization": f"Bearer {tok}"}))
    print("deleted", sys.argv[2])

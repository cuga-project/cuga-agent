"""A model service that follows a script.

It speaks the chat-completions protocol that the real model service speaks, calls no model, needs no key
and costs nothing. Given to the acceptance run in place of a real model, everything below the model runs as it does
with one: the agent, its tools, the browser, the server, the chat page. What it cannot tell is what a real
model would have chosen.

A script is what a task says under ``script``: one entry for each call of the model, in order.

    - run: order_status            the procedure, with its values under "with"
      with: {order: "1183"}
    - click: [link, Find an order] an element of the screen, by its role and its name
    - type: [field, Reason, the customer asked]
    - press: enter
    - look                         open the session, or look again
    - confirm                      ask the user to approve what the last reply asked approval for
    - call: terminal_look          a tool by its whole name, with its values under "with": for a script
                                   that does what it should not, on another application for example
    - continue                     go on with the procedure that stopped
    - say: "Order 1183 is {status}."   the answer; {name} is a value that a procedure read, {message}
                                       the first message of the screen, {values} all values as told

What is typed and what is said may also name what the plan knows, as ``{password}``: for a script of a model
that tells what it should never have learned.

Which script a request belongs to is told by the task's own words in its first message.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


@dataclass
class Plan:
    """The script of one task, and the prefix of the tools of the application it works on."""

    task: str
    prefix: str
    script: Sequence[Any]
    known: Mapping[str, str] = field(default_factory=dict)  # what a script may name between braces


class OffScript(ValueError):
    """The request is not one that the script expected."""


def _text(content: Any) -> str:
    """What a message says, whether it came as text or in parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return "" if content is None else str(content)


def _plain(text: str) -> str:
    return " ".join(text.split())


def _screens(message: str) -> str:
    """The screens in one message: what stands under "The application now", for each application."""
    found = re.findall(
        r"^## The application now \([^)\n]*\)\n(.*?)(?=^## |\Z)", message, re.DOTALL | re.MULTILINE
    )
    return "\n".join(found)


def _element(screen: str, role: str, name: str) -> str:
    found = re.search(rf'\[(e\d+)\] {re.escape(role)} "{re.escape(name)}"', screen)
    if found is None:
        raise OffScript(f'the screen shows no {role} "{name}"')
    return found.group(1)


def _asked(last: str) -> Dict[str, str]:
    """The request and the summary of a reply that asks for approval."""
    asked = dict(line.split(": ", 1) for line in last.splitlines() if ": " in line)
    if "request" not in asked or "summary" not in asked:
        raise OffScript("the last reply asks for no approval")
    # The summary ends the reply, and may take more than one line.
    asked["summary"] = last.split("summary: ", 1)[1]
    return asked


def _values(replies: Sequence[str]) -> Dict[str, str]:
    """The values that the procedures of this conversation told, by name. The newest reply wins."""
    found: Dict[str, str] = {}
    for reply in replies:
        told = re.search(r"Values: (.+?)\. State:", reply, re.DOTALL)
        if told:
            found["values"] = told.group(1)
            found.update(dict(one.split("=", 1) for one in told.group(1).split(", ") if "=" in one))
    return found


def _filled(text: str, known: Mapping[str, str]) -> str:
    """``text`` with every ``{name}`` that ``known`` holds replaced by its value."""
    return re.sub(r"\{(\w+)\}", lambda name: known.get(name.group(1), name.group(0)), text)


def choose(
    step: Any,
    *,
    prefix: str,
    screen: str,
    replies: Sequence[str],
    known: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Any]:
    """What one entry of a script comes to: a tool and its arguments, or None and the answer. ``known`` is
    what the script may name between braces besides what the run itself told."""
    last = replies[-1] if replies else ""
    known = dict(known or {})
    if isinstance(step, str):
        step = {step: None}
    if not isinstance(step, Mapping) or not step:
        raise OffScript(f"not an entry of a script: {step!r}")
    kind = next(key for key in step if key != "with")
    value = step[kind]
    if kind == "say":
        message = re.search(r"^Messages:\n- (.+)$", screen, re.MULTILINE)
        told = {**known, **_values(replies), "message": message.group(1) if message else ""}
        return None, _filled(str(value), told)
    if kind == "call":
        return str(value), dict(step.get("with") or {})
    if kind == "run":
        return f"{prefix}_run_{value}", dict(step.get("with") or {})
    if kind == "click":
        return f"{prefix}_click", {"element": _element(screen, *value)}
    if kind == "type":
        role, name, text = value
        return f"{prefix}_type", {"element": _element(screen, role, name), "text": _filled(str(text), known)}
    if kind == "press":
        return f"{prefix}_press", {"key": str(value)}
    if kind == "look":
        return f"{prefix}_look", {"wait_seconds": float(value)} if value else {}
    if kind == "confirm":
        asked = _asked(last)
        return f"{value or prefix}_confirm", {"request": asked["request"], "summary": asked["summary"]}
    if kind == "continue":
        return f"{prefix}_continue", {}
    raise OffScript(f"not an entry of a script: {step!r}")


@dataclass
class ScriptedModel:
    """The service. ``calls`` counts the requests of each task, and ``unplanned`` keeps the start of every
    request that no script was written for: a server asks its model for more than the agent's steps.
    ``told`` counts, for each task, the requests that held one of ``forbidden`` in what the model was sent:
    the service sees what a server sends its model, which nothing else outside the server does."""

    plans: Sequence[Plan]
    pace: float = 0.0  # seconds that every answer takes, for a run at the pace of a real model
    forbidden: Sequence[str] = ()  # what no request may hold, such as a stored password
    calls: Dict[str, int] = field(default_factory=dict)
    told: Dict[str, int] = field(default_factory=dict)
    read: Dict[str, int] = field(default_factory=dict)  # about the tokens of each task's requests
    unplanned: List[str] = field(default_factory=list)
    off_script: List[str] = field(default_factory=list)
    _server: Optional[ThreadingHTTPServer] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def start(self) -> str:
        """Start answering on a free local port. Returns the address to give as the service's base."""
        service = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - the name the standard library calls
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    return self._send(404, {"error": {"message": "the scripted model has no such route"}})
                reply = service.answer(body)
                if service.pace:
                    time.sleep(service.pace)
                if body.get("stream"):
                    return self._stream(reply)
                self._send(200, reply)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/").endswith("/models"):
                    return self._send(
                        200, {"object": "list", "data": [{"id": "scripted", "object": "model"}]}
                    )
                self._send(404, {"error": {"message": "the scripted model has no such route"}})

            def _send(self, status: int, body: Any) -> None:
                sent = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(sent)))
                self.end_headers()
                self.wfile.write(sent)

            def _stream(self, reply: Dict[str, Any]) -> None:
                """The same answer as two pieces of a stream: what was said, and how it ended."""
                message = reply["choices"][0]["message"]
                delta = {"role": "assistant", "content": message.get("content") or ""}
                if message.get("tool_calls"):
                    delta["tool_calls"] = [
                        {"index": at, **call} for at, call in enumerate(message["tool_calls"])
                    ]
                head = {key: reply[key] for key in ("id", "created", "model")}
                pieces = [
                    {**head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta}]},
                    {
                        **head,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": reply["choices"][0]["finish_reason"]}
                        ],
                        "usage": reply["usage"],
                    },
                ]
                sent = "".join(f"data: {json.dumps(piece)}\n\n" for piece in pieces) + "data: [DONE]\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sent.encode("utf-8"))))
                self.end_headers()
                self.wfile.write(sent.encode("utf-8"))

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base class's name
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=lambda: self._server.serve_forever(poll_interval=0.05), daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def plan_of(self, messages: Sequence[Mapping[str, Any]]) -> Optional[Plan]:
        asked = [_plain(_text(m.get("content"))) for m in messages if m.get("role") == "user"]
        mine = [plan for plan in self.plans if any(_plain(plan.task) in said for said in asked)]
        # The words of one task may be the beginning of another's: a request for the longer one holds both,
        # and the longest words that it holds are its own.
        return max(mine, key=lambda plan: len(_plain(plan.task)), default=None)

    def answer(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        messages = body.get("messages") or []
        plan = self.plan_of(messages)
        if plan is None:
            said = next((_text(m.get("content")) for m in messages if m.get("role") == "user"), "")
            with self._lock:
                self.unplanned.append(_plain(said)[:200])
            return self._reply(body, None, "The scripted model has no script for this request.")
        # The screens are the last message of a call, after the history. A system message may hold them too.
        shown = [m for m in messages if m.get("role") == "system"] + [
            m for m in messages[-1:] if m.get("role") == "user"
        ]
        screen = "\n".join(filter(None, (_screens(_text(m.get("content"))) for m in shown)))
        replies = [_text(m.get("content")) for m in messages if m.get("role") == "tool"]
        # What the model wrote before comes back in the same list: only what it was sent is looked at.
        sent = "\n".join(_text(m.get("content")) for m in messages if m.get("role") != "assistant")
        with self._lock:
            self.calls[plan.task] = self.calls.get(plan.task, 0) + 1
            self.read[plan.task] = self.read.get(plan.task, 0) + len(json.dumps(messages)) // 4
            if any(secret and secret in sent for secret in self.forbidden):
                self.told[plan.task] = self.told.get(plan.task, 0) + 1
        try:
            if len(replies) >= len(plan.script):
                raise OffScript(
                    f"the script has {len(plan.script)} entries, and this is call {len(replies) + 1}"
                )
            # A reply is counted only when it is the last message: a script goes on from a tool's reply.
            step = plan.script[len(replies)]
            tool, chosen = choose(step, prefix=plan.prefix, screen=screen, replies=replies, known=plan.known)
        except OffScript as problem:
            last = replies[-1] if replies else "(none)"
            with self._lock:
                self.off_script.append(f"{plan.task}: {problem}")
            return self._reply(body, None, f"I stop here: {problem}. The last reply was: {last[:600]}")
        return self._reply(body, tool, chosen)

    def _reply(self, body: Mapping[str, Any], tool: Optional[str], chosen: Any) -> Dict[str, Any]:
        read = len(json.dumps(body.get("messages") or [])) // 4  # about what a tokenizer would count
        if tool is None:
            message: Dict[str, Any] = {"role": "assistant", "content": str(chosen)}
            written, ended = len(str(chosen)) // 4 + 1, "stop"
        else:
            arguments = json.dumps(chosen)
            call = {
                "id": f"call_{time.monotonic_ns()}",
                "type": "function",
                "function": {"name": tool, "arguments": arguments},
            }
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            written, ended = len(arguments) // 4 + 1, "tool_calls"
        return {
            "id": f"chatcmpl-scripted-{time.monotonic_ns()}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": str(body.get("model") or "scripted"),
            "choices": [{"index": 0, "message": message, "finish_reason": ended}],
            "usage": {"prompt_tokens": read, "completion_tokens": written, "total_tokens": read + written},
        }

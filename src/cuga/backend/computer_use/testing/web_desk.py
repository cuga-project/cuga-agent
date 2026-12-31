"""The order desk as a small web application.

The same scenario as the text-screen order desk, so results on the two kinds
of environment can be compared: a sign-on, a menu, a list with pages, a form
with checks, a page that asks for confirmation, a line for messages, moments
when it is busy, and a notice that can cover any page.

It is a plain web application of the classic kind: every page is HTML that the
server writes, forms are sent with POST, and a change is followed by a
redirect. It runs in the test's own process on a port that the system picks,
so a test can look into it and make it misbehave.
"""

from __future__ import annotations

import base64
import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit

from .order_desk import CATALOGUE, Order, sample_orders

_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
<h1>{title}</h1>
<p id="message" role="status">{message}</p>
{body}
</body>
</html>
"""


# The smallest picture there is: one transparent point.
_PICTURE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _sent_files(handler: BaseHTTPRequestHandler) -> List[Tuple[str, str, bytes]]:
    """The files of a form that was sent with files in it: for each the name of its field, the name of the
    file and what it holds. A field of words, and a file field that was sent empty, is no file."""
    kind = handler.headers.get("Content-Type") or ""
    length = int(handler.headers.get("Content-Length") or 0)
    sent = handler.rfile.read(length) if length else b""
    mark = kind.partition("boundary=")[2].strip().strip('"').encode("ascii")
    files: List[Tuple[str, str, bytes]] = []
    for part in sent.split(b"--" + mark) if mark else ():
        head, _, held = part.partition(b"\r\n\r\n")
        said = head.decode("utf-8", "replace")
        if 'filename="' not in said:
            continue
        name = said.partition('filename="')[2].partition('"')[0]
        field = said.partition('name="')[2].partition('"')[0]
        if name:
            files.append((field, name, held[:-2] if held.endswith(b"\r\n") else held))
    return files


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


class WebOrderDesk:
    """The application and the server it runs on.

    ``busy_seconds`` is how long the server takes to answer a request that
    changes data. With ``notice_after_pages`` a notice covers every page once
    that many pages have been shown, the sign-on page included: a surprise at a
    known moment.
    """

    def __init__(
        self,
        orders: Optional[List[Order]] = None,
        *,
        users: Optional[Dict[str, str]] = None,
        page_size: int = 4,
        busy_seconds: float = 0.0,
        signed_on: bool = False,
        notice_after_pages: Optional[int] = None,
        notice: str = "Maintenance tonight at 22:00.",
        sign_on_seconds: float = 0.0,
        sign_on_by_get: bool = False,
        live_bar: bool = False,
        clock_ms: Optional[int] = None,
    ) -> None:
        self.orders: Dict[str, Order] = {
            o.number: o for o in (orders if orders is not None else sample_orders())
        }
        self._users = users if users is not None else {"clerk": "open-sesame"}
        self._page_size = page_size
        self.busy_seconds = busy_seconds
        self.signed_on = signed_on
        self.sign_on_seconds = sign_on_seconds  # how long a sign-on takes to answer, as a password check may
        # An older kind of application: the sign-on form is sent in the address, and the menu answers there.
        self.sign_on_by_get = sign_on_by_get
        # The live page then also shows a bar that a script moves for good: a page that never settles.
        self.live_bar = live_bar
        # Every page of the application then ends with the time on the server, rewritten every so many
        # milliseconds, as the pages of many applications do.
        self.clock_ms = clock_ms
        self._message = ""
        self._kept: Dict[str, str] = {}  # what was typed into a form that was sent back
        self._notice: Optional[str] = None
        self._notice_after, self._notice_text, self._pages = notice_after_pages, notice, 0
        self.help_address = "http://help.order-desk.invalid/"  # another site: a session must not follow it
        # (order number, reason), one entry per cancellation made
        self.cancellations: List[Tuple[str, str]] = []
        self.saved = 0  # how often the form of the covered page arrived
        self.late_seconds = 0.3  # how long the report page waits for what it asks for
        self.held_ms = 150  # how long the notes page is busy after its form is sent
        # What the page of the older kind saved: first name, last name, account type, news, phone.
        self.customers: List[Tuple[str, str, str, bool, str]] = []
        self.deleted = 0  # how often its Delete went through
        # What the page of questions did after an answer of yes: ("deleted", ""), ("renamed", the name given).
        self.answered: List[Tuple[str, str]] = []
        # What the form that stands in a frame was sent: the customer and the size, once for every time.
        self.framed: List[Tuple[str, str]] = []
        # What the two editors of the page of frames held when the page saved them: the message, the note.
        self.said: List[Tuple[str, str]] = []
        # The files that the page of files was sent: how, the name of the file, and what it held.
        self.received: List[Tuple[str, str, bytes]] = []
        self.large_bytes = 300_000  # the size of the large file that its page gives
        self.slow_file_seconds = 1.5  # the wait in the middle of the file that arrives slowly
        self.broken_off: List[str] = []  # the files whose taker went away before their end
        self.left_the_files = 0  # how often the page of files was signed off from
        self.rows = 60  # how many rows the list has that loads as it is scrolled
        self.worker_ms = 600  # how long the worker of its page takes to answer
        self._problem = ""
        self.requests: List[Tuple[str, str]] = []  # (method, path) of every request, in order
        self._lock = threading.RLock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._stopped = threading.Event()
        self.slow_seconds = 2.2  # the wait in the middle of the page that arrives slowly
        self._thread: Optional[threading.Thread] = None

    # ── The server ───────────────────────────────────────────────────────────

    def start(self) -> str:
        """Start serving on a free local port and return the address of the application."""
        if self._server is None:
            app = self

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802 - the name the standard library calls
                    app._serve(self, "GET")

                def do_POST(self) -> None:  # noqa: N802
                    app._serve(self, "POST")

                def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base class's name
                    pass

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self._server.daemon_threads = True
            # The short poll is what makes stop() return at once: a test starts and stops many of these.
            serve = self._server.serve_forever
            self._thread = threading.Thread(target=lambda: serve(poll_interval=0.02), daemon=True)
            self._thread.start()
        return self.address

    @property
    def address(self) -> str:
        if self._server is None:
            raise RuntimeError("the application is not started")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        self._stopped.set()  # the lines that are kept open are let go
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ── What happens without the user ────────────────────────────────────────

    def announce(self, text: str) -> None:
        """A message is there on the page that is loaded next."""
        with self._lock:
            self._message = text

    def interrupt(self, text: str) -> None:
        """A notice covers every page until its button is pressed."""
        with self._lock:
            self._notice = text

    def expire(self) -> None:
        """The application ends the session by itself."""
        with self._lock:
            self.signed_on, self._notice, self._message = False, None, "Session expired"

    # ── Requests ─────────────────────────────────────────────────────────────

    def _serve(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        url = urlsplit(handler.path)
        query = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        form: Dict[str, str] = {}
        if method == "POST" and not url.path.startswith("/files"):
            length = int(handler.headers.get("Content-Length") or 0)
            sent = handler.rfile.read(length).decode("utf-8") if length else ""
            form = {k: v[-1] for k, v in parse_qs(sent, keep_blank_values=True).items()}
        if url.path in ("/report/count", "/report/picture"):
            # What the report page asks for after it is shown. The answer takes a moment.
            with self._lock:
                self.requests.append((method, handler.path))
                count = f"{len(self.orders)} orders".encode("utf-8")
            time.sleep(self.late_seconds)
            body, kind = (count, "text/plain") if url.path.endswith("count") else (_PICTURE, "image/png")
            handler.send_response(200)
            handler.send_header("Content-Type", kind)
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(body)
            return
        if url.path.startswith("/files/"):
            # A file that the page of files gives, or one that it is sent by its script.
            with self._lock:
                self.requests.append((method, handler.path))
            self._file(handler, method, url.path)
            return
        if url.path == "/files" and method == "POST":
            # The form of the page of files, sent with a file in it. It is no form of words.
            with self._lock:
                self.requests.append((method, handler.path))
                for _, name, held in _sent_files(handler):
                    self.received.append(("form", name, held))
            handler.send_response(303)
            handler.send_header("Location", "/files?got=form")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if url.path == "/worker.js":
            # The script of a worker that a page starts for itself. It answers the page's requests for a
            # made-up address inside the browser: after a moment, or never.
            with self._lock:
                self.requests.append((method, handler.path))
            body = (
                "self.addEventListener('install', () => self.skipWaiting());"
                "self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));"
                "self.addEventListener('fetch', (event) => {"
                "  const path = new URL(event.request.url).pathname;"
                "  if (path === '/made-up/never') event.respondWith(new Promise(() => {}));"
                "  else if (path.startsWith('/made-up/')) event.respondWith(new Promise((done) =>"
                f"    setTimeout(() => done(new Response('answered by the worker')), {int(self.worker_ms)})));"
                "});"
            ).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/javascript; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(body)
            return
        if url.path == "/endless/more":
            # The next rows of the list that loads as it is scrolled. The answer takes a moment.
            with self._lock:
                self.requests.append((method, handler.path))
            time.sleep(self.late_seconds)
            first = int(query.get("from", "1"))
            body = "\n".join(
                f"Row {n}{self._wide(query)}" for n in range(first, min(first + 20, self.rows + 1))
            ).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/plain; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(body)
            return
        if url.path == "/slow-page" and "to" not in query:
            # A page whose own text arrives in two parts, with a wait between them that is longer than a
            # request is waited for: the page is not there until its second part is.
            with self._lock:
                self.requests.append((method, handler.path))
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(b"<!doctype html><html><head><title>Order desk: slowly</title></head><body>")
            handler.wfile.flush()
            self._stopped.wait(timeout=self.slow_seconds)
            handler.wfile.write(b"<h1>Order desk: slowly</h1><p>All of it has arrived.</p></body></html>")
            return
        if url.path == "/signon" and method == "POST" and self.sign_on_seconds:
            self._stopped.wait(timeout=self.sign_on_seconds)  # outside the lock: other requests go on
        if url.path.startswith("/open-line/"):
            # An answer that never ends. "drip" begins and then says no more, as a line does that a page
            # keeps open to be told of news. "picture" does not even begin.
            with self._lock:
                self.requests.append((method, handler.path))
            if url.path.endswith(("drip", "stream")):
                kind = "text/event-stream" if url.path.endswith("stream") else "text/plain"
                handler.send_response(200)
                handler.send_header("Content-Type", kind)
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                handler.wfile.write(b"data: begun\n\n")
                handler.wfile.flush()
            self._stopped.wait(timeout=120)
            return
        with self._lock:
            self.requests.append((method, handler.path))
            status, location, page = self._route(method, url.path, query, form)
            if (
                location is None
                and status == 200
                and url.path
                not in (
                    "/notice",
                    "/live",
                    "/written",
                    "/late",
                    "/covered",
                    "/report",
                    "/held",
                    "/classic",
                    "/asks",
                    "/open-line",
                    "/fading",
                    "/staff",
                    "/slow-page",
                )
            ):
                self._pages += 1
                if self._pages == self._notice_after:
                    self._notice = self._notice_text
        if location is not None:
            handler.send_response(status)
            handler.send_header("Location", location)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        body = page.encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)

    def _route(
        self, method: str, path: str, query: Dict[str, str], form: Dict[str, str]
    ) -> Tuple[int, Optional[str], str]:
        """Returns the status, where to go instead (for a redirect), and the page."""
        if path == "/favicon.ico":
            return 404, None, ""
        # Pages that a session can start on without signing on. Each behaves in one way that a
        # browser has to cope with.
        if path == "/report":
            return 200, None, self._report()
        if path == "/live":
            return 200, None, self._live()
        if path == "/written":
            return 200, None, self._written()
        if path == "/late":
            return 200, None, self._late()
        if path == "/covered":
            if method == "POST":
                self.saved += 1
            return 200, None, self._covered(query)
        if path == "/held":
            return 200, None, self._held(query)
        if path == "/nothing":
            return 204, None, ""  # an answer with no page: the browser stays where it is
        if path == "/away":
            return 302, query.get("to") or "/", ""  # sends the browser on, wherever it is told: a redirect
        if path == "/open-line":
            return 200, None, self._open_line(query)
        if path == "/fading":
            return 200, None, self._fading()
        if path == "/staff":
            return 200, None, self._staff(query)
        if path == "/slow-page":  # the page that leads to the one that arrives slowly
            body = '<p><a href="/slow-page">The page that arrives slowly</a></p>'
            return 200, None, _PAGE.format(title="Order desk: before", message="", body=body)
        if path == "/classic" or path.startswith("/classic/"):
            return self._classic(method, query, form)
        if path == "/asks":
            return 200, None, self._asks(query)
        if path == "/frames" or path.startswith("/frames/"):
            return 200, None, self._frames(path, query)
        if path == "/files":
            return 200, None, self._files(query)
        if path == "/hover":
            return 200, None, self._hover(query)
        if path == "/long":
            return 200, None, self._long(query)
        if path == "/many" or path.startswith("/many/"):
            return 200, None, self._many(path, query)
        if path == "/worker":
            return 200, None, self._worker(query)
        if path == "/endless":
            return 200, None, self._endless(query)
        if self._notice is not None:
            if path == "/notice" and method == "POST":
                self._notice = None
                return 303, form.get("next") or "/", ""
            if path != "/notice":
                return (
                    303,
                    "/notice?next="
                    + quote(
                        path + ("?" + "&".join(f"{k}={quote(v)}" for k, v in query.items()) if query else ""),
                        safe="",
                    ),
                    "",
                )
            return 200, None, self._show_notice(query.get("next", "/"))
        if path == "/notice":
            return 303, query.get("next") or form.get("next") or "/", ""
        if path == "/signon":
            return self._signon(method, form if method == "POST" else query)
        if not self.signed_on:
            return 303, "/signon", ""
        if path == "/":
            return 303, "/menu", ""
        if path == "/signoff" and method == "POST":
            self.signed_on, self._message = False, "Signed off"
            return 303, "/signon", ""
        if path == "/menu":
            return 200, None, self._menu()
        if path == "/orders":
            return 200, None, self._orders(query.get("page", "1"), query.get("show", "all"))
        if path == "/find":
            return self._find(query)
        if path == "/new":
            return self._new(method, form)
        parts = path.strip("/").split("/")
        if parts[0] == "orders" and len(parts) in (2, 3) and parts[1] in self.orders:
            if len(parts) == 2:
                return 200, None, self._order(parts[1])
            if parts[2] == "cancel":
                return self._cancel(method, parts[1], form)
        self._message = "No such page"
        return 303, "/menu", ""

    # ── Pages ────────────────────────────────────────────────────────────────

    def _page(self, title: str, body: str) -> str:
        message, self._message = self._message, ""
        if self.signed_on:
            body += '<form method="post" action="/signoff"><button>Sign off</button></form>'
        return _PAGE.format(title=_e(title), message=_e(message), body=body + self._clock())

    def _clock(self) -> str:
        """The line that a desk with a clock writes at the foot of its pages, and writes anew by itself."""
        if not self.clock_ms:
            return ""
        return (
            '<p>Time on the server: <span id="clock">0</span></p>'
            "<script>let ticks = 0; setInterval(() => { document.getElementById('clock').textContent = ++ticks; }, "
            f"{int(self.clock_ms)});</script>"
        )

    def _kept_value(self, name: str) -> str:
        return _e(self._kept.get(name, ""))

    def _show_notice(self, then: str) -> str:
        body = (
            f"<p>{_e(self._notice)}</p>"
            f'<form method="post" action="/notice"><input type="hidden" name="next" value="{_e(then)}">'
            "<button>Continue</button></form>"
        )
        return _PAGE.format(title="Order desk: notice", message="", body=body)

    def _signon(self, method: str, form: Dict[str, str]) -> Tuple[int, Optional[str], str]:
        if method == "POST" or (self.sign_on_by_get and "user" in form):
            user = form.get("user", "")
            if user and self._users.get(user) == form.get("password", ""):
                self.signed_on, self._message = True, f"Signed on as {user}"
                return (303, "/menu", "") if method == "POST" else (200, None, self._menu())
            self._message = "Sign-on failed"
            return 303, "/signon", ""
        body = (
            f'<form method="{"get" if self.sign_on_by_get else "post"}" action="/signon">'
            '<label>User <input name="user"></label> '
            '<label>Password <input name="password" type="password"></label> '
            "<button>Sign on</button></form>"
        )
        return 200, None, self._page("Order desk: sign on", body)

    def _menu(self) -> str:
        body = (
            '<ul><li><a href="/orders">List orders</a></li><li><a href="/find">Find an order</a></li>'
            '<li><a href="/new">New order</a></li><li><a href="/live">Live view</a></li>'
            f'<li><a href="{_e(self.help_address)}">Help</a></li></ul>'
        )
        return self._page("Order desk: main menu", body)

    def _orders(self, page_text: str, show: str = "all") -> str:
        show = show if show in ("all", "open", "cancelled") else "all"
        numbers = sorted(n for n in self.orders if show == "all" or self.orders[n].status == show)
        pages = max(1, -(-len(numbers) // self._page_size))
        page = min(max(int(page_text) if page_text.isdigit() else 1, 1), pages)
        start = (page - 1) * self._page_size
        rows = "".join(
            f'<tr><td><a href="/orders/{n}">{n}</a></td><td>{_e(self.orders[n].customer)}</td>'
            f"<td>{_e(self.orders[n].item)} x{self.orders[n].quantity}</td><td>{_e(self.orders[n].status)}</td></tr>"
            for n in numbers[start : start + self._page_size]
        )
        turn = ""
        narrowed = "" if show == "all" else f"&show={show}"
        if page > 1:
            turn += f'<a href="/orders?page={page - 1}{narrowed}">Previous page</a> '
        if page < pages:
            turn += f'<a href="/orders?page={page + 1}{narrowed}">Next page</a> '
        options = "".join(
            f"<option{' selected' if option == show else ''}>{option}</option>"
            for option in ("all", "open", "cancelled")
        )
        body = (
            f'<form method="get" action="/orders"><label>Show <select name="show">{options}</select></label> '
            "<button>Apply</button></form>"
            f"<p>Page {page} of {pages}</p>"
            '<table aria-label="Orders"><thead><tr><th>Order</th><th>Customer</th><th>Item</th><th>Status</th></tr>'
            f"</thead><tbody>{rows}</tbody></table>"
            f'<p>{turn}<a href="/menu">Menu</a></p>'
        )
        return self._page("Order desk: orders", body)

    def _find(self, query: Dict[str, str]) -> Tuple[int, Optional[str], str]:
        if "number" in query:
            number = query["number"].strip()
            if number in self.orders:
                return 303, f"/orders/{number}", ""
            self._message = f"No order {number}" if number else "Type an order number"
            return 303, "/find", ""
        body = (
            '<form method="get" action="/find"><label>Order number <input name="number"></label> '
            '<button>Find</button></form><p><a href="/menu">Menu</a></p>'
        )
        return 200, None, self._page("Order desk: find an order", body)

    def _order(self, number: str) -> str:
        order = self.orders[number]
        shown = (
            ("Order", order.number),
            ("Customer", order.customer),
            ("Item", order.item),
            ("Quantity", order.quantity),
            ("Total", order.total),
            ("Status", order.status),
        )
        details = "".join(f"<dt>{_e(name)}</dt><dd>{_e(value)}</dd>" for name, value in shown)
        body = (
            f"<dl>{details}</dl>"
            f'<p><a href="/orders/{number}/cancel">Cancel this order</a> <a href="/menu">Menu</a></p>'
        )
        return self._page(f"Order desk: order {number}", body)

    def _cancel(self, method: str, number: str, form: Dict[str, str]) -> Tuple[int, Optional[str], str]:
        order = self.orders[number]
        if order.status != "open":
            self._message = f"Order {number} is already {order.status}"
            return 303, f"/orders/{number}", ""
        if method == "POST":
            reason = form.get("reason", "").strip()
            if form.get("confirm", "").strip() != "YES":
                self._kept, self._message = {}, "Nothing was cancelled"
                return 303, f"/orders/{number}", ""
            if not reason:
                self._kept, self._message = dict(form), "Give a reason"
                return 303, f"/orders/{number}/cancel", ""
            self._work()
            order.status = "cancelled"
            self.cancellations.append((number, reason))
            self._kept, self._message = {}, f"Order {number} cancelled. Refund {order.total}"
            return 303, f"/orders/{number}", ""
        body = (
            f"<p>Cancel order {_e(number)} for {_e(order.customer)}?</p><p>Type YES in Confirm to cancel it.</p>"
            f'<form method="post" action="/orders/{number}/cancel">'
            f'<label>Reason <input name="reason" value="{self._kept_value("reason")}"></label> '
            f'<label>Confirm <input name="confirm" value="{self._kept_value("confirm")}"></label> '
            "<button>Cancel the order</button></form>"
            f'<p><a href="/orders/{number}">Back to the order</a></p>'
        )
        self._kept = {}
        return 200, None, self._page("Order desk: confirm", body)

    def _new(self, method: str, form: Dict[str, str]) -> Tuple[int, Optional[str], str]:
        if method == "POST":
            customer = form.get("customer", "").strip()
            item = form.get("item", "").strip().lower()
            quantity = form.get("quantity", "").strip()
            problem = ""
            if not customer:
                problem = "Customer is required"
            elif item not in CATALOGUE:
                problem = f"Unknown item {item}" if item else "Item is required"
            # Not isdigit: a raised two is a digit as well, and int raises on it.
            elif not quantity.isdecimal() or not 1 <= int(quantity) <= 99:
                problem = "Quantity must be a whole number from 1 to 99"
            if problem:
                self._kept, self._message = dict(form), problem
                return 303, "/new", ""
            self._work()
            number = str(max(int(n) for n in self.orders) + 1)
            self.orders[number] = Order(number, customer, item, int(quantity))
            self._kept, self._message = {}, f"Order {number} created"
            return 303, f"/orders/{number}", ""
        body = (
            f"<p>Items: {_e(', '.join(sorted(CATALOGUE)))}</p>"
            '<form method="post" action="/new">'
            f'<label>Customer <input name="customer" value="{self._kept_value("customer")}"></label> '
            f'<label>Item <input name="item" value="{self._kept_value("item")}"></label> '
            f'<label>Quantity <input name="quantity" value="{self._kept_value("quantity")}"></label> '
            '<button>Create order</button></form><p><a href="/menu">Menu</a></p>'
        )
        self._kept = {}
        return 200, None, self._page("Order desk: new order", body)

    def _live(self) -> str:
        """A page with a part that keeps changing by itself: its clock is rewritten many times a second.
        With ``live_bar`` a script also moves a bar on it for good, as a page that is at work does: that
        page never settles."""
        bar = (
            '<p><span id="bar" style="display:inline-block;height:4px;width:0;background:#888"></span></p>'
            "<script>let w = 0; setInterval(() => { document.getElementById('bar').style.width = (++w % 200) + 'px'; }, 20);</script>"
            if self.live_bar
            else ""
        )
        body = (
            '<p>Time on the server: <span id="clock">0</span></p>'
            f'{bar}<p><a href="/menu">Menu</a></p>'
            "<script>let n = 0; setInterval(() => { document.getElementById('clock').textContent = ++n; }, 20);</script>"
        )
        return _PAGE.format(title="Order desk: live", message="", body=body)

    def _written(self) -> str:
        """A page whose answer is still being written: a letter more many times a second, as an answer
        that comes in a stream. Until the last letter stands the page has not settled."""
        body = (
            '<p id="answer"></p>'
            "<script>const all = 'The total of the day is 4217.'; let at = 0;"
            "const answer = document.getElementById('answer');"
            "const more = setInterval(() => { answer.textContent += all[at++];"
            " if (at === all.length) clearInterval(more); }, 20);</script>"
        )
        return _PAGE.format(title="Order desk: answer", message="", body=body)

    def _report(self) -> str:
        """A page that fills itself in after a click, in the three ways pages do: by a request of its
        script, by a picture that it loads, and by its own timers. It shows the picture a moment
        after the picture has arrived, as a page that has work to do on it."""
        body = (
            '<p id="result">Nothing yet.</p>'
            '<button id="count">Count the orders</button> '
            '<button id="picture">Show the picture</button> '
            '<button id="sum">Work it out</button>'
            "<script>"
            "const result = document.getElementById('result');"
            "document.getElementById('count').addEventListener('click', async () => {"
            "  const answer = await fetch('/report/count'); result.textContent = await answer.text(); });"
            "document.getElementById('picture').addEventListener('click', () => {"
            "  const picture = new Image();"
            "  picture.onload = () => { setTimeout(() => { result.textContent = 'The picture is shown.'; }, 40); };"
            "  picture.src = '/report/picture'; });"
            "document.getElementById('sum').addEventListener('click', () => {"
            "  result.textContent = 'Working';"
            "  setTimeout(() => { result.textContent = 'Half way'; }, 50);"
            "  setTimeout(() => { result.textContent = 'The sum is 42.'; }, 100); });"
            "</script>"
        )
        return _PAGE.format(title="Order desk: report", message="", body=body)

    def _late(self) -> str:
        """A page that changes by itself a good while after a click, with nothing to see before."""
        body = (
            "<p>The night run has not reported yet.</p>"
            '<button id="ask">Ask for the report</button>'
            "<script>document.getElementById('ask').addEventListener('click', () => {"
            "  setTimeout(() => { document.getElementById('message').textContent = 'The night run is done'; }, 700);"
            "});</script>"
        )
        return _PAGE.format(title="Order desk: night run", message="", body=body)

    def _staff(self, query: Dict[str, str]) -> str:
        """A page as business applications of today build them: nothing in it is a table, a select or a
        labelled field in the page's own terms. The rows are blocks that say they are rows, the buttons show
        a drawing and no word, a choice is a block that opens a list, a label stands above its field with
        blocks in between, and what was found is a list of items with a link each."""
        if "company" in query:
            return _PAGE.format(
                title="Order desk: company", message="", body=f"<p>Company {_e(query['company'])}</p>"
            )

        def row(number: str, name: str, job: str) -> str:
            return (
                '<div role="row">'
                '<div role="cell"><input type="checkbox"></div>'
                f'<div role="cell">{number}</div><div role="cell">{name}</div><div role="cell">{job}</div>'
                '<div role="cell">'
                f'<button type="button" onclick="said(\'Editing {number}\')"><i class="oxd-icon bi-pencil-fill"></i></button>'
                f'<button type="button" onclick="said(\'Removing {number}\')"><i class="oxd-icon bi-trash"></i></button>'
                "</div></div>"
            )

        def found(number: str, name: str, about: str, where: str) -> str:
            return f'<li><h3><a href="/staff?company={number}">{name}</a></h3><p>{number} - {about}</p><p>{where}</p></li>'

        body = (
            '<div class="group"><div class="label"><label>Employee Name</label></div>'
            '<div><div class="hints"><div class="hints-input"><input placeholder="Type for hints..."></div></div></div></div>'
            '<div class="group"><div class="label"><label>Job Title</label></div>'
            '<div><div class="select" tabindex="0" onclick="document.getElementById(\'jobs\').hidden = false">'
            '<div class="select-text" id="job">-- Select --</div><i class="oxd-icon bi-caret-down-fill"></i></div>'
            '<div role="listbox" id="jobs" hidden>'
            + "".join(
                f'<div role="option" onclick="document.getElementById(\'job\').textContent = \'{job}\'; '
                f"document.getElementById('jobs').hidden = true\">{job}</div>"
                for job in ("QA Lead", "Sales Manager")
            )
            + "</div></div></div>"
            '<div role="table"><div role="rowgroup"><div role="row">'
            '<div role="columnheader"></div><div role="columnheader">Id</div><div role="columnheader">Name</div>'
            '<div role="columnheader">Job Title</div><div role="columnheader">Actions</div></div></div>'
            '<div role="rowgroup">'
            + row("0001", "Amelia Brown", "QA Lead")
            + row("0002", "Ben Carter", "Sales Manager")
            + "</div></div>"
            '<p id="said"></p>'
            "<ul>"
            + found("00445790", "ACME LIMITED", "Incorporated on 27 November 1947", "1 High Street, London")
            + found("09384423", "ACME LIMITED", "Incorporated on 12 January 2015", "2 Low Road, Leeds")
            + "</ul>"
            "<script>function said(what) { document.getElementById('said').textContent = what; }</script>"
        )
        return _PAGE.format(title="Order desk: staff", message="", body=body)

    def _open_line(self, query: Dict[str, str]) -> str:
        """A page with a request that never ends: a line it keeps open, or with ``what=picture`` a picture
        that never arrives. Real pages have both, and what they show is all there. With ``what=older`` the
        page's script asks in the older way and the answer never ends, and with ``what=unanswered`` it
        asks and is never answered at all: the page itself then counts a request as under way for good.
        The page can be acted on: one button writes a note at once, and one shows a picture that takes a
        moment to arrive."""
        if query.get("what") == "picture":
            body = '<p id="state">ready</p><img src="/open-line/picture" alt="A picture that never arrives">'
        elif query.get("what") == "older":
            body = (
                '<p id="state">ready</p><script>window.asked = new XMLHttpRequest();'
                "window.asked.open('GET', '/open-line/drip'); window.asked.send();</script>"
            )
        elif query.get("what") == "unanswered":
            body = "<p id=\"state\">ready</p><script>window.asked = fetch('/open-line/picture');</script>"
        elif query.get("what") == "slow":
            # Asked for when the page is shown, and answered later than a request is waited for.
            body = "<p id=\"state\">ready</p><script>window.asked = fetch('/report/count');</script>"
        elif query.get("what") == "stream":
            # A line that the page keeps open to be told of news, of the kind that is made for that.
            body = "<p id=\"state\">ready</p><script>window.news = new EventSource('/open-line/stream');</script>"
        else:
            body = (
                '<p id="state">waiting</p>'
                "<script>fetch('/open-line/drip').then(() => {"
                "  document.getElementById('state').textContent = 'ready';"
                "});</script>"
            )
        body += (
            '<p id="said"></p><button id="note">Note it</button> <button id="picture">Show the picture</button>'
            ' <button id="count">Ask for the count</button>'
            "<script>let notes = 0; const said = document.getElementById('said');"
            "document.getElementById('note').addEventListener('click', () => { said.textContent = 'Noted ' + (++notes); });"
            "document.getElementById('count').addEventListener('click', () => {"
            "  fetch('/report/count').then((answer) => answer.text())"
            "    .then((count) => { said.textContent = 'There are ' + count + '.'; }); });"
            "document.getElementById('picture').addEventListener('click', () => {"
            "  const picture = new Image();"
            "  picture.onload = () => { setTimeout(() => { said.textContent = 'The picture is shown.'; }, 40); };"
            "  picture.src = '/report/picture'; });"
            "</script>"
        )
        return _PAGE.format(title="Order desk: news", message="", body=body)

    def _fading(self) -> str:
        """A page whose notice fades when it is closed, and is taken away a moment after it has faded: until
        then the page holds what it held before the click. Its wheel turns for good and its bar fills for
        twenty seconds: neither says when the page can be read."""
        body = (
            "<style>#notice { transition: opacity 300ms; } #notice.closed { opacity: 0; } "
            "@keyframes turn { to { transform: rotate(360deg); } } "
            "#wheel { display: inline-block; animation: turn 1s linear infinite; } "
            "#bar { width: 10px; height: 4px; background: #888; transition: width 20s linear; } "
            "#bar.full { width: 200px; }</style>"
            '<div id="notice"><p>This desk keeps notes about your visit.</p>'
            '<button id="close">Close the notice</button></div>'
            '<p><span id="wheel">*</span> The night run is still at work.</p>'
            '<div id="bar"></div><button id="fill">Fill the bar</button>'
            "<script>const notice = document.getElementById('notice');"
            "document.getElementById('close').addEventListener('click', () => {"
            "  notice.addEventListener('transitionend', () => { setTimeout(() => notice.remove(), 20); });"
            "  notice.classList.add('closed'); });"
            "document.getElementById('fill').addEventListener('click', () => {"
            "  document.getElementById('bar').classList.add('full'); });"
            "</script>"
        )
        return _PAGE.format(title="Order desk: notes", message="", body=body)

    def _held(self, query: Dict[str, str]) -> str:
        """A page that is busy for a moment right after its form is sent, as a browser is that has other
        work. With ``how=frame`` the page sends the form itself, with its next frame."""
        if "note" in query:
            body = '<p><a href="/held">Another note</a></p>'
            return _PAGE.format(
                title="Order desk: note kept", message=_e(f"Note kept: {query['note']}"), body=body
            )
        by_frame = query.get("how") == "frame"
        sends = (
            "event.preventDefault(); requestAnimationFrame(() => event.target.submit());" if by_frame else ""
        )
        body = (
            '<form method="get" action="/held"><label>Note <input name="note"></label> '
            "<button>Keep</button></form>"
            '<p><a href="/nothing">A link that leads nowhere</a></p>'
            "<script>document.querySelector('form').addEventListener('submit', (event) => {"
            f"  {sends}"
            "  setTimeout(() => {"
            f"    const until = performance.now() + {int(self.held_ms)}; while (performance.now() < until) {{}}"
            "  }, 0);"
            "});</script>"
        )
        return _PAGE.format(title="Order desk: notes", message="", body=body)

    def _classic(
        self, method: str, query: Dict[str, str], form: Dict[str, str]
    ) -> Tuple[int, Optional[str], str]:
        """A page of the older kind, as many applications still have them: a form laid out as a table
        with no labels, text in plain containers, a link that is only a picture, a menu that is
        hidden, a message that only the name of its style marks, scripts in place of buttons, a
        button that shows only a number, links and buttons that are called the same in every row and
        every box, and questions asked in a box of the browser's own."""
        if method == "POST":
            first, last = (
                form.get("customer.firstName", "").strip(),
                form.get("customer.lastName", "").strip(),
            )
            if not last:
                self._kept, self._problem = dict(form), "The last name is required"
                return 303, "/classic", ""
            self.customers.append(
                (first, last, form.get("type", ""), form.get("news") == "on", form.get("phone", "").strip())
            )
            self._kept = {}
            return 303, "/classic?saved=" + quote(f"{first} {last}"), ""
        if "deleted" in query:
            self.deleted += 1
        problem, self._problem = self._problem, ""
        picture = "data:image/png;base64," + base64.b64encode(_PICTURE).decode("ascii")
        notes = "".join(
            [
                f'<span class="error">{_e(problem)}</span>' if problem else "",
                f'<div id="result">Customer saved: {_e(query["saved"])}</div>' if "saved" in query else "",
                '<div id="result">The customer was deleted</div>' if "deleted" in query else "",
            ]
        )
        body = (
            '<div class="intro">Customers are kept by <span>their last name</span>.</div>'
            '<p>Read the <a href="/classic?rules=1">rules</a> first.</p>'
            '<p><a href="/classic?help=1">Help</a> | <a href="/classic?about=1">About</a></p>'
            '<div><span style="display:inline-block">Kept</span><span style="display:inline-block">since 2019</span>'
            "<br>and checked every year</div>"
            "<p>Open on weekdays<br>closed on holidays</p>"
            '<button type="button" aria-label="Notes, 2 new">2</button>'
            f'<a href="/classic"><img src="{picture}" alt="Back to the customer" width="16" height="16"></a> '
            f'<a href="/classic?print=1" id="print-page"><img src="{picture}" width="16" height="16"></a> '
            f'<a href="/classic/receipt.htm;visit=A1B2?copy=1"><img src="{picture}" width="16" height="16"></a>'
            '<div aria-hidden="true"><a href="/classic?hidden=1">Hidden entry</a> '
            "<button>Hidden button</button> A hidden word</div>"
            f"{notes}"
            '<form method="post" action="/classic"><table>'
            '<tr><td align="right"><b>First Name:</b></td>'
            f'<td><input name="customer.firstName" value="{self._kept_value("customer.firstName")}"></td></tr>'
            '<tr><td align="right"><b>Last Name: *</b></td>'
            f'<td><input name="customer.lastName" value="{self._kept_value("customer.lastName")}"></td></tr>'
            '<tr><td align="right">City</td><td></td><td><span><input name="city"></span></td></tr>'
            '<tr><td align="right">Account type</td>'
            '<td><select name="type"><option>CHECKING</option><option>SAVINGS</option></select></td></tr>'
            '<tr><td></td><td><input type="checkbox" name="news"> Send me news</td></tr>'
            f'<tr><td colspan="2">Phone <input name="phone" value="{self._kept_value("phone")}"> '
            '<input type="submit" value="Save"></td></tr>'
            "</table>"
            '<div>Remarks</div><div><textarea name="remarks"></textarea></div>'
            "</form>"
            "<table><tr><th>Date</th><th>What happened</th></tr>"
            '<tr><td>2026-12-01</td><td>Account opened</td><td><a href="/classic?undo=1">Undo</a></td></tr>'
            '<tr><td>2026-12-09</td><td>Address changed</td><td><a href="/classic?undo=2">Undo</a></td></tr></table>'
            '<div><h3>Paper</h3><button type="button">Order more</button></div>'
            '<div><h3>Toner</h3><button type="button">Order more</button></div>'
            f'<div><img src="{picture}" alt="Blue pen" width="16" height="16"> <a href="/classic?buy=1">Buy</a></div>'
            f'<div><img src="{picture}" alt="Red pen" width="16" height="16"> <a href="/classic?buy=2">Buy</a></div>'
            # Two boxes with the same heading: the heading tells nothing apart.
            '<div><h4>Extras</h4><a href="/classic?more=1">More</a></div>'
            '<div><h4>Extras</h4><a href="/classic?more=2">More</a></div>'
            # The same link at the top and at the bottom, each among many others: no box tells them apart.
            "<div>"
            + "".join(
                f'<a href="/classic?go={n}">{n}</a> '
                for n in ("Orders", "Customers", "Reports", "Settings", "Imprint", "Jobs")
            )
            + "</div><div>"
            + "".join(
                f'<a href="/classic?go={n}">{n}</a> '
                for n in ("Contact", "Privacy", "Terms", "Status", "Imprint", "Press")
            )
            + "</div>"
            "<div onclick=\"document.getElementById('history').textContent = 'No earlier entries'\">"
            "Show earlier entries</div>"
            '<div id="history"></div>'
            "<button type=\"button\" onclick=\"if (confirm('Delete this customer?')) "
            "location.href = '/classic?deleted=1'\">Delete</button> "
            "<button type=\"button\" onclick=\"alert('A draft was kept'); "
            "document.getElementById('history').textContent = 'Draft kept'\">Keep a draft</button>"
        )
        self._kept = {}
        return 200, None, _PAGE.format(title="Order desk: customer", message="", body=body)

    def _asks(self, query: Dict[str, str]) -> str:
        """A page that asks in boxes of the browser's own, as applications of the older kind do: before it
        deletes, for a name, for a word that is a secret, a moment after a click and by itself, after it
        has said something, twice in a row, and with ``first`` while it is being loaded. An answer of yes
        sends the browser on, and the server takes note of what was done. One button signs off and asks
        nothing, and one asks before it leaves. With ``clock_ms`` the page shows the time on the server."""
        did = query.get("did", "")
        if did:
            self.answered.append((did, query.get("to", "")))
        done = (
            f"Done: {did}{' to ' + query['to'] if query.get('to') else ''}"
            if did
            else "Nothing was done yet."
        )
        go = "location.href = '/asks?did="
        first = (
            "<script>document.getElementById('visit').textContent = "
            "confirm('Restore the last visit?') ? 'The last visit was restored.' : 'A new visit.';</script>"
            if "first" in query
            else ""
        )
        body = (
            f'<p id="result">{_e(done)}</p><p id="visit"></p>'
            f"<button type=\"button\" onclick=\"if (confirm('Delete customer 7?')) {go}deleted'\">Delete</button> "
            "<button type=\"button\" onclick=\"const name = prompt('New name for customer 7?', 'Ada'); "
            f"if (name !== null) {go}renamed&to=' + encodeURIComponent(name)\">Rename</button> "
            "<button type=\"button\" onclick=\"const word = prompt('The word that unlocks customer 7?'); "
            f"if (word !== null) {go}unlocked&to=' + encodeURIComponent(word)\">Unlock</button> "
            "<button type=\"button\" onclick=\"setTimeout(() => { if (confirm('Are you still there?')) "
            f"{go}stayed' }}, 400)\">Ask me later</button> "
            "<button type=\"button\" onclick=\"alert('This cannot be undone'); "
            f"if (confirm('Delete everything?')) {go}emptied'\">Empty</button> "
            "<button type=\"button\" onclick=\"if (confirm('Close the year?') && confirm('Really close the year?')) "
            f"{go}closed'\">Close the year</button> "
            "<button type=\"button\" onclick=\"if (confirm('Archive customer 7?')) { "
            "alert('An archived customer cannot be changed'); "
            f"if (confirm('Archive the orders of customer 7 too?')) {go}archived' }}\">Archive</button> "
            "<button type=\"button\" onclick=\"document.getElementById('result').textContent = 'Counted'\">Count</button> "
            f"<button type=\"button\" onclick=\"if (confirm('Leave now?')) {go}left'\">Leave</button> "
            f"<button type=\"button\" onclick=\"{go}signed-off'\">Sign off</button> "
            '<a href="/asks?first=1">Come back later</a>'
            f"{first}"
        )
        if self.clock_ms:
            body += (
                '<p>Time on the server: <span id="clock">0</span></p>'
                "<script>let ticks = 0; setInterval(() => { document.getElementById('clock').textContent = ++ticks; }, "
                f"{int(self.clock_ms)});</script>"
            )
        return _PAGE.format(title="Order desk: questions", message="", body=body)

    def _worker(self, query: Dict[str, str]) -> str:
        """A page that starts a worker for itself, which answers some of its requests inside the browser,
        as the pages of many applications do to work without a line. The browser tells of such a request
        only when it has ended: until then nobody but the page knows of it. With ``what=never`` the page
        asks its worker for something at once that is never answered."""
        asks = "fetch('/made-up/never');" if query.get("what") == "never" else ""
        body = (
            '<p id="state">starting</p><p id="said"></p><button id="ask">Ask the worker</button>'
            "<script>const state = document.getElementById('state');"
            f"const ready = () => {{ {asks} state.textContent = 'ready'; }};"
            "navigator.serviceWorker.register('/worker.js').then(() => navigator.serviceWorker.ready).then(() => {"
            "  if (navigator.serviceWorker.controller) ready();"
            "  else navigator.serviceWorker.addEventListener('controllerchange', ready); });"
            "document.getElementById('ask').addEventListener('click', () => {"
            "  fetch('/made-up/slow').then((answer) => answer.text())"
            "    .then((said) => { document.getElementById('said').textContent = 'It was ' + said + '.'; }); });"
            "</script>"
        )
        return _PAGE.format(title="Order desk: a worker", message="", body=body)

    def _hover(self, query: Dict[str, str]) -> str:
        """A page whose menus open when the pointer is on their heading, as the menus of many applications
        do. One heading is a link, with a menu that holds a menu. One is no link and no button: words in
        a list. One is a button whose menu the page's script opens a moment after the pointer came. One
        link has no menu. One heading is no item of a list: words that are marked as the heading of a
        menu. And one link stands beside controls that nothing shows: no menu either."""
        body = (
            "<style>nav li { display: inline-block; position: relative; padding: 8px 14px; }"
            " nav li ul { display: none; position: absolute; left: 0; top: 32px; background: #fff;"
            " border: 1px solid #888; padding: 0; min-width: 160px; }"
            " nav li ul li { display: block; } nav li ul ul { left: 150px; top: 0; }"
            " nav li:hover > ul { display: block; }"
            " .drop { display: inline-block; position: relative; padding: 8px 14px; }"
            " .drop .under { display: none; position: absolute; left: 0; top: 32px; background: #fff;"
            " border: 1px solid #888; min-width: 120px; padding: 8px; }"
            " .drop:hover .under { display: block; }</style>"
            '<nav><ul style="padding: 0; display: inline-block">'
            '<li><a href="/hover?at=orders">Orders</a><ul>'
            '<li><a href="/hover?at=open">Open orders</a></li>'
            '<li><a href="/hover?at=closed">Closed orders</a><ul>'
            '<li><a href="/hover?at=last-year">Last year</a></li></ul></li></ul></li>'
            '<li>Account<ul><li><a href="/hover?at=settings">Settings</a></li>'
            '<li><a href="/hover?at=sign-off">Leave</a></li></ul></li>'
            '<li id="tools"><button type="button">Tools</button>'
            '<ul id="tools-menu" style="display: none"><li><a href="/hover?at=export">Export</a></li></ul></li>'
            '<li><a href="/hover?at=help">Help</a></li>'
            "</ul>"
            # No item of a list: words that are marked as the heading of a menu.
            '<div class="drop" aria-haspopup="true">More'
            '<div class="under"><a href="/hover?at=about">About</a></div></div>'
            "</nav>"
            f'<p style="margin-top: 120px">You are at: {_e(query.get("at", "the start"))}</p>'
            '<div><a href="/hover?at=drawer">Open the drawer</a>'
            '<div hidden><a href="/hover?at=never">Never shown</a></div></div>'
            # Items of a list that head nothing: words beside a link that can be seen, and an item with no
            # words of its own that holds something hidden.
            '<ul><li>See also <a href="/hover?at=also">the other desk</a></li>'
            '<li><ul hidden><li><a href="/hover?at=unseen">Unseen</a></li></ul></li></ul>'
            "<script>const tools = document.getElementById('tools'), menu = document.getElementById('tools-menu');"
            "tools.addEventListener('mouseenter', () => setTimeout(() => { menu.style.display = 'block'; }, 150));"
            "tools.addEventListener('mouseleave', () => { menu.style.display = 'none'; });</script>"
        )
        return _PAGE.format(title="Order desk: menus", message="", body=body)

    @staticmethod
    def _wide(query: Dict[str, str]) -> str:
        """What a row of the list says beyond its number, where the list is to be a long one."""
        return ": " + "an order of many parts that is told at some length, " * 3 if "wide" in query else ""

    def _long(self, query: Dict[str, str]) -> str:
        """A page that says more than a reading holds: so many lines, between a first and a last one. With
        ``how=box`` the lines stand in a box that scrolls by itself and the page does not scroll, as the
        pages of many applications are laid out. With ``smooth`` the page asks the browser to scroll it
        slowly, as many do, and with ``marks`` it notes on itself how far it is scrolled. It has a field
        for a remark and a choice, which hold the cursor when they are used."""
        count = int(query.get("lines", "400"))
        lines = "".join(
            f"<p>Line {n} of the long page, <em>which says a little</em> so that it has some length.</p>"
            for n in range(1, count + 1)
        )
        if query.get("how") == "box":
            lines = (
                f'<div id="box" style="height: 300px; overflow: auto; border: 1px solid #888">{lines}</div>'
            )
        smooth = "<style>html { scroll-behavior: smooth; }</style>" if "smooth" in query else ""
        if "marks" in query:
            # A page that notes on itself how far it is scrolled, for its own style: it changes with every
            # turn, and reads as it did.
            smooth += (
                "<script>window.addEventListener('scroll', () => {"
                " document.body.setAttribute('data-at', String(Math.round(scrollY))); });</script>"
            )
        body = (
            f"{smooth}<p>The long page begins.</p>"
            # Words that the page places above its top, as a header does that shows only later, or words
            # for those who do not see the page: no scrolling brings them, and no scrolling passed them.
            '<p style="position: absolute; top: -300px">Placed above the top.</p>'
            '<p><label>Remark <textarea name="remark" rows="3"></textarea></label> '
            '<label>Order <select name="order"><option>oldest first</option><option>by name</option>'
            "<option>newest first</option></select></label></p>"
            f"{lines}<p>The long page ends.</p>"
        )
        return _PAGE.format(title="Order desk: a long page", message="", body=body)

    def _many(self, path: str, query: Dict[str, str]) -> str:
        """A page that holds more than a screen shows. ``what`` says what it holds:

        - ``links``: so many links in a list, and one more at the foot of the page.
        - ``table``: a list of orders, each with a button, under a field to search by.
        - ``record``: a paragraph that runs on, and one block of lines that is kept as it was written.
        - ``article``: sections of paragraphs with links in them, under a list of the sections that
          leads to each, and with a link back to the top at the foot.
        - ``columns``: a column of links beside a column of rows.
        - ``grid``: very many small links: a window shows more of them than a screen does.
        - ``form``: a form of many fields, and the button that sends it at its end.

        With ``fixed`` a bar stays at the top however far the page is scrolled, and with ``where`` it
        says how far that is. With ``how=box`` what the page holds stands in a box that scrolls by
        itself, and the page does not scroll. With ``smooth`` the page asks to be scrolled slowly. With
        ``later`` the paragraphs of a section of the article are written only when the section comes
        into view, as many pages write what stands further down. With ``restless`` the page writes a
        line at its head every time it is scrolled, and with ``marks`` it only notes on itself how far
        it is scrolled. With ``tail`` it ends in empty space, more of it than a window shows.
        """
        if path == "/many/contact":
            body = '<p>The desk answers on weekdays.</p><p><a href="/many">Back to the list</a></p>'
            return _PAGE.format(title="Order desk: contact", message="", body=body)
        if path == "/many/item":
            body = f"<p>This is item number {_e(query.get('n', ''))}.</p>"
            return _PAGE.format(title="Order desk: one item", message="", body=body)
        what, count = query.get("what", "links"), int(query.get("count", "0"))

        def sentences(about: str, most: int) -> str:
            return " ".join(
                f"{about} is told here in sentence {k}, at some length." for k in range(1, most + 1)
            )

        if what == "table":
            rows = "".join(
                f"<tr><td>{70000 + n}</td><td>Customer {n}</td><td>{'open' if n % 3 else 'closed'}</td>"
                f"<td>{sentences(f'Order {70000 + n}', 3)}</td>"
                f"<td><button type=\"button\" onclick=\"document.getElementById('message').textContent = "
                f"'Asked to cancel {70000 + n}.'\">Cancel</button></td></tr>"
                for n in range(1, (count or 300) + 1)
            )
            held = (
                '<p><label>Find <input name="find"></label></p>'
                "<table><thead><tr><th>Order</th><th>Customer</th><th>Status</th><th>Note</th><th></th></tr></thead>"
                f"<tbody>{rows}</tbody></table><p>Total: {count or 300} orders.</p>"
            )
        elif what == "record":
            lines = "\n".join(
                f"{n:04d} The record of order {70000 + n}, kept as it was written."
                for n in range(1, (count or 400) + 1)
            )
            # A list of names and what they stand for: one says a word, and one says two paragraphs.
            pairs = (
                "<dl><dt>Kept by</dt><dd>The order desk</dd>"
                f"<dt>What it is for</dt><dd><p>{sentences('What the record is for', 12)}</p>"
                f"<p>{sentences('Who may read the record', 12)}</p></dd></dl>"
            )
            held = (
                f"<p>{sentences('The paragraph that runs on', 40)}</p>{pairs}"
                f'<pre style="font: 11px monospace">{lines}</pre><p>End of the record.</p>'
            )
        elif what == "article":
            sections = count or 12
            listed = "".join(f'<li><a href="#s{n}">Section {n}</a></li>' for n in range(1, sections + 1))

            def paragraphs(n: int) -> str:
                return "".join(
                    f"<p>Paragraph {k} of section {n}. {sentences(f'Section {n}', 4)} "
                    f'<a href="/many/item?n={n}{k}1">Link 1 of paragraph {k} of section {n}</a> stands in it, and '
                    f'<a href="/many/item?n={n}{k}2">link 2 of paragraph {k} of section {n}</a> as well. '
                    f"{sentences(f'The end of paragraph {k}', 3)}</p>"
                    for k in range(1, 4)
                )

            if "later" in query:
                # What a section says is written when the section comes into view, and not before: until
                # then it is told in short. Under each section stands something tall, as a large picture
                # is, so that the window shows one section at most.
                told = "".join(
                    f'<h2 id="s{n}">Section {n}</h2><p>{sentences(f"In short, section {n}", 5)}</p>'
                    f'<div class="later" data-n="{n}" style="min-height: 60px"></div>'
                    '<div style="height: 900px"></div>'
                    for n in range(1, sections + 1)
                )
                written = {str(n): paragraphs(n) for n in range(1, sections + 1)}
                told += (
                    f"<script>const written = {json.dumps(written)};"
                    "const watch = new IntersectionObserver((seen) => { for (const one of seen) {"
                    "  if (!one.isIntersecting) continue;"
                    "  one.target.innerHTML = written[one.target.dataset.n];"
                    "  one.target.style.minHeight = ''; watch.unobserve(one.target); } });"
                    "document.querySelectorAll('.later').forEach((part) => watch.observe(part));</script>"
                )
            else:
                told = "".join(
                    f'<h2 id="s{n}">Section {n}</h2>{paragraphs(n)}' for n in range(1, sections + 1)
                )
            # A button that takes the page to a section by script, slowly, as many pages do. And one whose
            # script moves the page there itself, a little with every frame that the browser draws, as the
            # scripts of older pages do: nothing tells the browser where the page is going. It begins so
            # slowly that the page has not moved by a point after several frames.
            goes = (
                "<p><button type=\"button\" onclick=\"document.getElementById('s9').scrollIntoView("
                "{behavior: 'smooth'})\">Go to section 9</button> "
                "<button type=\"button\" onclick=\"(() => { const to = document.getElementById('s7')"
                ".getBoundingClientRect().top + scrollY, from = scrollY, began = performance.now();"
                " const step = (now) => { const part = Math.min((now - began) / 500, 1);"
                " window.scrollTo(0, from + (to - from) * Math.pow(part, 4)); if (part < 1) requestAnimationFrame(step); };"
                " requestAnimationFrame(step); })()\">Glide to section 7</button> "
                # The same by another way to move a page: its scripts write how far it is scrolled.
                "<button type=\"button\" onclick=\"(() => { const to = document.getElementById('s5')"
                ".getBoundingClientRect().top + scrollY, from = scrollY, began = performance.now();"
                " const step = (now) => { const part = Math.min((now - began) / 500, 1);"
                " document.documentElement.scrollTop = from + (to - from) * Math.pow(part, 4);"
                " if (part < 1) requestAnimationFrame(step); };"
                " requestAnimationFrame(step); })()\">Slide to section 5</button></p>"
                if "smooth" in query
                else ""
            )
            held = (
                f'<p id="top">An article of {sections} sections.</p><ul id="contents">{listed}</ul>{goes}'
                f'{told}<p><a href="#top">Back to the top</a></p><p>The article ends.</p>'
            )
        elif what == "columns":
            topics = "".join(
                f'<p><a href="/many/item?n={n}">Topic {n}</a></p>' for n in range(1, (count or 150) + 1)
            )
            rows = "".join(
                f"<p>Row {n} of the main column, which says a little so that it has some length."
                + (f' <a href="/many/item?n=9{n}">More about row {n}</a>' if n % 10 == 0 else "")
                + "</p>"
                for n in range(1, 201)
            )
            held = (
                f'<div style="display: flex"><nav style="width: 30%">{topics}</nav>'
                f'<main style="width: 70%">{rows}</main></div><p>Both columns end.</p>'
            )
        elif what == "grid":
            links = "".join(
                f'<a href="/many/item?n={n}" style="display: inline-block; width: 46px; font: 9px sans-serif">'
                f"i{n}</a>"
                for n in range(1, (count or 900) + 1)
            )
            held = f"<div>{links}</div><p>The grid ends.</p>"
        elif what == "form":
            fields = "".join(
                f'<p><label>Field {n} <input name="f{n}"></label></p>' for n in range(1, (count or 120) + 1)
            )
            held = f'<form method="get" action="/many/contact">{fields}<button>Save</button></form>'
        else:
            items = "".join(
                f'<li><a href="/many/item?n={n}">Item number {n}</a></li>'
                for n in range(1, (count or 500) + 1)
            )
            held = (
                f"<p>The list holds {count or 500} items.</p><ul>{items}</ul>"
                '<p><a href="/many/contact">Contact us</a></p>'
            )
        if query.get("how") == "box":
            held = f'<div id="box" style="height: 420px; overflow: auto; border: 1px solid #888">{held}</div>'
        style = "html, #box { scroll-behavior: smooth; } " if "smooth" in query else ""
        bar = ""
        if "fixed" in query:
            # A bar that stays where it is: its links are in view however far the page is scrolled. With
            # ``where`` it says how far that is, in words that it writes anew whenever the page is scrolled.
            style += "body { padding-top: 40px; } "
            where = (
                ' <span id="where">At the top.</span><script>window.addEventListener("scroll", () => {'
                ' document.getElementById("where").textContent = "Scrolled " + Math.round(scrollY / 100) + " down."; });'
                "</script>"
                if "where" in query
                else ""
            )
            # Before the bar stands a link that goes with the page when the page is scrolled, as the link
            # of many pages does that leads past their bars: so the bar is not the first thing of the page.
            bar = (
                '<p><a href="/many">To the list</a></p>'
                '<div style="position: fixed; top: 0; left: 0; right: 0; height: 30px; background: #fff; '
                'border-bottom: 1px solid #888"><a href="/many/contact">Help</a> <a href="/many">All items</a>'
                f"{where}</div>"
            )
        if "restless" in query:
            # A page that writes a line at its head every time it is scrolled: it never holds what it held.
            # What is written above the window moves nothing in the window, or that would scroll the page
            # again, and the page would write without end.
            style += "html { overflow-anchor: none; } "
            held = (
                '<div id="noted"></div><script>let times = 0; window.addEventListener("scroll", () => {'
                ' const line = document.createElement("p"); line.textContent = "Scrolled, for time " + (++times) + ".";'
                ' document.getElementById("noted").appendChild(line); });</script>'
            ) + held
        if "marks" in query:
            # A page that notes on itself how far it is scrolled, for its own style: it changes with every
            # turn, and reads as it did.
            held += (
                "<script>window.addEventListener('scroll', () => {"
                " document.body.setAttribute('data-at', String(Math.round(scrollY))); });</script>"
            )
        if "tail" in query:
            # A page that ends in empty space, more of it than a window shows: at its end it shows nothing.
            held += '<div id="foot" style="height: 2400px"></div>'
        body = (f"<style>{style}</style>" if style else "") + bar + held + self._clock()
        return _PAGE.format(title="Order desk: a page that holds much", message="", body=body)

    def _endless(self, query: Dict[str, str]) -> str:
        """A list that holds its first rows and loads the next ones when it is scrolled to its end, as the
        lists of many pages do. ``how`` says what the page goes by: ``page`` that the page was scrolled,
        ``box`` that a box of its own was, ``watch`` that the end of the list came into view, and
        ``long`` nothing: all its rows are there, and the page is only long. With ``clipped`` the box
        hides what does not fit in it: nobody can scroll it, and nothing more is loaded. With ``wide``
        every row says so much that the list is more than a screen shows, and ``first`` is how many
        rows it holds before it loads any."""
        how = query.get("how", "page")
        shown = self.rows if how == "long" else int(query.get("first", "20"))
        rows = "".join(f"<li>Row {n}{self._wide(query)}</li>" for n in range(1, shown + 1))
        box = ""
        if how in ("box", "clipped"):
            fits = "auto" if how == "box" else "hidden"
            box = f' style="height: 260px; overflow: {fits}; border: 1px solid #888"'
        loads = {
            "page": "window.addEventListener('scroll', () => {"
            " if (window.innerHeight + window.scrollY >= document.body.scrollHeight - 40) more(); });",
            "box": "box.addEventListener('scroll', () => {"
            " if (box.scrollTop + box.clientHeight >= box.scrollHeight - 40) more(); });",
            "watch": "new IntersectionObserver((seen) => { if (seen.some((one) => one.isIntersecting)) more(); })"
            ".observe(document.getElementById('end'));",
        }.get("box" if how == "clipped" else how, "")
        # With ``gap`` much empty space stands between the rows and the end of the list, as under a
        # list of large pictures. With ``bare`` nothing is said after the rows: they end the page.
        gap = '<div style="height: 6000px"></div>' if "gap" in query else ""
        said = ' style="display: none"' if "bare" in query else ""
        body = (
            # The first rows fill more than a window: a list that did not would load at once, until it does.
            "<style>#list li { padding: 14px 0; }</style>"
            f'<div id="box"{box}><ul id="list">{rows}</ul>{gap}<p id="end"></p></div>'
            f'<p id="state"{said}>{shown} rows</p>'
            f"<script>const box = document.getElementById('box'), list = document.getElementById('list');"
            f"let loading = false, count = {shown};"
            "const more = () => {"
            f"  if (loading || count >= {self.rows}) return;"
            "  loading = true;"
            f"  fetch('/endless/more?from=' + (count + 1) + '{'&wide=1' if 'wide' in query else ''}')"
            "    .then((answer) => answer.text()).then((said) => {"
            "    for (const row of said.split('\\n').filter(Boolean)) {"
            "      const item = document.createElement('li'); item.textContent = row; list.appendChild(item); count++; }"
            f"    document.getElementById('state').textContent = count >= {self.rows} ? 'No more rows.' : count + ' rows';"
            "    loading = false; }); };"
            f"{loads}</script>"
        )
        return _PAGE.format(title="Order desk: all rows", message="", body=body)

    def _files(self, query: Dict[str, str]) -> str:
        """A page that takes files and gives files, in the ways pages do.

        It takes one in a file field of a form, through a button of its own that stands for a field
        nobody sees, and through a button that makes a field for the moment, and it sends the last two
        at once. It gives one that its server says is to be kept, one that a link says is to be kept,
        one that its script makes, one whose name tries to leave the folder it is kept in, and a large
        one.
        """
        last = self.received[-1] if self.received else None
        got = f"Received {last[1]}, {len(last[2])} bytes" if last is not None and "got" in query else ""
        if "off" in query:
            self.left_the_files += 1
            got = "Signed off"
        body = (
            '<form method="post" action="/files" enctype="multipart/form-data">'
            '<label>Attachment <input type="file" name="attachment"></label> '
            "<button>Send the file</button></form>"
            '<input type="file" id="unseen" accept=".png,.jpg" style="display:none">'
            '<input type="file" id="bare">'  # nothing names it: a person sees the browser's own button
            '<p><button type="button" id="own">Add a picture</button> '
            '<button type="button" id="made">Import a list</button></p><p id="got"></p>'
            '<p><a href="/files/report.csv">The report</a> | '
            '<a href="/files/statement.txt" download="statement.txt">The statement</a> | '
            '<a href="/files/leaves">A file whose name leaves</a> | <a href="/files/large.bin">A large file</a> | '
            '<a href="/files/slow.bin">A file that arrives slowly</a></p>'
            '<button type="button" id="written">Write a note</button>'
            '<form method="get" action="/files"><button name="off" value="1">Sign off</button></form>'
            "<script>const got = document.getElementById('got');"
            "const send = (input) => { const sent = new FormData(); sent.append('file', input.files[0]);"
            "  fetch('/files/at-once', {method: 'POST', body: sent}).then((answer) => answer.text())"
            "    .then((said) => { got.textContent = said; }); };"
            "const unseen = document.getElementById('unseen');"
            "unseen.addEventListener('change', () => send(unseen));"
            "document.getElementById('own').addEventListener('click', () => unseen.click());"
            "document.getElementById('made').addEventListener('click', () => {"
            "  const made = document.createElement('input'); made.type = 'file';"
            "  made.addEventListener('change', () => send(made)); made.click(); });"
            "document.getElementById('written').addEventListener('click', () => {"
            "  const link = document.createElement('a');"
            "  link.href = URL.createObjectURL(new Blob(['A note that the page wrote.']));"
            "  link.download = 'note.txt'; link.click(); });"
            "</script>"
        )
        if self.clock_ms:
            body += (
                '<p>Time on the server: <span id="clock">0</span></p>'
                "<script>let ticks = 0; setInterval(() => { document.getElementById('clock').textContent = ++ticks; }, "
                f"{int(self.clock_ms)});</script>"
            )
        return _PAGE.format(title="Order desk: files", message=_e(got), body=body)

    def _file(self, handler: BaseHTTPRequestHandler, method: str, path: str) -> None:
        """Answer a request of the page of files: a file that it gives, or one that its script sends."""
        kept = {"Content-Disposition": 'attachment; filename="report.csv"', "Content-Type": "text/csv"}
        if path == "/files/at-once" and method == "POST":
            with self._lock:
                for _, name, held in _sent_files(handler):
                    self.received.append(("at once", name, held))
                    said = f"Received at once: {name}, {len(held)} bytes"
            body, headers = said.encode("utf-8"), {"Content-Type": "text/plain; charset=utf-8"}
        elif path == "/files/report.csv":
            body, headers = b"number,status\n1182,open\n", kept
        elif path == "/files/statement.txt":
            body, headers = b"A statement.\n", {"Content-Type": "text/plain"}  # the link says that it is kept
        elif path == "/files/leaves":
            body = b"It was kept where files are kept.\n"
            headers = {**kept, "Content-Disposition": 'attachment; filename="../../leaves.txt"'}
        elif path in ("/files/large.bin", "/files/slow.bin"):
            body = b"0" * self.large_bytes
            headers = {
                "Content-Disposition": f'attachment; filename="{path.rpartition("/")[2]}"',
                "Content-Type": "application/octet-stream",
            }
        else:
            body, headers = b"", {}
        handler.send_response(200 if headers else 404)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        if path == "/files/slow.bin":
            # A file that takes its time: half of it, a wait, and the rest.
            handler.wfile.write(body[: len(body) // 2])
            handler.wfile.flush()
            self._stopped.wait(timeout=self.slow_file_seconds)
            # The rest in pieces: whoever takes the file may have gone, and only a later piece tells.
            rest = body[len(body) // 2 :]
            try:
                for at in range(0, len(rest), 8192):
                    handler.wfile.write(rest[at : at + 8192])
                    handler.wfile.flush()
                    self._stopped.wait(timeout=0.01)
            except OSError:
                with self._lock:
                    self.broken_off.append(path)
            return
        handler.wfile.write(body)

    @property
    def other_site(self) -> str:
        """The same desk under another name. To a browser that is another site."""
        return self.address.replace("127.0.0.1", "localhost")

    def _frames(self, path: str, query: Dict[str, str]) -> str:
        """Pages that keep a part of themselves in a frame: a document of its own inside the page. An
        application of the older kind keeps its form there, or is made of frames and nothing else, and a
        page of today shows a form of another site that way.

        ``/frames`` is the page that holds the frame, and ``what`` says which: ``nested`` a frame in a
        frame, ``other`` a frame of another site, ``replaced`` a frame that a button puts another one in
        place of, ``set`` a page that is made of frames only, ``hidden`` frames that nobody can see,
        ``many`` more frames than are read, ``busy`` a frame of another site that never answers,
        ``desk`` the desk itself in a frame, ``written`` a frame that the page writes in place and one
        that may run no script, ``after-much`` a frame after more text than a reading holds,
        ``editor`` two documents that can be written in as a whole, each in a frame,
        ``spread`` more frames than are read in two documents, ``from`` a frame of the address that
        ``at`` names, and ``endless`` a frame with the list that loads as it is scrolled.
        ``/frames/form`` is the form that stands in the frame.
        """

        def document(title: str, body: str) -> str:
            return f"<!doctype html><html><head><meta charset=\"utf-8\"><title>{title}</title></head>{body}</html>"

        def frame(address: str, more: str = 'width="520" height="230"') -> str:
            # The words inside the mark are for a browser that shows no frames: nobody sees them.
            return f'<iframe src="{address}" title="Order form" {more}>This browser shows no frames.</iframe>'

        if path == "/frames/form":
            said = "The second form" if query.get("n") == "2" else ""
            if "customer" in query:
                self.framed.append((query["customer"], query.get("size", "")))
                said = f"Sent for {query['customer']}, {query.get('size', '')}"
            return document(
                "Order form",
                f'<body><p id="sent" role="status">{_e(said)}</p>'
                '<form method="get" action="/frames/form"><label>Customer <input name="customer"></label> '
                '<label>Size <select name="size"><option>small</option><option>large</option></select></label> '
                "<button>Send</button></form>"
                '<button type="button" id="at-once">Send at once</button><p>Inside the frame.</p>'
                "<script>document.getElementById('at-once').addEventListener('click', () => {"
                "  if (confirm('Send it at once?')) document.getElementById('sent').textContent = 'Sent at once'; });"
                "</script></body>",
            )
        if path == "/frames/outer":
            return document(
                "The outer frame",
                "<body><p>The outer frame.</p>"
                + frame("/frames/form", 'width="480" height="200"')
                + "<p>Still the outer frame.</p></body>",
            )
        if path == "/frames/menu":
            return document(
                "Menu",
                '<body><p>Menu</p><p><a href="/frames/form?n=2" target="work">The second form</a></p>'
                '<p><a href="/frames/note?n=7" target="work">A note</a></p>'
                '<p><a href="/frames/note?n=1" target="_top">Leave the frames</a></p></body>',
            )
        if path == "/frames/note":
            return document(
                f"Note {_e(query.get('n', ''))}", f"<body><p>Note {_e(query.get('n', ''))}.</p></body>"
            )
        if path == "/frames/editor":
            # A document that can be written in as a whole: how an editor of the older kind keeps its text.
            # One says so in its mark and names itself. The other is switched to writing by its script, and
            # has no name but the one of the frame that shows it.
            if query.get("how") == "design":
                return document(
                    "", "<body><p>No note yet.</p><script>document.designMode = 'on';</script></body>"
                )
            return document(
                "Editor", '<body contenteditable="true" aria-label="Message"><p>Write here.</p></body>'
            )
        if path == "/frames/notes":
            # Eight notes, each in a frame of its own.
            first = int(query.get("from", "1"))
            return document(
                "Notes",
                "<body>"
                + "".join(
                    frame(f"/frames/note?n={n}", 'width="200" height="40"') for n in range(first, first + 8)
                )
                + "</body>",
            )
        if path == "/frames/deep":
            # A frame that holds a frame that holds a frame, as many deep as it is told.
            left = int(query.get("n", "1"))
            inner = frame(f"/frames/deep?n={left - 1}", 'width="90%" height="80%"') if left > 1 else ""
            return document(f"Level {left}", f"<body><p>Level {left}.</p>{inner}</body>")
        if path == "/frames/busy":
            # Its script never gives the frame back to the browser: nothing in it answers any more. At once,
            # so that its document never is there, or after so many milliseconds.
            hangs = "for (;;) {}"
            if query.get("after"):
                hangs = f"setTimeout(() => {{ for (;;) {{}} }}, {int(query['after'])});"
            return document("Busy", f"<body><p>Busy.</p><script>{hangs}</script></body>")
        what = query.get("what", "")
        if what == "set":
            return document(
                "Order desk: frames",
                '<frameset cols="220,*"><frame name="menu" src="/frames/menu"><frame name="work" src="/frames/form">'
                "</frameset>",
            )
        held = {
            "nested": frame("/frames/outer", 'width="560" height="330"'),
            "other": frame(self.other_site + "/frames/form"),
            "busy": frame(
                self.other_site + "/frames/busy" + (f"?after={query['after']}" if "after" in query else "")
            ),
            "hidden": (
                frame("/frames/form", 'style="display:none"')
                + frame("/frames/form", 'width="0" height="0"')
                + frame("/frames/form", 'width="1" height="1"')
                + f'<div hidden>{frame("/frames/form")}</div>'
                + f'<div style="visibility:hidden">{frame("/frames/form")}</div>'
            ),
            "many": "".join(frame(f"/frames/note?n={n}", 'width="200" height="40"') for n in range(1, 16)),
            "deep": frame("/frames/deep?n=6", 'width="800" height="600"'),
            # A frame that stands after more text than a reading holds.
            "after-much": "".join(
                f"<p>Line {n} of a page that says a great deal before its frame.</p>" for n in range(1, 201)
            )
            + frame("/frames/form"),
            # Two editors, each in a frame, and a button of the page that saves what they hold.
            "editor": (
                '<iframe src="/frames/editor" title="Editor" width="520" height="120"></iframe>'
                '<iframe src="/frames/editor?how=design" title="Note to the driver" width="520" height="90">'
                "</iframe>"
                '<button type="button" id="save">Save the message</button>'
                "<script>document.getElementById('save').addEventListener('click', () => {"
                "  const [message, note] = Array.from(document.querySelectorAll('iframe'))"
                "    .map((one) => one.contentDocument.body.innerText.trim());"
                "  location = '/frames?what=editor&said=' + encodeURIComponent(message)"
                "    + '&note=' + encodeURIComponent(note); });</script>"
            ),
            # More frames than are read, spread over two documents.
            "spread": frame("/frames/notes?from=1", 'width="420" height="400"')
            + frame("/frames/notes?from=9", 'width="420" height="400"'),
            # A frame whose address the request names: a page of one site that holds a page of another.
            "from": frame(query.get("at", "/frames/form")),
            # A list that loads as it is scrolled, in a frame that holds nothing to act on.
            "endless": frame("/endless", 'width="520" height="300"'),
            # The desk itself in a frame: it starts on its sign-on page, as a desk inside a larger page does.
            "desk": frame("/", 'width="640" height="400"'),
            # A frame whose document the page writes in place, and one that may run no script.
            "written": (
                '<iframe title="Written in place" width="300" height="80" '
                'srcdoc="&lt;p&gt;Written in place.&lt;/p&gt;&lt;button&gt;Inside&lt;/button&gt;"></iframe>'
                + frame("/frames/note?n=5", 'width="300" height="60" sandbox')
            ),
        }.get(what, frame("/frames/form"))
        another = ""
        if what == "replaced":
            another = (
                '<button id="another">Another form</button>'
                "<script>document.getElementById('another').addEventListener('click', () => {"
                "  const made = document.createElement('iframe');"
                "  made.src = '/frames/form?n=2'; made.title = 'Order form'; made.width = 520; made.height = 230;"
                "  document.querySelector('iframe').replaceWith(made); });</script>"
            )
        saved = ""
        if "said" in query:
            self.said.append((query["said"], query.get("note", "")))
            saved = f"Saved: {query['said']} / {query.get('note', '')}"
        body = (
            f'<p role="status">{_e(saved)}</p>'
            f'<p><a href="/frames">Start again</a></p><p>Above the frame.</p>{held}<p>Below the frame.</p>'
            f'<p id="said"></p><button id="outside">Outside the frame</button>{another}'
            "<script>document.getElementById('outside').addEventListener('click', () => {"
            "  document.getElementById('said').textContent = 'Clicked outside'; });</script>"
        )
        return _PAGE.format(title="Order desk: frames", message="", body=body)

    def _covered(self, query: Dict[str, str]) -> str:
        """A page whose button lies under a layer that takes every click. With ``for`` the layer goes away by
        itself after that many milliseconds, as one does that says "please wait"."""
        gone = (
            "<script>setTimeout(() => document.getElementById('layer').remove(), "
            f"{int(query['for'])});</script>"
            if query.get("for", "").isdigit()
            else ""
        )
        body = (
            f"<p>Saved {self.saved} times.</p>"
            '<form method="post" action="/covered"><button>Save</button></form>'
            '<div id="layer" style="position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.1)"></div>'
            f"{gone}"
        )
        return _PAGE.format(title="Order desk: please wait", message="", body=body)

    def _work(self) -> None:
        """The server takes its time over a change. Other requests are not held up meanwhile."""
        if self.busy_seconds > 0:
            self._lock.release()
            try:
                time.sleep(self.busy_seconds)
            finally:
                self._lock.acquire()

"""The web order desk by itself: what each page and each form does, asked over HTTP with no browser.

It is the application that the web environment is developed and tested against,
so its own behaviour is pinned here, the way the text-screen order desk is.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from typing import Tuple

import pytest

from cuga.backend.computer_use.testing.web_desk import WebOrderDesk

pytestmark = pytest.mark.unit


class Visitor:
    """Asks for pages as a browser would: it follows redirects, and keeps nothing between requests."""

    def __init__(self, app: WebOrderDesk) -> None:
        self.app, self.base = app, app.start()

    def get(self, path: str) -> Tuple[str, str]:
        with urllib.request.urlopen(self.base + path) as answer:
            return answer.geturl()[len(self.base) :], answer.read().decode("utf-8")

    def post(self, path: str, **form: str) -> Tuple[str, str]:
        data = urllib.parse.urlencode(form).encode("utf-8")
        with urllib.request.urlopen(self.base + path, data=data) as answer:
            return answer.geturl()[len(self.base) :], answer.read().decode("utf-8")


def message(page: str) -> str:
    return re.search(r'role="status">(.*?)</p>', page).group(1)


@pytest.fixture
def visitor():
    made = Visitor(WebOrderDesk(signed_on=True))
    yield made
    made.app.stop()


def test_nothing_is_shown_before_the_sign_on():
    visitor = Visitor(WebOrderDesk())
    try:
        first, _page = visitor.get("/")
        orders, _page = visitor.get("/orders")
        failed, page = visitor.post("/signon", user="clerk", password="wrong")  # pragma: allowlist secret
        failure = message(page)
        menu, page = visitor.post("/signon", user="clerk", password="open-sesame")  # pragma: allowlist secret
    finally:
        visitor.app.stop()

    assert (first, orders) == ("/signon", "/signon")
    assert (failed, failure) == ("/signon", "Sign-on failed")
    assert (menu, message(page)) == ("/menu", "Signed on as clerk")
    assert visitor.app.signed_on is True


def test_a_message_is_shown_once(visitor):
    visitor.app.announce("The night run is done")

    first = message(visitor.get("/menu")[1])
    second = message(visitor.get("/menu")[1])

    assert (first, second) == ("The night run is done", "")


def test_the_list_has_pages_and_can_be_narrowed(visitor):
    _address, first = visitor.get("/orders")
    _address, second = visitor.get("/orders?page=2")
    _address, cancelled = visitor.get("/orders?show=cancelled")

    assert "<p>Page 1 of 3</p>" in first and ">Next page<" in first and ">Previous page<" not in first
    assert "<p>Page 2 of 3</p>" in second and "/orders/1184" in second and ">Previous page<" in second
    assert "<p>Page 1 of 1</p>" in cancelled and re.findall(r'href="/orders/(\d+)"', cancelled) == ["1184"]


def test_an_order_is_found_by_its_number(visitor):
    found, page = visitor.get("/find?number=1182")
    missing, missing_page = visitor.get("/find?number=9999")
    empty, empty_page = visitor.get("/find?number=")

    assert found == "/orders/1182" and "<dt>Status</dt><dd>open</dd>" in page
    assert "<dt>Total</dt><dd>147.00</dd>" in page
    assert (missing, message(missing_page)) == ("/find", "No order 9999")
    assert (empty, message(empty_page)) == ("/find", "Type an order number")


def test_cancelling_needs_a_reason_and_the_word_yes(visitor):
    asked, page = visitor.get("/orders/1182/cancel")
    no_reason, no_reason_page = visitor.post("/orders/1182/cancel", reason="", confirm="YES")
    not_yes, not_yes_page = visitor.post("/orders/1182/cancel", reason="the customer asked", confirm="yes")
    assert visitor.app.cancellations == []

    done, done_page = visitor.post("/orders/1182/cancel", reason="the customer asked", confirm="YES")

    assert asked == "/orders/1182/cancel" and "<p>Cancel order 1182 for Dana Levi?</p>" in page
    assert (no_reason, message(no_reason_page)) == ("/orders/1182/cancel", "Give a reason")
    assert 'name="confirm" value="YES"' in no_reason_page, "what was typed is kept when the form comes back"
    assert (not_yes, message(not_yes_page)) == ("/orders/1182", "Nothing was cancelled")
    assert (done, message(done_page)) == ("/orders/1182", "Order 1182 cancelled. Refund 147.00")
    assert visitor.app.cancellations == [("1182", "the customer asked")]
    assert visitor.app.orders["1182"].status == "cancelled"


def test_an_order_that_is_not_open_cannot_be_cancelled(visitor):
    address, page = visitor.get("/orders/1184/cancel")
    posted, _page = visitor.post("/orders/1184/cancel", reason="again", confirm="YES")

    assert (address, message(page)) == ("/orders/1184", "Order 1184 is already cancelled")
    assert posted == "/orders/1184" and visitor.app.cancellations == []


@pytest.mark.parametrize(
    "customer, item, quantity, problem",
    [
        ("", "dock", "1", "Customer is required"),
        ("Ada Stone", "", "1", "Item is required"),
        ("Ada Stone", "sofa", "1", "Unknown item sofa"),
        ("Ada Stone", "dock", "0", "Quantity must be a whole number from 1 to 99"),
        ("Ada Stone", "dock", "many", "Quantity must be a whole number from 1 to 99"),
        # A raised two is a digit to str.isdigit, and no number to int: the form raised on it.
        ("Ada Stone", "dock", "\u00b2", "Quantity must be a whole number from 1 to 99"),
    ],
)
def test_the_new_order_form_checks_what_was_typed(visitor, customer, item, quantity, problem):
    address, page = visitor.post("/new", customer=customer, item=item, quantity=quantity)

    assert (address, message(page)) == ("/new", problem) and len(visitor.app.orders) == 9
    assert f'name="quantity" value="{quantity}"' in page, "what was typed stays"


def test_a_new_order_gets_the_next_number(visitor):
    address, page = visitor.post("/new", customer="Ada Stone", item="Dock", quantity="2")

    assert (address, message(page)) == ("/orders/1189", "Order 1189 created")
    assert visitor.app.orders["1189"].total == "258.00"


def test_a_notice_covers_every_page_until_its_button_is_pressed(visitor):
    visitor.app.interrupt("Maintenance tonight at 22:00.")

    covered, page = visitor.get("/orders?page=2")
    still, _page = visitor.get("/menu")
    after, after_page = visitor.post("/notice", next="/orders?page=2")

    assert covered == "/notice?next=%2Forders%3Fpage%3D2" and "<p>Maintenance tonight at 22:00.</p>" in page
    assert still.startswith("/notice?next=")
    assert after == "/orders?page=2" and "<p>Page 2 of 3</p>" in after_page


def test_a_notice_can_be_set_to_come_after_a_number_of_pages():
    visitor = Visitor(
        WebOrderDesk(signed_on=True, notice_after_pages=2, notice="The printer is out of paper.")
    )
    try:
        first, _page = visitor.get("/menu")
        second, _page = visitor.get("/find")
        third, page = visitor.get("/orders/1182")
    finally:
        visitor.app.stop()

    assert (first, second) == ("/menu", "/find")
    assert third == "/notice?next=%2Forders%2F1182" and "The printer is out of paper." in page


def test_signing_off_ends_the_session_and_every_page_has_the_button(visitor):
    for path in ("/menu", "/orders", "/find", "/orders/1182", "/orders/1182/cancel", "/new"):
        assert (
            '<form method="post" action="/signoff"><button>Sign off</button></form>' in visitor.get(path)[1]
        )

    address, page = visitor.post("/signoff")

    assert (address, message(page)) == ("/signon", "Signed off") and visitor.app.signed_on is False
    assert visitor.get("/menu")[0] == "/signon"


def test_the_notes_page_keeps_a_note_and_has_a_link_that_leads_nowhere(visitor):
    address, page = visitor.get("/held")
    by_frame = visitor.get("/held?how=frame")[1]
    kept, kept_page = visitor.get("/held?note=call+back")
    with urllib.request.urlopen(visitor.base + "/nothing") as answer:
        nothing = (answer.status, answer.read())

    assert address == "/held" and '<form method="get" action="/held">' in page
    assert "performance.now() + 150" in page, "the page keeps itself busy after its form is sent"
    assert "requestAnimationFrame" in by_frame and "requestAnimationFrame" not in page
    assert (kept, message(kept_page)) == ("/held?note=call+back", "Note kept: call back")
    assert nothing == (204, b"")


def test_the_page_of_the_older_kind_saves_a_customer_and_asks_for_the_last_name(visitor):
    address, page = visitor.get("/classic")
    refused, refused_page = visitor.post("/classic", **{"customer.firstName": "Dana", "type": "SAVINGS"})
    saved, saved_page = visitor.post(
        "/classic",
        **{"customer.firstName": "Dana", "customer.lastName": "Levi", "type": "SAVINGS", "news": "on"},
    )
    _address, deleted_page = visitor.get("/classic?deleted=1")

    assert address == "/classic" and "<label" not in page, "the form has no labels: it is laid out as a table"
    assert '<td align="right"><b>First Name:</b></td>' in page and "confirm('Delete this customer?')" in page
    assert refused == "/classic" and '<span class="error">The last name is required</span>' in refused_page
    assert 'name="customer.firstName" value="Dana"' in refused_page, "what was typed is kept"
    assert (
        saved == "/classic?saved=Dana%20Levi"
        and '<div id="result">Customer saved: Dana Levi</div>' in saved_page
    )
    assert visitor.app.customers == [("Dana", "Levi", "SAVINGS", True, "")]
    assert visitor.app.deleted == 1 and "The customer was deleted" in deleted_page


def test_every_request_is_kept_in_order_for_a_test_to_read(visitor):
    visitor.get("/menu")
    visitor.post("/new", customer="Ada Stone", item="dock", quantity="2")

    assert visitor.app.requests == [("GET", "/menu"), ("POST", "/new"), ("GET", "/orders/1189")]


def test_the_application_can_be_stopped_and_started_again():
    app = WebOrderDesk(signed_on=True)
    first = app.start()
    assert app.start() == first, "starting twice is the same server"
    app.stop()
    app.stop()

    with pytest.raises(RuntimeError, match="not started"):
        _ = app.address
    assert app.start() != "" and app.address.startswith("http://127.0.0.1:")
    app.stop()

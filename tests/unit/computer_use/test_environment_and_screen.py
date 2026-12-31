"""The values an environment produces, the order desk, and the contract every environment has to keep."""

from __future__ import annotations

import pytest

from cuga.backend.computer_use import (
    Action,
    Effect,
    Element,
    EnvironmentFailure,
    InvalidAction,
    Observation,
    Secret,
    SignOnRefused,
    StaleObservation,
    make_observation,
    render,
)
from cuga.backend.computer_use.model import content_digest
from cuga.backend.computer_use.render import shortened, what_the_screen_holds
from cuga.backend.computer_use.testing.contract import ContractViolation, check_environment, check_stall
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen

pytestmark = pytest.mark.unit

CREDENTIALS = {"user": "clerk", "password": "open-sesame"}  # pragma: allowlist secret


async def no_sleep(seconds: float) -> None:
    pass


def environment(app: OrderDesk, **options) -> InMemoryTextScreen:
    options = {"settle_timeout": 0.2, "poll": 0.05, "sleep": no_sleep, **options}
    return InMemoryTextScreen(app, credentials=CREDENTIALS.__getitem__, **options)


def field(observation, name):
    return next(e for e in observation.elements if e.role == "field" and e.name == name)


# ── Observations ─────────────────────────────────────────────────────────────


def test_the_digest_names_the_content_and_not_the_ids():
    shown = [Element("e1", "field", "Order", "1182"), Element("e2", "field", "Status", "open")]
    renumbered = [Element("x9", "field", "Order", "1182"), Element("x7", "field", "Status", "open")]
    changed = [Element("e1", "field", "Order", "1182"), Element("e2", "field", "Status", "cancelled")]

    same = content_digest("t", "a", shown, ("m",)) == content_digest("t", "a", renumbered, ("m",))

    assert same
    assert content_digest("t", "a", shown, ("m",)) != content_digest("t", "a", changed, ("m",))
    assert content_digest("t", "a", shown, ("m",)) != content_digest("t", "a", shown, ())


def test_two_elements_cannot_share_an_id():
    with pytest.raises(ValueError, match="unique"):
        make_observation(
            version=1,
            stable=True,
            title="t",
            address="a",
            elements=[Element("e1", "field", "A"), Element("e1", "field", "B")],
        )


def test_which_effects_change_something():
    assert [e for e in Effect if e.changes_something] == [Effect.WRITE, Effect.DESTRUCTIVE, Effect.LEAVE]
    assert [e.at_least_write() for e in Effect] == [
        Effect.READ,
        Effect.WRITE,
        Effect.WRITE,
        Effect.DESTRUCTIVE,
        Effect.LEAVE,
    ]


def test_an_action_is_written_down_without_its_secret():
    action = Action("type", {"element": "e2", "text": Secret("password")})

    assert action.masked() == {"name": "type", "args": {"element": "e2", "text": {"secret": "password"}}}


# ── The text form ────────────────────────────────────────────────────────────


def test_the_text_form_shows_what_is_on_the_screen():
    observation = make_observation(
        version=4,
        stable=True,
        title="Order desk: order 1182",
        address="ORDER",
        elements=[
            Element("e1", "field", "Status", "open"),
            Element("e2", "field", "Command", "", editable=True),
        ],
        messages=("Type a command",),
        body="Commands: C cancels the order",
    )

    assert render(observation, state="order").text == (
        "Screen: Order desk: order 1182\n"
        "At: ORDER | state: order | version 4\n"
        "Messages:\n"
        "- Type a command\n"
        "Elements:\n"
        '[e1] field "Status" = "open"\n'
        '[e2] field "Command" (editable)\n'
        "Text:\n"
        "Commands: C cancels the order"
    )


def test_the_text_form_says_when_the_state_is_unknown_or_still_changing():
    observation = make_observation(version=2, stable=False, title="Working", address="ORDER", elements=[])

    assert (
        render(observation).text.splitlines()[1]
        == "At: ORDER | state: not recognised | version 2, still changing"
    )


def test_the_last_screen_of_a_session_that_ended_says_so_and_holds_nothing_to_type_into():
    """An application may end its session by itself, as a program does that is left. Its last screen is
    read as every screen is, and it is settled: nothing on it takes an action any more."""
    held = [Element("e1", "option", "1", "Send"), Element("e2", "field", "Note", "kept")]
    last = make_observation(
        version=7, stable=True, title="Desk", address="FORM", elements=held, messages=["Bye"], ended=True
    )

    assert last.ended and render(last, state="form").text.splitlines()[:4] == [
        "Screen: Desk",
        "At: FORM | state: form | version 7, ended",
        "Messages:",
        "- Bye",
    ]
    assert not make_observation(version=1, stable=True, title="", address="", elements=[]).ended
    for wrong in (
        {"stable": False, "elements": held},
        {"stable": True, "elements": [Element("e1", "field", "Note", "", True)]},
    ):
        with pytest.raises(ValueError, match="settled, with nothing to type into"):
            make_observation(version=1, title="Desk", address="FORM", ended=True, **wrong)


@pytest.mark.parametrize("limit", [300, 1000, 4000])
def test_the_text_form_never_exceeds_its_limit_and_counts_what_it_left_out(limit):
    rows = [Element(f"e{i}", "row", str(1000 + i), "a customer, an item x3, open") for i in range(1, 201)]
    observation = make_observation(
        version=1, stable=True, title="Orders", address="ORDERS", elements=rows, body="x" * 5000
    )

    rendering = render(observation, limit=limit)

    assert len(rendering.text) <= limit
    assert rendering.elements_shown + rendering.elements_left_out == 200
    assert rendering.elements_left_out > 0
    assert f"({rendering.elements_left_out} more elements are not shown)" in rendering.text
    assert rendering.text.startswith("Screen: Orders\n"), "the heading always fits first"


@pytest.mark.parametrize("held", ["nothing else", "a button", "a line of text"])
def test_a_screen_whose_messages_alone_are_longer_than_its_limit_says_that_it_is_cut(held):
    """What stands above the elements is written out whole, whatever its length. A message as long as a
    page took the whole screen, which ended in the middle of it with nothing said."""
    message = "A long message. " * 437 + "END."
    observation = make_observation(
        version=1,
        stable=True,
        title="t",
        address="a",
        elements=[Element("e1", "button", "OK")] if held == "a button" else [],
        messages=(message,),
        body="One line." if held == "a line of text" else "",
    )

    rendering = render(observation)

    assert len(rendering.text) <= 6000
    assert rendering.text.startswith(
        "Screen: t\nAt: a | state: not recognised | version 1\nMessages:\n- A long"
    )
    assert rendering.text.endswith("\n(cut off: the screen holds more than is shown)")
    if held != "nothing else":
        assert not rendering.whole, "what the screen had no room for is counted as before"


def test_when_a_screen_is_cut_the_fields_that_can_be_typed_into_are_kept():
    rows = [Element(f"e{i}", "row", str(1000 + i), "a customer, an item x3, open") for i in range(1, 41)]
    fields = [Element("e41", "field", "Open order", "", editable=True), Element("e42", "field", "Page", "1")]
    observation = make_observation(
        version=1, stable=True, title="Orders", address="ORDERS", elements=[*rows, *fields]
    )

    rendering = render(observation, limit=400)
    lines = rendering.text.splitlines()

    assert '[e41] field "Open order" (editable)' in lines, "the input field is there although it comes last"
    assert lines.index('[e41] field "Open order" (editable)') > lines.index(
        '[e1] row "1001" = "a customer, an item x3, open"'
    )
    assert '[e42] field "Page" = "1"' not in lines and rendering.elements_left_out > 30
    assert len(rendering.text) <= 400


def test_a_field_that_holds_a_long_text_is_shown_by_its_beginning_and_its_end():
    """An editor may hold a whole document. Written out in full it took all the room of the screen: neither
    it nor the fields after it were shown."""
    long = "The first words. " + "More of it. " * 800 + "The last words."
    observation = make_observation(
        version=1,
        stable=True,
        title="Edit",
        address="EDIT",
        elements=[
            Element("e1", "field", "Message", long, editable=True),
            Element("e2", "field", "Subject", "Tuesday", editable=True),
            Element("e3", "button", "Save"),
        ],
    )

    rendering = render(observation)
    lines = rendering.text.splitlines()

    message = next(line for line in lines if line.startswith('[e1] field "Message"'))
    assert message.startswith('[e1] field "Message" = "The first words. More of it.')
    assert message.endswith('More of it. The last words." (editable)') and len(message) < 480
    assert f"[... {len(long) - 380} more characters ...]" in message, "and it says how much it leaves out"
    assert '[e2] field "Subject" = "Tuesday" (editable)' in lines and '[e3] button "Save"' in lines
    assert rendering.elements_left_out == 0

    short = "x" * 400
    whole = render(
        make_observation(
            version=1,
            stable=True,
            title="t",
            address="a",
            elements=[Element("e1", "field", "Note", short, editable=True)],
        )
    )
    assert f'[e1] field "Note" = "{short}" (editable)' in whole.text.splitlines(), (
        "a text of 400 characters is whole"
    )


def test_the_text_of_a_screen_has_a_share_of_it_however_many_elements_there_are():
    """A page with very many links left its text no room: a model was shown the links of an article, and
    nothing of what the article says."""
    links = [Element(f"e{i}", "link", f"A link of the page, number {i}") for i in range(1, 401)]
    text = "\n".join(f"Sentence {n} of what the page says." for n in range(1, 301))
    article = make_observation(
        version=1, stable=True, title="Article", address="ARTICLE", elements=links, body=text
    )

    rendering = render(article)
    shown = rendering.text.split("\nText:\n", 1)[1]

    assert len(rendering.text) <= 6000 and len(shown) >= 1900, "a third of the screen is the text's"
    assert shown.startswith("Sentence 1 of what the page says.") and shown.endswith("(text cut off)")
    assert rendering.elements_shown > 60
    assert f"({400 - rendering.elements_shown} more elements are not shown)" in rendering.text

    few_words = render(
        make_observation(
            version=1, stable=True, title="List", address="LIST", elements=links, body="Two words."
        )
    )
    assert few_words.text.endswith("Text:\nTwo words."), "a text that says little takes what it needs"
    assert few_words.elements_shown > rendering.elements_shown


def test_a_small_screen_is_shown_whole():
    rendering = render(
        make_observation(
            version=1,
            stable=True,
            title="t",
            address="a",
            elements=[Element("e1", "option", "1", "List orders")],
        )
    )

    assert (rendering.elements_shown, rendering.elements_left_out) == (1, 0)
    assert "not shown" not in rendering.text


def test_what_a_person_is_told_about_the_screen_they_approve_an_action_on():
    confirm = make_observation(
        version=1,
        stable=True,
        title="Order desk: confirm",
        address="CONFIRM",
        elements=[
            Element("e1", "field", "Reason", "the customer asked", editable=True),
            Element("e2", "field", "Confirm", "YES", editable=True),
            Element(
                "e3", "field", "Password", "", editable=True
            ),  # hidden by the environment: nothing to tell
            Element("e4", "field", "Status", "open"),
        ],
        body="Cancel order 1182 for Dana Levi?\nType YES in Confirm to cancel it.",
    )
    empty = make_observation(version=1, stable=True, title="t", address="a", elements=[])
    long = make_observation(
        version=1,
        stable=True,
        title="t",
        address="a",
        elements=[Element(f"e{i}", "field", f"Field {i}", "x" * 30, editable=True) for i in range(1, 9)],
        body="y" * 300,
    )

    assert what_the_screen_holds(confirm) == (
        "The screen says: Cancel order 1182 for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES."
    )
    assert what_the_screen_holds(empty) == ""
    heading = make_observation(
        version=1, stable=True, title="t", address="a", elements=[], body="Checkout: Overview\nTotal: $43.18"
    )
    assert what_the_screen_holds(heading) == "The screen says: Checkout: Overview.", (
        "a line with no mark at its end gets one, so that what follows it reads as a new sentence"
    )
    prompt = make_observation(
        version=1,
        stable=True,
        title="sqlite3",
        address="sqlite3",
        elements=[Element("e1", "cursor", "the cursor", "orders> delete from orders;", editable=True)],
        body="SQLite version 3\norders> delete from orders;",
    )
    assert what_the_screen_holds(prompt) == (
        'The screen says: SQLite version 3. Before the cursor: "orders> delete from orders;".'
    ), "what a key sends on a terminal is the line that the cursor stands in"
    nothing_typed = make_observation(
        version=1,
        stable=True,
        title="vim",
        address="vim",
        elements=[Element("e1", "cursor", "the cursor", "", editable=True)],
    )
    assert what_the_screen_holds(nothing_typed) == ""
    form = make_observation(
        version=1,
        stable=True,
        title="t",
        address="a",
        elements=[
            Element("e1", "field", "Reason", "late", editable=True),
            Element("e2", "cursor", "the cursor", "Command ===> cancel", editable=True),
        ],
    )
    assert what_the_screen_holds(form) == 'Filled in: Reason=late. Before the cursor: "Command ===> cancel".'
    clock = make_observation(
        version=1,
        stable=True,
        title="t",
        address="a",
        elements=[Element("e1", "cursor", "the cursor", "Time 12:00:05", editable=True)],
        body="Time 12:00:05",
        changing=["Time 12:00:05"],
    )
    assert what_the_screen_holds(clock) == "", "a line that will read otherwise is not what was agreed to"
    command = "delete from orders where " + "x" * 200 + " and status = 'open'"
    endless = make_observation(
        version=1,
        stable=True,
        title="t",
        address="a",
        elements=[Element("e1", "cursor", "the cursor", command, editable=True)],
    )
    # What a key or a click sends is told by how it begins and how it ends, with the number of characters
    # between them: a person who agrees to it knows how much of it they were not shown.
    sent = what_the_screen_holds(endless).removeprefix('Before the cursor: "').removesuffix('".')
    assert sent.startswith("delete from orders where xxx") and sent.endswith("xxx and status = 'open'")
    assert len(sent) <= 200 and _all_of_it(sent) == len(command)
    at_a_terminal = make_observation(
        version=1,
        stable=True,
        title="t",
        address="a",
        elements=[Element("e1", "cursor", "the cursor", shortened(command * 3, 200), editable=True)],
    )
    assert shortened(command * 3, 200) in what_the_screen_holds(at_a_terminal), (
        "what a terminal tells of a long line is not cut a second time: its number would be wrong"
    )
    said, filled = what_the_screen_holds(long).split(" Filled in: ")
    assert said == "The screen says: " + "y" * 97 + "..."
    assert filled.startswith("Field 1=xxx") and filled.endswith("xxx.") and len(filled) <= 161
    assert filled == shortened(", ".join(f"Field {i}=" + "x" * 30 for i in range(1, 9)), 160) + "."
    assert " [... " in filled and " more characters ...] " in filled


def _all_of_it(shown: str) -> int:
    """How long a text was, from what a person is shown of it: the two ends and the number between them."""
    start, _, rest = shown.partition(" [... ")
    count, _, end = rest.partition(" more characters ...] ")
    return len(start) + int(count) + len(end)


def test_the_count_of_a_shortened_text_is_of_all_that_is_not_shown():
    """A cut that falls among blanks leaves them out of both parts. They are not shown either, so they
    are counted: the two parts and the count come to the length of the text."""
    among_blanks = "a" * 100 + " " * 100 + "b" * 100
    assert _all_of_it(shortened(among_blanks, 200)) == len(among_blanks)
    for text in ("word " * 90, "x" * 400, "  " + "y " * 300, "one  two   three    " * 30):
        for room in (120, 160, 200):
            cut = shortened(text, room)
            assert _all_of_it(cut) == len(text) and len(cut) <= room, (text[:12], room)


# ── The order desk ───────────────────────────────────────────────────────────


def desk_at(code: str, **options) -> OrderDesk:
    app = OrderDesk(signed_on=True, **options)
    steps = {
        "MENU": [],
        "ORDERS": [("Option", "1")],
        "FIND": [("Option", "2")],
        "NEW": [("Option", "3")],
        "ORDER": [("Option", "2"), ("Order number", "1182")],
        "CONFIRM": [("Option", "2"), ("Order number", "1182"), ("Command", "C")],
    }[code]
    for name, text in steps:
        app.type(name, text)
        app.press("enter")
    assert app.screen().code == code
    return app


def test_the_desk_starts_at_the_sign_on_and_lets_a_known_user_in():
    app = OrderDesk()

    app.type("User", "clerk")
    app.type("Password", "wrong")
    app.press("enter")
    assert (app.screen().code, app.screen().message) == ("SIGNON", "Sign-on failed")

    app.type("User", "clerk")
    app.type("Password", "open-sesame")
    app.press("enter")
    assert (app.screen().code, app.screen().message) == ("MENU", "Signed on as clerk")


def test_the_password_is_never_shown():
    app = OrderDesk()
    app.type("Password", "open-sesame")

    password = next(f for f in app.screen().fields if f.name == "Password")

    assert password.hidden and password.value == "open-sesame", "the application holds it"
    observation = InMemoryTextScreen(app)._snapshot()  # noqa: SLF001
    assert field(observation, "Password").value == "", "the environment does not pass it on"


def test_the_list_has_pages():
    app = desk_at("ORDERS")
    first = [key for key, _ in app.screen().rows]

    app.press("page_down")
    second = [key for key, _ in app.screen().rows]
    app.press("page_down")
    app.press("page_down")

    assert first == ["1180", "1181", "1182", "1183"] and second == ["1184", "1185", "1186", "1187"]
    assert app.screen().lines == ("Page 3 of 3",) and app.screen().message == "This is the last page"
    app.press("page_up")
    assert app.screen().lines == ("Page 2 of 3",)


def test_an_order_is_opened_from_the_list_or_by_its_number():
    from_list = desk_at("ORDERS")
    from_list.type("Open order", "1185")
    from_list.press("enter")
    by_number = desk_at("ORDER")

    assert from_list.screen().title == "Order desk: order 1185"
    assert {f.name: f.value for f in by_number.screen().fields} == {
        "Order": "1182",
        "Customer": "Dana Levi",
        "Item": "keyboard",
        "Quantity": "3",
        "Total": "147.00",
        "Status": "open",
        "Command": "",
    }

    missing = desk_at("FIND")
    missing.type("Order number", "9999")
    missing.press("enter")
    assert (missing.screen().code, missing.screen().message) == ("FIND", "No order 9999")


def test_cancelling_needs_a_reason_and_the_word_yes():
    app = desk_at("CONFIRM")

    app.type("Confirm", "YES")
    app.press("enter")
    assert (app.screen().code, app.screen().message) == ("CONFIRM", "Give a reason")
    assert app.cancellations == []

    app.type("Reason", "damaged in transit")
    app.press("enter")
    assert app.screen().message == "Order 1182 cancelled. Refund 147.00"
    assert app.orders["1182"].status == "cancelled" and app.cancellations == [("1182", "damaged in transit")]

    app.type("Command", "C")
    app.press("enter")
    assert (app.screen().code, app.screen().message) == ("ORDER", "Order 1182 is already cancelled")


@pytest.mark.parametrize("confirm, key", [("yes please", "enter"), ("YES", "escape")])
def test_anything_but_yes_and_enter_cancels_nothing(confirm, key):
    app = desk_at("CONFIRM")
    app.type("Reason", "changed my mind")
    app.type("Confirm", confirm)

    app.press(key)

    assert (app.screen().code, app.screen().message) == ("ORDER", "Nothing was cancelled")
    assert app.orders["1182"].status == "open" and app.cancellations == []


@pytest.mark.parametrize(
    "customer, item, quantity, message",
    [
        ("", "dock", "1", "Customer is required"),
        ("Ada Stone", "sofa", "1", "Unknown item sofa"),
        ("Ada Stone", "dock", "0", "Quantity must be a whole number from 1 to 99"),
        ("Ada Stone", "dock", "many", "Quantity must be a whole number from 1 to 99"),
        # A raised two is a digit to str.isdigit, and no number to int: the form raised on it.
        ("Ada Stone", "dock", "\u00b2", "Quantity must be a whole number from 1 to 99"),
    ],
)
def test_the_new_order_form_checks_what_was_typed(customer, item, quantity, message):
    app = desk_at("NEW")
    for name, text in (("Customer", customer), ("Item", item), ("Quantity", quantity)):
        app.type(name, text)

    app.press("enter")

    assert (app.screen().code, app.screen().message) == ("NEW", message) and len(app.orders) == 9
    assert {f.name: f.value for f in app.screen().fields}["Quantity"] == quantity, "what was typed stays"


def test_while_the_desk_is_busy_it_shows_that_and_ignores_keys():
    app = desk_at("NEW", busy_ticks=2)
    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
        app.type(name, text)

    app.press("enter")
    busy = app.screen()
    app.press("escape")  # ignored
    app.tick()
    still_busy = app.screen().ready
    app.tick()

    assert (busy.ready, busy.message) == (False, "Working") and still_busy is False
    assert app.screen().ready and app.screen().message == "Order 1189 created"
    assert app.orders["1189"].total == "258.00"


def test_a_notice_covers_the_screen_until_enter_and_keeps_what_was_typed_underneath():
    app = desk_at("CONFIRM")
    app.type("Reason", "the customer asked")

    app.interrupt("Maintenance tonight at 22:00.")
    covered = app.screen()
    app.press("escape")  # only enter takes a notice away
    still_covered = app.screen().code
    with pytest.raises(KeyError):
        app.type("Reason", "another reason")
    app.press("enter")

    assert (covered.code, covered.title) == ("NOTICE", "Order desk: notice")
    assert (
        covered.lines == ("Maintenance tonight at 22:00.", "Press enter to go on.") and covered.fields == ()
    )
    assert still_covered == "NOTICE"
    assert app.screen().code == "CONFIRM" and app.cancellations == [], "the enter went to the notice only"
    assert {f.name: f.value for f in app.screen().fields}["Reason"] == "the customer asked"


def test_a_notice_can_be_set_to_come_after_a_number_of_keys():
    app = OrderDesk(signed_on=True, notice_after_keys=2, notice="The printer is out of paper.")
    app.type("Option", "2")

    app.press("enter")
    after_one = app.screen().code
    app.type("Order number", "1182")
    app.press("enter")
    after_two = app.screen()
    app.press("enter")

    assert after_one == "FIND" and after_two.code == "NOTICE"
    assert after_two.lines[0] == "The printer is out of paper."
    assert app.screen().code == "ORDER", "the key that brought the notice had already done its work"


def test_a_field_that_is_not_on_the_screen_cannot_be_typed_into():
    with pytest.raises(KeyError):
        desk_at("MENU").type("Order number", "1182")
    with pytest.raises(KeyError):
        desk_at("ORDER").type("Status", "cancelled")


# ── The environment over the desk ────────────────────────────────────────────


async def test_opening_signs_on_and_closing_signs_off():
    app = OrderDesk()
    session = environment(app)

    first = await session.open()
    await session.close()

    assert (first.address, first.version, first.stable) == ("MENU", 1, True)
    assert app.screen().code == "SIGNON" and app.screen().message == "Signed off"


async def test_a_refused_sign_on_does_not_open_a_session():
    mistyped = {"user": "clerk", "password": "wrong"}  # pragma: allowlist secret
    session = InMemoryTextScreen(OrderDesk(), credentials=mistyped.__getitem__)

    with pytest.raises(SignOnRefused, match="sign-on was refused"):  # the kind that is not tried again soon
        await session.open()
    with pytest.raises(EnvironmentFailure, match="no credentials"):
        await InMemoryTextScreen(OrderDesk()).open()


async def test_the_version_rises_only_when_the_content_changes():
    app = OrderDesk()
    session = environment(app)
    first = await session.open()

    typed = await session.act(
        Action("type", {"element": field(first, "Option").id, "text": "2"}), expected_version=1
    )
    same = await session.observe()
    app.announce("Maintenance at 18:00")
    by_itself = await session.observe()

    assert (typed.version, same.version, by_itself.version) == (2, 2, 3)
    assert typed.digest == same.digest != by_itself.digest
    with pytest.raises(StaleObservation) as stale:
        await session.act(Action("press", {"key": "enter"}), expected_version=typed.version)
    assert (stale.value.expected, stale.value.current) == (2, 3)
    assert app.screen().code == "MENU", "the refused key was not pressed"


@pytest.mark.parametrize(
    "action, problem",
    [
        (Action("press", {"key": "f13"}), "unknown key"),
        (Action("type", {"element": "e1", "text": "x"}), "no field"),
        (Action("type", {"element": "e99", "text": "x"}), "no field"),
        (Action("type", {"element": "e5", "text": 7}), "text must be a string"),
        (Action("swipe"), "unknown action"),
    ],
)
async def test_an_action_that_does_not_fit_the_screen_is_refused_and_sends_nothing(action, problem):
    app = OrderDesk()
    session = environment(app)
    first = await session.open()
    assert field(first, "Option").id == "e5"

    with pytest.raises(InvalidAction, match=problem):
        await session.act(action, expected_version=first.version)

    assert session.sent == [] and (await session.observe()).digest == first.digest


async def test_a_secret_is_typed_by_its_name():
    app = OrderDesk()
    session = environment(app)
    await session.open()
    app.sign_off()
    screen = await session.observe()

    await session.act(
        Action("type", {"element": field(screen, "Password").id, "text": Secret("password")}),
        expected_version=screen.version,
    )

    assert next(f for f in app.screen().fields if f.name == "Password").value == "open-sesame"


async def test_a_secret_that_was_typed_does_not_come_back_with_the_screen():
    """The application shows what is typed into a plain field, and repeats it in its messages."""
    app = OrderDesk(signed_on=True)
    session = environment(app)
    menu = await session.open()
    typed = await session.act(
        Action("type", {"element": field(menu, "Option").id, "text": Secret("password")}),
        expected_version=menu.version,
    )

    assert field(typed, "Option").value == "(hidden)"
    assert app.screen().fields[0].value == "open-sesame", "the application got the value"

    app.announce("You typed open-sesame as an option")
    said = await session.observe()

    assert said.messages == ("You typed (hidden) as an option",)
    assert "open-sesame" not in render(said).text


async def test_the_password_that_the_sign_on_typed_does_not_come_back_with_the_screen_either():
    """The environment types it by itself when it opens the session, as the web and the terminal do. It
    was no typed secret here, so a message that repeated it came back with it."""
    app = OrderDesk()
    session = environment(app)
    await session.open()

    app.announce("The password open-sesame expires in 3 days")
    said = await session.observe()

    assert app.screen().code == "MENU", "the sign-on was the environment's own"
    assert said.messages == ("The password (hidden) expires in 3 days",)
    assert "open-sesame" not in render(said).text


def test_only_what_was_typed_as_a_secret_is_hidden_and_a_very_short_value_is_left():
    from cuga.backend.computer_use.environment import hide

    assert hide("pay 1234 to 12345", ["1234", "12345"]) == "pay (hidden) to (hidden)", "the longer one first"
    assert hide("room 12, code 12", ["12"]) == "room 12, code 12", "it would take out half the screen"
    assert hide("nothing to hide", []) == "nothing to hide"


def test_a_secret_is_hidden_in_the_form_an_address_carries_it_in():
    """A form that is sent by GET puts what was typed into the next address, encoded for an address."""
    from cuga.backend.computer_use.environment import hide

    secret = "open sesame/42!"  # pragma: allowlist secret
    assert hide("https://desk.example/find?number=open+sesame%2F42%21&page=1", [secret]) == (
        "https://desk.example/find?number=(hidden)&page=1"
    )
    assert (
        hide("https://desk.example/find/open%20sesame%2F42%21", [secret])
        == "https://desk.example/find/(hidden)"
    )
    assert (
        hide("https://desk.example/find/open%20sesame/42%21", [secret])
        == "https://desk.example/find/(hidden)"
    )


async def test_the_environment_keeps_the_contract():
    passed = await check_environment(
        lambda: environment(OrderDesk()),
        change=lambda observation: Action("type", {"element": field(observation, "Option").id, "text": "2"}),
    )

    assert passed == [
        "actions_are_described",
        "open_returns_a_state",
        "observing_changes_nothing",
        "an_old_version_is_refused",
        "an_invalid_action_is_refused",
        "a_change_raises_the_version",
        "waiting_is_bounded",
        "a_closed_session_refuses",
    ]


async def test_an_application_that_never_settles_is_reported_as_not_stable():
    app = desk_at("CONFIRM", busy_ticks=10_000)
    app.type("Reason", "damaged")
    app.type("Confirm", "YES")
    session = environment(app)

    after = await check_stall(lambda: session, stall=lambda observation: Action("press", {"key": "enter"}))

    assert after.stable is False and after.messages == ("Working",)


class _AcceptsOldVersions(InMemoryTextScreen):
    async def act(self, action, *, expected_version):
        return await super().act(action, expected_version=(await self.observe()).version)


class _ForgetsToRaiseTheVersion(InMemoryTextScreen):
    def _snapshot(self):
        observation = super()._snapshot()
        return make_observation(
            version=1,
            stable=observation.stable,
            title=observation.title,
            address=observation.address,
            elements=observation.elements,
            messages=observation.messages,
            body=observation.body,
        )


class _WorksAfterClose(InMemoryTextScreen):
    def _require_open(self):
        return None


@pytest.mark.parametrize(
    "broken, check",
    [
        (_AcceptsOldVersions, "an_old_version_is_refused"),
        (_ForgetsToRaiseTheVersion, "a_change_raises_the_version"),
        (_WorksAfterClose, "a_closed_session_refuses"),
    ],
)
async def test_the_contract_checks_catch_an_environment_that_breaks_a_promise(broken, check):
    def make():
        return broken(OrderDesk(), credentials=CREDENTIALS.__getitem__, settle_timeout=0.2, sleep=no_sleep)

    with pytest.raises(ContractViolation) as violation:
        await check_environment(
            make,
            change=lambda observation: Action(
                "type", {"element": field(observation, "Option").id, "text": "2"}
            ),
        )

    assert violation.value.check == check


# ── A line that changes by itself ────────────────────────────────────────────


def _with_a_clock(time: str, total: str = "5", **more: str) -> Observation:
    return make_observation(
        version=1,
        stable=True,
        title="Totals",
        address="app://totals",
        elements=[],
        body=f"Time: {time}\nTotal: {total}",
        changing=[f"Time: {time}"],
        **more,
    )


def test_a_reading_that_is_still_an_earlier_screen_keeps_the_digest_it_is_given():
    """An environment says so of a reading that differs from an earlier one only where the application
    writes something anew by itself. With nothing said, the digest is taken over all that is shown."""
    at_one, at_two = _with_a_clock("1"), _with_a_clock("2")

    assert at_one.digest != at_two.digest and at_one.changing == ("Time: 1",)
    assert _with_a_clock("2", digest=at_one.digest).digest == at_one.digest


def test_the_screen_tells_which_of_its_lines_change_by_themselves():
    assert render(_with_a_clock("1")).text == (
        "Screen: Totals\n"
        "At: app://totals | state: not recognised | version 1\n"
        "Changes by itself, and is not waited for:\n"
        "- Time: 1\n"
        "Text:\n"
        "Time: 1\n"
        "Total: 5"
    )
    plain = make_observation(
        version=1, stable=True, title="Totals", address="app://totals", elements=[], body="Time: 1\nTotal: 5"
    )
    assert "Changes by itself" not in render(plain).text


def test_a_person_who_approves_is_not_quoted_a_line_that_changes_by_itself():
    assert what_the_screen_holds(_with_a_clock("1")) == "The screen says: Total: 5."

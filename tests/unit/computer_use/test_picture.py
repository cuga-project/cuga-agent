"""A picture of a screen: where its elements are, what is painted over in it, and what a profile's masks
do to it. And the stepper's part: the screen of a picture is the screen that the next action is checked
against."""

from __future__ import annotations

import io
from typing import Any, Dict, List, Optional

import pytest

from cuga.backend.computer_use import MemoryJournal, Profile, SessionKey, SessionRegistry, Stepper
from cuga.backend.computer_use.environment import HIDDEN
from cuga.backend.computer_use.gate import Gate
from cuga.backend.computer_use.masks import HIDES_TEXT, with_masks
from cuga.backend.computer_use.picture import (
    PAINT,
    Box,
    Picture,
    Pictured,
    enlarged,
    painted,
    rows_of_a_list,
    size_of,
    with_a_list,
)
from cuga.backend.computer_use.picture import ROW as LIST_ROW
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen


pytestmark = pytest.mark.unit
KEY = SessionKey("", "conversation-1", "order-desk")
WIDTH, ROW = 400, 30


def an_image(width: int = WIDTH, height: int = 300, colour: Any = (255, 255, 255)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(out, format="PNG")
    return out.getvalue()


IMAGE = an_image()


class Drawn(InMemoryTextScreen):
    """The text desk as an environment that gives pictures. Element number n of a screen stands in row n:
    from 10 to 310 across, and 20 high."""

    def __init__(self, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self.pictures = 0
        self.withheld = ""  # why no image is given, when none is
        self.keys: Dict[str, str] = {}  # a key, and the name of the field it stands for
        self.cursor_in = ""  # the name of the field that holds the cursor of the application
        self.shifted = 0  # rows that the screen moved down by after its picture was taken
        self._places: Dict[str, Box] = {}

    async def picture(self) -> Picture:
        self.pictures += 1
        screen = await self.observe()
        named = {element.name: element.id for element in screen.elements}
        self._places = {
            element.id: Box(10, 10 + ROW * at, 300, 20) for at, element in enumerate(screen.elements)
        }
        keys = {key: named[name] for key, name in self.keys.items() if name in named}
        if self.withheld:
            return Picture(screen, withheld=self.withheld, keys=keys, cursor=named.get(self.cursor_in))
        return Picture(screen, IMAGE, WIDTH, 300, dict(self._places), cursor=named.get(self.cursor_in))

    async def at(self, x: float, y: float) -> Optional[str]:
        y -= self.shifted * ROW
        return next((one for one, box in self._places.items() if box.holds(x, y)), None)


SIGN_ON = {"user": "clerk", "password": "open-sesame"}  # pragma: allowlist secret


def pixel(image: bytes, x: int, y: int) -> Any:
    from PIL import Image

    with Image.open(io.BytesIO(image)) as opened:
        return opened.convert("RGB").getpixel((x, y))


# ── A box and an image ───────────────────────────────────────────────────────


def test_a_box_holds_the_points_within_it_and_not_its_far_edges():
    box = Box(10, 20, 100, 30)

    assert box.holds(10, 20) and box.holds(109.9, 49.9) and box.middle == (60, 35)
    assert not box.holds(110, 35) and not box.holds(60, 50) and not box.holds(9.9, 35)


def test_the_part_of_a_box_that_an_image_shows():
    assert Box(10, 20, 100, 30).within(400, 300) == Box(10, 20, 100, 30)
    assert Box(-40, 280, 100, 60).within(400, 300) == Box(0, 280, 60, 20), "cut at the edges"
    assert Box(400, 20, 100, 30).within(400, 300) is None, "beside the image"
    assert Box(10, 300.5, 100, 30).within(400, 300) is None
    assert Box(10, 299.5, 100, 30).within(400, 300) is None, "less than a pixel of it is no place"


def test_the_size_of_an_image_is_read_from_it():
    assert size_of(an_image(321, 123)) == (321, 123)
    with pytest.raises(ValueError):
        size_of(b"\xff\xd8\xff\xe0 a picture of another kind")


def test_what_is_painted_over_is_gone_and_the_rest_is_as_it_was():
    image = an_image(200, 100)

    over = painted(image, [Box(50.4, 20.6, 40, 30)])

    assert size_of(over) == (200, 100)
    assert pixel(over, 60, 30) == PAINT and pixel(over, 89, 49) == PAINT
    assert pixel(over, 50, 20) == PAINT and pixel(over, 91, 51) == PAINT, (
        "an edge between two pixels shows nothing"
    )
    assert pixel(over, 10, 10) == (255, 255, 255) and pixel(over, 120, 30) == (255, 255, 255)
    assert painted(image, []) is image, "an image with nothing to paint over is not opened"
    assert painted(image, [Box(5, 5, 0.4, 20)]) is image


def test_an_image_is_made_larger_as_a_whole_and_one_that_stays_as_large_as_it_is_comes_back_as_given():
    image = painted(an_image(100, 60), [Box(40, 20, 40, 20)])

    larger = enlarged(image, 1.5)

    assert size_of(larger) == (150, 90)
    assert pixel(larger, 90, 45) == PAINT, "the block that stood in the middle stands in the middle"
    assert pixel(larger, 20, 10) == (255, 255, 255) == pixel(larger, 140, 80), "and the page around it"
    assert pixel(image, 90, 45) == (255, 255, 255), "which is not where the block stood before"
    assert size_of(enlarged(an_image(401, 301), 1.5)) == (602, 452), "a size is a whole number of pixels"
    assert enlarged(image, 1) is image


def test_the_list_of_a_choice_stands_under_it_and_above_it_where_there_is_no_room_below():
    under = Box(48, 80, 76, 21)

    rows, left_out = rows_of_a_list(under, ["all", "open", "cancelled"], (400, 300))

    assert left_out == 0 and [option for option, _ in rows] == ["all", "open", "cancelled"]
    assert rows[0][1] == Box(48, 101, 88, LIST_ROW), (
        "under the choice, and as wide as its longest option needs"
    )
    assert [row.y for _, row in rows] == [101, 101 + LIST_ROW, 101 + 2 * LIST_ROW], "each row under the last"

    above, _ = rows_of_a_list(Box(48, 270, 76, 21), ["all", "open", "cancelled"], (400, 300))
    assert above[-1][1].y + LIST_ROW == 270, "the last row ends where the choice begins"
    at_the_edge, _ = rows_of_a_list(Box(380, 80, 76, 21), ["all"], (400, 300))
    assert at_the_edge[0][1].x + at_the_edge[0][1].width == 400, "and it stays inside the image"


def test_a_list_with_more_options_than_the_image_has_room_for_shows_the_first_and_counts_the_rest():
    many = [f"option {number}" for number in range(1, 41)]

    rows, left_out = rows_of_a_list(Box(10, 10, 100, 20), many, (400, 300))

    assert len(rows) == (300 - 30) // LIST_ROW and left_out == 40 - len(rows)
    assert rows[-1][1].y + LIST_ROW <= 300 and rows[0][0] == "option 1"
    assert rows_of_a_list(Box(10, 10, 100, 20), [], (400, 300)) == ([], 0)
    assert rows_of_a_list(Box(10, 10, 100, 20), ["a"], (0, 0)) == ([], 1), "an image of no size has no room"


def test_an_open_list_is_drawn_as_a_browser_shows_one_and_the_rest_of_the_image_is_as_it_was():
    image = an_image(400, 300)

    drawn, rows, left_out = with_a_list(image, Box(48, 80, 76, 21), ["all", "open", "cancelled"], "open")

    assert size_of(drawn) == (400, 300) and left_out == 0
    chosen, other = rows[1][1], rows[0][1]
    assert pixel(drawn, chosen.x + chosen.width - 6, chosen.y + 12) == (200, 220, 250), (
        "the chosen one is marked"
    )
    assert pixel(drawn, other.x + other.width - 6, other.y + 12) == (255, 255, 255)
    written = [pixel(drawn, other.x + x, other.y + y) for x in range(6, 40) for y in range(4, 20)]
    assert any(max(point) < 100 for point in written), "the option is written in its row"
    assert pixel(drawn, other.x, other.y) == (118, 118, 118), "and the list has an edge"
    assert pixel(drawn, 300, 200) == (255, 255, 255) == pixel(drawn, 20, 20)
    assert with_a_list(image, Box(48, 80, 76, 21), [], "")[0] is image, "no options: no list"


def test_an_open_list_has_a_ground_of_its_own_over_whatever_the_page_shows_there():
    page = (40, 90, 60)

    drawn, rows, _ = with_a_list(an_image(400, 300, page), Box(48, 80, 76, 21), ["all", "open"], "open")

    other = rows[0][1]
    assert pixel(drawn, other.x + other.width - 6, other.y + 12) == (255, 255, 255), "a row is paper"
    assert pixel(drawn, 300, 200) == page == pixel(drawn, 20, 20), "and the page is as it was"


def test_a_drawn_environment_is_one_that_gives_pictures_and_a_plain_one_is_not():
    assert isinstance(Drawn(OrderDesk()), Pictured)
    assert not isinstance(InMemoryTextScreen(OrderDesk()), Pictured)


# ── Masks ────────────────────────────────────────────────────────────────────


def masked(masks: List[Any], inner: Optional[Any] = None) -> Any:
    profile = Profile.model_validate(
        {"name": "order-desk", "kind": "text_screen", "signatures": [], "masks": masks}
    )
    inner = inner or Drawn(OrderDesk(), credentials=SIGN_ON.__getitem__)
    return with_masks(lambda: inner, profile)()


async def to_an_order(environment: Any) -> None:
    """Sign on and go to order 1183: a screen whose fields hold what a profile may want hidden."""
    seen = await environment.open()
    for name, text in (("Option", "2"), ("Order number", "1183")):
        field = next(e.id for e in seen.elements if e.name == name)
        seen = await environment.act(_typed(field, text), expected_version=seen.version)
        seen = await environment.act(_pressed("enter"), expected_version=seen.version)


def _typed(element: str, text: str) -> Any:
    from cuga.backend.computer_use import Action

    return Action("type", {"element": element, "text": text})


def _pressed(key: str) -> Any:
    from cuga.backend.computer_use import Action

    return Action("press", {"key": key})


async def test_a_profile_without_masks_leaves_the_environment_and_its_pictures_as_they_are():
    inner = Drawn(OrderDesk(), credentials=SIGN_ON.__getitem__)

    assert masked([], inner) is inner


async def test_an_element_that_a_mask_hides_is_painted_over_where_it_stands():
    environment = masked([{"element": {"role": "field", "name": "Customer"}}])
    await to_an_order(environment)

    taken = await environment.picture()

    names = [element.name for element in taken.observation.elements]
    row = names.index("Customer")
    assert taken.observation.elements[row].value == HIDDEN, "the screen of the picture is the masked one"
    assert pixel(taken.image, 20, 10 + ROW * row + 10) == PAINT, "and so is the image"
    other = names.index("Status")
    assert pixel(taken.image, 20, 10 + ROW * other + 10) == (255, 255, 255), "what no mask names is left"
    assert taken.places.keys() == {element.id for element in taken.observation.elements}, "its place stays"
    assert size_of(taken.image) == (WIDTH, 300)


async def test_where_a_mask_hides_text_that_has_no_place_no_image_is_given():
    environment = masked([{"text": r"Signed on as \w+"}])
    await environment.open()

    taken = await environment.picture()

    assert taken.image is None and taken.withheld == HIDES_TEXT
    assert taken.observation.messages == (HIDDEN,), "the screen is told as every screen is: masked"


async def test_a_mask_that_hides_nothing_on_this_screen_leaves_its_image():
    environment = masked([{"element": {"role": "field", "name": "Customer"}}, {"text": "4111[0-9 ]+"}])
    await environment.open()  # the menu: no customer on it, and no number

    taken = await environment.picture()

    assert taken.image == IMAGE and taken.withheld == ""


async def test_a_screen_that_was_given_no_image_gets_none_from_the_masks_and_is_masked_all_the_same():
    inner = Drawn(OrderDesk(), credentials=SIGN_ON.__getitem__)
    inner.withheld = "the page may show a stored secret"
    environment = masked([{"text": r"Signed on as \w+"}], inner)
    await environment.open()

    taken = await environment.picture()

    assert taken.image is None and taken.withheld == "the page may show a stored secret"
    assert taken.observation.messages == (HIDDEN,)


async def test_an_environment_with_masks_gives_pictures_only_where_the_one_inside_does():
    plain = masked([{"text": "x"}], InMemoryTextScreen(OrderDesk(), credentials=SIGN_ON.__getitem__))
    drawn = masked([{"text": "x"}])

    assert plain.picture is None and callable(drawn.picture)
    await drawn.open()
    await drawn.picture()
    assert await drawn.at(20, 20) == "e1", "where an element is, is no secret: it is asked of the one inside"


# ── The stepper ──────────────────────────────────────────────────────────────


def a_stepper(app: Optional[OrderDesk] = None, drawn: bool = True) -> Any:
    app = app or OrderDesk()
    kind = Drawn if drawn else InMemoryTextScreen
    made: List[Any] = []

    def make() -> Any:
        made.append(kind(app, credentials=SIGN_ON.__getitem__, settle_timeout=0.2))
        return made[-1]

    stepper = Stepper(
        sessions=SessionRegistry(),
        journal=MemoryJournal(),
        gate=Gate(),
        profile=desk_data.profile(),
        environment=make,
        settle_timeout=0.1,
    )
    return stepper, app, made


async def test_the_screen_of_a_picture_is_the_screen_that_the_next_action_is_checked_against():
    stepper, app, made = a_stepper()
    await stepper.look(KEY)
    app.type("Option", "9")  # the application goes on by itself: the screen that was looked at is an old one

    taken = await stepper.picture(KEY)

    assert next(e for e in taken.observation.elements if e.name == "Option").value == "9"
    option = next(e.id for e in taken.observation.elements if e.name == "Option")
    done = await stepper.act(KEY, "type", {"element": option, "text": "2"})
    assert done.outcome == "acted", "an action that was chosen on the picture is taken on its screen"


async def test_an_action_that_was_chosen_on_a_picture_of_an_older_screen_is_refused():
    stepper, app, made = a_stepper()
    await stepper.look(KEY)
    taken = await stepper.picture(KEY)
    option = next(e.id for e in taken.observation.elements if e.name == "Option")
    app.type("Option", "9")  # after the picture

    done = await stepper.act(KEY, "type", {"element": option, "text": "2"})

    assert done.outcome == "stale" and "Nothing was sent" in done.text
    assert app.screen().fields[0].value == "9"


async def test_no_picture_without_a_session_and_none_from_an_environment_that_gives_none():
    stepper, _, _ = a_stepper()
    assert await stepper.picture(KEY) is None and await stepper.at(KEY, 20, 20) is None

    plain, _, _ = a_stepper(drawn=False)
    await plain.look(KEY)
    assert await plain.picture(KEY) is None and await plain.at(KEY, 20, 20) is None


async def test_the_element_at_a_point_is_one_of_the_screen_that_was_shown():
    stepper, _, made = a_stepper()
    await stepper.look(KEY)
    taken = await stepper.picture(KEY)

    found = await stepper.at(KEY, 20, 10 + ROW * 3 + 5)

    assert found == taken.observation.elements[3]
    assert await stepper.at(KEY, 390, 295) is None, "nothing is there"
    made[-1]._places["e99"] = Box(0, 280, 400, 20)  # an id that the screen does not hold
    assert await stepper.at(KEY, 20, 290) is None, "and what is no element of the screen is nothing"


async def test_a_picture_that_cannot_be_taken_is_none_and_the_session_is_asked_by_a_look():
    stepper, _, made = a_stepper()
    await stepper.look(KEY)
    made[-1].drop()  # the connection is lost

    assert await stepper.picture(KEY) is None
    assert (await stepper.look(KEY)).outcome == "session_lost"


async def test_while_an_action_of_the_conversation_is_at_work_no_picture_is_taken():
    stepper, _, made = a_stepper()
    await stepper.look(KEY)
    stepper._sessions.enter(KEY)

    assert await stepper.picture(KEY) is None and await stepper.at(KEY, 20, 20) is None
    assert made[-1].pictures == 0

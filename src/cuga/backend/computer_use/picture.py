"""A picture of a screen, for a model that reads pictures.

Some models are made for computer use: they are sent a picture of the screen and answer with a
position in it, not with the name of an element. An environment that can draw its screen gives such
a model a ``Picture``: the image, the screen it is an image of, and where each element of that
screen is in it. The gate, the approval and the record need an element, so a position is turned
into the element at it before anything is decided: ``at`` of the environment says which one that
is.

An environment gives pictures by having two more methods than the contract asks for::

    async def picture(self) -> Picture     the screen as it is now, read anew, and an image of it
    async def at(self, x, y) -> str | None the id of the element at a point of the screen now

A kind that cannot draw its screen has neither, and no picture model can operate it.

A picture never shows what the text keeps back. Where an image would, the environment gives the
screen without an image and says why in ``withheld``: the model is then told the screen in words.
What an application only draws, a photograph or a drawing, is in the picture and in no text.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field
from typing import Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from .model import Observation

# What is painted over a part of an image that may not be shown: one flat grey.
PAINT = (112, 112, 112)
# The open list of a choice, as it is drawn into an image: how high a row is, and its colours.
ROW = 24
_PAPER, _INK, _EDGE, _CHOSEN = (255, 255, 255), (0, 0, 0), (118, 118, 118), (200, 220, 250)


@dataclass(frozen=True, slots=True)
class Box:
    """A part of an image: its left and upper edge, its width and its height, in pixels."""

    x: float
    y: float
    width: float
    height: float

    def holds(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height

    @property
    def middle(self) -> Tuple[float, float]:
        return self.x + self.width / 2, self.y + self.height / 2

    def within(self, width: float, height: float) -> Optional["Box"]:
        """The part of the box that an image of this size shows. None when it shows nothing of it."""
        left, top = max(self.x, 0.0), max(self.y, 0.0)
        right, bottom = min(self.x + self.width, width), min(self.y + self.height, height)
        if right - left < 1 or bottom - top < 1:
            return None
        return Box(left, top, right - left, bottom - top)


@dataclass(frozen=True, slots=True)
class Picture:
    """A screen, and an image of it.

    ``observation`` is the screen that the image shows: the reading that the environment made when it
    took the image. Whoever is shown the image is shown that screen, and an action is checked
    against it as against every screen.

    ``image`` is a PNG, ``width`` by ``height`` pixels. ``places`` says where each element of the
    screen is in it, by its id. An element that the image does not show has no place.

    ``image`` is None where no image may be given of this screen, and ``withheld`` says why, in
    words for the model. On such a screen ``keys`` names the keys that stand for one of its
    elements, as the keys of a keyboard answer a box of a browser: the name of the key, and the id
    of the element.

    ``cursor`` is the id of the element that what is typed goes into, where the screen says so.
    """

    observation: Observation
    image: Optional[bytes] = None
    width: int = 0
    height: int = 0
    places: Mapping[str, Box] = field(default_factory=dict)
    withheld: str = ""
    keys: Mapping[str, str] = field(default_factory=dict)
    cursor: Optional[str] = None


@runtime_checkable
class Pictured(Protocol):
    """What an environment that gives pictures has beside the contract of every environment."""

    async def picture(self) -> Optional[Picture]:
        """The screen as it is now, read anew, and an image of it. Changes nothing in the application.
        None from an environment that has no pictures after all, such as one that only stands around
        another."""

    async def at(self, x: float, y: float) -> Optional[str]:
        """The id of the element at this point of the screen as it is drawn now: the innermost element
        of the newest reading that a click at the point would reach. None when nothing that can be
        acted on is there. Changes nothing in the application."""


def size_of(image: bytes) -> Tuple[int, int]:
    """The width and the height that a PNG says it has."""
    if image[:8] != b"\x89PNG\r\n\x1a\n" or image[12:16] != b"IHDR":
        raise ValueError("not a PNG")
    width, height = struct.unpack(">II", image[16:24])
    return int(width), int(height)


def painted(image: bytes, over: Iterable[Box]) -> bytes:
    """``image`` with every box of ``over`` painted in one flat colour: nothing of what stood there is
    left in it. A PNG is given and a PNG comes back.

    The library that paints is loaded here and not before: an image with nothing to paint over costs
    nothing.
    """
    boxes = [box for box in over if box.width >= 1 and box.height >= 1]
    if not boxes:
        return image
    from PIL import Image, ImageDraw

    with Image.open(io.BytesIO(image)) as opened:
        drawn = opened.convert("RGB")
    draw = ImageDraw.Draw(drawn)
    for box in boxes:
        # A box is painted a pixel wider than it is: an edge that falls between two pixels shows nothing.
        draw.rectangle(
            (int(box.x) - 1, int(box.y) - 1, int(box.x + box.width) + 1, int(box.y + box.height) + 1),
            fill=PAINT,
        )
    out = io.BytesIO()
    drawn.save(out, format="PNG", compress_level=3)
    return out.getvalue()


def enlarged(image: bytes, times: float) -> bytes:
    """``image``, ``times`` as wide and ``times`` as high. A PNG is given and a PNG comes back. An image
    that is to stay as large as it is comes back as it was given, and costs nothing.

    A model that reads pictures may read small text wrong at the size of a browser's window. One read
    order 1184 as 184 at that size, and read it right in the same picture one and a half times as
    large.
    """
    if times == 1:
        return image
    from PIL import Image

    with Image.open(io.BytesIO(image)) as opened:
        drawn = opened.convert("RGB")
    drawn = drawn.resize((round(drawn.width * times), round(drawn.height * times)), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    drawn.save(out, format="PNG", compress_level=3)
    return out.getvalue()


def rows_of_a_list(
    under: Box, options: Sequence[str], size: Tuple[int, int]
) -> Tuple[List[Tuple[str, Box]], int]:
    """Where the rows of a choice's open list stand in an image of ``size``, and how many of the options
    have no row because the image has no room for them.

    The list stands under the choice, as a browser opens it, and above it where there is no room
    below. It is as wide as the choice, and wider where an option says more. Each option has a row
    of its own, in the order of the choice.
    """
    width, height = size
    if not options or width <= 0 or height <= 0:
        return [], len(options)
    wide = min(float(width), max(under.width, 60.0, 16.0 + 8.0 * max(len(option) for option in options)))
    left = max(0.0, min(under.x, width - wide))
    below, above = height - (under.y + under.height), under.y
    room = below if below >= ROW * len(options) or below >= above else above
    shown = max(1, min(len(options), int(room // ROW)))
    top = under.y + under.height if room == below else under.y - ROW * shown
    top = max(0.0, min(top, height - ROW * shown))
    rows = [(option, Box(left, top + ROW * at, wide, ROW)) for at, option in enumerate(options[:shown])]
    return rows, len(options) - shown


def with_a_list(
    image: bytes, under: Box, options: Sequence[str], chosen: str = ""
) -> Tuple[bytes, List[Tuple[str, Box]], int]:
    """``image`` with the open list of a choice drawn into it, as a browser shows one: a row for each
    option, and the option that is chosen marked. Returns the image, where each row is, and how many
    options have no row.

    The list that a browser opens for a choice is no part of its page, so no picture of the page
    shows it. A model that reads pictures clicks a choice and waits to see its list.
    """
    rows, left_out = rows_of_a_list(under, options, size_of(image))
    if not rows:
        return image, rows, left_out
    from PIL import Image, ImageDraw, ImageFont

    with Image.open(io.BytesIO(image)) as opened:
        drawn = opened.convert("RGB")
    draw = ImageDraw.Draw(drawn)
    try:
        letters = ImageFont.load_default(size=14)
    except TypeError:  # an older library has one size of letters only
        letters = ImageFont.load_default()
    first, last = rows[0][1], rows[-1][1]
    draw.rectangle((first.x, first.y, first.x + first.width - 1, last.y + last.height - 1), fill=_PAPER)
    for option, row in rows:
        if option == chosen:
            draw.rectangle((row.x, row.y, row.x + row.width - 1, row.y + row.height - 1), fill=_CHOSEN)
        draw.text((row.x + 8, row.y + 4), option, fill=_INK, font=letters)
    draw.rectangle((first.x, first.y, first.x + first.width - 1, last.y + last.height - 1), outline=_EDGE)
    out = io.BytesIO()
    drawn.save(out, format="PNG", compress_level=3)
    return out.getvalue(), rows, left_out

"""A terminal environment: a text-screen application behind a real character terminal.

The application is a program that draws its screens with the control
sequences of a character terminal and reads keys. The environment starts it on
a pseudo-terminal, keeps the grid of characters that a terminal would show,
and reads that grid into the same kind of observation as every other
environment: fields with a name and a value, options, rows, messages, text, a
version, and whether the screen has settled.

A character terminal carries no structure: no field has a name on the wire. So
how an application lays out its screens is told in data, a ``Layout``: where
the title stands, what a field looks like, what marks the application as busy,
which key moves to the next field. The defaults fit an application that writes
a field as ``Label: value`` and underlines what can be typed into. Every part
of a layout can be left out, and ``plain`` leaves out all of them: the screen
of a program that nobody described is its text, and the place where its cursor
stands.

Where the cursor stands outside every field, it is an element of its own that
can be typed into. What is typed there goes to the program character by
character, so it counts as a change, where typing into a field changes nothing
until a key sends the screen.

What a terminal cannot tell is that the application has taken a key in. The
environment waits for the application's first answer to what it sent, for a
bounded time, and then for the output to go quiet.

Nor does it tell why a row was written. A row that the program writes anew by
itself, again and again, as a clock does, is known by that (``WrittenAnew``):
it is no answer to a key, the screen is as quiet with it as without, and a
screen that differs from the one before only in such rows is the same screen.

A program on a terminal ends when it is left, and that is no loss of its
session. The action after which it ended returns its last screen, settled,
with nothing on it to act on and a message that says how it ended
(``Observation.ended``). The line is hung up then, and every call after it
finds no session.

A terminal takes only so much of what is typed in one go. The rest is sent as
the program reads, so a long text arrives whole. Where a program leaves the
editing of a line to its terminal, the terminal holds a line of so many bytes
and no more: a text that cannot fit is refused, and nothing of it is sent.

Pseudo-terminals are opened when a session opens, so importing this module
costs nothing and works on a system that has none.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
import signal
import sys
import time
import unicodedata
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, ConfigDict, model_validator

from .environment import (
    EnvironmentFailure,
    InvalidAction,
    Refused,
    SessionClosed,
    SessionEnded,
    SignOnRefused,
    StaleObservation,
    hide,
)
from .model import (
    Action,
    ActionSpec,
    Effect,
    Element,
    Observation,
    ParamSpec,
    Secret,
    content_digest,
    make_observation,
)
from .render import AT_THE_CURSOR, shortened

_LOG = logging.getLogger("cuga.computer_use")

# ── What a character terminal shows ──────────────────────────────────────────

_CONTROL = re.compile(
    r"\x1b\[([0-9;:?<=>]*)([ -/]*)([@-~])"  # a control sequence: its numbers, what marks it, the letter that ends it
    r"|\x1b\]([^\x07\x1b]*)(?:\x07|\x1b\\)"  # a word for the terminal itself, such as a title for the window
    r"|\x1b[PX^_][^\x1b]*\x1b\\"  # a string for the terminal itself, or for a program behind it: of no use here
    r"|\x1b([()])([0-9A-Za-z])"  # which set of characters is the first of the two, or the second
    r"|\x1b([78=>DEHMNOZc])"  # single commands
)
_UNFINISHED = re.compile(r"\x1b(?:\[[0-9;:?<=>]*[ -/]*|\][^\x07\x1b]*\x1b?|[PX^_][^\x1b]*\x1b?|[()])?$")
_LONGEST = 4096  # of a sequence that has not ended yet: a longer one never will
_KEPT = 500  # rows that have left the screen at its top: the newest so many are kept

# The set of characters that draws lines: what each letter stands for in it.
_LINES = dict(zip("`afgjklmnopqrstuvwxyz{|}~", "◆▒°±┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·"))

# What a program switches on and off that changes nothing in the text that is shown: how the cursor blinks,
# how the mouse and a paste are reported, what the window is told, how a key with a modifier is sent.
_NO_TEXT_IN_IT = frozenset(
    {5, 8, 9, 12, 13, 14, 40, 45, 66, 67, 1000, 1001, 1002, 1003, 1004, 1005, 1006, 1007, 1015, 1016}
    | {1034, 1035, 1036, 1037, 1039, 1042, 1043, 1046, 2004, 2026, 2027, 2031}
)
# The same for sequences that are marked: the mark before the numbers, the mark after them, and the letter.
_NO_TEXT_MARKED = frozenset(
    {(">", "", "m"), ("?", "", "m"), ("", "%", "m"), ("", " ", "q"), (">", "", "q"), ("?", "$", "p")}
    | {("", "$", "p"), ("?", "", "u"), (">", "", "u"), ("<", "", "u"), ("=", "", "u"), ("?", "", "n")}
    | {
        ("?", "", "s"),
        ("?", "", "r"),
        (">", "", "n"),
        (">", "", "t"),
        ("=", "", "c"),
        ("", "#", "{"),
        ("", "#", "}"),
    }
)
_WHAT_IT_IS = "\x1b[?1;2c"  # what a terminal of this kind answers when it is asked what it is


@dataclass(slots=True)
class Cell:
    """One place of the screen. A character that is two columns wide stands in the first of its two places,
    and the second holds nothing. A mark that is put on the letter before it stands with that letter."""

    char: str = " "
    underlined: bool = False
    reversed: bool = False
    bold: bool = False


class _Row(list):  # of Cell
    """The places of one row, and whether the line that is written in it goes on in the next row.

    A terminal holds rows, and a line that is longer than the screen is wide is written in more than
    one. Where the terminal let a line run on from this row, the two rows are one line. That is noted
    with the row, so that it stays with it wherever the row moves."""

    __slots__ = ("goes_on",)

    def __init__(self, columns: int) -> None:
        super().__init__(Cell() for _ in range(columns))
        self.goes_on = False


def _goes_on(row: List[Cell]) -> bool:
    """Whether the line that is written in ``row`` goes on in the row after it."""
    return row.goes_on  # type: ignore[attr-defined]


class Grid:
    """The characters a terminal shows, the cursor, and how each character is drawn.

    It follows the sequences that full-screen programs use: placing the cursor, erasing, and
    switching bold, underline and reverse on and off. It follows too what curses writes for a
    terminal of the xterm kind: a character repeated, characters and lines inserted, deleted and
    erased in place, a part of the screen that scrolls, inserting in place of writing over, the
    set of characters that draws lines, and a screen of the program's own, with the one before it
    back when the program leaves. A character takes as many places as it is wide.

    A program asks a terminal a few things: where the cursor is, and what the terminal is.
    ``answer`` is given what a terminal answers, to be sent to the program.

    A line that is longer than the screen is wide runs on into the next row, and the grid takes
    note of it as every terminal does (``goes_on``): read row by row, such a line would be two.

    A program that writes line after line pushes the screen up. The rows that leave at its top are
    kept (``left``), the newest of them and so many, as a terminal keeps them for whoever scrolls
    back: an answer is longer than the screen as often as not.

    Colours are read past, and so is what changes nothing in the text that is shown. What the
    grid does not know is read past as well, and counted in ``unknown``: it may have changed what
    the screen shows.
    """

    def __init__(
        self, rows: int = 24, columns: int = 80, answer: Optional[Callable[[str], None]] = None
    ) -> None:
        self.rows, self.columns = rows, columns
        self.cells: List[List[Cell]] = self._blank()
        self.row = self.column = 0
        self.title = ""  # what the program named its window
        self.cursor_shown = True
        self.application_keys = False  # the arrow keys are to be sent in their other form
        self.unknown: Dict[str, int] = {}
        self._answer = answer
        self._kept = (0, 0)
        self._rest = ""
        self._underlined = self._reversed = self._bold = False
        self._top, self._bottom = 0, rows - 1  # the part of the screen that scrolls
        self._last = " "  # the last character written, for a sequence that repeats it
        self._sets = [
            "B",
            "B",
        ]  # the two sets of characters a program switches between: B is plain, 0 draws lines
        self._shifted = 0  # which of the two is in use
        self._inserting = False  # what is written pushes the rest of the row along
        self._wraps = True  # a row that is full goes on in the next one
        self._before: Optional[Tuple[List[List[Cell]], int, int]] = None  # the screen under the program's own
        self.left: List[List[Cell]] = []  # the rows that left the screen at its top, the newest last
        self.dropped = 0  # how many more of them left before those, and were not kept

    def _blank(self) -> List[List[Cell]]:
        return [_Row(self.columns) for _ in range(self.rows)]

    def text(self, row: int) -> str:
        return "".join(cell.char for cell in self.cells[row])

    def goes_on(self, row: int) -> bool:
        """Whether the line in ``row`` goes on in the next row: it was longer than the screen is wide, and
        the terminal let it run on. Not when the program ended the line itself, however full the row is."""
        return _goes_on(self.cells[row])

    def _ends(self, row: int) -> None:
        """The end of ``row`` is not the text any more that ran on from it."""
        self.cells[row].goes_on = False  # type: ignore[attr-defined]

    def forget_what_left(self) -> None:
        """Keep none of the rows that have left the screen: what leaves from now on is another answer."""
        self.left, self.dropped = [], 0

    def places(self, row: int) -> List[int]:
        """The column of each character of ``text(row)``: they differ where a character is two columns wide,
        or stands with the letter before it."""
        return [column for column, cell in enumerate(self.cells[row]) for _ in cell.char]

    def feed(self, data: str) -> None:
        data, self._rest = self._rest + data, ""
        unfinished = _UNFINISHED.search(data)
        if unfinished:
            data, self._rest = data[: unfinished.start()], data[unfinished.start() :]
            if len(self._rest) > _LONGEST:
                # It never ends, or in a way that is not known here. Held for ever, nothing after it is read.
                self._rest = ""
                self._not_known("a string that did not end")
        at = 0
        for found in _CONTROL.finditer(data):
            self._write(data[at : found.start()])
            at = found.end()
            numbers, marks, letter, word, which, chosen, single = found.groups()
            if letter:
                self._command(numbers, marks, letter)
            elif word is not None:
                kind, _, said = word.partition(";")
                if kind in ("0", "2"):
                    self.title = said
            elif which:
                self._sets[0 if which == "(" else 1] = chosen
            elif single:
                self._single(single)
        self._write(data[at:])

    def _not_known(self, what: str) -> None:
        self.unknown[what] = self.unknown.get(what, 0) + 1

    def _say(self, answer: str) -> None:
        if self._answer is not None:
            self._answer(answer)

    def _single(self, letter: str) -> None:
        if letter == "7":
            self._kept = (self.row, self.column)
        elif letter == "8":
            self.row, self.column = self._kept
        elif letter == "c":
            self._erase(0, 0, self.rows - 1, self.columns - 1)
            self.row = self.column = 0
            self._as_it_starts()
        elif letter == "D":
            self._down()
        elif letter == "E":
            self.column = 0
            self._down()
        elif letter == "M":
            self._up()
        elif letter == "Z":
            self._say(_WHAT_IT_IS)
        elif letter not in "=>":  # how the keys of the number pad are sent changes no text
            self._not_known(f"ESC {letter}")

    def _as_it_starts(self) -> None:
        """Every way of writing as a terminal has it when it starts."""
        self._underlined = self._reversed = self._bold = False
        self._top, self._bottom = 0, self.rows - 1
        self._sets, self._shifted = ["B", "B"], 0
        self._inserting, self._wraps, self.cursor_shown, self.application_keys = False, True, True, False

    def _write(self, text: str) -> None:
        for char in text:
            if char == "\r":
                self.column = 0
            elif char == "\n":
                self._down()
            elif char == "\b":
                self.column = max(0, min(self.column, self.columns) - 1)
            elif char == "\t":
                self.column = min(self.columns - 1, (self.column // 8 + 1) * 8)
            elif char == "\x0e":
                self._shifted = 1
            elif char == "\x0f":
                self._shifted = 0
            elif char >= " " and char != "\x7f":
                self._put(char)

    def _put(self, char: str) -> None:
        if self._sets[self._shifted] == "0":
            char = _LINES.get(char, char)
        # Below this no character is wide and none is a mark: most of what a program writes is looked up nowhere.
        plain = char < "\u0300"
        if not plain and (unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me", "Cf")):
            # A mark that is put on the letter before it: it takes no place of its own.
            at = min(self.column, self.columns) - 1
            line = self.cells[self.row]
            if at >= 1 and not line[at].char:
                at -= 1  # the letter is two columns wide, and stands in the first of them
            if at >= 0:
                line[at].char += char
            return
        wide = not plain and unicodedata.east_asian_width(char) in ("W", "F")
        width = 2 if wide and self.columns >= 2 else 1
        if self.column + width > self.columns:
            if self._wraps:
                self.cells[self.row].goes_on = True  # type: ignore[attr-defined]
                self.column = 0
                self._down()
            else:
                self.column = self.columns - width  # a row that does not go on is written over at its end
        line = self.cells[self.row]
        written = [Cell(char, self._underlined, self._reversed, self._bold)]
        if width == 2:
            written.append(Cell("", self._underlined, self._reversed, self._bold))
        if self._inserting:
            line[self.column : self.column] = written
            del line[self.columns :]
            self._ends(self.row)  # what stood at its end was pushed out
        else:
            # Half of a wide character that is written over leaves no half behind.
            if not line[self.column].char and self.column > 0:
                line[self.column - 1] = Cell()
            after = self.column + width
            if after < self.columns and not line[after].char:
                line[after] = Cell()
            line[self.column : after] = written
            if after >= self.columns:
                # Full to its last place anew: whether it goes on shows with what comes next.
                self._ends(self.row)
        self.column += width
        self._last = char

    def _down(self) -> None:
        """One line down. At the foot of the part that scrolls, that part moves up by one instead."""
        if self.row == self._bottom:
            self._scroll(1)
        elif self.row < self.rows - 1:
            self.row += 1

    def _up(self) -> None:
        """One line up. At the head of the part that scrolls, that part moves down by one instead."""
        if self.row == self._top:
            self._scroll(-1)
        elif self.row > 0:
            self.row -= 1

    def _scroll(self, count: int, top: Optional[int] = None) -> None:
        """Move the lines of the part that scrolls, from ``top`` to its foot, up by ``count`` (down when
        ``count`` is negative). Empty lines come in where they leave."""
        top = self._top if top is None else top
        part = self.cells[top : self._bottom + 1]
        count = max(-len(part), min(len(part), count))
        if count > 0 and top == 0 and self._bottom == self.rows - 1 and self._before is None:
            # The whole of the ordinary screen moves up: a program is writing lines, not drawing a screen.
            self.left += part[:count]
            over = len(self.left) - _KEPT
            if over > 0:
                del self.left[:over]
                self.dropped += over
        empty = [_Row(self.columns) for _ in range(abs(count))]
        part = part[count:] + empty if count >= 0 else empty + part[:count]
        self.cells[top : self._bottom + 1] = part

    def _erase(self, top: int, left: int, bottom: int, right: int) -> None:
        for row in range(top, bottom + 1):
            first = left if row == top else 0
            last = right if row == bottom else self.columns - 1
            for column in range(first, last + 1):
                self.cells[row][column] = Cell()
            if last >= self.columns - 1:
                self._ends(row)
            if first == 0 and row > 0:
                self._ends(row - 1)  # what the row above ran on into is gone
        if (top, left, bottom, right) == (0, 0, self.rows - 1, self.columns - 1):
            self.forget_what_left()  # the program cleared the screen: what it writes now begins anew

    def _own_screen(self, on: bool, with_the_cursor: bool) -> None:
        """The program switches to a screen of its own, which starts empty, or back to the one before it,
        which is as it was."""
        if on:
            if self._before is None:
                self._before = (self.cells, self.row, self.column)
                self.cells = self._blank()
                self.forget_what_left()  # a screen that the program draws: the lines before it are not of it
            else:
                self._erase(0, 0, self.rows - 1, self.columns - 1)
            self.row = self.column = 0
        elif self._before is not None:
            cells, row, column = self._before
            self._before, self.cells = None, cells
            if with_the_cursor:
                self.row, self.column = row, column

    def _tab_stops(self, count: int) -> None:
        """Move the cursor ``count`` tab stops on, or back when ``count`` is negative."""
        for _ in range(abs(count)):
            if count > 0:
                self.column = min(self.columns - 1, (self.column // 8 + 1) * 8)
            else:
                self.column = max(0, (min(self.column, self.columns) - 1) // 8 * 8)

    def _marked(self, mark: str, numbers: str, given: List[int], marks: str, letter: str) -> None:
        """A sequence with a mark before its numbers or after them: it is another one than the plain one
        with the same letter, whatever its numbers are."""
        if mark == "?" and not marks and letter in "hl":
            on = letter == "h"
            for mode in given:
                if mode in (47, 1047, 1049):
                    self._own_screen(on, with_the_cursor=mode == 1049)
                elif mode == 25:
                    self.cursor_shown = on
                elif mode == 1:
                    self.application_keys = on
                elif mode == 7:
                    self._wraps = on
                elif mode == 1048:
                    if on:
                        self._kept = (self.row, self.column)
                    else:
                        self.row, self.column = self._kept
                elif mode not in _NO_TEXT_IN_IT:
                    self._not_known(f"ESC [ ?{mode} {letter}")
        elif mark == ">" and not marks and letter == "c":
            self._say("\x1b[>1;95;0c")
        elif (mark, marks, letter) == ("", "!", "p"):
            self._as_it_starts()
        elif (mark, marks, letter) not in _NO_TEXT_MARKED:
            self._not_known(f"ESC [ {mark}{numbers} {marks}{letter}")

    def _command(self, numbers: str, marks: str, letter: str) -> None:
        mark = numbers[:1] if numbers[:1] in ("?", "<", "=", ">") else ""
        plain = numbers[len(mark) :]
        given = [int(n) if n.isdigit() else 0 for n in re.split("[;:]", plain)] if plain else []
        if mark or marks:
            self._marked(mark, plain, given, marks, letter)
            return
        first = given[0] if given else 0
        count = max(first, 1)
        column = min(self.column, self.columns - 1)
        if letter in "Hf":
            self.row = min(max(first, 1), self.rows) - 1
            self.column = min(max(given[1] if len(given) > 1 else 1, 1), self.columns) - 1
        elif letter == "A":
            self.row = max(0, self.row - count)
        elif letter in "Be":
            self.row = min(self.rows - 1, self.row + count)
        elif letter in "Ca":
            self.column = min(self.columns - 1, self.column + count)
        elif letter == "D":
            self.column = max(0, self.column - count)
        elif letter in "EF":
            self.row = min(self.rows - 1, self.row + count) if letter == "E" else max(0, self.row - count)
            self.column = 0
        elif letter in "G`":
            self.column = min(count, self.columns) - 1
        elif letter == "d":
            self.row = min(count, self.rows) - 1
        elif letter in "IZ":
            self._tab_stops(count if letter == "I" else -count)
        elif letter == "J":
            if first == 0:
                self._erase(self.row, column, self.rows - 1, self.columns - 1)
            elif first == 1:
                self._erase(0, 0, self.row, column)
            elif first == 2:
                self._erase(0, 0, self.rows - 1, self.columns - 1)
            # 3 is for the lines that have scrolled off the screen: none are kept here
        elif letter == "K":
            if first == 0:
                self._erase(self.row, column, self.row, self.columns - 1)
            elif first == 1:
                self._erase(self.row, 0, self.row, column)
            else:
                self._erase(self.row, 0, self.row, self.columns - 1)
        elif letter == "m":
            numbers_given, at = given or [0], 0
            while at < len(numbers_given):
                number = numbers_given[at]
                at += 1
                if number in (38, 48, 58):
                    # A colour by the number of a table (5;n) or by red, green and blue (2;r;g;b): its
                    # numbers are not the numbers of underline, bold or reverse.
                    kind = numbers_given[at] if at < len(numbers_given) else None
                    at += 2 if kind == 5 else 4 if kind == 2 else 0
                elif number == 0:
                    self._underlined = self._reversed = self._bold = False
                elif number in (1, 22):
                    self._bold = number == 1
                elif number in (4, 24):
                    self._underlined = number == 4
                elif number in (7, 27):
                    self._reversed = number == 7
        elif letter == "r":
            top, bottom = (given + [0, 0])[:2]
            top, bottom = top or 1, bottom or self.rows
            if 1 <= top < bottom <= self.rows:
                self._top, self._bottom = top - 1, bottom - 1
                self.row = self.column = 0
        elif letter in "ST":
            self._scroll(count if letter == "S" else -count)
        elif letter in "LM":
            if self._top <= self.row <= self._bottom:
                self._scroll(-count if letter == "L" else count, top=self.row)
                self.column = 0
        elif letter in "@PX":
            line = self.cells[self.row]
            if letter == "@":
                line[column:column] = [Cell() for _ in range(count)]
                del line[self.columns :]
                self._ends(self.row)
            elif letter == "P":
                del line[column : column + count]
                line.extend(Cell() for _ in range(self.columns - len(line)))
                self._ends(self.row)
            else:
                self._erase(self.row, column, self.row, min(self.columns, column + count) - 1)
        elif letter == "b":
            for _ in range(count):
                self._put(self._last)
        elif letter in "hl":
            for mode in given:
                if mode == 4:
                    self._inserting = letter == "h"
                else:
                    self._not_known(f"ESC [ {mode} {letter}")
        elif letter == "n":
            if first == 6:
                self._say(f"\x1b[{self.row + 1};{min(self.column, self.columns - 1) + 1}R")
            elif first == 5:
                self._say("\x1b[0n")
            else:
                self._not_known(f"ESC [ {plain} n")
        elif letter == "c":
            self._say(_WHAT_IT_IS)
        elif letter == "s":
            self._kept = (self.row, self.column)
        elif letter == "u":
            self.row, self.column = self._kept
        elif letter not in "gt":  # tab stops stand every eight columns here, and the window is nobody's
            self._not_known(f"ESC [ {plain} {letter}")


# ── How one application lays out its screens ─────────────────────────────────

# What each key sends, as a terminal of the xterm kind sends it.
_KEYS = {
    "enter": "\r",
    "escape": "\x1b",
    "tab": "\t",
    "back_tab": "\x1b[Z",
    "backspace": "\x7f",
    "delete": "\x1b[3~",
    "insert": "\x1b[2~",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "page_up": "\x1b[5~",
    "page_down": "\x1b[6~",
    **{f"f{number}": f"\x1bO{letter}" for number, letter in zip(range(1, 5), "PQRS")},
    **{f"f{number}": f"\x1b[{code}~" for number, code in zip(range(5, 13), (15, 17, 18, 19, 20, 21, 23, 24))},
    **{f"ctrl_{letter}": chr(ord(letter) - 96) for letter in "abcdefghijklmnopqrstuvwxyz"},
}
# The keys that send another form once a program has asked the terminal for it.
_ASKED_FOR = {
    "up": "\x1bOA",
    "down": "\x1bOB",
    "right": "\x1bOC",
    "left": "\x1bOD",
    "home": "\x1bOH",
    "end": "\x1bOF",
}
# The keys that only move about: they change nothing in an application, as on the web.
_MOVING = ("tab", "back_tab", "up", "down", "left", "right", "home", "end", "page_up", "page_down")


# ── What the program writes anew by itself ───────────────────────────────────


def _form(text: str) -> str:
    """A row with its numbers left out: what stays of a clock when its time goes on."""
    return re.sub(r"\d+", "0", text)


@dataclass(slots=True)
class _Rewritten:
    turn: int
    length: int
    form: str
    times: int = 0
    same: int = 0
    numbers: int = 0
    goes: bool = False


class WrittenAnew:
    """Which rows of the screen the program writes anew by itself, again and again, as a clock does.

    A row is such a row when the program rewrote it while no key was being answered: from the second
    time that only its numbers were other ones and it grew no longer, and else from the third time at
    about its length. Text that only grows is still being written, and text of another length is
    other words: neither is such a row.

    What is sent begins a new turn, and the times are counted within one turn: a count that goes up by
    one with every key never is such a row. While a key is being answered nothing is counted, since
    what is written then is the answer, and a row that holds other words after it is known no more.
    """

    def __init__(self) -> None:
        self._turn = 0
        self._rows: Dict[int, _Rewritten] = {}

    def sent(self) -> None:
        """Something is sent to the program: a new turn begins."""
        self._turn += 1

    def rewritten(self, row: int, was: str, said: str, *, answering: bool) -> bool:
        """Take note that ``row`` read ``was`` and now reads ``said``, and say whether the row is one that
        the program writes anew by itself. ``answering`` is whether a key is being answered."""
        if said == was:
            return self.goes(row)  # nothing was written anew
        form = _form(said)
        known = self._rows.get(row)
        if known is None:
            known = self._rows[row] = _Rewritten(self._turn, len(was), _form(was))
        if known.turn != self._turn:
            known.turn, known.times, known.same, known.numbers = self._turn, 0, 0, 0
        more = len(said) - known.length
        # Only its numbers are other ones, and it is no longer than it was: a number that is still being
        # written gets a digit more each time, and reads like one that counts.
        only = form == known.form and more <= 0
        other = form != known.form if answering else abs(more) > 2 and not only
        known.length, known.form = len(said), form
        if other:
            # Written by itself, this is the first time that the row reads so. An answer is none.
            known.times, known.same, known.numbers, known.goes = int(not answering), 0, 0, False
        elif not answering:
            known.times += 1
            known.same += more <= 0  # text that grew every time is being written, not rewritten
            known.numbers = known.numbers + 1 if only else 0
            known.goes = known.goes or known.numbers >= 2 or (known.times >= 3 and known.same >= 1)
        return known.goes

    def goes(self, row: int) -> bool:
        """Whether ``row`` is known as one that the program writes anew by itself."""
        known = self._rows.get(row)
        return known is not None and known.goes


class Layout(BaseModel):
    """How an application lays out its screens, and which keys move about in them.

    Rows count from 0, and a negative row counts from the bottom. ``code`` finds the name of the
    screen in its title row. ``option``, ``entry`` and ``field`` each match one line and give two
    groups: the key and the text of an option, the first cell and the rest of an entry of a list,
    the label and the value of a field. A field can be typed into when its value is underlined.
    ``field`` may match more than once in a line that holds fields side by side: it is then
    written with no beginning and no end of the line in it. ``busy`` is what the status row shows
    while the application is not ready for a key.

    Every part can be left out, with None. With no title row the title of a screen is the one
    the program gives its window, or else the name of the program, and that name is the name of
    the screen. ``Layout.plain()`` leaves out every part: for a program that nobody described.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    title_row: Optional[int] = 0
    code: Optional[str] = r"\s{2,}(\S+)\s*$"
    message_row: Optional[int] = -2
    status_row: Optional[int] = -1
    busy: Optional[str] = "BUSY"
    option: Optional[str] = r"^\s*(\S{1,3})\.\s+(\S.*)$"
    entry: Optional[str] = r"^\s*(\S+)\s+\|\s+(\S.*)$"
    field: Optional[str] = r"^\s*([^:|]{1,30}):\s?(.*)$"
    hidden: str = "*"
    next_field: str = "tab"
    clear_field: str = "ctrl_u"
    keys: Mapping[str, str] = {}

    @classmethod
    def plain(cls) -> "Layout":
        """The layout of a program that nobody described: no row is set apart and no line is a field. Its
        screen is its text, and the place where the cursor stands."""
        return cls(
            title_row=None,
            code=None,
            message_row=None,
            status_row=None,
            busy=None,
            option=None,
            entry=None,
            field=None,
        )

    @model_validator(mode="after")
    def _usable(self) -> "Layout":
        for name in ("code", "option", "entry", "field"):
            pattern = getattr(self, name)
            if pattern is None:
                continue
            try:
                groups = re.compile(pattern).groups
            except re.error as exc:
                raise ValueError(f"{name} is not a valid regular expression: {exc}") from exc
            needed = 1 if name == "code" else 2
            if groups != needed:
                raise ValueError(
                    f"{name} needs {needed} group{'s' if needed > 1 else ''}, and it has {groups}"
                )
        if self.code is not None and self.title_row is None:
            raise ValueError("code finds the name of a screen in its title row, and there is no title row")
        for name in (self.next_field, self.clear_field):
            if name not in {**_KEYS, **self.keys}:
                raise ValueError(f"there is no key named {name!r}")
        return self

    def key(self, name: str) -> Optional[str]:
        return {**_KEYS, **self.keys}.get(name)


TYPE = ActionSpec(
    name="type",
    description=(
        "Replace the content of one editable field: nothing is sent to the application until a key is pressed. "
        "Or type at the cursor, where the screen shows it as an element: that goes to the application at once."
    ),
    params=(
        ParamSpec("element", "The id of the field, or of the cursor."),
        ParamSpec("text", "The text to type."),
    ),
    effect=Effect.READ,
    target="element",
    # What is typed where the cursor stands reaches the program character by character: in a program that
    # takes single keys, each one is a command.
    by_target=(("cursor", "", Effect.WRITE),),
)
KEYS = tuple(_KEYS)
_PRESS = (
    "Press one key: enter, escape, tab, back_tab, backspace, delete, insert, up, down, left, right, home, end, "
    "page_up, page_down, f1 to f12, or ctrl_ and a letter, as ctrl_c."
)
PRESS = ActionSpec(
    name="press",
    description=_PRESS,
    params=(ParamSpec("key", "The name of the key."),),
    effect=Effect.WRITE,
    # The keys that only move about send nothing that an application acts on, as typing into a field sends
    # nothing. Escape leaves what is open, as going back does. Every other key may be a command.
    by_value=(*(("key", name, Effect.READ) for name in _MOVING), ("key", "escape", Effect.NAVIGATE)),
)


@dataclass(frozen=True, slots=True)
class SignIn:
    """The names of the two fields of the sign-on screen, and the names under which the credentials are stored."""

    user_field: str = "User"
    password_field: str = "Password"
    user: str = "user"
    password: str = "password"  # pragma: allowlist secret


@dataclass(frozen=True, slots=True)
class _Box:
    """Where an editable field stands on the grid."""

    row: int
    first: int
    last: int


# The variables of this process that every program is given: where it finds programs and its own files,
# who runs it, its language and its time. A process that operates an application holds its model keys
# and the application's stored values in its variables, and a program can show its own: with a shell as
# the program, one command does. No variable for a proxy either: its address can hold a password.
_GIVEN = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TZ", "TMPDIR")
_GIVEN_BY_ITS_BEGINNING = "LC_"  # what the language is used for, one variable for each use
_EXIT = 0.5  # seconds: how long the system is given to say how a program ended, once its line has gone dead
CURSOR = "the cursor"  # what the place where the cursor stands is called, wherever it stands
_ABOVE = 3000  # characters of what has left the screen at its top that a reading tells
_HELD = AT_THE_CURSOR  # characters of what stands before the cursor: a line is as long as a program makes it


def _held(before: str) -> str:
    """What stands before the cursor in its line, whole up to a length. A longer line is told by how it
    begins and how it ends, with the number of characters between them: of a command, the two ends are
    the parts that say what it does and to what, and the number says how much of it is not shown."""
    return shortened(before, _HELD)


def _signal(status: int) -> str:
    try:
        return signal.Signals(-status).name
    except ValueError:
        return str(-status)


def _how_it_ended(status: Optional[int]) -> str:
    """What the last screen of a program says of its end. ``status`` is None where the system did not say
    in time: the program closed its terminal and ran on, and hanging up ends it."""
    if not status:
        return "The program has ended."
    if status > 0:
        return f"The program has ended with exit status {status}."
    return f"The program was ended by the signal {_signal(status)}."


def longest_line(fd: Optional[int]) -> Optional[int]:
    """How many bytes a line may hold on the terminal ``fd`` while its program reads whole lines and leaves
    the editing of a line to the terminal. None while the program reads its keys itself, as every program
    that draws its screen does, and where the system does not say.

    One system cuts a longer line and hands the rest on, and another never hands it on: both were measured.
    """
    if fd is None:
        return None
    try:
        import termios

        if not termios.tcgetattr(fd)[3] & termios.ICANON:
            return None
        if sys.platform.startswith("linux"):
            # What its terminals hold. The number that this system itself names is one it does not keep to.
            return 4095
        return os.fpathconf(fd, "PC_MAX_CANON") - 1  # the end of the line is one of them
    except Exception:  # noqa: BLE001 - a system that does not say has no limit that is known here
        return None


class TerminalEnvironment:
    """A session with a program that runs on a pseudo-terminal of its own.

    ``command`` starts the program. The program has ``start_timeout`` seconds to show its first
    screen, and after that a screen has ``settle_timeout`` seconds to settle. ``react`` is how
    long the application is given to answer a key with its first output, and ``quiet`` how long
    the output has to be silent before the screen counts as settled.

    ``escape`` is how long a program that reads the keys of the keypad is given to act on a lone
    Escape key. That key is one byte, and the same byte begins every arrow and function key, so
    such a program waits after it to see whether more follows: a second, as a rule. Until then it
    has done nothing, or has only shown that a key is pending. Zero for a program that is known
    to act at once.

    The program is not given the variables of this process: it is given the few that any program
    needs to run, then the ones that ``variables`` names, where this process has them, and then
    what ``environment`` holds, a name with its value. It runs as the user of this process.
    """

    kind = "terminal"

    def __init__(
        self,
        command: Sequence[str],
        *,
        layout: Optional[Layout] = None,
        credentials: Optional[Callable[[str], str]] = None,
        sign_in: Optional[SignIn] = None,
        rows: int = 24,
        columns: int = 80,
        settle_timeout: float = 2.0,
        start_timeout: float = 10.0,
        quiet: float = 0.05,
        react: float = 0.25,
        escape: float = 1.2,
        environment: Optional[Mapping[str, str]] = None,
        variables: Sequence[str] = (),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._command = list(command)
        self._layout = layout or Layout()
        self._credentials = credentials
        self._sign_in = sign_in
        self._rows, self._columns = rows, columns
        self._settle_timeout, self._quiet, self._react = settle_timeout, quiet, react
        self._escape = escape
        self._start_timeout = (
            start_timeout  # for the first screen: a program takes longer to start than to answer
        )
        self._environment = dict(environment or {})
        self._variables = tuple(variables)
        self._sleep = sleep
        # What the program is called: the name of its screens where the layout has no row for a title.
        self._name = os.path.basename(self._command[0]) if self._command else ""
        self._grid = Grid(rows, columns, answer=self._answer)
        self._told_what_is_not_known = False
        self._decode = codecs.getincrementaldecoder("utf-8")("replace")
        self._fd: Optional[int] = None
        self._process: Any = None
        self._ended = False  # the program's line has gone dead: it ended, or it closed its terminal
        self._exit: Optional[int] = None  # how it ended, as the system says it
        self._last_output = 0.0
        self._outputs = 0
        self._version = 0
        self._digest = ""
        self._by_itself = WrittenAnew()
        self._answering = False  # a key was sent, and the screen has not settled after it yet
        self._drawn = self._drawing()  # the screen after all that was read
        # The last reading: what names its screen and its elements, how each row stood, and what its
        # cursor held.
        self._read_as: Optional[Tuple[Any, Any, Any]] = None
        self._boxes: Dict[str, _Box] = {}
        # How many bytes of text were typed since the last key, to a program that reads whole lines: they
        # stand in the line that its terminal holds for it.
        self._line = 0
        self._typed_secrets: set = set()
        self.was_opened = False
        self.sent: List[Action] = []

    def actions(self) -> Sequence[ActionSpec]:
        own = sorted(name for name in self._layout.keys if name not in _KEYS)
        if not own:
            return (TYPE, PRESS)
        # The keys that the layout of this application adds are told with the others.
        return (TYPE, replace(PRESS, description=f"{_PRESS} This application also has: {', '.join(own)}."))

    @property
    def not_known(self) -> Dict[str, int]:
        """What the program wrote that this terminal does not know, and how often. Such a thing may have
        changed what the screen shows, so a screen that is read wrongly is looked into here first."""
        return dict(self._grid.unknown)

    # ── The contract ─────────────────────────────────────────────────────────

    async def open(self) -> Observation:
        self.was_opened = True
        try:
            import fcntl
            import pty
            import struct
            import termios
        except ImportError as exc:  # a system without pseudo-terminals
            raise EnvironmentFailure("a terminal session needs a system with pseudo-terminals") from exc
        variables = {
            name: value
            for name, value in os.environ.items()
            if name in _GIVEN or name.startswith(_GIVEN_BY_ITS_BEGINNING) or name in self._variables
        }
        variables.update({"TERM": "xterm", "LINES": str(self._rows), "COLUMNS": str(self._columns)})
        variables.update(self._environment)
        fd, program_side = pty.openpty()
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", self._rows, self._columns, 0, 0))
            self._process = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=program_side,
                stdout=program_side,
                stderr=program_side,
                env=variables,
                start_new_session=True,
            )
        except OSError as exc:
            os.close(fd)
            raise EnvironmentFailure(f"the program could not be started: {type(exc).__name__}") from exc
        except BaseException:
            # Cancelled while the program was being started, as a rule. The session does not hold this end
            # of the terminal yet, so closing the session would not find it: it is closed here.
            os.close(fd)
            raise
        finally:
            os.close(program_side)
        self._fd = fd
        os.set_blocking(fd, False)
        asyncio.get_running_loop().add_reader(fd, self._read)
        try:
            observation = await self._settle(
                self._start_timeout, since=self._outputs, first=self._start_timeout
            )
            if observation.ended:
                raise EnvironmentFailure(self._ended_at_once())
            if not self._outputs:
                # Silence after a key can mean that the key changed nothing. Silence from a program that
                # was just started means that it has not started: an empty screen is not its first screen.
                raise EnvironmentFailure(f"the program showed nothing in {self._start_timeout:g} seconds")
            if self._sign_in is not None and _named(observation, self._sign_in.password_field):
                observation = await self._sign_on(observation)
            return observation
        except Exception:
            await self.close()  # no session was opened, and no program is left behind
            raise
        except BaseException:
            self._end()  # cancelled: hang up and go, the program is seen out in the background
            raise

    async def observe(self) -> Observation:
        self._require_open()
        return self._snapshot(stable=self._is_quiet())

    async def act(self, action: Action, *, expected_version: int) -> Observation:
        self._require_open()
        current = self._snapshot(stable=self._is_quiet())
        if expected_version != current.version:
            raise StaleObservation(expected_version, current.version)
        try:
            send = self._prepare(action, current)
        except Refused:
            raise
        except Exception as exc:  # noqa: BLE001 - nothing was sent: no outcome is unknown
            raise InvalidAction(
                f"the action could not be made ready, and nothing was sent: {type(exc).__name__}"
            ) from exc
        self._grid.forget_what_left()  # what leaves the screen from here on is the answer to this action
        after = await send()
        self.sent.append(action)
        return after

    async def wait(self, *, timeout: float) -> Observation:
        self._require_open()
        return await self._settle(timeout, since=None, first=0.0)

    async def close(self) -> None:
        leaving = self._end()
        if leaving is not None:
            # The program is gone when this returns: whoever closed the session may end its loop next.
            await asyncio.wait({leaving})

    def drop(self) -> None:
        """End the session without a word, as a line that is cut does."""
        self._end()

    def lines(self) -> List[str]:
        """What the terminal shows right now, line by line, as a person at the terminal would see it. For a
        person: a record of a run, or a look at what went wrong. What a secret typed is not taken out."""
        return [self._grid.text(row).rstrip() for row in range(self._rows)]

    # ── Inside ───────────────────────────────────────────────────────────────

    def _require_open(self) -> None:
        if self._ended:
            self._end()  # found ended, by a call that nobody was waiting in: nothing is held for it any longer
            raise SessionEnded("the program has ended")
        if self._fd is None:
            raise SessionClosed("the session is not open")

    def _read(self) -> None:
        """Take in what the program wrote since the last time."""
        assert self._fd is not None
        try:
            data = os.read(self._fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:  # the program is gone
            self._ended = True
            asyncio.get_running_loop().remove_reader(self._fd)
            return
        before = self._drawn
        self._grid.feed(self._decode.decode(data))
        if self._grid.unknown and not self._told_what_is_not_known:
            self._told_what_is_not_known = True
            _LOG.warning(
                "%s: the program wrote %s, which this terminal does not know. What its screens show may be read "
                "wrongly from here on.",
                self._name,
                next(iter(self._grid.unknown)),
            )
        self._drawn = self._drawing()
        if self._only_by_itself(before, self._drawn):
            # A clock went on. The application answered nothing, and the screen is as quiet as it was.
            return
        self._last_output = time.monotonic()
        self._outputs += 1

    def _drawing(self) -> Tuple[Tuple[str, bytes], ...]:
        """Every row as the screen is read from it: what it says, and which of its places are underlined."""
        grid = self._grid
        return tuple(
            (grid.text(row).rstrip(), bytes(cell.underlined for cell in grid.cells[row]))
            for row in range(self._rows)
        )

    def _only_by_itself(
        self, before: Sequence[Tuple[str, bytes]], after: Sequence[Tuple[str, bytes]]
    ) -> bool:
        """Take note of the rows that were written anew between two drawings, and say whether that is all
        that was written, and each of them is a row that the program writes anew by itself. An answer that
        changes no row, as one that only moves the cursor, is an answer."""
        some, only = False, True
        for row, (was, now) in enumerate(zip(before, after)):
            if was != now:
                self._by_itself.rewritten(row, was[0], now[0], answering=self._answering)
                some, only = True, only and self._goes(row)
        return some and only

    def _goes(self, row: int) -> bool:
        """Whether ``row`` is known as one that the program writes anew by itself. A row with a place to
        type in never is: what stands there is what was typed."""
        return self._by_itself.goes(row) and not any(self._drawn[row][1])

    def _end(self) -> Optional["asyncio.Task[None]"]:
        """Hang up, and tell the program to end. Returns the task that sees the program out, if it still runs."""
        fd, process, self._fd, self._process = self._fd, self._process, None, None
        if fd is not None:
            try:
                asyncio.get_running_loop().remove_reader(fd)
            except RuntimeError:
                pass
            try:
                os.close(fd)  # the line is hung up: a program that reads its terminal ends
            except OSError:
                pass
        if process is not None and process.returncode is None:
            # A program that does not end by itself is ended.
            async def see_it_out() -> None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    await process.wait()

            try:
                try:
                    # The line is hung up for all that runs in front of it: the program and what it has
                    # started. The program leads its session, so its number is the one of their group.
                    os.killpg(process.pid, signal.SIGHUP)
                except PermissionError:
                    pass  # all of the group has ended and waits to be seen out
                leaving = asyncio.get_running_loop().create_task(see_it_out())
                leaving.add_done_callback(lambda done: done.cancelled() or done.exception())
                return leaving
            except (ProcessLookupError, RuntimeError):
                pass
        return None

    def _answer(self, said: str) -> None:
        """What a terminal answers when a program asks it something. It is nobody's key: no turn begins."""
        if self._fd is not None:
            try:
                os.write(self._fd, said.encode("utf-8"))
            except OSError:
                pass  # the program is gone: the next reading says so

    async def _write(self, keys: str) -> None:
        """Send keys to the program, all of them.

        A terminal takes only so much in one go: about a thousand bytes on one system and twelve thousand
        on another. The rest is sent as the program reads. It was once sent in one go and never looked
        at again, and a long text arrived cut, without a word. A program that reads nothing for as long as
        a screen has to settle is not waited for any longer: when nothing at all went in, that is a
        refusal, and when a part did, what the program makes of that part is not known.
        """
        self._by_itself.sent()
        data = keys.encode("utf-8")
        # Text that follows text stands in one line, where the terminal holds the line for its program: how
        # much of it was typed is counted. A key begins the count anew, since which keys end a line and
        # which take from it is the program's to say. So does what goes to a program that reads its keys
        # itself: no line is held for that one.
        counted = longest_line(self._fd) is not None and not any(
            ord(char) < 32 or char == "\x7f" for char in keys
        )
        if not counted:
            self._line = 0
        sent, since = 0, time.monotonic()
        while sent < len(data):
            took = 0
            try:
                if self._fd is not None:
                    took = os.write(self._fd, data[sent:])
            except OSError:
                # Full: the program has not read what it was sent before. Or dead, on a system that takes
                # nothing for a dead line: the reading finds that at the next turn of this loop.
                pass
            if took:
                sent, since = sent + took, time.monotonic()
                if counted:
                    self._line += took
                continue
            part = f"the program took {sent} of the {len(data)} bytes that were typed"
            if self._ended or self._fd is None:
                if sent:
                    raise EnvironmentFailure(f"{part}, and its session ended")
                self._require_open()
            if time.monotonic() - since >= self._settle_timeout:
                if sent:
                    raise EnvironmentFailure(f"{part}, and read no more for {self._settle_timeout:g} seconds")
                raise InvalidAction("the program does not read what is typed to it, and nothing was sent")
            await self._sleep(0.005)

    async def _send(self, keys: str) -> Observation:
        """Send keys, and wait for the application to answer and to go quiet again."""
        before = self._outputs
        self._last_output = time.monotonic()
        self._answering = True  # what is written from here on is the answer, until the screen has settled
        try:
            await self._write(keys)
            # A lone Escape to a program that reads the keys of the keypad: what it does with the key, it
            # does later. Read a quarter of a second after the key, the screen was told as unchanged.
            late = self._escape if keys == "\x1b" and self._grid.application_keys else 0.0
            return await self._settle(self._settle_timeout, since=before, first=self._react, least=late)
        finally:
            self._answering = False

    def _busy(self) -> bool:
        layout = self._layout
        if layout.busy is None or layout.status_row is None:
            return False
        return layout.busy in self._grid.text(layout.status_row % self._rows)

    def _is_quiet(self) -> bool:
        return not self._ended and time.monotonic() - self._last_output >= self._quiet and not self._busy()

    async def _settle(
        self, timeout: float, *, since: Optional[int], first: float, least: float = 0.0
    ) -> Observation:
        """Wait until the screen has settled, for at most ``timeout`` seconds.

        With ``since``, the application is first given ``first`` seconds to write anything at all
        in answer to what was sent: silence right after a key is not yet a screen that has settled.
        And no screen counts as settled before ``least`` seconds have gone by, whatever was written.
        """
        started = time.monotonic()
        deadline = started + timeout
        while True:
            now = time.monotonic()
            answered = since is None or self._outputs > since or now - started >= first
            if self._ended:
                return await self._the_end()
            if answered and now - started >= least and self._is_quiet():
                return self._snapshot(stable=True)
            if now >= deadline:
                return self._snapshot(stable=False)
            await self._sleep(0.005)

    async def _the_end(self) -> Observation:
        """The last screen of a program that has ended: what it shows, and how the program ended. It was once
        told as a screen that may still change, and the call after it found the session lost: a program that
        was left as the user asked looked like one that had gone missing. The line is hung up here, so
        nothing is held for a session that is over."""
        process = self._process
        if process is not None and self._exit is None:
            try:
                # The line goes dead a moment before the system says how the program ended.
                self._exit = await asyncio.wait_for(process.wait(), timeout=_EXIT)
            except asyncio.TimeoutError:
                pass  # it closed its terminal and runs on: hanging up ends it
        last = self._snapshot(stable=True, ended=_how_it_ended(self._exit))
        self._end()
        return last

    def _ended_at_once(self) -> str:
        """Why no session was opened, for whoever set the program up: how the program ended, and the last
        thing it said. Nothing was typed to it yet, so what it shows holds no secret that was typed."""
        why = "the program ended before it showed a screen"
        if self._exit:
            why += (
                f", with exit status {self._exit}"
                if self._exit > 0
                else f", by the signal {_signal(self._exit)}"
            )
        last = next((line.strip() for line in reversed(self.lines()) if line.strip()), "")
        return f'{why}. It said last: "{last[:120]}"' if last else why

    async def _sign_on(self, observation: Observation) -> Observation:
        assert self._sign_in is not None
        if self._credentials is None:
            raise EnvironmentFailure("the application asks for a sign-on and no credentials were given")
        for name, secret in (
            (self._sign_in.user_field, self._sign_in.user),
            (self._sign_in.password_field, self._sign_in.password),
        ):
            element = _named(observation, name)
            if element is None:
                raise EnvironmentFailure(f"the sign-on screen has no field {name!r}")
            value = self._credentials(secret)
            if secret == self._sign_in.password:
                self._typed_secrets.add(value)  # no screen shows it from here on
            observation = await self._fill(element, value)
            if observation.ended:
                raise EnvironmentFailure("the program ended while the sign-on was typed")
        before = self._outputs
        after = await self._send(_KEYS["enter"])
        if self._outputs == before:
            # Nothing was written yet. Checking a password can take longer than a key is given to be
            # answered: the application gets the time that a screen has to settle.
            after = await self._settle(self._settle_timeout, since=before, first=self._settle_timeout)
        if after.ended:
            # A program that ends when it is sent a sign-on has not taken it, whatever it said last. It is
            # a refusal, and not a failure that the next try may get past: every try counts against the
            # account.
            raise SignOnRefused("the program ended when the sign-on was sent")
        if self._outputs == before:
            # A refusal keeps every conversation from the application for a long while: only an answer is
            # taken for one.
            raise EnvironmentFailure(
                f"the sign-on was not answered in time: nothing was written for {self._settle_timeout:g} seconds"
            )
        if _named(after, self._sign_in.password_field) is not None:
            raise SignOnRefused("the sign-on was refused")
        return after

    def _prepare(self, action: Action, current: Observation) -> Callable[[], Awaitable[Any]]:
        """Check the action against the screen and return what sends it. Nothing is sent here."""
        if action.name == "press":
            name = str(action.args.get("key"))
            if name not in KEYS and name not in self._layout.keys:
                raise InvalidAction(f"unknown key {action.args.get('key')!r}")
            return lambda: self._send(self._key(name))
        if action.name != "type":
            raise InvalidAction(f"unknown action {action.name!r}")
        element = current.element(str(action.args.get("element")))
        if element is None:
            raise InvalidAction(f"no element {action.args.get('element')!r} on this screen")
        if element.role not in ("field", "cursor") or not element.editable:
            raise InvalidAction(f"{element.role} {element.name!r} cannot be typed into")
        text = action.args.get("text")
        if isinstance(text, Secret):
            if self._credentials is None:
                raise InvalidAction("the action carries a secret and no credentials were given")
            text = self._credentials(text.name)
            self._typed_secrets.add(text)
        if not isinstance(text, str):
            raise InvalidAction("text must be a string")
        if any(ord(char) < 32 or char == "\x7f" for char in text):
            raise InvalidAction("text may not hold a key: use press for keys")
        most, size = longest_line(self._fd), len(text.encode("utf-8"))
        if most is not None and size > most:
            # A line that is cut is another line, and a command that is cut is another command.
            raise InvalidAction(
                f"the program reads whole lines, and a line holds at most {most} bytes on this system: "
                f"the text has {size}, and nothing was sent"
            )
        if element.role == "cursor":
            if most is not None and self._line + size > most:
                # It would go on the line that was typed here since the last key, and the two together
                # would be cut as one long text is.
                raise InvalidAction(
                    f"the program reads whole lines, and a line holds at most {most} bytes on this system: "
                    f"the text has {size} after {self._line} that were typed since the last key, "
                    "and nothing was sent"
                )
            # With nothing to type nothing is sent, and the screen is read as it is. What this gives back is
            # awaited by whoever takes the action, and a screen that is read already cannot be awaited.
            return lambda: self._send(text) if text else self.observe()
        return lambda: self._fill(element, text)

    def _key(self, name: str) -> str:
        """What a key sends. A key of the layout's own stands above the terminal's, and an arrow key has the
        form that the program asked the terminal for."""
        if name not in self._layout.keys and self._grid.application_keys and name in _ASKED_FOR:
            return _ASKED_FOR[name]
        return self._layout.key(name) or ""

    async def _fill(self, element: Element, text: str) -> Observation:
        """Move to the field, empty it, and type. Moving about changes nothing in the application."""
        box = self._boxes.get(element.id)
        if box is None:
            raise InvalidAction(f"field {element.name!r} is not on the screen any more")
        move = self._layout.key(self._layout.next_field) or "\t"
        for _ in range(len(self._boxes) + 1):
            if self._grid.row == box.row and box.first <= self._grid.column <= box.last + 1:
                break
            moved = await self._send(move)
            if moved.ended:
                return moved  # the program ended on the way to the field: that is the news
        else:
            raise InvalidAction(
                f"field {element.name!r} could not be reached with the {self._layout.next_field} key"
            )
        emptied = await self._send(self._layout.key(self._layout.clear_field) or "")
        if emptied.ended or not text:
            return emptied if emptied.ended else self._snapshot(stable=self._is_quiet())
        try:
            return await self._send(text)
        except Refused as exc:
            # The field was emptied a moment ago: of the action as a whole it is not true that nothing was sent.
            raise EnvironmentFailure(
                "the field was emptied, and what was to be typed into it was not taken"
            ) from exc

    def _snapshot(self, *, stable: bool, ended: str = "") -> Observation:
        """Read the grid as the layout says, into what every environment shows.

        ``ended`` says how the program ended, for its last screen. That one is read as every screen is, so
        that it is recognised as they are and a profile hides in it what it hides in them. Only nothing on
        it takes a key: no field can be typed into, and the cursor is no place to type."""
        layout, grid = self._layout, self._grid

        def shown(text: str) -> str:
            return hide(text, self._typed_secrets)

        special = {
            row % self._rows
            for row in (layout.title_row, layout.message_row, layout.status_row)
            if row is not None
        }
        if layout.title_row is None:
            # A program that nobody described: its screens are called what it calls its window, and the
            # program's own name tells where one is.
            title, address = grid.title or self._name, self._name
        else:
            title = grid.text(layout.title_row % self._rows).rstrip()
            code = re.search(layout.code, title) if layout.code else None
            address = shown(code.group(1) if code else title.strip())
            if code:
                title = title[: code.start()]
        said = grid.text(layout.message_row % self._rows).strip() if layout.message_row is not None else ""
        options: List[Element] = []
        entries: List[Element] = []
        fields: List[Tuple[Element, Optional[_Box]]] = []
        # The lines of the text: the rows of each, and what each of those rows holds. A line that was
        # longer than the screen is wide stands in more than one row, and is one line.
        lines: List[Tuple[List[int], List[str]]] = []
        runs_on = False  # the row before this one is a line of the text that goes on in this one
        # The rows that left the screen at its top since the last action come first, numbered below 0:
        # they are text, the beginning of the answer that the screen shows the end of.
        above = len(grid.left)
        every = [*grid.left, *grid.cells]
        for at, cells in enumerate(every):
            row = at - above
            if row in special:
                runs_on = False
                continue
            whole = "".join(cell.char for cell in cells)
            if runs_on:
                # The rest of a line: it is no option and no field, whatever it looks like by itself.
                lines[-1][0].append(row)
                lines[-1][1].append(whole)
                runs_on = _goes_on(cells)
                continue
            line = whole.rstrip()
            if not line.strip():
                continue
            on_screen = row >= 0  # what has left the screen is text: nothing in it can be acted on
            option = re.match(layout.option, line) if layout.option and on_screen else None
            entry = re.match(layout.entry, line) if layout.entry and on_screen and not option else None
            # A field is looked for in the whole row: one that is empty is blanks to the end of it.
            found = (
                list(re.finditer(layout.field, whole))
                if layout.field and on_screen and not (option or entry)
                else []
            )
            if option:
                options.append(Element("", "option", shown(option.group(1)), shown(option.group(2).strip())))
            elif entry:
                entries.append(Element("", "row", shown(entry.group(1)), shown(entry.group(2).strip())))
            elif found:
                # A character may be two columns wide: where a field's value begins is a place in the text,
                # and what is underlined is a place on the screen.
                cells, places = grid.cells[row], grid.places(row)
                for at, field in enumerate(found):
                    first = places[field.start(2)] if field.start(2) < len(places) else self._columns
                    # A field ends where the next one of its line begins.
                    last = places[found[at + 1].start()] if at + 1 < len(found) else self._columns
                    marked = [c for c in range(first, last) if cells[c].underlined]
                    value = (
                        "".join(cells[c].char for c in marked).rstrip() if marked else field.group(2).strip()
                    )
                    if value and layout.hidden and set(value) == {layout.hidden}:
                        value = ""  # a password is shown as stars: its value is not known and not needed
                    box = _Box(row, marked[0], marked[-1]) if marked and not ended else None
                    name = shown(field.group(1).strip())
                    fields.append((Element("", "field", name, shown(value), box is not None), box))
            else:
                lines.append(([row], [whole]))
                runs_on = _goes_on(cells)
        # Of what left the screen, as much is told as a prompt can carry: the newest of it, which is what
        # stands right above the screen. How much is left out is said, so that nobody takes the rest for all.
        gone = [index for index, (rows_of, _) in enumerate(lines) if rows_of[-1] < 0]
        left_out, room = 0, _ABOVE
        for index in reversed(gone):
            room -= len("".join(lines[index][1]).strip()) + 1  # as it is told: without the blanks of its row
            if room < 0:
                left_out = index + 1
                break
        told_of_what_left = ""
        if grid.dropped or left_out:
            told_of_what_left = (
                f"{grid.dropped + len(gone)} lines have scrolled off the screen since the last action, and "
                f"the first {grid.dropped + left_out} of them are not shown."
            )
        del lines[:left_out]
        # A secret that was typed is taken out of the line, and not of its rows: it may stand across two.
        body = [shown("".join(held).strip()) for _, held in lines]
        self._boxes = {}
        numbered: List[Element] = []
        for element, box in (*((e, None) for e in options), *((e, None) for e in entries), *fields):
            identity = f"e{len(numbered) + 1}"
            numbered.append(Element(identity, element.role, element.name, element.value, element.editable))
            if box is not None:
                self._boxes[identity] = box
        # Where the cursor stands outside every field, a program takes what is typed there: a prompt, a
        # command line, a place in a text. It is an element of its own, called the same wherever it
        # stands, and it holds what stands before it in its line: the prompt, and what was typed after
        # it. That is what a key sends, and what a person who is asked about a key has to be shown. Not
        # where the program hides its cursor, and not in a row that the layout sets apart.
        at_row = grid.row
        in_a_field = any(
            b.row == at_row and b.first <= grid.column <= b.last + 1 for b in self._boxes.values()
        )
        its_line = range(0)  # the rows of the line that the cursor stands in, where it is an element
        if grid.cursor_shown and at_row not in special and not in_a_field and not ended:
            # Its line may have run on from the rows above it, also from rows that have left the screen.
            begins = at_row
            while begins > -above and begins - 1 not in special and _goes_on(every[begins - 1 + above]):
                begins -= 1
            before = "".join(cell.char for row in range(begins, at_row) for cell in every[row + above])
            before += "".join(cell.char for cell in grid.cells[at_row][: grid.column])
            identity = f"e{len(numbered) + 1}"
            numbered.append(Element(identity, "cursor", CURSOR, _held(shown(before.strip())), True))
            its_line = range(begins, at_row + 1)
        messages = tuple(told for told in (shown(said), told_of_what_left, ended) if told)
        text = "\n".join(body)
        digest = content_digest(shown(title.strip()), address, numbered, messages, text)
        # A clock that has gone on is the same screen. A reading that differs from the last one only in
        # rows that the program writes anew by itself keeps the version and the digest of the last one:
        # also the first reading on which such a row is known, so that an approval which was asked a
        # moment before it was known still names this screen. What names the screen and its elements has
        # to be as it was: an action is aimed by an id.
        rows = self._drawn
        going: Set[int] = {row for row in range(self._rows) if self._goes(row)}
        # How much has left the screen is part of it: more of the same lines is more, and no clock.
        named = (address, tuple((e.id, e.role, e.name, e.editable) for e in numbered), above + grid.dropped)
        # What the cursor holds is read from where the cursor stands: after a key that only moved the
        # cursor every row is as it was, and what is typed goes elsewhere. So it has to be as it was too.
        # Not where its line is one that the program writes anew by itself: there it goes on with the clock.
        holds = numbered[-1].value if its_line else None
        same = (
            not ended  # the last screen is a screen of its own, whatever stands on it
            and self._read_as is not None
            and self._read_as[0] == named
            and all(
                was == now for row, (was, now) in enumerate(zip(self._read_as[1], rows)) if row not in going
            )
            and (self._read_as[2] == holds or not going.isdisjoint(its_line))
        )
        if not same and digest != self._digest:
            self._version += 1
            self._digest = digest
        self._read_as = (named, rows, holds)
        return make_observation(
            version=self._version,
            stable=stable,
            title=shown(title.strip()),
            address=address,
            elements=numbered,
            messages=messages,
            body=text,
            # Told of the text only. A title, a message and the value of an element are read where they
            # stand, and what a profile hides in an element is not told a second time.
            changing=[]
            if ended
            else [line for line, (rows_of, _) in zip(body, lines) if any(row in going for row in rows_of)],
            digest=self._digest,
            ended=bool(ended),
        )


def _named(observation: Observation, name: str) -> Optional[Element]:
    return next((e for e in observation.elements if e.role == "field" and e.name == name), None)


# ── The terminal as a kind that a site names in its settings ─────────────────

_SETTINGS = (
    "command",
    "layout",
    "sign_in",
    "rows",
    "columns",
    "settle_seconds",
    "start_seconds",
    "quiet_seconds",
    "react_seconds",
    "escape_seconds",
    "variables",
)
_SECONDS = ("settle_seconds", "start_seconds", "quiet_seconds", "react_seconds")


def check(settings: Mapping[str, Any]) -> List[str]:
    """What is wrong with the settings of a terminal site, as far as can be told without starting its program."""
    wrong = [f"the terminal kind has no setting {name!r}" for name in settings if name not in _SETTINGS]
    command = settings.get("command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        wrong.append("command is missing: the program to start and its arguments, as a list")
    if "layout" in settings and settings["layout"] != "plain":
        try:
            Layout.model_validate(settings["layout"])
        except ValueError as exc:
            errors = getattr(exc, "errors", lambda: [])()
            said = [
                f"layout.{'.'.join(str(p) for p in e['loc'])}: {e['msg'].removeprefix('Value error, ')}"
                for e in errors
            ]
            wrong += [line.replace("layout.: ", "layout: ") for line in said] or [f"layout: {exc}"]
    sign_in = settings.get("sign_in")
    if sign_in is not None and (
        not isinstance(sign_in, dict) or any(k not in SignIn.__dataclass_fields__ for k in sign_in)
    ):
        wrong.append("sign_in holds user_field, password_field, user and password, and nothing else")
    for name in ("rows", "columns"):
        if name in settings and (
            not isinstance(settings[name], int) or isinstance(settings[name], bool) or settings[name] < 1
        ):
            wrong.append(f"{name} has to be a whole number of 1 or more")
    for name in _SECONDS:
        given = settings.get(name, 1)
        if isinstance(given, bool) or not isinstance(given, (int, float)) or given <= 0:
            wrong.append(f"{name} has to be a number of seconds above 0")
    named = settings.get("variables", [])
    if not isinstance(named, list) or not all(isinstance(name, str) and name for name in named):
        wrong.append(
            "variables has to be a list of names: the variables of this process that the program needs"
        )
    late = settings.get("escape_seconds", 0)
    if isinstance(late, bool) or not isinstance(late, (int, float)) or late < 0:
        wrong.append("escape_seconds has to be a number of seconds, 0 or more")
    return wrong


def source(settings: Mapping[str, Any], credentials: Optional[Callable[[str], str]] = None) -> Any:
    """The terminal kind: every session starts the site's program on a terminal of its own."""
    from .kinds import Source

    wrong = check(settings)
    if wrong:
        raise ValueError("; ".join(wrong))
    # "plain" is the layout of a program that nobody described: no row is set apart, and no line is a field.
    layout = (
        Layout.plain()
        if settings.get("layout") == "plain"
        else Layout.model_validate(settings.get("layout") or {})
    )
    sign_in = SignIn(**settings["sign_in"]) if settings.get("sign_in") else None
    options = {
        name: float(settings[key])
        for name, key in (
            ("settle_timeout", "settle_seconds"),
            ("start_timeout", "start_seconds"),
            ("quiet", "quiet_seconds"),
            ("react", "react_seconds"),
            ("escape", "escape_seconds"),
        )
        if key in settings
    }
    sizes = {name: int(settings[name]) for name in ("rows", "columns") if name in settings}
    variables = tuple(settings.get("variables") or ())

    def make() -> TerminalEnvironment:
        return TerminalEnvironment(
            settings["command"],
            layout=layout,
            credentials=credentials,
            sign_in=sign_in,
            variables=variables,
            **sizes,
            **options,
        )

    return Source(make=make)


source.check = check  # type: ignore[attr-defined]

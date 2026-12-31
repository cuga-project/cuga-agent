"""The terminal environment: what a character terminal shows, and the order desk as a real terminal program.

The first part needs nothing but strings. The second starts the order desk on a
pseudo-terminal of its own, a process per session, and operates it through
nothing but characters. It needs a system with pseudo-terminals.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import os
import re
import shutil
import sqlite3
import signal
import sys
from typing import Any, List

import pytest

from cuga.backend.computer_use import (
    SignOnRefused,
    Action,
    Effect,
    Element,
    EnvironmentFailure,
    Executor,
    Gate,
    GateRules,
    InvalidAction,
    MemoryJournal,
    Profile,
    Refused,
    Secret,
    SessionClosed,
    SessionEnded,
    SessionKey,
    SessionRegistry,
    StaleObservation,
    Status,
)
from cuga.backend.computer_use.executor import Approval
from cuga.backend.computer_use.terminal import KEYS, PRESS, TYPE, Grid, Layout, SignIn, TerminalEnvironment
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.contract import check_environment, check_stall
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.order_desk_terminal import LAYOUT, Program, draw, keys
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen

pytestmark = pytest.mark.unit
needs_a_terminal = pytest.mark.skipif(
    sys.platform == "win32", reason="there are no pseudo-terminals on this system"
)

CREDENTIALS = {
    "user": "clerk",
    "password": "open-sesame",  # pragma: allowlist secret
    "note": "kept-out-of-sight",
}
PROGRAM = [sys.executable, "-m", "cuga.backend.computer_use.testing.order_desk_terminal"]
# The desk is a module of this project, and a program is not given the variables of the process that
# starts it: where this process finds the project through a variable, the desk is given that one.
FOUND_AS_HERE = ("PYTHONPATH",)


# ── What a character terminal shows ──────────────────────────────────────────


def shown(grid: Grid) -> List[str]:
    return [grid.text(row).rstrip() for row in range(grid.rows) if grid.text(row).strip()]


def test_characters_go_where_the_cursor_is_and_a_full_line_goes_on_in_the_next():
    grid = Grid(rows=3, columns=5)

    grid.feed("abcdefg\r\nxy")

    assert shown(grid) == ["abcde", "fg", "xy"]
    assert (grid.row, grid.column) == (2, 2)


def test_the_last_line_moves_everything_up():
    grid = Grid(rows=2, columns=6)

    grid.feed("one\r\ntwo\r\nthree")

    assert shown(grid) == ["two", "three"]


def test_the_cursor_is_placed_and_moved_by_control_sequences():
    grid = Grid(rows=5, columns=20)

    grid.feed("\x1b[2;5Hat")  # row 2, column 5, counted from 1
    grid.feed("\x1b[A\x1b[3Dup")  # up one, back three
    grid.feed("\x1b[4;1H\x1b[2Cin")  # row 4, forward two
    grid.feed("\x1b[5d\x1b[9Gend")  # row 5, column 9
    grid.feed("\x1b[H!")  # home

    assert [grid.text(row).rstrip() for row in range(5)] == ["!  up", "    at", "", "  in", "        end"]


def test_erasing_takes_a_part_of_a_line_or_of_the_screen():
    def filled():
        grid = Grid(rows=3, columns=4)
        grid.feed("aaaa\r\nbbbb\r\ncccc\x1b[2;2H")
        return grid

    cases = {
        "\x1b[K": ["aaaa", "b", "cccc"],
        "\x1b[1K": ["aaaa", "  bb", "cccc"],
        "\x1b[2K": ["aaaa", "", "cccc"],
    }
    cases.update({"\x1b[J": ["aaaa", "b", ""], "\x1b[1J": ["", "  bb", "cccc"], "\x1b[2J": ["", "", ""]})
    for sequence, expected in cases.items():
        grid = filled()
        grid.feed(sequence)
        assert [grid.text(row).rstrip() for row in range(3)] == expected, repr(sequence)


def goes_on(grid: Grid) -> List[bool]:
    return [grid.goes_on(row) for row in range(grid.rows)]


def test_a_row_that_a_line_was_wrapped_out_of_goes_on_in_the_next_one():
    """A terminal holds rows, and a line that is longer than the screen is wide is written in more than
    one. The terminal takes note of where it let a line run on, as every terminal does: read row by row,
    such a line is two lines, and a word or a number at its fold is two."""
    wrapped, ended, exact = Grid(rows=3, columns=5), Grid(rows=3, columns=5), Grid(rows=3, columns=5)

    wrapped.feed("abcdefg\r\nxy")
    ended.feed("abc\r\ndefg")
    exact.feed("abcde\r\nfg")  # full to its last place, and ended there by the program

    assert shown(wrapped) == ["abcde", "fg", "xy"] and goes_on(wrapped) == [True, False, False]
    assert goes_on(ended) == [False, False, False] and goes_on(exact) == [False, False, False]


@pytest.mark.parametrize("fold", [" \x08", " \r"])
def test_a_line_that_a_program_folds_at_the_edge_by_itself_goes_on_as_well(fold):
    """A program that edits its own command line writes up to the edge, and then a blank that the terminal
    wraps, and steps back onto it: one such program steps back one place, and another to the start of the row."""
    grid = Grid(rows=3, columns=5)

    grid.feed("abcde" + fold + "fg")

    assert shown(grid) == ["abcde", "fg"] and goes_on(grid) == [True, False, False]
    assert (grid.row, grid.column) == (1, 2)


def test_a_row_goes_on_no_longer_once_its_end_or_the_start_of_the_next_one_is_taken_away():
    def folded() -> Grid:
        grid = Grid(rows=3, columns=5)
        grid.feed("abcdefg")
        return grid

    cases = {
        "\x1b[1;3H\x1b[K": "its end is erased",
        "\x1b[1;1H\x1b[2K": "the row is erased",
        "\x1b[2;2H\x1b[1K": "the start of the next row is erased",
        "\x1b[2;1H\x1b[2K": "the next row is erased",
        "\x1b[2J": "the screen is erased",
        "\x1b[1;2H\x1b[P": "a character is taken out of it, and its end moves",
        "\x1b[1;2H\x1b[@": "a character is put into it, and its end moves",
        "\x1b[1;2H\x1b[4hX": "a character is typed into it while the terminal inserts, and its end moves",
        "\x1b[1;4H\x1b[2X": "its last places are blanked",
        "\x1b[1;1HABCDE\r\n": "it is written anew to its last place, and ended there",
        "\x1bc": "the terminal is set back to how it starts",
    }
    for sequence, why in cases.items():
        grid = folded()
        grid.feed(sequence)
        assert not grid.goes_on(0), why
    for sequence, why in {
        "\x1b[1;2HX": "a place in the middle of it is written over",
        "\x1b[2;2H\x1b[K": "the end of the next row is erased",
        "\x1b[3;1Hxy": "another row is written",
        "\x1b[1;1HABCDEFG": "the whole line is written anew, and runs on again",
    }.items():
        grid = folded()
        grid.feed(sequence)
        assert grid.goes_on(0), why


def test_that_a_row_goes_on_stays_with_the_row_when_the_rows_move():
    grid = Grid(rows=3, columns=5)

    grid.feed("one\r\nabcdefg")  # the second row goes on in the third
    before = goes_on(grid)
    grid.feed("\r\nlast")  # the screen is full: everything moves up by one row
    moved = goes_on(grid)
    grid.feed("\x1b[?1049h")  # a screen of the program's own, empty
    own = goes_on(grid)
    grid.feed("\x1b[?1049l")
    back = goes_on(grid)

    assert before == [False, True, False] and moved == [True, False, False]
    assert shown(grid) == ["abcde", "fg", "last"]
    assert own == [False, False, False] and back == moved


def left(grid: Grid) -> List[str]:
    return ["".join(cell.char for cell in row).rstrip() for row in grid.left]


def test_the_rows_that_leave_the_screen_at_its_top_are_kept():
    """A program that writes line after line pushes the screen up, and what leaves at the top is what it
    said first. A terminal keeps those rows for whoever scrolls back. Here they are kept for whoever reads
    the answer to a key, which is longer than the screen as often as not."""
    grid = Grid(rows=3, columns=10)

    grid.feed("one\r\ntwo\r\nthree\r\nfour\r\nfive")

    assert shown(grid) == ["three", "four", "five"] and left(grid) == ["one", "two"]
    grid.forget_what_left()
    grid.feed("\r\nsix")
    assert left(grid) == ["three"] and grid.dropped == 0


def test_only_what_scrolls_off_the_whole_of_the_ordinary_screen_is_kept_and_a_cleared_screen_keeps_nothing():
    def scrolled(first: str = "", then: str = "") -> List[str]:
        grid = Grid(rows=3, columns=10)
        grid.feed(first + "one\r\ntwo\r\nthree\r\nfour" + then)
        return left(grid)

    assert scrolled() == ["one"]
    assert scrolled("\x1b[2;3r") == [], "a part of the screen that scrolls: its rows are not the top of it"
    assert scrolled("\x1b[?1049h") == [], "a screen of the program's own: it draws it, and writes no lines"
    assert scrolled(then="\x1b[2J") == [], "the program cleared the screen: it begins anew"
    assert scrolled(then="\x1b[?1049h") == [], "and so it does on a screen of its own"
    assert scrolled(then="\x1b[H\x1bM") == ["one"], "moving the screen down takes nothing off its top"


def test_of_the_rows_that_left_the_newest_are_kept_and_the_rest_are_counted():
    grid = Grid(rows=2, columns=10)

    grid.feed("".join(f"{number}\r\n" for number in range(1, 701)))

    assert len(grid.left) == 500 and grid.dropped == 199
    assert left(grid)[0] == "200" and left(grid)[-1] == "699" and shown(grid) == ["700"]
    grid.forget_what_left()
    assert len(grid.left) == 0 and grid.dropped == 0


def test_how_a_character_is_drawn_is_kept_with_it():
    grid = Grid(rows=1, columns=12)

    grid.feed("a\x1b[4mb\x1b[24mc\x1b[1;7md\x1b[0me\x1b[31;4mf")

    drawn = [(c.char, c.underlined, c.reversed, c.bold) for c in grid.cells[0][:6]]
    assert drawn == [
        ("a", False, False, False),
        ("b", True, False, False),
        ("c", False, False, False),
        ("d", False, True, True),
        ("e", False, False, False),
        ("f", True, False, False),  # a colour is read past, and the underline next to it is kept
    ]


def test_a_sequence_that_arrives_in_two_pieces_is_put_together():
    grid = Grid(rows=2, columns=10)

    for piece in ("ab\x1b", "[2;", "3Hcd\x1b]0;a title", "\x07ef\x1b(Bg"):
        grid.feed(piece)

    assert shown(grid) == ["ab", "  cdefg"], (
        "a title for the window and a choice of character set leave no mark"
    )


def test_what_the_grid_does_not_know_is_read_past():
    grid = Grid(rows=2, columns=10)

    grid.feed("a\x1b[?25l\x1b[38;5;200mb\x1b[5 qc\x07\x1b=d")

    assert shown(grid) == ["abcd"]


def test_the_numbers_of_a_colour_are_not_read_as_other_ways_of_drawing():
    """A colour is given by a number from a table, or by red, green and blue. In 38;5;4 the 4 is a colour, and
    not underline, which is how a terminal program marks a field."""
    grid = Grid(rows=1, columns=6)

    grid.feed("\x1b[38;5;4ma\x1b[48;2;7;4;1mb\x1b[0;4mc")

    drawn = [(c.char, c.underlined, c.reversed, c.bold) for c in grid.cells[0][:3]]
    assert drawn == [("a", False, False, False), ("b", False, False, False), ("c", True, False, False)]


def lines(grid: Grid) -> List[str]:
    return [grid.text(row).rstrip() for row in range(grid.rows)]


def test_curses_on_an_xterm_repeats_erases_inserts_and_deletes_in_place():
    """What curses writes for a terminal of the xterm kind, which is the kind a session says it is."""

    def at_b(*rows: str) -> Grid:
        grid = Grid(rows=4, columns=8)
        grid.feed("\r\n".join(rows) + "\x1b[1;2H")
        return grid

    repeated = Grid(rows=1, columns=8)
    repeated.feed("-\x1b[5b")
    assert lines(repeated) == ["------"], "a character, and how many times more"
    cases = {
        "\x1b[3X": ["a   ef", "two", "three", ""],
        "\x1b[2@": ["a  bcdef", "two", "three", ""],
        "\x1b[2P": ["adef", "two", "three", ""],
        "\x1b[2;1H\x1b[1L": ["abcdef", "", "two", "three"],
        "\x1b[1M": ["two", "three", "", ""],
    }
    for sequence, expected in cases.items():
        grid = at_b("abcdef", "two", "three")
        grid.feed(sequence)
        assert lines(grid) == expected, repr(sequence)


def test_curses_on_an_xterm_scrolls_a_part_of_the_screen():
    """A program keeps a head and a foot in place and scrolls the lines between them."""

    def framed() -> Grid:
        grid = Grid(rows=4, columns=8)
        grid.feed("head\r\na\r\nb\r\nfoot\x1b[2;3r")
        return grid

    cases = {
        "\x1b[3;1H\n": ["head", "b", "", "foot"],  # a new line at the foot of the part
        "\x1b[3;1H\x1bD": ["head", "b", "", "foot"],  # the same, as a command
        "\x1b[2;1H\x1bM": ["head", "", "a", "foot"],  # back up a line at the head of the part
        "\x1b[1S": ["head", "b", "", "foot"],
        "\x1b[1T": ["head", "", "a", "foot"],
        "\x1b[2;1H\x1b[1L": ["head", "", "a", "foot"],
        "\x1b[2;1H\x1b[1M": ["head", "b", "", "foot"],
        "\x1b[r\x1b[4;1H\n": ["a", "b", "foot", ""],  # the whole screen again
    }
    for sequence, expected in cases.items():
        grid = framed()
        grid.feed(sequence)
        assert lines(grid) == expected, repr(sequence)


def test_a_program_that_switches_to_its_own_screen_starts_from_an_empty_one():
    grid = Grid(rows=2, columns=10)

    grid.feed("shell$ \x1b[?1049hmenu")

    assert shown(grid) == ["menu"]


def test_a_program_gets_the_screen_before_its_own_back_when_it_leaves(tmp_path):
    """A full-screen program draws on a screen of its own, and what stood there before is there again when
    it has ended: the list of a menu, under the editor that was started from it."""
    grid = Grid(rows=3, columns=12)
    grid.feed("1. Edit\r\n2. Leave\r\nChoice: ")

    grid.feed("\x1b[?1049h\x1b[Hthe editor")
    assert lines(grid) == ["the editor", "", ""]

    grid.feed("\x1b[?1049l")
    assert lines(grid) == ["1. Edit", "2. Leave", "Choice:"]
    grid.feed("2")
    assert lines(grid)[2] == "Choice: 2", "and the cursor stands where it stood"


def test_the_set_of_characters_that_draws_lines_is_drawn_as_lines():
    """A program draws a frame with the letters l, q, k, x, m and j, after it has switched to the set of
    characters in which those are corners and lines. Read as letters, a frame is noise around every field."""
    grid = Grid(rows=3, columns=8)

    grid.feed("\x1b(0lqqk\r\nx\x1b(BOK\x1b(0x\r\nmqqj\x1b(B q")

    assert lines(grid) == ["┌──┐", "│OK│", "└──┘ q"]

    # The other way a program has: it names the drawing set as its second one, and shifts to it and back.
    other = Grid(rows=1, columns=8)
    other.feed("\x1b)0a\x0eqx\x0fqx")
    assert lines(other) == ["a─│qx"]


def test_in_insert_mode_what_is_written_pushes_the_rest_of_the_row_along():
    """An editor that types into the middle of a line switches the terminal to inserting. Written over what
    stood there, the line would lose as many characters as were typed."""
    grid = Grid(rows=1, columns=12)
    grid.feed("note 01\r")

    grid.feed("\x1b[4hhey \x1b[4l")
    assert lines(grid) == ["hey note 01"]

    grid.feed("\rHEY")
    assert lines(grid) == ["HEY note 01"], (
        "and when inserting is switched off again, characters are written over"
    )
    grid.feed("\r\x1b[4h123456")
    assert lines(grid) == ["123456HEY no"], "what is pushed past the end of the row is gone"


def test_only_a_plain_m_says_how_characters_are_drawn():
    """An editor writes ESC [ > 4 ; 2 m to say how keys are to be sent, and asks for it with ESC [ ? 4 m.
    Read as the plain sequence, the 4 switches underline on, and underline is how a field is known."""
    grid = Grid(rows=1, columns=6)

    grid.feed("\x1b[>4;2ma\x1b[?4mb\x1b[4%mc\x1b[4md")

    assert [cell.underlined for cell in grid.cells[0][:4]] == [False, False, False, True]
    assert not grid.unknown, "the first two are known, and nothing is to be done for them"


def test_a_string_that_a_program_sends_to_the_terminal_itself_is_not_drawn():
    grid = Grid(rows=1, columns=20)

    for piece in (
        "a\x1bP+q544e\x1b\\b",
        "\x1b_for an application\x1b\\c\x1b^private",
        "\x1b\\d\x1bXstart\x1b\\e",
    ):
        grid.feed(piece)

    assert lines(grid) == ["abcde"]


def test_a_string_for_the_terminal_that_never_ends_does_not_swallow_the_screen():
    """A program that is cut off in the middle of such a string, or writes one that this terminal does not
    know how to end, would else never be read again."""
    grid = Grid(rows=1, columns=20)

    grid.feed("a\x1bP" + "x" * 5000)
    grid.feed("b")

    assert lines(grid) == ["ab"] and grid.unknown == {"a string that did not end": 1}


def test_a_character_takes_as_many_places_as_it_is_wide():
    """A character of an East Asian script takes two columns, and a mark that is put on the letter before it
    takes none. A program places what follows by columns: with every character in one place, a field
    after such text is read from the wrong columns."""
    grid = Grid(rows=2, columns=10)

    grid.feed("日本\x1b[1;6HX\r\ncafe\u0301\x1b[2;5H!")

    assert lines(grid) == ["日本 X", "cafe\u0301!"]
    assert grid.places(1)[:6] == [0, 1, 2, 3, 3, 4], "the mark stands in the place of its letter"
    assert [cell.char for cell in grid.cells[0][:6]] == ["日", "", "本", "", " ", "X"]
    grid.feed("\x1b[1;2Ha")
    assert lines(grid)[0] == " a本 X", "half of a wide character that is written over leaves no half behind"
    grid.feed("\x1b[1;3Hb")
    assert lines(grid)[0] == " ab  X" and len(grid.places(0)) == 10, "nor does the other half"
    marked = Grid(rows=1, columns=6)
    marked.feed("か\u3099x")
    assert [cell.char for cell in marked.cells[0][:3]] == ["か\u3099", "", "x"], "a mark on a wide letter"

    edge = Grid(rows=2, columns=3)
    edge.feed("ab日")
    assert lines(edge) == ["ab", "日"], "one that does not fit at the end of a row goes to the next"


def test_a_row_that_is_full_stays_as_it_is_when_the_program_switched_wrapping_off():
    grid = Grid(rows=2, columns=4)

    grid.feed("\x1b[?7labcdef")
    assert lines(grid) == ["abcf", ""]

    grid.feed("\x1b[?7h\rabcdef")
    assert lines(grid) == ["abcd", "ef"]


def test_the_cursor_moves_by_lines_columns_and_tab_stops():
    grid = Grid(rows=4, columns=20)

    grid.feed("\x1b[2;5Ha\x1b[Eb\x1b[2Fc\x1b[4`d\x1b[2ae\x1b[2ef\x1b[Ig\x1b[2Zh")

    assert lines(grid) == ["c  d  e", "    a", "b      fh       g", ""]


def test_the_terminal_answers_the_few_questions_that_have_an_answer():
    """A program asks where the cursor is, whether the terminal is well, and what kind of terminal it is.
    One that gets no answer waits for it, or draws for a terminal that it guessed."""
    answered = []
    grid = Grid(rows=5, columns=20, answer=answered.append)

    grid.feed("\x1b[3;7H\x1b[6n\x1b[5n\x1b[c\x1b[>c\x1b[0c\x1bZ")

    assert answered == ["\x1b[3;7R", "\x1b[0n", "\x1b[?1;2c", "\x1b[>1;95;0c", "\x1b[?1;2c", "\x1b[?1;2c"]
    assert not grid.unknown

    silent = Grid(rows=2, columns=5)
    silent.feed("\x1b[6na")
    assert lines(silent) == ["a", ""], "a grid that nobody listens to reads the question past"


def test_the_grid_knows_whether_the_cursor_is_shown_and_how_the_arrow_keys_are_to_be_sent():
    grid = Grid(rows=1, columns=5)
    assert grid.cursor_shown and not grid.application_keys

    grid.feed("\x1b[?25l\x1b[?1h")
    assert not grid.cursor_shown and grid.application_keys

    grid.feed("\x1b[?25h\x1b[?1l")
    assert grid.cursor_shown and not grid.application_keys


def test_the_name_that_a_program_gives_its_window_is_kept():
    grid = Grid(rows=1, columns=10)

    grid.feed("\x1b]0;notes.txt - the editor\x07a\x1b]2;orders\x1b\\b\x1b]11;?\x07c")

    assert grid.title == "orders" and lines(grid) == ["abc"]


def test_what_the_grid_does_not_know_is_counted_and_what_changes_no_text_is_not():
    """Most of what a program writes besides text changes nothing that is read: how the cursor looks, how
    the mouse reports, how a paste is marked. That is known, and nothing is done for it. What is not known
    may have changed what the screen shows, so it is counted, for whoever has to look into a wrong reading."""
    grid = Grid(rows=2, columns=10)

    grid.feed(
        "\x1b[?2004h\x1b[?1000h\x1b[?12l\x1b[22;2t\x1b[2 q\x1b=\x1b>\x1b[?1004h\x1b[?1034h\x1b[3J\x1b[?u"
    )
    assert not grid.unknown

    grid.feed("a\x1b[?6h\x1b[20h\x1b[1;2$x\x1bNb\x1b[?6h\x1b[5i")
    assert lines(grid)[0] == "ab", "it is read past all the same"
    assert grid.unknown == {"ESC [ ?6 h": 2, "ESC [ 20 h": 1, "ESC [ 1;2 $x": 1, "ESC N": 1, "ESC [ 5 i": 1}


@pytest.mark.parametrize("reset", ["\x1b[!p", "\x1bc"])
def test_a_program_that_puts_the_terminal_back_as_it_started_gets_every_way_of_writing_back(reset):
    grid = Grid(rows=2, columns=4)
    grid.feed("\x1b[4h\x1b(0\x1b[?7l\x1b[?25l\x1b[?1h\x1b[4m\x1b[1;1r")

    grid.feed(f"{reset}\x1b[Hqqqqq\rx")

    assert lines(grid) == ["qqqq", "x"], "as letters, going on in the next row, and written over there"
    assert grid.cursor_shown and not grid.application_keys and not grid.cells[0][0].underlined


# What nine programs of this machine wrote on 2026-12-23 besides text: two editors, a pager, the manual, a
# database's command line, a list of processes that redraws itself, and a program that draws a box.
WRITTEN_BY_REAL_PROGRAMS = [
    "\x1b[5;10H",
    "\x1b[H",
    "\x1b[1m",
    "\x1b[m",
    "\x1b[0;7m",
    "\x1b[K",
    "\x1b[12C",
    "\x1b[7d",
    "\x1bM",
    "\x1b[?25l",
    "\x1b[?25h",
    "\x1b(B",
    "\x1b(0",
    "\x1b[4l",
    "\x1b[4h",
    "\x1b[1;23r",
    "\x1b[9G",
    "\x1b[?1049h",
    "\x1b[?1049l",
    "\x1b[?1h",
    "\x1b[?1l",
    "\x1b=",
    "\x1b>",
    "\x1b[2J",
    "\x1b[J",
    "\x1b[?2004h",
    "\x1b[?2004l",
    "\x1b[>4;2m",
    "\x1b[>4;m",
    "\x1b[?4m",
    "\x1b[?12h",
    "\x1b[?12l",
    "\x1b[22;2t",
    "\x1b[22;1t",
    "\x1b[23;2t",
    "\x1b[23;1t",
    "\x1b[6n",
    "\x1b[2M",
    "\x1b[L",
    "\x1b[?7h",
    "\x1b[3P",
    "\x1b[?1004h",
    "\x1b[?1004l",
    "\x1bP+q436f\x1b\\",
    "\x1b[0%m",
    "\x1b[>c",
    "\x1b[?1034h",
]


@pytest.mark.parametrize("written", WRITTEN_BY_REAL_PROGRAMS)
def test_what_real_programs_wrote_is_known(written):
    grid = Grid(rows=24, columns=80, answer=lambda _answer: None)

    grid.feed(f"a{written}")

    assert not grid.unknown, written
    assert "".join(lines(grid)).strip("a") == "", "and none of it is drawn"


# ── The order desk as a terminal program, without a terminal ─────────────────


def test_the_program_draws_a_field_underlined_and_leaves_the_cursor_in_it():
    program = Program(OrderDesk(signed_on=True))
    grid = Grid()

    grid.feed(draw(program.screen(), program.current))

    assert shown(grid)[0].split() == ["Order", "desk:", "main", "menu", "MENU"]
    assert "  1. List orders" in shown(grid) and grid.text(6).startswith("  Option: ")
    assert [c.underlined for c in grid.cells[6][8:12]] == [False, False, True, True], (
        "the value, not its label"
    )
    assert (grid.row, grid.column) == (6, 10), "the cursor stands at the start of the field"


def test_the_program_reads_keys_from_what_arrives():
    assert keys(b"ab\t\x1b[Z\r\x7f\x15") == ["a", "b", "tab", "back_tab", "enter", "backspace", "clear"]
    assert keys(b"\x1b") == ["escape"] and keys(b"\x1b[6~\x1b[5~") == ["page_down", "page_up"]
    assert keys(b"\x1b[1;5Cx") == ["x"], "a sequence it does not know is read past"
    assert keys(b"\x03") == ["quit"]


def test_the_program_reads_a_letter_of_more_than_one_byte_as_one_key():
    """A terminal sends a letter that is not of the English alphabet as two bytes or more. Each byte was
    read as a key of its own, and none of them is a letter."""
    assert keys("é".encode("utf-8")) == ["é"]
    assert keys("Zoë €9\r".encode("utf-8")) == ["Z", "o", "ë", " ", "€", "9", "enter"]

    # What arrives is read as it comes, and a letter may come in two readings.
    letters = codecs.getincrementaldecoder("utf-8")("replace")
    euro = "€".encode("utf-8")
    assert keys(b"a" + euro[:2], letters) == ["a"], "the letter has not all arrived"
    assert keys(euro[2:] + b"\t", letters) == ["€", "tab"]


def test_the_program_types_into_the_current_field_and_moves_between_fields():
    program = Program(OrderDesk())
    for key in "clerk":
        program.take(key)
    program.take("tab")
    for key in "open-sesamX":
        program.take(key)
    program.take("backspace")
    program.take("e")
    program.take("enter")

    assert program.screen().code == "MENU" and program.current == "Option"
    program.take("7")
    program.take("clear")
    assert program.screen().fields[0].value == ""
    assert program.take("quit") is False


# ── The terminal environment on the program ──────────────────────────────────


def terminal(*arguments: str, **options: Any) -> TerminalEnvironment:
    settings = {"layout": LAYOUT, "credentials": CREDENTIALS.__getitem__, "sign_in": SignIn(), **options}
    return TerminalEnvironment([*PROGRAM, *arguments], variables=FOUND_AS_HERE, **settings)


def field(observation, name: str):
    return next(e for e in observation.elements if e.role == "field" and e.name == name)


def typing(observation, name: str, text: Any) -> Action:
    return Action("type", {"element": field(observation, name).id, "text": text})


ENTER = Action("press", {"key": "enter"})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


@needs_a_terminal
async def test_the_terminal_environment_keeps_the_contract():
    passed = await check_environment(lambda: terminal(), change=lambda seen: typing(seen, "Option", "2"))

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


@needs_a_terminal
async def test_an_application_that_stays_busy_is_reported_as_not_settled_and_waiting_shows_the_result():
    # Busy for three seconds, and waited for during one. The margins are wide on purpose: on a machine
    # that is busy itself, a tight one makes the test fail and says nothing about the environment.
    environment = terminal("--busy-ticks", "60", settle_timeout=1.0)
    menu = await environment.open()
    try:
        new = await do(environment, await do(environment, menu, typing(menu, "Option", "3")), ENTER)
        for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
            new = await do(environment, new, typing(new, name, text))

        busy = await do(environment, new, ENTER)

        assert busy.stable is False and busy.messages == ("Working",)
        done = await environment.wait(timeout=30.0)
        assert done.stable and done.messages == ("Order 1189 created",)
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_letter_of_more_than_one_byte_arrives_in_the_program_as_it_was_typed():
    environment = terminal("--signed-on")
    menu = await environment.open()
    try:
        new = await do(environment, await do(environment, menu, typing(menu, "Option", "3")), ENTER)

        typed = await do(environment, new, typing(new, "Customer", "Zoë, café"))

        assert field(typed, "Customer").value == "Zoë, café"
    finally:
        await environment.close()


@needs_a_terminal
async def test_an_application_that_never_settles_still_gives_the_screen_back():
    session = terminal("--busy-ticks", "1000", "--signed-on", settle_timeout=1.0)

    async def to_the_send(first):
        new = await do(session, await do(session, first, typing(first, "Option", "3")), ENTER)
        for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
            new = await do(session, new, typing(new, name, text))
        return new

    first = await session.open()
    filled = await to_the_send(first)
    session.open = lambda: _already(filled)  # the check opens the session itself: it is open, and filled in

    after = await check_stall(lambda: session, stall=lambda observation: ENTER)

    assert after.stable is False and after.messages == ("Working",)


async def _already(observation):
    return observation


@needs_a_terminal
async def test_the_terminal_shows_what_the_same_application_shows_without_one():
    """Screen by screen, the grid of characters is read back into the fields, options, entries, messages and
    text that the application holds. Only the characters passed between the two."""
    plain = InMemoryTextScreen(OrderDesk(), credentials=CREDENTIALS.__getitem__)
    behind_a_terminal = terminal()
    here, there = await plain.open(), await behind_a_terminal.open()
    walk = [
        ("Option", "1"),
        ENTER,
        Action("press", {"key": "page_down"}),
        Action("press", {"key": "escape"}),
        ("Option", "2"),
        ENTER,
        ("Order number", "1182"),
        ENTER,
        ("Command", "C"),
        ENTER,
        ("Reason", "the customer asked"),
        ("Confirm", "YES"),
        ENTER,
    ]

    def content(seen):
        elements = [(e.role, e.name, e.value, e.editable) for e in seen.elements]
        return seen.title, seen.address, elements, seen.messages, seen.body, seen.stable

    try:
        assert content(there) == content(here)
        for step in walk:
            here = await do(plain, here, step if isinstance(step, Action) else typing(here, *step))
            there = await do(
                behind_a_terminal, there, step if isinstance(step, Action) else typing(there, *step)
            )
            assert content(there) == content(here), step
        assert here.messages == ("Order 1182 cancelled. Refund 147.00",)
    finally:
        await behind_a_terminal.close()


@needs_a_terminal
async def test_the_procedure_of_the_application_runs_by_code_through_the_terminal():
    """The profile and the procedure are the ones that were written for the application without a terminal."""
    sessions, journal = SessionRegistry(), MemoryJournal()
    executor = Executor(sessions=sessions, journal=journal, gate=Gate(GateRules()), settle_timeout=2.0)
    key = SessionKey("", "conversation-1", "order-desk")

    asked = await executor.start(
        key,
        environment=lambda: terminal(),
        profile=desk_data.profile(),
        procedure=desk_data.procedure(desk_data.CANCEL_ORDER),
        params={"order": "1182", "reason": "the customer asked"},
    )
    assert asked.status is Status.APPROVAL_NEEDED and asked.step == "confirm", asked.reason
    assert "Cancel order 1182 for Dana Levi?" in asked.request.summary
    done = await executor.resume(key, approval=Approval(request=asked.request.id, approved=True, by="dana"))
    await sessions.close_all()

    assert done.status is Status.DONE, done.reason
    assert done.values == {"refund": "147.00", "status": "cancelled"} and done.actions == 10


@needs_a_terminal
async def test_a_password_is_never_shown_and_a_secret_that_was_typed_does_not_come_back():
    environment = terminal(sign_in=None)
    sign_on = await environment.open()
    try:
        assert [e.name for e in sign_on.elements] == ["User", "Password"]
        typed = await do(environment, sign_on, typing(sign_on, "User", "clerk"))
        typed = await do(environment, typed, typing(typed, "Password", Secret("password")))
        assert field(typed, "Password").value == "", "it shows as stars, and stars are not a value"
        menu = await do(environment, typed, ENTER)
        find = await do(environment, await do(environment, menu, typing(menu, "Option", "2")), ENTER)

        named = await do(environment, find, typing(find, "Order number", Secret("note")))

        assert field(named, "Order number").value == "(hidden)", "what was typed by its name is not read back"
        assert CREDENTIALS["note"] not in str(named) and CREDENTIALS["password"] not in str(named)
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_sign_on_that_is_refused_opens_no_session():
    wrong = {"user": "clerk", "password": "wrong"}  # pragma: allowlist secret
    environment = terminal(credentials=wrong.__getitem__)

    with pytest.raises(SignOnRefused, match="the sign-on was refused"):
        await environment.open()
    with pytest.raises(SessionClosed):
        await environment.observe()


@needs_a_terminal
async def test_a_sign_on_that_is_answered_late_is_not_taken_for_a_refusal():
    """The program checks the password for a while before it draws its menu: longer than a key is given to be
    answered. A refusal would keep every conversation from the application for ten minutes."""
    late = terminal("--sign-on-seconds", "0.6", settle_timeout=3.0)
    opened = await late.open()
    assert opened.title == "Order desk: main menu"
    await late.close()

    silent = terminal("--sign-on-seconds", "3", settle_timeout=1.0)
    with pytest.raises(EnvironmentFailure, match="the sign-on was not answered in time") as failed:
        await silent.open()
    assert not isinstance(failed.value, SignOnRefused)


@needs_a_terminal
async def test_a_failure_before_anything_is_sent_is_a_refusal_and_not_an_unknown_outcome():
    """A stored secret that is not there: nothing was sent, so nothing is unknown about the application."""
    environment = terminal()
    menu = await environment.open()

    with pytest.raises(InvalidAction, match="nothing was sent"):
        await environment.act(typing(menu, "Option", Secret("no-such-secret")), expected_version=menu.version)
    await environment.close()


@needs_a_terminal
async def test_the_password_of_the_sign_on_is_hidden_as_a_typed_secret_is():
    environment = terminal()

    await environment.open()

    assert CREDENTIALS["password"] in environment._typed_secrets  # noqa: SLF001 - what the screens are cleared of
    await environment.close()


@needs_a_terminal
async def test_a_program_that_cannot_be_started_or_that_ends_at_once_opens_no_session():
    missing = TerminalEnvironment(["no-such-program-on-this-machine"], layout=LAYOUT)
    ends = TerminalEnvironment([sys.executable, "-c", "pass"], layout=LAYOUT, settle_timeout=1.0)

    with pytest.raises(EnvironmentFailure, match="the program could not be started"):
        await missing.open()
    with pytest.raises(EnvironmentFailure, match="the program ended before it showed a screen"):
        await ends.open()


@needs_a_terminal
async def test_what_does_not_fit_the_screen_is_refused_and_nothing_is_sent():
    environment = terminal()
    menu = await environment.open()
    try:
        option = menu.elements[0]  # an option of the menu: it shows something and takes no typing
        for action, problem in (
            (Action("press", {"key": "f13"}), "unknown key 'f13'"),
            (Action("type", {"element": option.id, "text": "2"}), "cannot be typed into"),
            (Action("type", {"element": "e99", "text": "2"}), "no element 'e99' on this screen"),
            (typing(menu, "Option", "2\r"), "text may not hold a key"),
            (Action("swipe", {}), "unknown action 'swipe'"),
        ):
            with pytest.raises(InvalidAction, match=problem):
                await do(environment, menu, action)
        with pytest.raises(StaleObservation):
            await environment.act(typing(menu, "Option", "2"), expected_version=menu.version - 1)

        assert environment.sent == [] and (await environment.observe()).version == menu.version
    finally:
        await environment.close()


@needs_a_terminal
async def test_typing_replaces_what_the_field_held_and_goes_to_the_field_that_was_named():
    """A terminal has one cursor. The environment moves it to the field, empties the field and types."""
    environment = terminal()
    menu = await environment.open()
    try:
        new = await do(environment, await do(environment, menu, typing(menu, "Option", "3")), ENTER)
        new = await do(environment, new, typing(new, "Quantity", "7"))  # the third field first
        new = await do(environment, new, typing(new, "Customer", "Ada"))
        new = await do(environment, new, typing(new, "Customer", "Ada Stone"))  # the same field again
        new = await do(environment, new, typing(new, "Item", "dock"))
        new = await do(environment, new, typing(new, "Quantity", ""))  # and one is emptied

        assert [(e.name, e.value) for e in new.elements] == [
            ("Customer", "Ada Stone"),
            ("Item", "dock"),
            ("Quantity", ""),
        ]
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_session_whose_program_went_away_refuses():
    environment = terminal()
    menu = await environment.open()

    environment.drop()

    with pytest.raises(SessionClosed):
        await do(environment, menu, typing(menu, "Option", "2"))
    with pytest.raises(SessionClosed):
        await environment.wait(timeout=0.1)


@needs_a_terminal
async def test_a_program_that_shows_nothing_opens_no_session():
    """Silence after a key can mean that the key changed nothing. Silence from a program that was just
    started means that it has not started: an empty screen is not its first screen."""
    silent = [sys.executable, "-c", "import time; time.sleep(60)"]
    environment = TerminalEnvironment(silent, start_timeout=0.3)

    with pytest.raises(EnvironmentFailure, match="showed nothing in 0.3 seconds"):
        await environment.open()
    with pytest.raises(SessionClosed):
        await environment.observe()


@needs_a_terminal
async def test_a_program_that_is_slow_to_start_is_waited_for_longer_than_a_screen_is():
    """How long a program takes to show its first screen says nothing about how long a screen takes to
    settle after a key, so the two have a limit each."""
    slow = "import time; time.sleep(0.6); print('Title'); print('  Name: ', flush=True); time.sleep(60)"
    environment = TerminalEnvironment([sys.executable, "-c", slow], settle_timeout=0.1)

    first = await environment.open()
    try:
        assert [e.name for e in first.elements if e.role == "field"] == ["Name"] and first.stable
    finally:
        await environment.close()


@contextlib.contextmanager
def ended_whatever_happens(pid: int):
    """A test that fails leaves no program behind either."""
    try:
        yield
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@needs_a_terminal
@pytest.mark.parametrize("hangup", ["heeded", "ignored"])
async def test_the_program_is_gone_when_the_session_has_been_closed(hangup):
    """Whoever closes a session may end its event loop right after, so nothing is left for later. A program
    that does not end when its line is hung up is ended."""
    ignore = "signal.signal(signal.SIGHUP, signal.SIG_IGN); " if hangup == "ignored" else ""
    program = f"import os, signal, time; {ignore}print(os.getpid(), flush=True); time.sleep(60)"
    environment = TerminalEnvironment([sys.executable, "-c", program])
    await environment.open()
    pid = int(environment.lines()[0])

    with ended_whatever_happens(pid):
        await asyncio.wait_for(environment.close(), timeout=10.0)

        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


TOLD_TO_GO = """
import pathlib, signal, sys, time

def told(*_):
    pathlib.Path(sys.argv[1]).write_text("told")
    raise SystemExit

signal.signal(signal.SIGHUP, told)
print("ready", flush=True)
time.sleep(60)
"""
STARTS_ANOTHER = f"""
import os, subprocess, sys, time

other = subprocess.Popen([sys.executable, "-c", {TOLD_TO_GO!r}, sys.argv[1]], stdout=subprocess.PIPE)
other.stdout.readline()  # it listens for the hangup now
print(os.getpid(), other.pid, flush=True)
time.sleep(60)
"""


@needs_a_terminal
async def test_what_the_program_started_is_told_to_go_with_it(tmp_path):
    """A line that is hung up is hung up for all that runs in front of it. A program that ended at once
    left what it had started running, because only the program was told."""
    told = tmp_path / "told"
    environment = TerminalEnvironment([sys.executable, "-c", STARTS_ANOTHER, str(told)])
    await environment.open()
    pid, other = (int(word) for word in environment.lines()[0].split())

    with ended_whatever_happens(pid), ended_whatever_happens(other):
        await asyncio.wait_for(environment.close(), timeout=10.0)

        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        for _ in range(100):
            if told.exists():
                break
            await asyncio.sleep(0.05)
        assert told.exists(), "what the program had started was not told that the line is hung up"


@needs_a_terminal
async def test_the_program_is_gone_when_a_session_could_not_be_opened():
    program = (
        "import os, signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
        "print('pid', os.getpid()); print('  User: '); print('  Password: ', flush=True); time.sleep(60)"
    )
    environment = TerminalEnvironment([sys.executable, "-c", program], sign_in=SignIn())

    with pytest.raises(EnvironmentFailure, match="no credentials were given"):
        await asyncio.wait_for(environment.open(), timeout=10.0)

    pid = int(environment.lines()[0].split()[1])
    with ended_whatever_happens(pid):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@needs_a_terminal
async def test_a_start_that_is_cancelled_leaves_neither_end_of_its_terminal_open(monkeypatch):
    """The call is cancelled while the program is being started. The session holds nothing yet, so closing
    it hangs up nothing: the terminal's own end stayed open, one more for every start that was cancelled."""
    import pty

    ends, openpty = [], pty.openpty
    monkeypatch.setattr(pty, "openpty", lambda: ends.append(openpty()) or ends[-1])
    environment = TerminalEnvironment([sys.executable, "-c", "import time; time.sleep(60)"])
    opening = asyncio.ensure_future(environment.open())
    await asyncio.sleep(0)  # the program is being started, and the call waits to be told that it runs
    assert not opening.done() and environment._process is None  # noqa: SLF001 - nothing is held yet

    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    await environment.close()

    for end in ends[0]:
        with pytest.raises(OSError):
            os.fstat(end)


@needs_a_terminal
async def test_a_layout_is_data_and_another_application_gets_another_one():
    """A program that lays out its one screen differently: the title on the second row, no name of the screen,
    a field with an arrow, and its message at the top."""
    script = (
        "import sys, tty; tty.setraw(0);"
        "sys.stdout.write('\\x1b[2J\\x1b[1;1HREADY\\x1b[2;1HStock check\\x1b[4;1HItem => \\x1b[4mdock      \\x1b[0m');"
        "sys.stdout.flush(); sys.stdin.read(1)"
    )
    layout = Layout(title_row=1, code=None, message_row=0, status_row=None, field=r"^(\S.*?) => (.*)$")
    environment = TerminalEnvironment([sys.executable, "-c", script], layout=layout)

    seen = await environment.open()
    await environment.close()

    assert (seen.title, seen.address, seen.messages) == ("Stock check", "Stock check", ("READY",))
    assert [(e.role, e.name, e.value, e.editable) for e in seen.elements] == [("field", "Item", "dock", True)]


def test_a_layout_that_cannot_work_is_refused():
    with pytest.raises(ValueError, match="field needs 2 groups, and it has 1"):
        Layout(field=r"^(\S+):$")
    with pytest.raises(ValueError, match="option is not a valid regular expression"):
        Layout(option="(")
    with pytest.raises(ValueError, match="there is no key named 'hop'"):
        Layout(next_field="hop")
    assert Layout(keys={"hop": "\x1bOP"}, next_field="hop").key("hop") == "\x1bOP"


def test_the_profile_of_the_application_recognises_its_screens_whatever_shows_them():
    assert (
        Profile.model_validate({**desk_data.PROFILE, "kind": "terminal"}).states == desk_data.profile().states
    )


# ── From files, and through an agent ─────────────────────────────────────────

SITE = {
    "kind": "terminal",
    "command": PROGRAM,
    "layout": {"field": LAYOUT.field},
    "sign_in": {"user": "DESK_USER", "password": "DESK_PASSWORD"},  # pragma: allowlist secret
    "settle_seconds": 2.0,
    "variables": list(FOUND_AS_HERE),
}
STORED = {"DESK_USER": "clerk", "DESK_PASSWORD": "open-sesame"}  # pragma: allowlist secret


def the_folder(folder):
    import yaml

    (folder / "procedures").mkdir(parents=True)
    (folder / "site.yaml").write_text(yaml.safe_dump(SITE))
    profile = {"signatures": desk_data.PROFILE["signatures"], "effects": desk_data.PROFILE["effects"]}
    (folder / "profile.yaml").write_text(yaml.safe_dump(profile))
    (folder / "procedures" / "cancel-order.yaml").write_text(yaml.safe_dump(desk_data.CANCEL_ORDER))
    return folder


def test_the_terminal_kind_checks_its_settings_without_starting_anything(tmp_path):
    from cuga.backend.computer_use.files import check
    from cuga.backend.computer_use.terminal import check as check_settings

    assert check(the_folder(tmp_path / "order-desk")) == []
    own = {name: value for name, value in SITE.items() if name != "kind"}  # what of the site is the kind's
    assert check_settings({"command": "desk"}) == [
        "command is missing: the program to start and its arguments, as a list"
    ]
    assert check_settings({**own, "colour": "green", "rows": 0}) == [
        "the terminal kind has no setting 'colour'",
        "rows has to be a whole number of 1 or more",
    ]
    assert check_settings({**own, "layout": {"field": "(", "next_field": "tab"}}) == [
        "layout: field is not a valid regular expression: missing ), unterminated subpattern at position 0"
    ]
    assert check_settings({**own, "sign_in": {"badge": "x"}}) == [
        "sign_in holds user_field, password_field, user and password, and nothing else"
    ]
    assert check_settings({**own, "start_seconds": 30, "react_seconds": "soon", "quiet_seconds": 0}) == [
        "quiet_seconds has to be a number of seconds above 0",
        "react_seconds has to be a number of seconds above 0",
    ]


@needs_a_terminal
async def test_a_terminal_application_described_in_files_is_operated_by_a_real_agent(tmp_path, monkeypatch):
    """Everything at once: the files of a site, the terminal kind, a program on a terminal of its own, and a
    real ``CugaAgent`` with a scripted model that starts the procedure. No line of code names the application."""
    from cuga.backend.computer_use.adapter import ComputerUse

    from .test_agent_end_to_end import (
        ScriptedModel,
        approval,
        confirming,
        reporting_values,
        running,
        settings_for_an_agent,
    )

    settings_for_an_agent(monkeypatch, tmp_path)
    use = ComputerUse.from_folder(the_folder(tmp_path / "order-desk"), credentials=STORED.__getitem__)
    plan = [
        running("terminal_run_cancel_order", order="1182", reason="the customer asked"),
        lambda screen, last: ("terminal_confirm", confirming(screen, last)[1]),
        reporting_values,
    ]
    model = ScriptedModel({"Cancel": plan})
    agent = await use.create_agent(model=model, reset_policy_storage=True, filesystem_sync=False)
    try:
        paused = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id="terminal")
        assert "Cancel order 1182 for Dana Levi?" in paused.answer

        done = await agent.invoke(None, thread_id="terminal", action_response=approval(True))
    finally:
        await use.aclose()
        await agent.aclose()

    assert done.answer == "The procedure is done. refund=147.00, status=cancelled."
    assert len(model.seen) == 3 and use.values("terminal") == {"refund": "147.00", "status": "cancelled"}
    assert "terminal_type" in model.bound[0] and "terminal_run_cancel_order" in model.bound[0]


@needs_a_terminal
async def test_the_lines_of_the_terminal_can_be_read_as_a_person_sees_them():
    environment = terminal()
    await environment.open()
    try:
        lines = environment.lines()
    finally:
        await environment.close()

    assert len(lines) == 24 and lines[0].split() == ["Order", "desk:", "main", "menu", "MENU"]
    assert "  2. Find an order" in lines and lines[22] == "Signed on as clerk"


# ── A program that nobody described: its keys, its cursor, its text ──────────

# Says back what it was sent, key by key, as a full-screen program reads its keys. "q" ends it.
SAYS_WHAT_IT_GETS = """
import os, sys, termios, tty
fd = sys.stdin.fileno()
before = termios.tcgetattr(fd)
tty.setraw(fd)
os.write(1, b"\\x1b[2J\\x1b[H" + sys.argv[1].encode().decode("unicode_escape").encode() + b"ready\\r\\n")
try:
    while True:
        data = os.read(fd, 100)
        if not data or data == b"q":
            break
        os.write(1, b"got " + repr(data)[2:-1].encode() + b"\\r\\n")
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, before)
"""


def says_what_it_gets(first: str = "", **settings: Any) -> TerminalEnvironment:
    """A session with the program above. ``first`` is what the program writes before anything else."""
    settings.setdefault("layout", Layout.plain())
    return TerminalEnvironment([sys.executable, "-c", SAYS_WHAT_IT_GETS, first], **settings)


async def got(environment, observation, key: str) -> str:
    """What the program says it was sent for one key."""
    after = await environment.act(Action("press", {"key": key}), expected_version=observation.version)
    return after.body.splitlines()[-1].removeprefix("got ")


@needs_a_terminal
async def test_every_key_of_a_terminal_is_sent_as_a_terminal_sends_it():
    environment = says_what_it_gets()
    screen = await environment.open()
    try:
        sent = {}
        for key in ("up", "down", "right", "left", "home", "end", "insert", "delete", "page_up", "page_down"):
            sent[key] = await got(environment, await environment.observe(), key)
        for key in (
            "f1",
            "f4",
            "f5",
            "f12",
            "ctrl_a",
            "ctrl_c",
            "ctrl_z",
            "backspace",
            "back_tab",
            "tab",
            "enter",
        ):
            sent[key] = await got(environment, await environment.observe(), key)
    finally:
        await environment.close()

    assert screen.body == "ready"
    assert sent == {
        "up": "\\x1b[A", "down": "\\x1b[B", "right": "\\x1b[C", "left": "\\x1b[D", "home": "\\x1b[H",
        "end": "\\x1b[F", "insert": "\\x1b[2~", "delete": "\\x1b[3~", "page_up": "\\x1b[5~",
        "page_down": "\\x1b[6~", "f1": "\\x1bOP", "f4": "\\x1bOS", "f5": "\\x1b[15~", "f12": "\\x1b[24~",
        "ctrl_a": "\\x01", "ctrl_c": "\\x03", "ctrl_z": "\\x1a", "backspace": "\\x7f", "back_tab": "\\x1b[Z",
        "tab": "\\t", "enter": "\\r",
    }  # fmt: skip


@needs_a_terminal
async def test_an_arrow_key_is_sent_in_the_form_that_the_program_asked_for():
    """A full-screen program tells the terminal to send the arrow keys in their other form, and reads only
    that form from then on. Sent in the first form, an arrow is three characters of text to it."""
    environment = says_what_it_gets("\\x1b[?1h")
    await environment.open()
    try:
        arrows = [await got(environment, await environment.observe(), key) for key in ("up", "left", "end")]
        page = await got(environment, await environment.observe(), "page_down")
    finally:
        await environment.close()

    assert arrows == ["\\x1bOA", "\\x1bOD", "\\x1bOF"] and page == "\\x1b[6~"


@needs_a_terminal
async def test_a_key_that_the_layout_names_stands_above_the_terminals_own_and_is_told_with_the_others():
    layout = Layout.plain().model_copy(update={"keys": {"send": "\x1bOM", "up": "k"}})
    environment = says_what_it_gets("\\x1b[?1h", layout=layout)
    await environment.open()
    try:
        sent = [await got(environment, await environment.observe(), key) for key in ("send", "up")]
        with pytest.raises(InvalidAction, match="unknown key"):
            await environment.act(
                Action("press", {"key": "f13"}), expected_version=(await environment.observe()).version
            )
    finally:
        await environment.close()

    assert sent == ["\\x1bOM", "k"]
    press = next(spec for spec in environment.actions() if spec.name == "press")
    assert press.description.endswith("This application also has: send.")
    assert says_what_it_gets().actions()[1] is PRESS


def test_the_keys_that_only_move_change_nothing_and_every_other_key_may():
    def of(key: str) -> Effect:
        return PRESS.effect_of(Action("press", {"key": key}))

    moving = ("tab", "back_tab", "up", "down", "left", "right", "home", "end", "page_up", "page_down")
    assert all(of(key) is Effect.READ for key in moving)
    assert of("escape") is Effect.NAVIGATE
    others = [key for key in KEYS if key not in (*moving, "escape")]
    assert len(others) == 42 and all(of(key) is Effect.WRITE for key in others), (
        "enter, f1 to f12, control keys"
    )
    assert of("a key of the layout's own") is Effect.WRITE


@needs_a_terminal
async def test_where_the_cursor_stands_outside_every_field_it_can_be_typed_into():
    """A program asks for a line at a prompt. Nothing on the wire says that the prompt is a field: what can
    be typed into is where the cursor stands. It is an element, and it holds what stands before it in its
    line: the prompt, and what was typed after it. It is called the same wherever it stands."""
    asks = "name = input('Your name: '); print('Hello, ' + name + '.'); input('Again? ')"
    environment = TerminalEnvironment([sys.executable, "-c", asks], layout=Layout.plain())
    prompt = await environment.open()
    try:
        cursor = prompt.elements[-1]
        typed = await environment.act(
            Action("type", {"element": cursor.id, "text": "Dana"}), expected_version=prompt.version
        )
        after = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)
    finally:
        await environment.close()

    assert (cursor.role, cursor.name, cursor.value, cursor.editable) == (
        "cursor",
        "the cursor",
        "Your name:",
        True,
    )
    assert typed.body == "Your name: Dana"
    assert (typed.elements[-1].name, typed.elements[-1].value) == ("the cursor", "Your name: Dana")
    assert after.body.splitlines() == ["Your name: Dana", "Hello, Dana.", "Again?"]
    assert (after.elements[-1].name, after.elements[-1].value) == ("the cursor", "Again?")


@needs_a_terminal
async def test_an_empty_text_that_is_typed_where_the_cursor_stands_sends_nothing_and_shows_the_screen_as_it_is():
    """To type nothing is no failure. It ended in an error of this code after nothing had been sent, and
    whoever took the action was told that its outcome is not known."""
    environment = says_what_it_gets()
    first = await environment.open()
    try:
        after = await environment.act(
            Action("type", {"element": first.elements[-1].id, "text": ""}), expected_version=first.version
        )
    finally:
        await environment.close()

    assert first.elements[-1].role == "cursor"
    assert after.body == first.body == "ready", "the program got nothing"
    assert (after.version, after.digest) == (first.version, first.digest)


def test_typing_where_the_cursor_stands_is_a_change_and_typing_into_a_field_is_not():
    """What is typed at the cursor reaches the program character by character. In a program that takes
    single keys each character is a command, so a person is asked first where approvals are on."""
    typing = Action("type", {"element": "e1", "text": "dd"})

    assert TYPE.effect_of(typing, Element("e1", "cursor", "the cursor", "", True)) is Effect.WRITE
    assert TYPE.effect_of(typing, Element("e1", "field", "Name", "", True)) is Effect.READ


@needs_a_terminal
@pytest.mark.parametrize(
    "written, why",
    [
        ("\\x1b[?25l", "the program hides its cursor: it takes no text now"),
        ("\\x1b[24;1H", "the cursor is parked in a row that the layout sets apart"),
    ],
)
async def test_a_cursor_that_is_hidden_or_parked_is_no_place_to_type(written, why):
    layout = Layout.plain().model_copy(update={"status_row": -1})
    environment = says_what_it_gets("", layout=layout)
    first = await environment.open()
    try:
        await environment._send(written.encode().decode("unicode_escape"))  # noqa: SLF001 - nothing the program reads
        environment._grid.feed(written.encode().decode("unicode_escape"))  # noqa: SLF001 - as if the program wrote it
        after = await environment.observe()
    finally:
        await environment.close()

    assert [e.role for e in first.elements] == ["cursor"]
    assert [e.role for e in after.elements if e.role == "cursor"] == [], why


@needs_a_terminal
async def test_a_program_that_nobody_described_is_its_text_and_is_called_what_it_calls_its_window():
    named = says_what_it_gets("\\x1b]2;The order book\\x07 1. List orders\\r\\n Name: nobody\\r\\n")
    plain = says_what_it_gets()
    first = await named.open()
    other = await plain.open()
    await named.close()
    await plain.close()

    assert (first.title, first.address) == ("The order book", os.path.basename(sys.executable))
    assert first.body.splitlines() == ["1. List orders", "Name: nobody", "ready"], (
        "no line is an option or a field"
    )
    assert first.messages == () and [e.role for e in first.elements] == ["cursor"]
    assert other.title == other.address == os.path.basename(sys.executable), "a program that names no window"


def test_a_site_names_the_plain_layout_and_a_layout_with_a_code_needs_a_title_row(tmp_path):
    from cuga.backend.computer_use import terminal

    assert terminal.check({"command": ["sqlite3"], "layout": "plain"}) == []
    made = terminal.source({"command": [sys.executable, "-c", "pass"], "layout": "plain"}).make()
    assert made._layout == Layout.plain()  # noqa: SLF001
    assert terminal.check({"command": ["x"], "layout": "simple"}) != []
    with pytest.raises(ValueError, match="there is no title row"):
        Layout(title_row=None)


# Says which of the variables that it is asked about it was given, and how each begins.
SAYS_ITS_VARIABLES = """
import os, sys
for name in sys.argv[1:]:
    print(name + "=" + os.environ.get(name, "(not given)")[:30])
input()
"""


@needs_a_terminal
async def test_a_program_is_given_a_few_variables_of_the_process_and_the_ones_that_were_named(monkeypatch):
    """A process that operates an application holds its model keys and the application's stored values in
    its variables, and a program can show its own: with a shell as the program, one command does. So a
    program is given what any program needs to run, what its site names, and what code gives it."""
    monkeypatch.setenv("KEY_OF_THE_SERVER", "kept-by-the-server")
    proxy = "http://somebody:word@proxy.invalid:3128"  # pragma: allowlist secret
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("NAMED_BY_THE_SITE", "passed-on")
    monkeypatch.setenv("LC_TIME", "C")
    monkeypatch.delenv("NAMED_AND_NOT_SET", raising=False)
    asked = ["KEY_OF_THE_SERVER", "HTTPS_PROXY", "NAMED_BY_THE_SITE", "NAMED_AND_NOT_SET", "GIVEN_IN_CODE"]
    asked += ["PATH", "LC_TIME", "TERM", "COLUMNS"]
    environment = TerminalEnvironment(
        [sys.executable, "-c", SAYS_ITS_VARIABLES, *asked],
        layout=Layout.plain(),
        variables=["NAMED_BY_THE_SITE", "NAMED_AND_NOT_SET"],
        environment={"GIVEN_IN_CODE": "from-code"},
    )
    first = await environment.open()
    await environment.close()
    said = dict(line.split("=", 1) for line in first.body.splitlines() if "=" in line)

    assert said["KEY_OF_THE_SERVER"] == "(not given)", "a variable that nobody named stays with the process"
    assert said["HTTPS_PROXY"] == "(not given)", "the address of a proxy can hold a password"
    assert (said["NAMED_BY_THE_SITE"], said["NAMED_AND_NOT_SET"]) == ("passed-on", "(not given)")
    assert said["GIVEN_IN_CODE"] == "from-code"
    assert said["PATH"] != "(not given)" and said["LC_TIME"] == "C", "what any program needs to run"
    assert (said["TERM"], said["COLUMNS"]) == ("xterm", "80")


def test_a_site_names_the_variables_that_its_program_needs():
    from cuga.backend.computer_use import terminal

    site = {"command": [sys.executable, "-c", "pass"], "layout": "plain"}
    assert terminal.check({**site, "variables": ["ORACLE_HOME", "NLS_LANG"]}) == []
    made = terminal.source({**site, "variables": ["ORACLE_HOME", "NLS_LANG"]}).make()
    assert made._variables == ("ORACLE_HOME", "NLS_LANG")  # noqa: SLF001
    assert terminal.source(site).make()._variables == ()  # noqa: SLF001
    for not_names in ("ORACLE_HOME", {"ORACLE_HOME": "/opt/oracle"}, ["ORACLE_HOME", ""], [7]):
        assert terminal.check({**site, "variables": not_names}) == [
            "variables has to be a list of names: the variables of this process that the program needs"
        ], not_names


# Draws a form with two fields side by side, as a form of an older application does, and types into them.
TWO_IN_A_LINE = """
import os, sys, termios, tty
fd = sys.stdin.fileno(); before = termios.tcgetattr(fd); tty.setraw(fd)
values, at = ["", ""], 0
def draw():
    cells = [v.ljust(8) for v in values]
    out = "\\x1b[2J\\x1b[HCustomer\\r\\n\\r\\n  First: \\x1b[4m%s\\x1b[0m  Last: \\x1b[4m%s\\x1b[0m\\r\\n" % tuple(cells)
    out += "\\x1b[3;%dH" % ((10 if at == 0 else 26) + len(values[at]))
    os.write(1, out.encode())
draw()
try:
    while True:
        data = os.read(fd, 100)
        if not data: break
        for byte in data.decode():
            if byte == "\\t": at = 1 - at
            elif byte == "\\x15": values[at] = ""
            elif byte == "\\r": values = [v.upper() for v in values]
            elif byte >= " ": values[at] += byte
        draw()
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, before)
"""


@needs_a_terminal
async def test_two_fields_side_by_side_are_two_fields_when_the_layout_says_what_one_looks_like():
    layout = Layout(message_row=None, status_row=None, code=None, field=r"(\w+): (\S*)")
    environment = TerminalEnvironment([sys.executable, "-c", TWO_IN_A_LINE], layout=layout)
    form = await environment.open()
    try:
        last = next(e for e in form.elements if e.name == "Last")
        typed = await environment.act(
            Action("type", {"element": last.id, "text": "Levi"}), expected_version=form.version
        )
        first = next(e for e in typed.elements if e.name == "First")
        typed = await environment.act(
            Action("type", {"element": first.id, "text": "Dana"}), expected_version=typed.version
        )
        sent = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)
    finally:
        await environment.close()

    assert [(e.role, e.name, e.value, e.editable) for e in form.elements] == [
        ("field", "First", "", True),
        ("field", "Last", "", True),
    ], "and the cursor stands in the first of them, so it is no element of its own"
    assert [(e.name, e.value) for e in sent.elements] == [("First", "DANA"), ("Last", "LEVI")]


# Shows what it was sent in every place a layout reads: the name of the screen, an option, an entry of a
# list and a field, each time as the name and as the value.
SHOWS_IT_EVERYWHERE = """
import os, sys, termios, tty
fd = sys.stdin.fileno(); before = termios.tcgetattr(fd); tty.setraw(fd)
os.write(1, b"\\x1b[2J\\x1b[HThe desk  START\\r\\n")
try:
    said = os.read(fd, 100).decode()
    lines = ["The desk  " + said, "  1. " + said, "  " + said + " | " + said, "  " + said + ": " + said, ""]
    os.write(1, ("\\x1b[2J\\x1b[H" + "\\r\\n".join(lines)).encode())
    os.read(fd, 100)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, before)
"""


@needs_a_terminal
async def test_a_typed_secret_is_hidden_wherever_the_program_shows_it_also_in_a_name():
    layout = Layout(message_row=None, status_row=None)
    environment = TerminalEnvironment(
        [sys.executable, "-c", SHOWS_IT_EVERYWHERE], layout=layout, credentials=CREDENTIALS.__getitem__
    )
    first = await environment.open()
    try:
        after = await environment.act(
            Action("type", {"element": first.elements[-1].id, "text": Secret("note")}),
            expected_version=first.version,
        )
    finally:
        await environment.close()

    assert first.address == "START" and first.elements[-1].role == "cursor"
    assert after.address == "(hidden)", "the name of the screen"
    assert [(e.role, e.name, e.value) for e in after.elements if e.role != "cursor"] == [
        ("option", "1", "(hidden)"),
        ("row", "(hidden)", "(hidden)"),
        ("field", "(hidden)", "(hidden)"),
    ]
    assert CREDENTIALS["note"] not in " ".join([after.title, after.body, *(e.name for e in after.elements)])


@needs_a_terminal
async def test_a_secret_that_a_prompt_shows_as_it_is_typed_is_hidden_in_what_the_cursor_holds_too():
    environment = TerminalEnvironment(
        [sys.executable, "-c", "input('Word: ')"], layout=Layout.plain(), credentials=CREDENTIALS.__getitem__
    )
    prompt = await environment.open()
    try:
        typed = await environment.act(
            Action("type", {"element": prompt.elements[-1].id, "text": Secret("note")}),
            expected_version=prompt.version,
        )
    finally:
        await environment.close()

    assert typed.body == "Word: (hidden)" and typed.elements[-1].value == "Word: (hidden)"


def read_as(layout: Layout, written: str, secrets=()) -> Any:
    """What a screen is read as under a layout, with no program: the characters are given to the grid."""
    environment = TerminalEnvironment(["no program"], layout=layout)
    environment._typed_secrets.update(secrets)  # noqa: SLF001
    environment._grid.feed(written)  # noqa: SLF001
    environment._drawn = environment._drawing()  # noqa: SLF001
    return environment._snapshot(stable=True)  # noqa: SLF001


def test_a_secret_is_hidden_in_the_key_of_an_option_where_a_layout_lets_a_key_be_long():
    layout = Layout(message_row=None, status_row=None, option=r"^\s*(\S+)\.\s+(\S.*)$")

    screen = read_as(
        layout, "Menu  MENU\r\n  kept-out-of-sight. Leave\x1b[?25l", secrets=["kept-out-of-sight"]
    )

    assert [(e.role, e.name, e.value) for e in screen.elements] == [("option", "(hidden)", "Leave")]


def test_a_field_after_wide_characters_is_read_from_where_it_stands_on_the_screen():
    """Six characters of two columns each, then two fields close together. Where a value begins is a place
    in the text of the row, and what is underlined is a place on the screen: taken one for the other, the
    second field reaches back into the first."""
    layout = Layout(message_row=None, status_row=None, code=None, field=r"(\S+): (\S*)")
    row = "\r\n\u304a\u5ba2\u69d8\u306e\u540d\u524d: \x1b[4mDana    \x1b[0m L: \x1b[4mLevi  \x1b[0m\x1b[?25l"

    screen = read_as(layout, "Customer" + row)

    assert [(e.name, e.value, e.editable) for e in screen.elements] == [
        ("\u304a\u5ba2\u69d8\u306e\u540d\u524d", "Dana", True),
        ("L", "Levi", True),
    ]


@needs_a_terminal
async def test_text_that_holds_the_key_that_takes_a_character_back_is_refused():
    environment = TerminalEnvironment([sys.executable, "-c", "input('Name: ')"], layout=Layout.plain())
    prompt = await environment.open()
    try:
        for text in ("a\x7fb", "a\rb", "\x1b"):
            with pytest.raises(InvalidAction, match="use press for keys"):
                await environment.act(
                    Action("type", {"element": prompt.elements[-1].id, "text": text}),
                    expected_version=prompt.version,
                )
        assert environment.sent == []
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_program_that_asks_the_terminal_where_the_cursor_is_gets_its_answer():
    asks = (
        "import os, sys, termios, tty\n"
        "fd = sys.stdin.fileno(); before = termios.tcgetattr(fd); tty.setraw(fd)\n"
        "os.write(1, b'\\x1b[5;9H\\x1b[6n')\n"
        "answer = os.read(fd, 20)\n"
        "termios.tcsetattr(fd, termios.TCSADRAIN, before)\n"
        "os.write(1, b'\\r\\nthe terminal said ' + repr(answer)[2:-1].encode() + b'\\r\\n')\n"
        "import time; time.sleep(30)\n"
    )
    environment = TerminalEnvironment([sys.executable, "-c", asks], layout=Layout.plain())
    try:
        screen = await environment.open()
    finally:
        await environment.close()

    assert "the terminal said \\x1b[5;9R" in screen.body


@needs_a_terminal
async def test_what_a_program_writes_that_the_terminal_does_not_know_is_told_once(caplog):
    environment = says_what_it_gets("\\x1b[?6h\\x1b[?6h\\x1b[20h")
    with caplog.at_level(logging.WARNING, logger="cuga.computer_use"):
        screen = await environment.open()
        await got(environment, screen, "up")
        await environment.close()

    assert environment.not_known == {"ESC [ ?6 h": 2, "ESC [ 20 h": 1}
    told = [record.getMessage() for record in caplog.records if "does not know" in record.getMessage()]
    assert len(told) == 1 and "ESC [ ?6 h" in told[0] and os.path.basename(sys.executable) in told[0]
    assert screen.body == "ready", "it is read past all the same"


# ── A program that ends, and a text that is long ─────────────────────────────

# Reads its keys one by one. "q" says a last word and ends, "3" ends with the exit status 3, "k" is ended by
# a signal, and "w" says that it is saving, and says its last word and ends half a second later. The key
# ctrl_c ends it without a word. Started with the word hidden, it hides its cursor.
ENDS = """
import os, signal, sys, time, tty
tty.setraw(0)
os.write(1, (b"\\x1b[?25l" if sys.argv[1:] == ["hidden"] else b"") + b"ready\\r\\n")
while True:
    key = os.read(0, 1)
    if key == b"\\x03":
        sys.exit(0)
    if key == b"3":
        sys.exit(3)
    if key == b"k":
        os.kill(os.getpid(), signal.SIGKILL)
    if key == b"w":
        os.write(1, b"saving\\r\\n")
        time.sleep(0.5)
    if key in (b"q", b"w", b""):
        os.write(1, b"bye\\r\\n")
        sys.exit(0)
    os.write(1, b"got " + key + b"\\r\\n")
"""


def ends(*arguments: str, **settings: Any) -> TerminalEnvironment:
    return TerminalEnvironment([sys.executable, "-c", ENDS, *arguments], layout=Layout.plain(), **settings)


async def keyed(environment, screen, text: str):
    """Type where the cursor stands, as the keys of a program that reads its keys are typed."""
    return await environment.act(
        Action("type", {"element": screen.elements[-1].id, "text": text}), expected_version=screen.version
    )


@needs_a_terminal
async def test_a_program_that_ends_after_a_key_shows_its_last_screen_and_says_that_it_has_ended():
    """A program that was left has not gone missing. The key that ended it was sent, its last screen is
    read, and that screen is settled: nothing on it changes any more, and nothing on it can be acted on."""
    environment = ends()
    first = await environment.open()

    last = await keyed(environment, first, "q")

    assert last.ended and last.stable, "it was told as a screen that may still change"
    assert environment._fd is None, "the line is hung up with it"  # noqa: SLF001
    assert last.messages == ("The program has ended.",) and last.elements == ()
    assert last.body.splitlines() == ["ready", "bye"] and last.version == first.version + 1
    assert not first.ended and len(environment.sent) == 1


# A form of an older application: a title with the name of the screen, an option, a field to type into
# and a line of text. Enter sends the form: the program says so in its message row, and ends.
A_FORM_THAT_ENDS = """
import os, sys, tty
tty.setraw(0)
value = ""
def draw(said=""):
    form = "\\x1b[2J\\x1b[HThe desk  FORM\\r\\n\\r\\n  1. Send\\r\\n  Note: \\x1b[4m%s\\x1b[0m\\r\\nKept for a year."
    os.write(1, (form % value.ljust(20) + "\\x1b[23;1H" + said + "\\x1b[4;%dH" % (9 + len(value))).encode())
draw()
while True:
    for key in os.read(0, 100).decode():
        if key == "\\r":
            draw("Sent. Goodbye.")
            sys.exit(0)
        value = "" if key == "\\x15" else value + key if key >= " " else value
    draw()
"""


@needs_a_terminal
async def test_the_last_screen_of_a_described_application_is_read_as_its_screens_are_and_takes_no_key():
    """Its name, its options and its fields are what they were, so the screen is recognised as before and
    a profile hides in it what it hid before. A secret that was typed stays out of it. Only nothing on it
    can be typed into any more, and the cursor is no place to type."""
    environment = TerminalEnvironment(
        [sys.executable, "-c", A_FORM_THAT_ENDS], credentials=CREDENTIALS.__getitem__
    )
    form = await environment.open()
    note = next(e for e in form.elements if e.name == "Note")
    typed = await environment.act(
        Action("type", {"element": note.id, "text": Secret("note")}), expected_version=form.version
    )

    last = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)

    assert [(e.role, e.name, e.value, e.editable) for e in form.elements] == [
        ("option", "1", "Send", False),
        ("field", "Note", "", True),
    ]
    assert last.ended and last.stable and (last.title.strip(), last.address) == ("The desk", "FORM")
    assert [(e.role, e.name, e.value, e.editable) for e in last.elements] == [
        ("option", "1", "Send", False),
        ("field", "Note", "(hidden)", False),
    ]
    assert last.messages == ("Sent. Goodbye.", "The program has ended.") and last.body == "Kept for a year."
    recognises = Profile(
        name="desk",
        kind="terminal",
        signatures=[{"state": "form", "address": "FORM", "has": [{"name": "Note"}]}],
    )
    assert recognises.recognise(last).state == "form"


@needs_a_terminal
async def test_after_its_program_has_ended_a_session_is_closed_and_holds_nothing():
    environment = ends()
    first = await environment.open()
    last = await keyed(environment, first, "q")

    with pytest.raises(SessionClosed):
        await environment.act(Action("press", {"key": "enter"}), expected_version=last.version)
    with pytest.raises(SessionClosed):
        await environment.observe()
    with pytest.raises(SessionClosed):
        await environment.wait(timeout=0.1)

    assert len(environment.sent) == 1 and environment._fd is None  # noqa: SLF001 - no line is left open
    assert environment.lines()[:2] == ["ready", "bye"], "a person can still read what it showed last"
    await environment.close()  # and to close it once more is nothing


@needs_a_terminal
@pytest.mark.parametrize(
    ("key", "said"),
    [
        ("q", "The program has ended."),
        ("3", "The program has ended with exit status 3."),
        ("k", "The program was ended by the signal SIGKILL."),
    ],
)
async def test_how_a_program_ended_is_told_with_its_last_screen(key, said):
    environment = ends()
    first = await environment.open()

    last = await keyed(environment, first, key)

    assert last.messages == (said,) and last.ended


@needs_a_terminal
async def test_a_program_that_ends_while_it_is_waited_for_is_told_as_ended_by_the_wait():
    environment = ends(quiet=1.0, settle_timeout=0.2)  # settled only after a whole second of silence
    first = await environment.open()
    saving = await keyed(environment, first, "w")
    assert not saving.stable and not saving.ended and saving.body.splitlines() == ["ready", "saving"]

    last = await environment.wait(timeout=5.0)

    assert last.ended and last.stable and last.body.splitlines() == ["ready", "saving", "bye"]
    assert last.messages == ("The program has ended.",)


@needs_a_terminal
async def test_a_program_that_ended_by_itself_since_the_last_action_takes_no_key_and_nothing_is_sent():
    """Nobody was reading when it ended, so nobody was shown its last screen: the next action finds no
    session. A key written to a terminal whose program is gone is taken by some systems, and goes nowhere."""
    environment = ends()
    first = await environment.open()
    saving = await keyed(environment, first, "w")
    assert saving.stable and not saving.ended
    await asyncio.sleep(1.0)

    with pytest.raises(SessionEnded):
        await environment.act(Action("press", {"key": "enter"}), expected_version=saving.version)

    assert len(environment.sent) == 1 and environment._fd is None  # noqa: SLF001 - and no line is left open


@needs_a_terminal
async def test_a_key_for_a_program_that_died_a_moment_ago_is_told_as_one_for_a_program_that_has_ended():
    """The program is gone, and nothing here has read that yet. One system refuses what is written to a
    dead line: nothing was sent. Another takes it and lets it fall, and the reading after it finds the end."""
    import time

    environment = ends()
    first = await environment.open()
    os.kill(environment._process.pid, signal.SIGKILL)  # noqa: SLF001
    time.sleep(0.3)  # and this loop reads nothing meanwhile

    try:
        after = await environment.act(Action("press", {"key": "enter"}), expected_version=first.version)
    except SessionEnded:
        after = None
    finally:
        await environment.close()

    assert after is None or after.messages == ("The program was ended by the signal SIGKILL.",)


@needs_a_terminal
async def test_a_text_that_was_half_taken_when_its_program_ended_is_not_told_as_refused():
    """A part of the text went in, and then the program ended: what it made of that part is not known."""
    stops = "import os, time, tty; tty.setraw(0); os.write(1, b'busy\\r\\n'); time.sleep(0.5); os._exit(0)"
    environment = TerminalEnvironment([sys.executable, "-c", stops], layout=Layout.plain())
    first = await environment.open()
    try:
        with pytest.raises(EnvironmentFailure, match="bytes that were typed, and its session ended") as cut:
            await keyed(environment, first, "x" * 200_000)
    finally:
        await environment.close()

    assert not isinstance(cut.value, Refused) and environment.sent == []


@needs_a_terminal
async def test_a_program_that_ends_without_a_word_and_shows_nothing_new_still_shows_another_screen():
    """Its cursor is hidden and it writes nothing as it goes: row for row the screen is what it was. It is
    the last screen all the same, and no reading of it is taken for the one before."""
    environment = ends("hidden")
    first = await environment.open()

    last = await environment.act(Action("press", {"key": "ctrl_c"}), expected_version=first.version)

    assert first.elements == () and last.elements == () and last.body == first.body == "ready"
    assert last.ended and last.version == first.version + 1 and last.digest != first.digest


# Counts in its third row, again and again, and ends at the first key.
COUNTS_AND_ENDS = """
import os, select, sys, tty
tty.setraw(0)
os.write(1, b"\\x1b[2J\\x1b[Hcounting\\r\\n")
count = 0
while not select.select([0], [], [], 0.05)[0]:
    count += 1
    os.write(1, b"\\x1b[3;1Hcount %04d\\x1b[1;9H" % count)
"""


@needs_a_terminal
async def test_nothing_on_the_last_screen_is_told_as_a_line_that_changes_by_itself():
    environment = TerminalEnvironment([sys.executable, "-c", COUNTS_AND_ENDS], layout=Layout.plain())
    counting = await environment.open()
    for _ in range(100):
        if counting.changing:
            break
        await asyncio.sleep(0.05)
        counting = await environment.observe()

    last = await keyed(environment, counting, "q")

    assert len(counting.changing) == 1 and counting.changing[0].startswith("count ")
    assert last.ended and last.changing == () and last.body.splitlines()[-1].startswith("count ")


@needs_a_terminal
async def test_a_program_that_ends_at_once_is_told_with_how_it_ended_and_what_it_said_last():
    """Whoever set the program up reads why it did not start in the program's own words."""
    program = "import sys; print('starting'); print('cannot open the file orders.db'); sys.exit(2)"
    refuses = TerminalEnvironment([sys.executable, "-c", program], layout=Layout.plain())
    says_nothing = TerminalEnvironment([sys.executable, "-c", "pass"], layout=Layout.plain())

    with pytest.raises(EnvironmentFailure) as refused:
        await refuses.open()
    with pytest.raises(EnvironmentFailure) as nothing:
        await says_nothing.open()

    assert str(refused.value) == (
        "the program ended before it showed a screen, with exit status 2. "
        'It said last: "cannot open the file orders.db"'
    )
    assert str(nothing.value) == "the program ended before it showed a screen"


def a_program_that_ends(folder, **more: Any):
    """The files of a site whose program nobody described: it is its text, and one key ends it."""
    import yaml

    (folder / "procedures").mkdir(parents=True)
    site = {
        "kind": "terminal",
        "command": [sys.executable, "-c", ENDS],
        "layout": "plain",
        "open_early": True,
    }
    site["rules"] = {"free": ["read", "navigate", "write", "destructive"]}
    (folder / "site.yaml").write_text(yaml.safe_dump({**site, **more}))
    (folder / "profile.yaml").write_text(yaml.safe_dump({"signatures": []}))
    return folder


def at_the_cursor(text: str):
    """A step of a scripted model: type where the cursor stands on the screen it is shown."""
    import re

    def step(screen: str, last: str) -> Any:
        return "terminal_type", {"element": re.search(r"\[(e\d+)\] cursor", screen).group(1), "text": text}

    return step


def told_and_shown(screen: str, last: str) -> str:
    """The answer of a scripted model: what its last call was told, and the screen it is shown now."""
    return f"{last}\n{screen}"


@needs_a_terminal
async def test_an_agent_that_leaves_a_program_is_told_so_and_shown_its_last_screen(tmp_path, monkeypatch):
    """A user asked for the program to be left. A real model was told that its screen had not settled, then
    that the session was lost and that its last key may or may not have arrived, and it was put in front
    of the program started anew. It is told what happened: the key was sent, and the program has ended."""
    from cuga.backend.computer_use.adapter import ComputerUse

    from .test_agent_end_to_end import ScriptedModel, settings_for_an_agent

    settings_for_an_agent(monkeypatch, tmp_path)
    use = ComputerUse.from_folder(a_program_that_ends(tmp_path / "ends"))
    model = ScriptedModel({"Leave": [at_the_cursor("q"), told_and_shown]})
    agent = await use.create_agent(model=model, reset_policy_storage=True, filesystem_sync=False)
    name = os.path.basename(sys.executable)
    try:
        left = await agent.invoke("Leave the program.", thread_id="leaves")
        sessions = len(use.sessions)
    finally:
        await use.aclose()
        await agent.aclose()

    told, _, shown = left.answer.partition("\n")
    assert told == (
        f'Done: type on cursor "the cursor". State: not recognised, at "{name}". '
        "Messages: The program has ended."
    )
    assert shown.splitlines()[-8:] == [
        "This screen was read after your last action (type on cursor \"the cursor\"): it already shows what "
        "that action did.",
        f"Screen: {name}",
        f"At: {name} | state: not recognised | version 2, ended",
        "Messages:",
        "- The program has ended.",
        "Text:",
        "ready",
        "bye",
    ]
    assert "Elements:" not in shown
    assert len(model.seen) == 2 and sessions == 1, "it was not started anew by itself"
    assert use.stepper.record(use.key("leaves")).status != "outcome_unknown"


@needs_a_terminal
async def test_an_agent_that_goes_on_after_its_program_ended_is_given_the_program_started_anew(
    tmp_path, monkeypatch
):
    from cuga.backend.computer_use.adapter import ComputerUse

    from .test_agent_end_to_end import ScriptedModel, settings_for_an_agent

    settings_for_an_agent(monkeypatch, tmp_path)
    use = ComputerUse.from_folder(a_program_that_ends(tmp_path / "ends"))
    plan = [at_the_cursor("q"), lambda screen, last: ("terminal_press", {"key": "enter"}), told_and_shown]
    model = ScriptedModel({"Leave": plan})
    agent = await use.create_agent(model=model, reset_policy_storage=True, filesystem_sync=False)
    try:
        went_on = await agent.invoke("Leave the program and go on.", thread_id="goes-on")
    finally:
        await use.aclose()
        await agent.aclose()

    told, _, shown = went_on.answer.partition("\n")
    assert told == (
        "Not done: the application has ended its session, so nothing was sent. A new session is open, and "
        "its screen is shown: choose again from it."
    )
    assert "ended" not in shown and shown.rstrip().endswith("Text:\nready")
    assert '] cursor "the cursor"' in shown, "the program started anew can be typed to"


@needs_a_terminal
async def test_the_next_request_after_a_program_ended_finds_it_started_anew_and_says_so(
    tmp_path, monkeypatch
):
    from cuga.backend.computer_use.adapter import ComputerUse

    from .test_agent_end_to_end import ScriptedModel, settings_for_an_agent

    settings_for_an_agent(monkeypatch, tmp_path)
    use = ComputerUse.from_folder(a_program_that_ends(tmp_path / "ends"))
    model = ScriptedModel({"Leave": [at_the_cursor("q"), told_and_shown], "What": [told_and_shown]})
    agent = await use.create_agent(model=model, reset_policy_storage=True, filesystem_sync=False)
    try:
        await agent.invoke("Leave the program.", thread_id="twice")
        again = await agent.invoke("What does the program show?", thread_id="twice")
    finally:
        await use.aclose()
        await agent.aclose()

    assert "The session of this conversation had ended, and this is a new one" in again.answer
    assert again.answer.rstrip().endswith("Text:\nready") and "has ended." not in again.answer


# Shows what it is sent as a terminal that edits no line shows it: character by character, and a new line
# with a prompt for the Enter key.
ECHOES = """
import os, tty
tty.setraw(0)
os.write(1, b"ready\\r\\n> ")
while True:
    data = os.read(0, 65536)
    if not data:
        break
    os.write(1, data.replace(b"\\r", b"\\r\\n> "))
"""


def echoes(**settings: Any) -> TerminalEnvironment:
    return TerminalEnvironment([sys.executable, "-c", ECHOES], layout=Layout.plain(), **settings)


@needs_a_terminal
async def test_a_line_that_is_longer_than_the_screen_is_wide_is_read_as_the_one_line_it_is():
    """Read row by row, a command of a hundred and thirty characters was two lines, and the word at the fold
    was two words. The cursor holds the whole of what stands before it, from where its line begins."""
    command = "select number, customer from orders where status = 'cancelled' and customer like 'Lea%' order by number"
    environment = echoes()
    prompt = await environment.open()
    try:
        typed = await keyed(environment, prompt, command)
        rows = [line for line in environment.lines() if line]
        entered = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)
        short = await keyed(
            environment, entered, "x" * 78
        )  # full to the last place of its row, and no further
    finally:
        await environment.close()

    assert len(command) > 80 and rows == ["ready", ("> " + command)[:80], ("> " + command)[80:]]
    assert typed.body.splitlines() == ["ready", "> " + command], "one line, as it was typed"
    assert typed.elements[-1].value == "> " + command
    assert entered.body.splitlines() == ["ready", "> " + command, ">"]
    assert short.body.splitlines()[-1] == "> " + "x" * 78 and short.elements[-1].value == "> " + "x" * 78


@needs_a_terminal
async def test_a_line_that_was_typed_at_the_foot_of_the_screen_is_held_whole_though_its_beginning_left():
    """A prompt stands at the foot of the screen as soon as a program has written a screenful. A long command
    that is typed there pushes its own beginning up, and off the screen when it is long enough."""
    environment = TerminalEnvironment([sys.executable, "-c", ECHOES], layout=Layout.plain(), rows=4)
    prompt = await environment.open()
    command = "update orders set status = 'cancelled' where number in (" + ", ".join(
        map(str, range(1100, 1160))
    )
    try:
        typed = await keyed(environment, prompt, command + ");")
        rows = [row for row in environment.lines() if row]
    finally:
        await environment.close()

    assert len(command) > 4 * 80 and len(rows) == 4 and not rows[0].startswith(">")
    assert typed.body.splitlines() == ["ready", "> " + command + ");"]
    held = typed.elements[-1].value
    assert held.startswith("> update orders set status = 'cancelled' where number in (1100, 1101")
    assert held.endswith("1158, 1159);") and " more characters ...] " in held


@needs_a_terminal
async def test_what_the_cursor_holds_is_told_whole_up_to_a_length_and_then_with_its_middle_left_out():
    environment = echoes()
    prompt = await environment.open()
    try:
        typed = await keyed(
            environment, prompt, "delete from orders where " + "x" * 300 + " and status = 'open'"
        )
    finally:
        await environment.close()

    held = typed.elements[-1].value
    assert held.startswith("> delete from orders where xxx") and held.endswith("xxx and status = 'open'")
    assert len(held) <= 200 and " [... " in held and " more characters ...] " in held, (
        "how it begins and how it ends, which is what a person looks at, and how much stands between"
    )
    start, _, rest = held.partition(" [... ")
    count, _, end = rest.partition(" more characters ...] ")
    assert len(start) + int(count) + len(end) == len(
        "> delete from orders where " + "x" * 300 + " and status = 'open'"
    )
    assert (
        typed.body.splitlines()[-1].endswith("x and status = 'open'")
        and len(typed.body.splitlines()[-1]) > 300
    )


@needs_a_terminal
async def test_a_person_who_is_asked_about_a_key_is_shown_the_line_that_the_key_sends():
    """Where a person is asked first, they were asked about the Enter key with the first line of the screen
    and nothing else: the line that the key would send was not in what they agreed to."""
    from cuga.backend.computer_use.stepper import APPROVAL_NEEDED, Stepper

    sessions = SessionRegistry()
    stepper = Stepper(
        sessions=sessions,
        journal=MemoryJournal(),
        gate=Gate(GateRules()),
        profile=Profile(name="plain", kind="terminal", signatures=[]),
        environment=echoes,
    )
    key = SessionKey("tenant", "conversation", "plain")
    name = os.path.basename(sys.executable)
    try:
        prompt = (await stepper.look(key)).observation
        typing = await stepper.act(
            key, "type", {"element": prompt.elements[-1].id, "text": "delete from orders;"}
        )
        await stepper.confirm(key, typing.request.id, by="dana")
        stepper.view(key)
        enter = await stepper.act(key, "press", {"key": "enter"})
    finally:
        await sessions.close_all()

    assert typing.outcome == enter.outcome == APPROVAL_NEEDED
    assert typing.request.summary == (
        f'On "{name}" (a state that is not recognised): type on "the cursor" with text=delete from orders;. '
        'The screen says: ready. Before the cursor: ">". It may change data.'
    )
    assert enter.request.summary == (
        f'On "{name}" (a state that is not recognised): press with key=enter. '
        'The screen says: ready. Before the cursor: "> delete from orders;". It may change data.'
    )


# Takes a number at its prompt and writes that many lines, as a program does that is asked for a list.
LISTS = """
import os, tty
tty.setraw(0)
os.write(1, b"ready\\r\\n> ")
typed = b""
while True:
    data = os.read(0, 100)
    if not data:
        break
    for byte in data:
        if byte == 13:
            listed = b"".join(b"\\r\\nline %03d" % number for number in range(1, int(typed or b"0") + 1))
            os.write(1, listed + b"\\r\\n> ")
            typed = b""
        else:
            typed += bytes([byte])
            os.write(1, bytes([byte]))
"""


async def listed(count: int):
    """The readings of a program that was asked for ``count`` lines: the answer, and the screen after one
    more key. And the rows of the terminal while the answer stood on it."""
    environment = TerminalEnvironment([sys.executable, "-c", LISTS], layout=Layout.plain())
    prompt = await environment.open()
    try:
        asked = await keyed(environment, prompt, str(count))
        answer = await environment.act(Action("press", {"key": "enter"}), expected_version=asked.version)
        rows = [row for row in environment.lines() if row]
        later = await keyed(environment, answer, "0")
    finally:
        await environment.close()
    return answer, rows, later


@needs_a_terminal
async def test_an_answer_that_is_longer_than_the_screen_is_read_whole():
    """Forty lines on a screen of twenty-four rows: the first seventeen had left the screen when it was
    read, and with them the line that asked for them. A person scrolls back. What the program wrote in
    answer to the last action is the answer, however much of it still stands on the screen."""
    answer, rows, later = await listed(40)

    lines = [f"line {number:03d}" for number in range(1, 41)]
    assert rows == [*lines[17:], ">"] and len(rows) == 24, "what a person sees without scrolling back"
    assert answer.body.splitlines() == ["ready", "> 40", *lines, ">"] and answer.messages == ()
    assert later.body.splitlines() == [*lines[17:], "> 0"], "another action: the screen is the screen again"


@needs_a_terminal
async def test_of_an_answer_that_is_far_longer_than_the_screen_the_end_is_read_and_the_rest_is_counted():
    answer, rows, _ = await listed(900)

    told = re.fullmatch(
        r"(\d+) lines have scrolled off the screen since the last action, and the first (\d+) of them are "
        r"not shown\.",
        answer.messages[0],
    )
    scrolled, not_shown = int(told.group(1)), int(told.group(2))
    lines = answer.body.splitlines()
    first = int(lines[0].split()[1])
    assert scrolled == 902 - 23, (
        "the word ready, the line that asked, and nine hundred lines, less a screen of them"
    )
    assert lines == [*(f"line {number:03d}" for number in range(first, 901)), ">"]
    assert not_shown == first + 1, "the two lines before the list, and the lines of the list before this one"
    assert 2000 < len(answer.body) <= 3000 + 24 * 80, "as much of what left as a prompt can carry"


@needs_a_terminal
async def test_a_secret_that_stands_across_two_rows_is_hidden_as_one():
    """Typed near the edge of the screen, a secret runs on into the next row. Looked for row by row, neither
    half of it is the secret."""
    environment = echoes(credentials=CREDENTIALS.__getitem__)
    prompt = await environment.open()
    try:
        near_the_edge = await keyed(environment, prompt, "x" * 70)
        typed = await environment.act(
            Action("type", {"element": near_the_edge.elements[-1].id, "text": Secret("note")}),
            expected_version=near_the_edge.version,
        )
        rows = [row for row in environment.lines() if row]
    finally:
        await environment.close()

    assert rows[-2].endswith("x" + CREDENTIALS["note"][:8]) and rows[-1] == CREDENTIALS["note"][8:]
    assert typed.body.splitlines()[-1] == "> " + "x" * 70 + "(hidden)"
    assert typed.elements[-1].value == "> " + "x" * 70 + "(hidden)"


def test_a_row_that_the_layout_sets_apart_ends_the_line_that_ran_on_into_it():
    """The row of the messages is read as the message, whatever ran on into it, and the row after it begins
    a line of its own."""
    layout = Layout(
        title_row=None, code=None, message_row=1, status_row=None, option=None, entry=None, field=None
    )

    read = read_as(layout, "x" * 85 + "\r\na line of its own")

    assert read.messages == ("xxxxx",) and read.body.splitlines() == ["x" * 80, "a line of its own"]


# Reads the keys of the keypad as the usual library for screens does: after the first byte of a key that may
# be longer, it waits to see whether the rest follows, and takes the byte for the Escape key when none does.
# A box is open, and the Escape key closes it. The wait is its first argument, in seconds.
WAITS_AFTER_ESCAPE = """
import os, select, sys, tty
tty.setraw(0)
asks = b"\\x1b[?1h\\x1b=" if sys.argv[2] == "keypad" else b""
os.write(1, asks + b"\\x1b[2J\\x1b[HOrders\\r\\n\\r\\n  a box is open\\r\\n")
while True:
    key = os.read(0, 1)
    if key == b"\\x1b":
        if select.select([0], [], [], float(sys.argv[1]))[0]:
            os.write(1, b"an arrow: " + repr(os.read(0, 10)).encode() + b"\\r\\n")
        else:
            os.write(1, b"\\x1b[3;1H\\x1b[2K  the box is closed\\r\\n")
    elif key in (b"q", b""):
        break
"""


def waits_after_escape(wait: float = 1.0, keys: str = "keypad", **settings: Any) -> TerminalEnvironment:
    program = [sys.executable, "-c", WAITS_AFTER_ESCAPE, str(wait), keys]
    return TerminalEnvironment(program, layout=Layout.plain(), **settings)


async def pressed(environment, screen, key: str):
    """The screen after a key, and how long the key took."""
    started = asyncio.get_running_loop().time()
    after = await environment.act(Action("press", {"key": key}), expected_version=screen.version)
    return after, asyncio.get_running_loop().time() - started


@needs_a_terminal
async def test_a_lone_escape_is_told_once_the_program_has_acted_on_it():
    """The Escape key is one byte, and that byte begins every arrow and function key. So a program that
    reads the keys of the keypad waits after it, a second as a rule, before it takes it for the Escape key.
    The screen was read after a quarter of a second: the key was told as one that changed nothing, and
    the action after it found another screen than the one it was chosen on."""
    environment = waits_after_escape()
    box = await environment.open()
    try:
        closed, took = await pressed(environment, box, "escape")
        await asyncio.sleep(0.5)
        later = await environment.observe()
    finally:
        await environment.close()

    assert box.body.splitlines() == ["Orders", "a box is open"]
    assert closed.body.splitlines() == ["Orders", "the box is closed"] and closed.stable
    assert later.version == closed.version and 1.0 <= took < 2.0


@needs_a_terminal
async def test_only_a_lone_escape_to_a_program_that_reads_the_keypad_is_waited_for():
    """An arrow key begins with the same byte and is no Escape key: its bytes come together. And a program
    that never asked for the keys of the keypad takes every byte as it comes."""
    reads_the_keypad, reads_bytes = waits_after_escape(), waits_after_escape(0.0, "bytes")
    box, plain = await reads_the_keypad.open(), await reads_bytes.open()
    try:
        arrow, arrow_took = await pressed(reads_the_keypad, box, "up")
        at_once, at_once_took = await pressed(reads_bytes, plain, "escape")
    finally:
        await reads_the_keypad.close()
        await reads_bytes.close()

    assert arrow.body.splitlines()[-1] == "an arrow: b'OA'" and arrow_took < 0.8
    assert at_once.body.splitlines()[-1] == "the box is closed" and at_once_took < 0.8


@needs_a_terminal
async def test_how_long_a_lone_escape_is_waited_for_is_a_setting_and_stays_within_the_time_a_screen_has():
    """A site whose program acts on the key at once says so, and a key never takes longer than a screen has
    to settle: where that is too short for the wait, the screen is told as one that may still change."""
    from cuga.backend.computer_use.terminal import check as check_settings
    from cuga.backend.computer_use.terminal import source

    command = [sys.executable, "-c", WAITS_AFTER_ESCAPE, "0", "keypad"]
    no_wait = source({"command": command, "layout": "plain", "escape_seconds": 0}).make()
    short = waits_after_escape(settle_timeout=0.4)
    quick, box = await no_wait.open(), await short.open()
    try:
        closed, took = await pressed(no_wait, quick, "escape")
        unsettled, bounded = await pressed(short, box, "escape")
    finally:
        await no_wait.close()
        await short.close()

    assert closed.body.splitlines()[-1] == "the box is closed" and took < 0.8
    assert not unsettled.stable and bounded < 0.9
    assert check_settings({"command": command, "escape_seconds": 2.5}) == []
    assert check_settings({"command": command, "escape_seconds": -1}) == [
        "escape_seconds has to be a number of seconds, 0 or more"
    ]
    assert check_settings({"command": command, "escape_seconds": "soon"}) == [
        "escape_seconds has to be a number of seconds, 0 or more"
    ]


# A sign-on screen with two fields. The program ends at the key that is its first argument, after as many
# seconds as its second one says. Given a third, it clears the screen and says a last word before it goes.
SIGNS_ON_AND_ENDS = """
import os, sys, time, tty
tty.setraw(0)
form = "\\x1b[2J\\x1b[HDesk  SIGNON\\r\\n\\r\\n  User: \\x1b[4m          \\x1b[0m\\r\\n"
form += "  Password: \\x1b[4m          \\x1b[0m\\x1b[3;9H"
os.write(1, form.encode())
ends_at, wait = sys.argv[1].encode().decode("unicode_escape").encode(), float(sys.argv[2])
while True:
    key = os.read(0, 1)
    if key == ends_at or not key:
        time.sleep(wait)
        os.write(1, b"\\x1b[2J\\x1b[HToo many tries.\\r\\n" if sys.argv[3:] else b"")
        sys.exit(0)
    if key == b"\\t":
        os.write(1, b"\\x1b[4;13H")
"""


@needs_a_terminal
@pytest.mark.parametrize(
    ("ends_at", "wait", "last_word", "refused", "said"),
    [
        ("c", 0, [], False, "the program ended while the sign-on was typed"),  # the first letter of the user
        ("\\t", 0, [], False, "the program ended while the sign-on was typed"),  # on the way to the password
        (
            "\\x15",
            0,
            [],
            False,
            "the program ended while the sign-on was typed",
        ),  # the key that empties a field
        ("\\r", 0, [], True, "the program ended when the sign-on was sent"),
        ("\\r", 0.6, [], True, "the program ended when the sign-on was sent"),  # later than a key is answered
        # It says why and shows no sign-on any more: a last screen is no first screen, whatever stands on it.
        ("\\r", 0, ["says"], True, "the program ended when the sign-on was sent"),
    ],
)
async def test_a_program_that_ends_during_its_sign_on_opens_no_session_and_is_told_as_what_it_is(
    ends_at, wait, last_word, refused, said
):
    """A program that ends when it is sent a sign-on has not taken it: that is a refusal, and the next try
    counts against the account like the first. One that ends before the sign-on was sent refused nothing."""
    environment = TerminalEnvironment(
        [sys.executable, "-c", SIGNS_ON_AND_ENDS, ends_at, str(wait), *last_word],
        credentials=CREDENTIALS.__getitem__,
        sign_in=SignIn(),
    )

    with pytest.raises(EnvironmentFailure) as failure:
        await environment.open()

    assert str(failure.value) == said and isinstance(failure.value, SignOnRefused) is refused
    assert not isinstance(failure.value, Refused) and environment._fd is None  # noqa: SLF001


@needs_a_terminal
async def test_a_field_that_was_emptied_and_then_not_typed_into_is_not_told_as_untouched():
    """Typing into a field is the key that empties it, and then the text. When the text is not taken after
    that key was, something was sent: it is no refusal, whatever stopped the text."""
    layout = Layout(message_row=None, status_row=None, code=None, field=r"(\w+): (\S*)")
    environment = TerminalEnvironment([sys.executable, "-c", TWO_IN_A_LINE], layout=layout)
    form = await environment.open()
    write, sent = environment._write, []  # noqa: SLF001

    async def takes_one_key(keys: str) -> None:
        if sent:
            raise InvalidAction("the program does not read what is typed to it, and nothing was sent")
        sent.append(keys)
        await write(keys)

    environment._write = takes_one_key  # noqa: SLF001
    try:
        with pytest.raises(EnvironmentFailure, match="the field was emptied") as failure:
            await environment.act(
                Action("type", {"element": form.elements[0].id, "text": "Dana"}),
                expected_version=form.version,
            )
    finally:
        await environment.close()

    assert not isinstance(failure.value, Refused) and sent == ["\x15"]


@needs_a_terminal
async def test_what_has_left_the_screen_is_text_whatever_a_layout_would_make_of_it():
    """Thirty options on a screen of twenty-four rows. The ones that stand on it are options, and the ones
    that left are what the program said before: nothing in them can be acted on."""
    writes = (
        "import time; [print(f'  {n}. item {n}') for n in range(1, 31)]; "
        "print('Choice: ', end='', flush=True); time.sleep(60)"
    )
    layout = Layout(title_row=None, code=None, message_row=None, status_row=None)
    environment = TerminalEnvironment([sys.executable, "-c", writes], layout=layout)
    first = await environment.open()
    await environment.close()

    options = [(e.name, e.value) for e in first.elements if e.role == "option"]
    assert first.body.splitlines() == [f"{n}. item {n}" for n in range(1, 8)]
    assert options == [(str(n), f"item {n}") for n in range(8, 31)]


def test_more_of_the_same_lines_is_another_screen():
    """Row for row the screen is what it was, and one more line has left it: the program wrote on."""
    environment = TerminalEnvironment(["no program"], layout=Layout.plain(), rows=3)

    def read(written: str) -> Any:
        environment._grid.feed(written)  # noqa: SLF001
        environment._drawn = environment._drawing()  # noqa: SLF001
        return environment._snapshot(stable=True)  # noqa: SLF001

    first = read("same\r\nsame\r\nsame")
    more = read("\r\nsame")

    assert first.body == "same\nsame\nsame" and more.body == "same\nsame\nsame\nsame"
    assert more.version == first.version + 1 and more.digest != first.digest


def test_a_cursor_that_holds_something_else_on_the_same_rows_is_another_screen():
    """Row for row the screen is what it was, and what the cursor holds is read from where the cursor stands.
    Told as the same screen, a text that was chosen for the end of a line was typed into the middle of it."""
    environment = TerminalEnvironment(["no program"], layout=Layout.plain())

    def read(written: str) -> Any:
        environment._grid.feed(written)  # noqa: SLF001
        environment._drawn = environment._drawing()  # noqa: SLF001
        return environment._snapshot(stable=True)  # noqa: SLF001

    first = read("alpha\r\nbeta")
    moved = read("\x1b[1;3H")
    stays = read("")

    assert (first.elements[-1].value, moved.elements[-1].value) == ("beta", "al") and moved.body == first.body
    assert moved.version == first.version + 1 and moved.digest != first.digest
    assert (stays.version, stays.digest) == (moved.version, moved.digest), "read again where it stands"


# Counts what it is sent until an exclamation mark comes, and says how much it was.
COUNTS = """
import os, time, tty
tty.setraw(0)
os.write(1, b"ready\\r\\n")
total = 0
while True:
    data = os.read(0, 65536)
    total += len(data)
    if not data or data.endswith(b"!"):
        break
os.write(1, b"got %d\\r\\n" % total)
time.sleep(60)
"""


@needs_a_terminal
@pytest.mark.parametrize("text", ["x" * 29_999 + "!", "né " * 5_000 + "!"])
async def test_a_long_text_arrives_whole(text):
    """A terminal takes only so much in one go: about a thousand bytes on one system and twelve thousand on
    another. What is left over is sent when the program has read, and none of it is lost."""
    environment = TerminalEnvironment([sys.executable, "-c", COUNTS], layout=Layout.plain())
    first = await environment.open()
    try:
        after = await keyed(environment, first, text)
    finally:
        await environment.close()

    assert after.body.splitlines()[-1] == f"got {len(text.encode())}"


@needs_a_terminal
async def test_a_program_that_reads_nothing_is_not_typed_to_for_ever():
    """A part of a long text went in before the program stopped reading: what it makes of that part is not
    known, so this is no refusal. After it the terminal takes nothing at all, and that is one."""
    never_reads = "import os, time, tty; tty.setraw(0); os.write(1, b'busy\\r\\n'); time.sleep(60)"
    environment = TerminalEnvironment(
        [sys.executable, "-c", never_reads], layout=Layout.plain(), settle_timeout=0.3
    )
    first = await environment.open()
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(EnvironmentFailure, match="of the 200000 bytes") as cut:
            await keyed(environment, first, "x" * 200_000)
        with pytest.raises(InvalidAction, match="nothing was sent"):
            await keyed(environment, await environment.observe(), "y")
        took = asyncio.get_running_loop().time() - started
    finally:
        await environment.close()

    assert not isinstance(cut.value, Refused) and took < 5.0 and environment.sent == []


# Reads one whole line, as a program does that leaves the editing of a line to its terminal.
READS_LINES = """
import sys, time
print("ready", flush=True)
line = sys.stdin.readline()
print("got", len(line), flush=True)
time.sleep(60)
"""


@needs_a_terminal
async def test_a_line_longer_than_the_terminal_holds_is_refused_where_a_program_reads_whole_lines():
    """A terminal that edits the line for its program holds a line of so many bytes and no more. One
    system then cuts a longer line and hands it on, and another never hands it on. A command that is
    cut is another command, so a text that cannot fit is not sent at all."""
    from cuga.backend.computer_use.terminal import longest_line

    environment = TerminalEnvironment([sys.executable, "-c", READS_LINES], layout=Layout.plain())
    first = await environment.open()
    try:
        most = longest_line(environment._fd)  # noqa: SLF001 - what this system's terminals hold
        assert most in (1023, 4095), "the two systems this was measured on"
        with pytest.raises(InvalidAction, match=f"a line holds at most {most} bytes"):
            await keyed(environment, first, "x" * (most + 1))
        typed = await keyed(environment, first, "x" * most)
        entered = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)
    finally:
        await environment.close()

    assert entered.body.splitlines()[-1] == f"got {most + 1}", "the longest line arrives whole, with its end"


@needs_a_terminal
async def test_a_text_that_follows_a_text_is_refused_where_the_two_make_a_line_longer_than_the_terminal_holds():
    """Typed with no key between them, two texts are one line. Each of the two was held against what a line
    holds by itself: a long text that was typed in two parts was cut, or never handed on, without a word."""
    from cuga.backend.computer_use.terminal import longest_line

    environment = TerminalEnvironment([sys.executable, "-c", READS_LINES], layout=Layout.plain())
    first = await environment.open()
    try:
        most = longest_line(environment._fd)  # noqa: SLF001 - what this system's terminals hold
        half = most // 2
        typed = await keyed(environment, first, "x" * half)
        with pytest.raises(InvalidAction, match=f"at most {most} bytes .* after {half} that were typed"):
            await keyed(environment, typed, "y" * (most - half + 1))
        typed = await keyed(environment, typed, "y" * (most - half))
        entered = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)
        await keyed(environment, entered, "z" * most)  # a key was pressed: what is typed now is another line
    finally:
        await environment.close()

    assert entered.body.splitlines()[-1] == f"got {most + 1}", "the two that fit arrive whole, with the end"


# Takes one key by itself, as a menu does, and then reads a whole line and leaves its editing to the terminal.
TAKES_A_KEY_AND_THEN_A_LINE = """
import sys, termios, time, tty
before = termios.tcgetattr(0)
tty.setraw(0)
sys.stdout.write("key? ")
sys.stdout.flush()
key = sys.stdin.read(1)
termios.tcsetattr(0, termios.TCSADRAIN, before)
print()
print("line? ", end="", flush=True)
line = sys.stdin.readline()
print("got", key, len(line), flush=True)
time.sleep(60)
"""


@needs_a_terminal
async def test_what_was_typed_while_a_program_read_its_keys_itself_is_no_part_of_the_line_it_reads_later():
    from cuga.backend.computer_use.terminal import longest_line

    environment = TerminalEnvironment(
        [sys.executable, "-c", TAKES_A_KEY_AND_THEN_A_LINE], layout=Layout.plain()
    )
    first = await environment.open()
    try:
        asked = await keyed(environment, first, "n")
        most = longest_line(environment._fd)  # noqa: SLF001
        typed = await keyed(environment, asked, "x" * most)
        entered = await environment.act(Action("press", {"key": "enter"}), expected_version=typed.version)
    finally:
        await environment.close()

    assert most is not None and asked.elements[-1].value == "line?"
    assert entered.body.splitlines()[-1] == f"got n {most + 1}", "the line is whole, and the key is not in it"


@needs_a_terminal
async def test_a_program_that_reads_its_keys_itself_is_typed_to_without_a_limit_of_a_line():
    from cuga.backend.computer_use.terminal import longest_line

    environment = says_what_it_gets()
    await environment.open()
    try:
        assert longest_line(environment._fd) is None  # noqa: SLF001
    finally:
        await environment.close()


# ── Programs that were not written for this project ──────────────────────────


def a_database(folder) -> str:
    path = str(folder / "orders.db")
    with contextlib.closing(sqlite3.connect(path)) as made:
        made.execute("create table orders(number text, customer text, status text)")
        made.executemany(
            "insert into orders values(?, ?, ?)",
            [(str(1180 + n), f"customer {n}", "open" if n % 3 else "cancelled") for n in range(12)],
        )
        made.commit()
    return path


@needs_a_terminal
@pytest.mark.skipif(shutil.which("sqlite3") is None, reason="this system has no sqlite3 program")
async def test_the_command_line_of_a_database_is_asked_and_changed_through_its_prompt(tmp_path):
    path = a_database(tmp_path)
    # The prompt is set here: what the program shows by itself differs from one version of it to the next.
    command = ["sqlite3", "-list", "-cmd", ".prompt 'orders> ' '   ...> '", path]
    environment = TerminalEnvironment(command, layout=Layout.plain(), environment={"HOME": str(tmp_path)})
    prompt = await environment.open()
    # Longer than the screen is wide: the program folds it at the edge in its own way.
    long = (
        "select number from orders where status = 'cancelled' and customer like 'customer%' order by number;"
    )
    try:
        asked = await keyed(environment, prompt, "select count(*) from orders where status = 'open';")
        counted = await environment.act(Action("press", {"key": "enter"}), expected_version=asked.version)
        change = await keyed(
            environment, counted, "update orders set status = 'cancelled' where number = '1181';"
        )
        changed = await environment.act(Action("press", {"key": "enter"}), expected_version=change.version)
        folded = await keyed(environment, changed, long)
        listed = await environment.act(Action("press", {"key": "enter"}), expected_version=folded.version)
    finally:
        await environment.close()

    cursor = prompt.elements[-1]
    assert (cursor.role, cursor.name, cursor.value) == ("cursor", "the cursor", "orders>")
    assert prompt.address == "sqlite3"
    assert asked.elements[-1].value == "orders> select count(*) from orders where status = 'open';"
    assert counted.body.splitlines()[-2:] == ["8", "orders>"]
    with contextlib.closing(sqlite3.connect(path)) as held:
        assert held.execute("select status from orders where number = '1181'").fetchone() == ("cancelled",)
    assert len("orders> " + long) > 80 and folded.body.splitlines()[-1] == "orders> " + long
    assert folded.elements[-1].value == "orders> " + long, "what the Enter key sends, whole"
    assert listed.body.splitlines()[-6:] == ["1180", "1181", "1183", "1186", "1189", "orders>"]
    assert environment.not_known == {}


@needs_a_terminal
@pytest.mark.skipif(shutil.which("vim") is None, reason="this system has no vim program")
async def test_an_editor_changes_a_file_through_keys_and_what_it_shows_is_read_as_it_draws_it(tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("".join(f"note {n:02d}\n" for n in range(1, 41)))
    command = ["vim", "-u", "NONE", "-N", "-i", "NONE", "-n", str(notes)]
    environment = TerminalEnvironment(command, layout=Layout.plain(), environment={"HOME": str(tmp_path)})
    first = await environment.open()

    async def keys(screen, text):
        return await environment.act(
            Action("type", {"element": screen.elements[-1].id, "text": text}), expected_version=screen.version
        )

    try:
        deleted = await keys(first, "dd")
        opened = await keys(deleted, "Oa new line")
        back = await environment.act(Action("press", {"key": "escape"}), expected_version=opened.version)
        # Escape where there is nothing to leave: the editor shows the key in a corner while it waits to
        # see whether more of a longer key follows, and takes it away a second later.
        again = await environment.act(Action("press", {"key": "escape"}), expected_version=back.version)
        await asyncio.sleep(1.3)
        stays = await environment.observe()
        down = await environment.act(Action("press", {"key": "page_down"}), expected_version=stays.version)
        command_line = await keys(down, ":wq")
        left = await environment.act(Action("press", {"key": "enter"}), expected_version=command_line.version)
    finally:
        await environment.close()

    assert first.body.splitlines()[:2] == ["note 01", "note 02"]
    assert deleted.body.splitlines()[0] == "note 02", "the line under it came up: lines are deleted in place"
    assert back.body.splitlines()[:2] == ["a new line", "note 02"]
    assert stays.version == again.version, "the screen after the key is the one that stays"
    assert down.body.splitlines()[0] != "a new line", "the page key turned the page"
    assert left.ended and left.messages == ("The program has ended.",), "it was left, and that is told"
    assert notes.read_text().splitlines()[:3] == ["a new line", "note 02", "note 03"]
    assert environment.not_known == {}


@needs_a_terminal
@pytest.mark.skipif(shutil.which("less") is None, reason="this system has no less program")
async def test_a_pager_is_turned_with_the_page_keys_and_searched(tmp_path):
    long = tmp_path / "long.txt"
    long.write_text("".join(f"line {n:03d}\n" for n in range(1, 301)))
    environment = TerminalEnvironment(
        ["less", str(long)], layout=Layout.plain(), environment={"HOME": str(tmp_path), "LESS": ""}
    )
    first = await environment.open()
    try:
        second = await environment.act(Action("press", {"key": "page_down"}), expected_version=first.version)
        found = await environment.act(
            Action("type", {"element": second.elements[-1].id, "text": "/line 150"}),
            expected_version=second.version,
        )
        shown_there = await environment.act(Action("press", {"key": "enter"}), expected_version=found.version)
        end = await environment.act(Action("press", {"key": "end"}), expected_version=shown_there.version)
    finally:
        await environment.close()

    assert first.body.splitlines()[0] == "line 001" and second.body.splitlines()[0] == "line 024"
    assert shown_there.body.splitlines()[0] == "line 150"
    assert "line 300" in end.body.splitlines()
    assert environment.not_known == {}

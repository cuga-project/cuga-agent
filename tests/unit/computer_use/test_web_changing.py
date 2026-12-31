"""What the web environment learns about a line of text in which a number keeps changing by itself.

The part that needs a browser is in ``tests/browser/computer_use``: which part of a page keeps changing, and
what follows from it. Here is what is kept of it from one page to the next.
"""

from __future__ import annotations

import pytest

from cuga.backend.computer_use.web import line_with_a_number_that_goes

pytestmark = pytest.mark.unit


def test_a_line_with_a_number_that_goes_is_learned_as_what_every_such_line_looks_like():
    known, without = line_with_a_number_that_goes("Time on the server: 3", "Time on the server: …")

    assert without == "Time on the server: …"
    assert known.fullmatch("Time on the server: 0") and known.fullmatch("Time on the server: 1284")
    assert not known.fullmatch("Time on the server: soon")
    assert not known.fullmatch("Time on the server: 3 and more"), "the whole line has to fit"
    assert not known.fullmatch("Total of the order: 3")


def test_a_time_is_learned_with_its_form_and_with_what_stands_beside_it():
    known, _ = line_with_a_number_that_goes(
        "Updated at 12:03:55 by the night run", "Updated at … by the night run"
    )

    assert known.fullmatch("Updated at 9:00:01 by the night run")
    assert not known.fullmatch("Updated at 12:03 by the night run"), "a time of another form is another line"
    assert not known.fullmatch("Updated at 12:03:55 by Dana Levi")


def test_a_time_that_stands_alone_is_learned_and_a_number_that_stands_alone_is_not():
    known, _ = line_with_a_number_that_goes("12:03:55", "…")

    assert known.fullmatch("09:00:01") and not known.fullmatch("1183")
    assert line_with_a_number_that_goes("3", "…") is None, "every line that is a number would fit"
    assert line_with_a_number_that_goes("Up 3", "Up …") is None, "two letters say too little about what it is"


@pytest.mark.parametrize(
    "line, without, why",
    [
        ("The light is red", "The light is …", "words that take turns are not a number that goes"),
        ("3 of 12 done", "… of … done", "two parts that change"),
        ("Time on the server: 3", "Time on the server: 3", "nothing in it changes by itself"),
        ("Time on the server: 3", "Clock of the server: …", "the line is not the one that was read"),
        ("Time on the server: ", "Time on the server: …", "there is nothing where the part stood"),
        ("Price: 12.50 EUR today", "Price: … today", "a part with letters in it"),
    ],
)
def test_a_line_that_says_too_little_or_too_much_is_not_learned(line, without, why):
    assert line_with_a_number_that_goes(line, without) is None, why

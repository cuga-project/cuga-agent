"""The walk of the call stack that the web driver gives the browser library.

The library takes the call stack at every call it gets. The walk it would take asks every frame for its
file, and for a frame of no file Python looks through every module that is loaded. These tests need no
browser: they hold the walk that the driver gives against the one it stands in for.
"""

from __future__ import annotations

import inspect
import sys
import types
from typing import Any, Callable, List, Tuple

import pytest

from cuga.backend.computer_use import web

pytestmark = pytest.mark.unit

# Code that was written while the program ran: its frame belongs to no file, as the lowest frames of a
# program do that was started as a module.
OF_NO_FILE = "def through(what):\n    return what()\n"


def through_a_frame_of_no_file(what: Callable[[], Any]) -> Any:
    made: dict = {}
    exec(compile(OF_NO_FILE, "<written while the program ran>", "exec"), made)  # noqa: S102 - the test's own text
    return made["through"](what)


def told(frames: List[Any]) -> List[Tuple[Any, str, int, str, Any, Any]]:
    """What a walk tells of each frame, in the words that the library reads."""
    return [
        (frame.frame, frame.filename, frame.lineno, frame.function, frame.code_context, frame.index)
        for frame in frames
    ]


def both() -> Tuple[List[Any], List[Any]]:
    return web._cheap_stack(0), inspect.stack(0)  # noqa: SLF001 - the two walks, from one line


def test_the_cheap_walk_tells_of_every_frame_what_the_dear_one_tells():
    cheap, dear = both()

    assert told(cheap) == told(dear) and len(cheap) > 5
    assert cheap[0].function == "both" and cheap[1].function == sys._getframe().f_code.co_name  # noqa: SLF001
    assert all(isinstance(frame, inspect.FrameInfo) for frame in cheap)


def test_it_tells_the_same_of_a_frame_of_no_file():
    cheap, dear = through_a_frame_of_no_file(both)

    assert told(cheap) == told(dear)
    assert [frame.filename for frame in cheap[:2]] == [__file__, "<written while the program ran>"]


def test_the_cheap_walk_asks_no_frame_for_its_module(monkeypatch):
    asked: List[Any] = []
    real = inspect.getmodule

    def counted(thing: Any, _filename: Any = None) -> Any:
        asked.append(_filename)
        return real(thing, _filename)

    monkeypatch.setattr(inspect, "getmodule", counted)

    through_a_frame_of_no_file(lambda: inspect.stack(0))
    assert "<written while the program ran>" in asked, (
        "the walk it stands in for asks, and that is what costs"
    )

    asked.clear()
    through_a_frame_of_no_file(lambda: web._cheap_stack(0))  # noqa: SLF001
    assert asked == []


@pytest.fixture
def library(monkeypatch):
    """The two modules of the browser library that take the call stack, as they were before this test and
    as they are again after it."""
    connection = pytest.importorskip("playwright._impl._connection")
    network = pytest.importorskip("playwright._impl._network")
    for module in (connection, network):
        monkeypatch.setattr(module, "inspect", inspect)
    return connection, network


def test_the_browser_library_is_given_the_cheap_walk_and_the_rest_of_inspect_as_it_is(library):
    assert web._walk_cheaply() == ["playwright._impl._connection", "playwright._impl._network"]  # noqa: SLF001

    for module in library:
        assert module.inspect.stack is web._cheap_stack  # noqa: SLF001
        assert module.inspect.FrameInfo is inspect.FrameInfo and module.inspect.isframe is inspect.isframe
    assert inspect.stack is not web._cheap_stack, "nobody else's walk is another one"  # noqa: SLF001

    given = library[0].inspect
    assert web._walk_cheaply() == ["playwright._impl._connection", "playwright._impl._network"]  # noqa: SLF001
    assert library[0].inspect is given, "given once"


def test_a_library_that_is_built_otherwise_is_left_as_it_is(monkeypatch):
    theirs = object()
    otherwise = types.ModuleType("playwright._impl._connection")
    otherwise.inspect = theirs  # not the module of that name: the library has made something of its own
    without = types.ModuleType("playwright._impl._network")  # and here it takes no stack any more
    monkeypatch.setitem(sys.modules, otherwise.__name__, otherwise)
    monkeypatch.setitem(sys.modules, without.__name__, without)

    assert web._walk_cheaply() == []  # noqa: SLF001

    assert otherwise.inspect is theirs and not hasattr(without, "inspect")

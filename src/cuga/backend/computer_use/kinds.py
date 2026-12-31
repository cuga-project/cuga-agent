"""The kinds of environment, by name.

A kind is what turns the settings of one site into environments: the web, a
terminal, or a kind that somebody else wrote for an application of theirs. A
site names its kind, and nothing else in a deployment's files is code.

A kind is a function. It takes the site's own settings and a way to get a
stored credential by its name, and gives a ``Source``. It may carry a second
function, ``check``, that says what is wrong with a set of settings.

A separate package adds a kind by naming it among its entry points, in the
group ``cuga.computer_use.kinds``. Nothing here names such a package, and a
kind is loaded only when a site asks for it.
"""

from __future__ import annotations

import importlib
import importlib.metadata
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

from .environment import Environment

GROUP = "cuga.computer_use.kinds"
Credentials = Callable[[str], str]


async def _nothing_to_close() -> None:
    return None


@dataclass(frozen=True, slots=True)
class Source:
    """Where the environments of one site come from.

    ``make`` gives a new environment for every session. ``aclose`` gives back
    what all of them share, such as one browser.
    """

    make: Callable[[], Environment]
    aclose: Callable[[], Awaitable[None]] = _nothing_to_close


Kind = Callable[[Mapping[str, Any], Optional[Credentials]], Source]


class UnknownKind(LookupError):
    def __init__(self, name: str) -> None:
        super().__init__(f"there is no kind of environment named {name!r}. Known: {', '.join(known())}")
        self.name = name


# The kinds that come with this package, by where each is found. None of them is loaded until asked for.
_OWN = {
    "web": "cuga.backend.computer_use.web:source",
    "terminal": "cuga.backend.computer_use.terminal:source",
}
_registered: Dict[str, Kind] = {}


def register(name: str, kind: Kind) -> None:
    """Add a kind from code. A package adds its kind through an entry point instead."""
    _registered[name] = kind


def _from_packages() -> Dict[str, Any]:
    return {point.name: point for point in importlib.metadata.entry_points(group=GROUP)}


def known() -> List[str]:
    return sorted({*_OWN, *_registered, *_from_packages()})


def kind(name: str) -> Kind:
    """The kind of this name. What was registered in code comes first, then this package's own, then other packages'."""
    if name in _registered:
        return _registered[name]
    if name in _OWN:
        module, _, attribute = _OWN[name].partition(":")
        return getattr(importlib.import_module(module), attribute)
    point = _from_packages().get(name)
    if point is None:
        raise UnknownKind(name)
    return point.load()


def source(name: str, settings: Mapping[str, Any], credentials: Optional[Credentials] = None) -> Source:
    return kind(name)(settings, credentials)


def problems(name: str, settings: Mapping[str, Any]) -> List[str]:
    """What is wrong with these settings for this kind, as far as the kind can tell without opening anything."""
    check = getattr(kind(name), "check", None)
    return list(check(settings)) if callable(check) else []

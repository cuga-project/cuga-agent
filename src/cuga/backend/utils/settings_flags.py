"""Read an on/off setting the way the deprecated env aliases are parsed.

Dynaconf parses ``DYNACONF_*`` env values on its own: ``true`` becomes a bool, ``1`` and
``0`` become ints, and ``TRUE``, ``yes``, ``off`` stay strings. ``setting_flag`` accepts all
of these: bool, int 0/1, and the strings ``true/1/yes/on`` and ``false/0/no/off``
(case-insensitive, trimmed, an inline `` #`` comment dropped), the same set
:func:`cuga.config_refs.coerce_like` accepts for the deprecated env names. Any other
value gives ``default``.
"""

from __future__ import annotations

from typing import Any

from cuga.config_refs import coerce_like


def as_flag(value: Any, default: bool) -> bool:
    """``value`` as a bool, or ``default`` when it is not a recognised on/off value."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value) if value in (0, 1) else default
    if isinstance(value, str):
        try:
            return coerce_like(value.split(" #", 1)[0], True)
        except ValueError:
            return default
    return default


def setting_flag(key: str, default: bool) -> bool:
    """The on/off setting ``key`` (dotted), read from ``cuga.config.settings`` now."""
    from cuga.config import settings

    return as_flag(settings.get(key, default), default)

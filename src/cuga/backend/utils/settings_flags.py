"""Read an on/off setting whether Dynaconf parsed it as a bool, an int 0/1 or a string like ``yes``."""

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

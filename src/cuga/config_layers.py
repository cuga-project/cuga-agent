"""Dynaconf loader that merges CUGA's layered TOML files: tables merge, later scalars and lists replace.

Dynaconf's own merge replaces whole tables or appends lists, hence this loader.
Imported very early: keep it to stdlib, dynaconf and loguru.
"""

from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from dynaconf import Dynaconf
from dynaconf.base import Settings
from dynaconf.loaders import env_loader
from loguru import logger

LOCAL_SETTINGS_FILENAME = "settings.local.toml"
LOCAL_SETTINGS_ENV = "CUGA_LOCAL_SETTINGS"

# Identifier recorded by Dynaconf for values that come from the merged files.
LOADER_IDENTIFIER = "cuga_layers"


@dataclass(frozen=True)
class Layer:
    """One settings file in the load order. ``path=None`` or a missing file adds nothing."""

    name: str
    path: str | os.PathLike[str] | None


@dataclass(frozen=True)
class LoadedLayer:
    """A layer that was read, with the data it contributed (before merging)."""

    name: str
    path: str
    data: dict[str, Any]


PostLoadStep = Callable[[Settings], None]


@dataclass
class LayerState:
    """Per-instance loader state: what to load and what was loaded last."""

    provider: Callable[[], list[Layer]]
    post_load: list[PostLoadStep] = field(default_factory=list)
    loaded: list[LoadedLayer] = field(default_factory=list)
    merged: dict[str, Any] = field(default_factory=dict)
    # Top-level key of a single-key load (``get(key, fresh=True)``); ``None`` for a full load.
    loading_key: str | None = None


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return ``base`` with ``override`` merged in: dicts recursively, other values replaced."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        current = result.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = deep_merge(current, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _lower_top_level(data: dict[str, Any]) -> dict[str, Any]:
    # So `[FEATURES]` and `[features]` in two files merge instead of replacing.
    return {str(k).lower(): v for k, v in data.items()}


def read_toml(path: str | os.PathLike[str]) -> dict[str, Any]:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def merge_layers(layers: Iterable[Layer]) -> tuple[dict[str, Any], list[LoadedLayer]]:
    """Read and merge ``layers`` in order. Missing files are skipped."""
    merged: dict[str, Any] = {}
    loaded: list[LoadedLayer] = []
    for layer in layers:
        if not layer.path:
            continue
        path = os.fspath(layer.path)
        if not os.path.isfile(path):
            continue
        data = _lower_top_level(read_toml(path))
        loaded.append(LoadedLayer(name=layer.name, path=path, data=data))
        merged = deep_merge(merged, data)
    return merged, loaded


def find_git_root(start: str | os.PathLike[str]) -> Path | None:
    """Return the first folder at or above ``start`` that contains ``.git`` (file or folder)."""
    current = Path(start).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def find_local_settings(cwd: str | os.PathLike[str] | None = None) -> Path | None:
    """Locate ``settings.local.toml``: ``CUGA_LOCAL_SETTINGS``, else the cwd, else the git root."""
    explicit = os.environ.get(LOCAL_SETTINGS_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path.resolve()
        logger.warning(
            f"{LOCAL_SETTINGS_ENV}={explicit!r} does not point to a file; no local settings loaded"
        )
        return None

    base = Path(cwd if cwd is not None else os.getcwd()).resolve()
    candidate = base / LOCAL_SETTINGS_FILENAME
    if candidate.is_file():
        return candidate
    git_root = find_git_root(base)
    if git_root is not None and git_root != base:
        candidate = git_root / LOCAL_SETTINGS_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _state_of(obj: Settings) -> LayerState | None:
    # Class attribute lookup: avoids Settings.__getattribute__ treating it as a setting.
    return type(obj).__dict__.get("_cuga_layer_state")


def load(obj: Settings, env=None, silent=True, key=None, validate=False) -> None:
    """Dynaconf loader entry point (``LOADERS_FOR_DYNACONF``)."""
    state = _state_of(obj)
    if state is not None:
        merged, loaded = merge_layers(state.provider())
        state.merged = merged
        state.loaded = loaded
        if key is None:
            if merged:
                obj.update(merged, loader_identifier=LOADER_IDENTIFIER, validate=validate)
        else:
            wanted = str(key).lower()
            if wanted in merged:
                obj.set(key, merged[wanted], loader_identifier=LOADER_IDENTIFIER, validate=validate)

    # DYNACONF_* env vars on top of every file, as Dynaconf does by default.
    env_loader.load(obj, env, silent=silent, key=key, validate=validate)

    if state is not None:
        state.loading_key = None if key is None else str(key).lower()
        try:
            for step in state.post_load:
                step(obj)
        finally:
            state.loading_key = None


def make_layered_settings(
    provider: Callable[[], list[Layer]],
    *,
    post_load: list[PostLoadStep] | None = None,
    **dynaconf_kwargs: Any,
) -> tuple[Dynaconf, LayerState]:
    """Build a Dynaconf instance whose files come from ``provider``, called on every load.

    ``post_load`` steps run after env vars apply; the list is kept by reference.
    """
    state = LayerState(provider=provider, post_load=post_load if post_load is not None else [])
    wrapper = type("CugaLayeredSettings", (Settings,), {"_cuga_layer_state": state})
    instance = Dynaconf(
        settings_files=[],
        loaders=[__name__],
        _wrapper_class=wrapper,
        **dynaconf_kwargs,
    )
    return instance, state

"""Layered settings files for :mod:`cuga.config`.

CUGA loads several TOML files on top of each other (``settings.toml``, the model,
mode and knowledge files, ``settings.local.toml``). This module merges them with
one rule:

* tables merge key by key, recursively;
* scalar values and lists from a later file replace the earlier ones.

Dynaconf's own behaviour is different: without ``merge_enabled`` a later file
replaces a whole top-level table, and with it lists are appended. So CUGA does
not hand the files to Dynaconf. Instead this module is registered as a Dynaconf
*loader* (see :func:`make_layered_settings`). On every load, including
``settings.reload()``, the loader:

1. asks the instance's layer provider which files to read, and merges them;
2. runs Dynaconf's env loader, so ``DYNACONF_<SECTION>__<KEY>`` env vars apply on
   top of every file, exactly as before;
3. runs the instance's post-load steps (for example the sandbox-mode platform
   fallback in :mod:`cuga.config`).

This module is imported very early: keep it to stdlib, dynaconf and loguru.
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
    # Set while post-load steps run for a single-key load (``settings.get(key, fresh=True)``),
    # which reloads only that key's top-level table; ``None`` during a full load.
    loading_key: str | None = None


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return ``base`` with ``override`` merged in; neither input is modified.

    Tables (dicts) merge key by key, recursively. Every other value, lists
    included, is replaced by the value from ``override``.
    """
    result = copy.deepcopy(base)
    for key, value in override.items():
        current = result.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = deep_merge(current, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _lower_top_level(data: dict[str, Any]) -> dict[str, Any]:
    # Dynaconf top-level keys are case-insensitive; normalise so `[FEATURES]` and
    # `[features]` in two files merge instead of one replacing the other.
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
    """Locate ``settings.local.toml``.

    ``CUGA_LOCAL_SETTINGS`` wins when set (a missing file there means no local
    layer). Otherwise the current folder, then the root of the git repository the
    current folder is in. No other parent folder is searched, so a folder cannot
    pick up a file from somewhere above the project.
    """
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
    """Build a Dynaconf instance whose files come from ``provider`` via :func:`load`.

    ``provider`` is called on every load (startup and ``reload()``), so it may
    re-discover files. ``post_load`` steps run after the env vars are applied;
    each receives the Dynaconf ``Settings`` object and may set values on it. The
    list is kept by reference, so steps appended to it later also run.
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

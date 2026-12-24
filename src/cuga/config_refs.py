"""Post-load steps for :mod:`cuga.config`: removed env names, secret-class checks, references.

Imported very early: keep it to stdlib, dynaconf and loguru.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Callable, Mapping

from dynaconf.base import Settings
from dynaconf.utils.parse_conf import parse_conf_data
from loguru import logger

from cuga import config_classes, config_removed
from cuga.config_layers import LoadedLayer, _state_of

REFERENCE_SCHEMES = ("env", "db", "vault", "aws")
_REFERENCE_RE = re.compile(r"^(env|db|vault|aws)://(\S+)$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BARE_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Model files keep their api_key forms, so the literal checks skip them.
_UNCHECKED_LAYERS = frozenset({"model"})

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class SecretLiteralError(ValueError):
    """A settings file holds a literal value for a secret-class setting."""


class RemovedEnvNameError(ValueError):
    """A removed env var that must not be ignored silently is set."""


def parse_reference(value: Any) -> tuple[str, str] | None:
    """Return ``(scheme, target)`` when ``value`` is a whole-value reference, else ``None``."""
    if not isinstance(value, str):
        return None
    match = _REFERENCE_RE.match(value.strip())
    if match is None:
        return None
    scheme, target = match.group(1), match.group(2)
    if scheme == "env" and not _ENV_NAME_RE.match(target):
        return None
    return scheme, target


def is_reference(value: Any) -> bool:
    return parse_reference(value) is not None


def env_reference_name(ref: str) -> str | None:
    parsed = parse_reference(ref)
    return parsed[1] if parsed and parsed[0] == "env" else None


_logged: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _logged:
        _logged.add(message)
        logger.warning(message)


def _set(value: str | None) -> bool:
    return value is not None and value.strip() != ""


def dynaconf_env_name(key: str) -> str:
    return "DYNACONF_" + key.upper().replace(".", "__")


def coerce_like(raw: str, current: Any) -> Any:
    """Parse the env string ``raw`` to the type of ``current``. Raises ``ValueError`` if it cannot."""
    if isinstance(current, bool):
        lowered = raw.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        raise ValueError(f"expected a boolean (true/false), got {raw!r}")
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError:
            return float(raw)
    if isinstance(current, float):
        return float(raw)
    if current is None or isinstance(current, str):
        return raw
    return parse_conf_data(raw, tomlfy=True)


def is_local_layer(layer: LoadedLayer) -> bool:
    return layer.name == "local"


def winning_user_layers(
    layers: list[LoadedLayer], key: str, user_layer: Callable[[LoadedLayer], bool] = is_local_layer
) -> list[str]:
    """Paths of the user layers that set ``key`` with no later shipped layer overriding it."""
    paths: list[str] = []
    for layer in reversed(layers):
        if _lookup(layer.data, key) is _MISSING:
            continue
        if not user_layer(layer):
            break
        paths.append(layer.path)
    return list(reversed(paths))


def key_set_by_operator(
    key: str,
    layers: list[LoadedLayer],
    environ: Mapping[str, str],
    user_layer: Callable[[LoadedLayer], bool] = is_local_layer,
) -> bool:
    """Whether a user file or a ``DYNACONF_*`` env var set ``key``."""
    return bool(winning_user_layers(layers, key, user_layer)) or _env_sets(key, environ)


def _env_sets(key: str, environ: Mapping[str, str]) -> bool:
    """Whether the ``DYNACONF_*`` var of ``key``, or of a parent table whose value holds ``key``, is set."""
    parts = key.split(".")
    for depth in range(len(parts), 0, -1):
        raw = environ.get(dynaconf_env_name(".".join(parts[:depth])))
        if not _set(raw):
            continue
        if depth == len(parts):
            return True
        try:
            parsed = parse_conf_data(raw, tomlfy=True)
        except Exception:
            continue
        if not isinstance(parsed, Mapping):
            parsed = getattr(parsed, "value", parsed)  # an @merge token carries its table in .value
        if isinstance(parsed, Mapping) and _lookup(parsed, ".".join(parts[depth:])) is not _MISSING:
            return True
    return False


def set_by_operator(key: str, environ: Mapping[str, str] | None = None) -> bool:
    """:func:`key_set_by_operator` for the live settings; env is read now, not at load."""
    from cuga import config as cuga_config  # imported here: cuga.config imports this module

    env = os.environ if environ is None else environ
    user_layer = getattr(cuga_config, "_is_user_layer", is_local_layer)
    return key_set_by_operator(
        key,
        cuga_config.settings_layers(),
        env,
        user_layer=user_layer,
    )


def warn_removed_env_names(_obj: Settings | None = None, environ: Mapping[str, str] | None = None) -> None:
    """Post-load step: warn once for each removed env var that is set. Its value is ignored."""
    env = os.environ if environ is None else environ
    fatal = sorted(name for name in config_removed.FATAL_REMOVED_ENV_NAMES if _set(env.get(name)))
    if fatal:
        raise RemovedEnvNameError(
            "; ".join(f"{name} was removed; use {config_removed.REMOVED_ENV_NAMES[name]}" for name in fatal)
            + ". Its value is not read, so unset it after moving the value."
        )
    for old, replacement in config_removed.REMOVED_ENV_NAMES.items():
        if _set(env.get(old)):
            _warn_once(f"{old} was removed; use {replacement}.")
    for pattern, replacement in config_removed.REMOVED_ENV_PATTERNS.items():
        regex = re.compile(pattern)
        for name in sorted(env):
            if name not in config_removed.REMOVED_ENV_NAMES and regex.fullmatch(name) and _set(env.get(name)):
                _warn_once(f"{name} was removed; use {replacement}.")


_MISSING = object()


def _lookup(data: Mapping[str, Any], dotted: str) -> Any:
    current: Any = data
    for part in dotted.split("."):
        if not isinstance(current, Mapping):
            return _MISSING
        if part in current:
            current = current[part]
            continue
        # Keys are case-insensitive at every depth, as Dynaconf reads them ([STORAGE.EMBEDDING] API_KEY).
        matches = [k for k in current if str(k).lower() == part.lower()]
        if not matches:
            return _MISSING
        current = current[matches[0]]
    return current


def _is_literal(value: Any) -> bool:
    if value is _MISSING or value is None:
        return False
    if isinstance(value, str) and (value.strip() == "" or is_reference(value)):
        return False
    return True


def _literal_sources(obj: Settings, key: str) -> list[str]:
    # Files only: a DYNACONF_* env value is already in env. Not the live value: it may be resolved.
    state = _state_of(obj)
    loaded = state.loaded if state is not None else []
    return [
        layer.path
        for layer in loaded
        if layer.name not in _UNCHECKED_LAYERS and _is_literal(_lookup(layer.data, key))
    ]


def check_setting_classes(obj: Settings) -> None:
    """Raise on a literal secret in a settings file; warn on a literal connection value."""
    state = _state_of(obj)
    for key, (kind, default_ref) in config_classes.SETTING_CLASSES.items():
        for layer in state.loaded if state is not None else []:
            value = _lookup(layer.data, key)
            if layer.name not in _UNCHECKED_LAYERS and isinstance(value, str) and not value.strip():
                # An older settings.toml with key = "" replaces the packaged reference.
                _warn_once(
                    f"{key} is empty in {layer.path}, which replaces {default_ref}: "
                    f"{env_reference_name(default_ref) or 'its env var'} is not read. Remove the line to use it."
                )
        sources = _literal_sources(obj, key)
        if not sources:
            continue
        env_name = env_reference_name(default_ref) or "an env var"
        where = ", ".join(sources)
        # The value is never logged.
        if kind == config_classes.SECRET:
            raise SecretLiteralError(
                f"{key} in {where} holds a literal secret. Put the value in the {env_name} env var "
                f"and keep {key} = \"{default_ref}\"."
            )
        _warn_once(
            f"{key} holds a literal value (in {where}); connection values belong in env. "
            f"Set {env_name} and keep {key} = \"{default_ref}\"."
        )


_SECRET_KEY_RE = re.compile(r"(^|_)(api_key|apikey|token|secret|password|passwd)$", re.IGNORECASE)
_SECRET_VALUE_RES = (
    re.compile(r"^sk-[A-Za-z0-9_\-]{16,}$"),
    re.compile(r"^(ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}$"),
    re.compile(r"^xox[abprs]-[A-Za-z0-9\-]{10,}$"),
    re.compile(r"^AKIA[0-9A-Z]{16}$"),
)


def _entropy(text: str) -> float:
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def looks_like_secret(key: str, value: Any) -> bool:
    """Heuristic: does a literal ``value`` at ``key`` look like a key, token or password?"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or is_reference(text) or _BARE_ENV_NAME_RE.match(text):
        return False
    leaf = key.rsplit(".", 1)[-1]
    if _SECRET_KEY_RE.search(leaf):
        return True
    if any(pattern.match(text) for pattern in _SECRET_VALUE_RES):
        return True
    if len(text) >= 32 and not re.search(r"[\s/\\.:]", text):
        classes = sum(bool(re.search(p, text)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
        return classes >= 3 and _entropy(text) >= 4.0
    return False


def _leaves(data: Any, prefix: str = ""):
    if isinstance(data, Mapping):
        for k, v in data.items():
            path = f"{prefix}.{k}" if prefix else str(k).lower()
            yield from _leaves(v, path)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            yield from _leaves(item, f"{prefix}[{index}]")
    else:
        yield prefix, data


def warn_secret_looking_local_values(obj: Settings) -> None:
    """Warn about values that look like secrets in the user's files (``settings.local.toml`` or a
    working-folder ``settings.toml``)."""
    import sys

    cuga_config = sys.modules.get("cuga.config")
    user_layer = getattr(cuga_config, "_is_user_layer", is_local_layer)
    state = _state_of(obj)
    for layer in state.loaded if state is not None else []:
        if not user_layer(layer):
            continue
        for path, value in _leaves(layer.data):
            if path in config_classes.SETTING_CLASSES:
                continue  # checked by check_setting_classes
            if looks_like_secret(path, value):
                _warn_once(
                    f"{path} in {layer.path} looks like a secret. Keep secrets in env (.env) and "
                    "reference them, for example env://MY_API_KEY."
                )


_referenced: dict[str, str] = {}


def referenced_settings() -> dict[str, str]:
    """``{dotted.key: reference}`` for every reference seen by the last settings load."""
    return dict(_referenced)


def referenced_env_names() -> list[str]:
    """Sorted env var names that the last settings load referenced with ``env://``."""
    names = {env_reference_name(ref) for ref in _referenced.values()}
    return sorted(name for name in names if name)


def _resolve_value(path: str, value: Any, seen: dict[str, str]) -> Any:
    if isinstance(value, list):
        return [_resolve_value(f"{path}[{i}]", item, seen) for i, item in enumerate(value)]
    if isinstance(value, Mapping):
        return {k: _resolve_value(f"{path}.{k}", v, seen) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    parsed = parse_reference(value)
    if parsed is None:
        if "env://" in value:
            _warn_once(
                f"{path} contains env:// inside a longer value; it is not resolved. A reference must be "
                "the whole value, for example env://NAME."
            )
        return value
    seen[path] = value.strip()
    scheme, target = parsed
    if scheme == "env":
        return os.environ.get(target)
    return value  # db://, vault://, aws://: resolved at use by resolve_secret


def _resolve_tree(
    obj: Settings, data: Mapping[str, Any], prefix: str, seen: dict[str, str], dotted_key: bool = False
) -> None:
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else str(k).lower()
        has_dot = dotted_key or "." in str(k)
        if isinstance(v, Mapping):
            _resolve_tree(obj, v, path, seen, has_dot)
            continue
        resolved = _resolve_value(path, v, seen)
        if resolved == v and type(resolved) is type(v):
            continue
        if has_dot:
            # obj.set() splits on dots, so it cannot address this key.
            _warn_once(f"Cannot resolve the reference at {path}: a key on its path contains a dot.")
            continue
        obj.set(path, resolved)


def resolve_references(obj: Settings) -> None:
    """Post-load step: class checks, local-file secret scan, then resolve ``env://`` references."""
    data = obj.as_dict()
    check_setting_classes(obj)
    warn_secret_looking_local_values(obj)
    seen: dict[str, str] = {}
    _resolve_tree(obj, data, "", seen)
    state = _state_of(obj)
    if state is not None and state.loading_key is not None:
        # A single-key load re-read only one table; the others hold resolved values already.
        # Drop that table's old records first so a reference it no longer holds is not reported.
        key = state.loading_key
        for path in [p for p in _referenced if p == key or p.startswith((f"{key}.", f"{key}["))]:
            del _referenced[path]
        _referenced.update(seen)
        return
    _referenced.clear()
    _referenced.update(seen)

"""Post-load steps for :mod:`cuga.config`: removed names and keys, secret-class checks, references.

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


class RemovedIsolationSettingError(ValueError):
    """An operator still sets a removed sandbox key that asked for isolation."""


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
    """Whether a user file or the ``DYNACONF_*`` env var set ``key``."""
    return bool(winning_user_layers(layers, key, user_layer)) or _set(environ.get(dynaconf_env_name(key)))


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
    for old, replacement in config_removed.REMOVED_ENV_NAMES.items():
        if _set(env.get(old)):
            _warn_once(f"{old} was removed; use {replacement}.")
    for pattern, replacement in config_removed.REMOVED_ENV_PATTERNS.items():
        regex = re.compile(pattern)
        for name in sorted(env):
            if name not in config_removed.REMOVED_ENV_NAMES and regex.fullmatch(name) and _set(env.get(name)):
                _warn_once(f"{name} was removed; use {replacement}.")


def warn_removed_settings(
    obj: Settings,
    environ: Mapping[str, str] | None = None,
    user_layer: Callable[[LoadedLayer], bool] = is_local_layer,
) -> None:
    """Post-load step: warn once for each removed settings key a user file or its env var sets.

    Its value is ignored. Uses the layers of the load in progress, so it works on the first load.
    """
    state = _state_of(obj)
    layers = state.loaded if state is not None else []
    env = os.environ if environ is None else environ
    for key, replacement in config_removed.REMOVED_SETTINGS.items():
        if key_set_by_operator(key, layers, env, user_layer=user_layer):
            _warn_once(f"{key} was removed; use {replacement}.")


# Removed keys whose value asked for isolation; ignoring them would run model code on the host.
_NOT_ISOLATED_SANDBOXES = frozenset({"", "native", "local"})


def _isolation_replacement(key: str, value: Any) -> str | None:
    """The setting to use instead when the removed ``key`` with ``value`` asked for isolation."""
    if key == "advanced_features.sandbox_mode":
        text = str(value if value is not None else "").strip().lower()
        return None if text in _NOT_ISOLATED_SANDBOXES else f'execution.sandbox = "{text}"'
    if key == "advanced_features.e2b_sandbox":
        on = value is True or (isinstance(value, int) and value == 1) or str(value).strip().lower() in _TRUE
        return 'execution.python_backend = "e2b"' if on else None
    return None


_ISOLATION_KEYS = ("advanced_features.sandbox_mode", "advanced_features.e2b_sandbox")


def stop_on_removed_isolation_settings(
    obj: Settings,
    environ: Mapping[str, str] | None = None,
    user_layer: Callable[[LoadedLayer], bool] = is_local_layer,
) -> None:
    """Post-load step: stop the load when an operator still sets a removed sandbox key to isolation.

    Only a user file or the key's ``DYNACONF_*`` env var counts, as in :func:`warn_removed_settings`.
    Other removed keys only warn.
    """
    state = _state_of(obj)
    layers = state.loaded if state is not None else []
    env = os.environ if environ is None else environ
    problems = []
    for key in _ISOLATION_KEYS:
        if not key_set_by_operator(key, layers, env, user_layer=user_layer):
            continue
        value = obj.get(key)
        replacement = _isolation_replacement(key, value)
        if replacement is not None:
            problems.append(f"{key} = {value!r}: set {replacement}")
    if problems:
        raise RemovedIsolationSettingError(
            "These removed settings asked for a sandbox, but they are no longer read, so model code "
            f"would run on the host: {'; '.join(problems)}. Remove the old key."
        )


_MISSING = object()


def _lookup(data: Mapping[str, Any], dotted: str) -> Any:
    current: Any = data
    for index, part in enumerate(dotted.split(".")):
        if not isinstance(current, Mapping):
            return _MISSING
        if index == 0:
            # Top-level keys are case-insensitive (Dynaconf upper-cases them).
            matches = [k for k in current if str(k).lower() == part]
            if not matches:
                return _MISSING
            current = current[matches[0]]
        elif part in current:
            current = current[part]
        else:
            return _MISSING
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
    for key, (kind, default_ref) in config_classes.SETTING_CLASSES.items():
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
    """Warn about values in ``settings.local.toml`` that look like secrets."""
    state = _state_of(obj)
    for layer in state.loaded if state is not None else []:
        if layer.name != "local":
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
        _referenced.update(seen)
        return
    _referenced.clear()
    _referenced.update(seen)

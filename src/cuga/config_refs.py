"""References in settings, secret-class checks and deprecated env names.

Post-load steps for :mod:`cuga.config`. They run after every settings load
(startup and ``reload()``), once the files are merged and the ``DYNACONF_*`` env
vars are applied:

1. :func:`apply_setting_aliases` maps deprecated env var names to their settings
   (table in :mod:`cuga.config_aliases`) and warns about removed env var names.
2. :func:`resolve_references` checks the secret and connection classes
   (:mod:`cuga.config_classes`), warns about secret-looking literals in
   ``settings.local.toml``, then resolves references:

   * a value that is exactly ``env://NAME`` becomes ``os.environ.get(NAME)`` (``None``
     when unset). Renamed env names in ``ENV_NAME_ALIASES`` are a fallback.
   * ``db://``, ``vault://`` and ``aws://`` values stay as they are; the secret store
     is not available at load, so they are resolved at use by ``resolve_secret``.
   * ``env://`` inside a longer string is not a reference: it is left as it is and
     logged.

   Every reference seen is recorded: :func:`referenced_settings` and
   :func:`referenced_env_names`.

:func:`set_by_operator` tells whether the operator set a key (a user file, its
``DYNACONF_*`` env var or a deprecated env name), as opposed to the shipped default.

This module is imported very early: keep it to stdlib, dynaconf and loguru.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Callable, Mapping

from dynaconf.base import Settings
from dynaconf.utils.parse_conf import parse_conf_data
from loguru import logger

from cuga import config_aliases, config_classes
from cuga.config_layers import LoadedLayer, _state_of

REFERENCE_SCHEMES = ("env", "db", "vault", "aws")
_REFERENCE_RE = re.compile(r"^(env|db|vault|aws)://(\S+)$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BARE_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Layers the literal checks skip: model files keep their api_key forms (plan assumption A3).
_UNCHECKED_LAYERS = frozenset({"model"})

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class SecretLiteralError(ValueError):
    """A secret-class setting holds a literal value instead of a reference."""


# --- references -------------------------------------------------------------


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


# --- once-per-process logging ---------------------------------------------

_logged: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _logged:
        _logged.add(message)
        logger.warning(message)


def _set(value: str | None) -> bool:
    return value is not None and value.strip() != ""


def lookup_env(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Value of env var ``name``, falling back to its deprecated names (``ENV_NAME_ALIASES``)."""
    env = os.environ if environ is None else environ
    value = env.get(name)
    olds = [old for old, new in config_aliases.ENV_NAME_ALIASES.items() if new == name and _set(env.get(old))]
    if _set(value):
        for old in olds:
            if env.get(old) != value:
                _warn_once(f"Both {name} and the deprecated {old} are set; using {name}. Remove {old}.")
        return value
    if olds:
        old = olds[0]
        _warn_once(f"{old} is deprecated; set {name} instead.")
        return env.get(old)
    return value


# --- deprecated env names -> settings -------------------------------------


def dynaconf_env_name(key: str) -> str:
    return "DYNACONF_" + key.upper().replace(".", "__")


def clean_env_value(old_name: str, raw: str) -> str:
    """Strip comments (and quotes for some names) the way the old readers did."""
    value = raw.split(" #", 1)[0].strip()
    if old_name in config_aliases.HASH_COMMENT_AND_QUOTES_STRIPPED:
        value = value.split("#")[0].strip().strip('"').strip("'").strip()
    return value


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
    """Paths of the user layers that set ``key`` with no later shipped layer setting it.

    Layers merge in order and a later file wins, so a user layer (``user_layer(layer)`` is
    true) counts only when its value is still the merged file value: a shipped layer after
    it (for example ``knowledge_settings.toml`` after a non-packaged ``settings.toml``)
    replaces it.
    """
    paths: list[str] = []
    for layer in reversed(layers):
        if _lookup(layer.data, key) is _MISSING:
            continue
        if not user_layer(layer):
            break
        paths.append(layer.path)
    return list(reversed(paths))


def _alias_applies(key: str, current: Any, environ: Mapping[str, str]) -> bool:
    # A deprecated name counts only when the load could apply its value; one it ignored
    # with a warning leaves the previous value in place.
    for old, target in config_aliases.SETTING_ALIASES.items():
        raw = environ.get(old) if target == key else None
        value = clean_env_value(old, raw) if raw else ""
        if not value:
            continue
        try:
            coerce_like(value, current)
        except ValueError:
            continue
        return True
    return False


def key_set_by_operator(
    key: str,
    layers: list[LoadedLayer],
    environ: Mapping[str, str],
    current: Any = None,
    user_layer: Callable[[LoadedLayer], bool] = is_local_layer,
    ignore_user_value: Any = None,
    ignore_user_value_set: bool = False,
) -> bool:
    """Whether ``key`` was set by the operator rather than only by the shipped files.

    True when a user layer holds the winning file value (:func:`winning_user_layers`),
    when its ``DYNACONF_<SECTION>__<KEY>`` env var is set, or when one of its deprecated
    env names (``SETTING_ALIASES``) is set with a value the load could apply (parsed
    like ``current``). The value does not matter: an operator value equal to the shipped
    default still counts, unless ``ignore_user_value_set`` is true: then a winning user
    layer whose value equals ``ignore_user_value`` does not count (a full copy of the
    packaged settings.toml repeats every default). Env values count regardless.
    """
    live = winning_user_layers(layers, key, user_layer)
    if live:
        if not ignore_user_value_set:
            return True
        top = next(layer for layer in reversed(layers) if layer.path == live[-1])
        if _lookup(top.data, key) != ignore_user_value:
            return True
    if _set(environ.get(dynaconf_env_name(key))):
        return True
    return _alias_applies(key, current, environ)


def packaged_default(key: str) -> Any:
    """The value of ``key`` in the packaged ``settings.toml``, or ``None`` when it has none."""
    from cuga import config as cuga_config  # imported here: cuga.config imports this module
    from cuga.config_layers import read_toml

    path = os.path.join(cuga_config.PACKAGE_ROOT, "settings.toml")
    try:
        value = _lookup({str(k).lower(): v for k, v in read_toml(path).items()}, key)
    except OSError:
        return None
    return None if value is _MISSING else value


def set_by_operator(
    key: str, environ: Mapping[str, str] | None = None, ignore_packaged_default: bool = False
) -> bool:
    """:func:`key_set_by_operator` for the live ``cuga.config.settings`` and its last load.

    User layers are the ones the load uses for alias suppression: ``settings.local.toml``
    and a ``settings.toml`` that is not the packaged one. Env is read now, so an env var set
    after the load is seen. With ``ignore_packaged_default``, a user file value equal to
    the packaged ``settings.toml`` default does not count (env values still do).
    """
    from cuga import config as cuga_config  # imported here: cuga.config imports this module

    env = os.environ if environ is None else environ
    user_layer = getattr(cuga_config, "_is_user_layer", is_local_layer)
    return key_set_by_operator(
        key,
        cuga_config.settings_layers(),
        env,
        current=cuga_config.settings.get(key),
        user_layer=user_layer,
        ignore_user_value=packaged_default(key) if ignore_packaged_default else None,
        ignore_user_value_set=ignore_packaged_default,
    )


def warn_removed_env_names(environ: Mapping[str, str] | None = None) -> None:
    """Warn once for each removed env var that is set; its value is ignored.

    Removed names are ``REMOVED_ENV_NAMES`` and the names that fully match a
    ``REMOVED_ENV_PATTERNS`` expression (``SETTING_ALIASES`` names never match).
    """
    env = os.environ if environ is None else environ
    for old, replacement in config_aliases.REMOVED_ENV_NAMES.items():
        if _set(env.get(old)):
            _warn_once(f"{old} is removed and ignored; {replacement}.")
    for pattern, replacement in config_aliases.REMOVED_ENV_PATTERNS.items():
        regex = re.compile(pattern)
        for name in sorted(env):
            if name in config_aliases.SETTING_ALIASES or not regex.fullmatch(name):
                continue
            if _set(env.get(name)):
                _warn_once(f"{name} is removed and ignored; {replacement}.")


def apply_setting_aliases(
    obj: Settings,
    environ: Mapping[str, str] | None = None,
    user_layer: Callable[[LoadedLayer], bool] = is_local_layer,
    quiet: bool = False,
) -> None:
    """Post-load step: apply deprecated env names from ``SETTING_ALIASES``.

    The new name wins over an old env name, and the conflict is logged, when the key is
    set by its ``DYNACONF_*`` env var or by a user file layer (``user_layer(layer)`` is true,
    e.g. ``settings.local.toml``) whose value is the winning file value (no later shipped
    layer sets the key, see :func:`winning_user_layers`). Shipped files (packaged
    settings.toml, model, mode and knowledge files) still lose to the old env name, as before.
    Removed env names (``REMOVED_ENV_NAMES``) are warned about here too.

    ``quiet=True`` applies the same values without logging. The phase-one load (which
    only chooses files) uses it: it does not see the later layers, so its conflict
    messages could be wrong; the full load logs them.
    """
    env = os.environ if environ is None else environ
    warn = (lambda _message: None) if quiet else _warn_once
    if not quiet:
        warn_removed_env_names(env)
    state = _state_of(obj)
    loaded = state.loaded if state is not None else []
    by_key: dict[str, list[str]] = {}
    for old, key in config_aliases.SETTING_ALIASES.items():
        by_key.setdefault(key, []).append(old)

    for key, olds in by_key.items():
        present = [(old, clean_env_value(old, env[old])) for old in olds if _set(env.get(old))]
        present = [(old, value) for old, value in present if value]
        if not present:
            continue
        new_env = dynaconf_env_name(key)
        if _set(env.get(new_env)):
            names = ", ".join(old for old, _ in present)
            warn(f"Both {new_env} and the deprecated {names} are set; using {new_env}. Remove {names}.")
            continue
        in_files = winning_user_layers(loaded, key, user_layer)
        if in_files:
            names = ", ".join(old for old, _ in present)
            warn(
                f"{key} is set in {', '.join(in_files)} and the deprecated {names} is also set; "
                f"using {key} from the file. Remove {names}."
            )
            continue
        old, value = present[0]
        for other, _ in present[1:]:
            warn(f"{old} and {other} are both set; using {old} for {key}. Both are deprecated.")
        try:
            coerced = coerce_like(value, obj.get(key))
        except ValueError as exc:
            warn(f"Ignoring deprecated {old}: {exc}. Set {key} in settings.local.toml or {new_env}.")
            continue
        warn(f"{old} is deprecated; set {key} in settings.local.toml or the {new_env} env var instead.")
        obj.set(key, coerced)


# --- secret / connection classes ------------------------------------------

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
    # Checks the files' own data and the DYNACONF_* env var, never the live value: after a
    # load that value may already be a resolved reference (single-key reloads run this again).
    sources: list[str] = []
    state = _state_of(obj)
    loaded = state.loaded if state is not None else []
    for layer in loaded:
        if layer.name in _UNCHECKED_LAYERS:
            continue
        if _is_literal(_lookup(layer.data, key)):
            sources.append(layer.path)
    env_name = dynaconf_env_name(key)
    if _is_literal(os.environ.get(env_name)):
        sources.append(f"the {env_name} env var")
    return sources


def check_setting_classes(obj: Settings) -> None:
    """Error on a literal for a secret-class key; warn on a literal for a connection-class key."""
    for key, (kind, default_ref) in config_classes.SETTING_CLASSES.items():
        sources = _literal_sources(obj, key)
        if not sources:
            continue
        env_name = env_reference_name(default_ref) or "an env var"
        where = ", ".join(sources)
        if kind == config_classes.SECRET:
            raise SecretLiteralError(
                f"{key} must be a reference such as {default_ref}, not a literal value (found in {where}). "
                f"Put the value in the {env_name} env var and keep {key} = \"{default_ref}\"."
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


# --- resolution -----------------------------------------------------------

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
        return lookup_env(target)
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

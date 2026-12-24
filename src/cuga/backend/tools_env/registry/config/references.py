"""Resolve ``env://NAME`` references in a parsed MCP servers file, one value at a time.

Fields that hold an address (``url``, ``readiness_url``, ``gateway.instance_url``, ``cwd`` and
``args`` items) resolve a whole-value ``env://NAME`` at load. Credentials (``auth.value`` and the
values under ``env``) keep the reference: the consumer resolves it with ``resolve_secret`` when it
is used, so the plaintext never lands in a saved agent config. Secret-store references
(``db://``, ``vault://``, ``aws://``) are only recorded; consumers resolve them.

``$NAME``, ``${NAME}`` (and ``%NAME%`` on Windows) are not expanded; they log a warning. A server
entry whose ``url``, ``auth.value`` or ``env`` value is exactly such a reference, or an
``env://NAME`` whose variable is not set, is skipped with an error: it would send the text as is.
"""

from __future__ import annotations

import copy
import os
import re
from typing import Any, Iterator, List, Optional, Tuple

from loguru import logger

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_WHOLE_ENV_SCHEME = re.compile(rf"^env://(?P<name>{_NAME})$")
# Shell-style references that are not expanded: $name, ${name}, and %name% on Windows.
_DOLLAR_REF = re.compile(r"\$([A-Za-z_]\w*)|\$\{([A-Za-z_]\w*)\}", re.ASCII)
_PERCENT_REF = re.compile(r"%(\w+)%", re.ASCII)
_ALLOWED_FIELDS = "url, readiness_url, gateway.instance_url, cwd, args items, auth.value or env"
_SECRET_SCHEMES = ("db://", "vault://", "aws://")
_ENV_FIELD_KEYS = ("env", "environment")

FieldPath = Tuple[Any, ...]


def _resolves_at_load(path: FieldPath) -> bool:
    """Address fields: a whole-value ``env://NAME`` is replaced by the variable's value at load."""
    if path in (("url",), ("readiness_url",), ("gateway", "instance_url"), ("cwd",)):
        return True
    return len(path) == 2 and path[0] == "args" and isinstance(path[1], int)


def _resolves_at_use(path: FieldPath) -> bool:
    """Credential fields: the reference is kept and resolved by the consumer when used."""
    return path == ("auth", "value") or (len(path) == 2 and path[0] in _ENV_FIELD_KEYS)


def _is_allowed_field(path: FieldPath) -> bool:
    return _resolves_at_load(path) or _resolves_at_use(path)


_FIELD_ROOTS = ("url", "readiness_url", "cwd", "gateway", "args", "auth", *_ENV_FIELD_KEYS)


def _is_inert(path: FieldPath) -> bool:
    """True when no field at or below ``path`` resolves (every allowed field is at most two deep)."""
    if not path:
        return False
    if len(path) == 1:
        return path[0] not in _FIELD_ROOTS
    return len(path) > 2 or not _is_allowed_field(path)


def _must_resolve(path: FieldPath) -> bool:
    """Fields whose unresolved reference skips the server entry (the text would be sent as is)."""
    return path == ("url",) or _resolves_at_use(path)


def _field_label(path: FieldPath) -> str:
    label = ""
    for part in path:
        if isinstance(part, int):
            label += f"[{part}]"
        else:
            label += f".{part}" if label else str(part)
    return label


def _whole_env_name(value: str) -> Optional[str]:
    match = _WHOLE_ENV_SCHEME.match(value)
    return match.group("name") if match else None


def _shell_refs(value: str) -> List[Tuple[str, str]]:
    """(as written, name) for each ``$NAME`` or ``${NAME}`` (and ``%NAME%`` on Windows) in ``value``."""
    matches = list(_DOLLAR_REF.finditer(value))
    if os.name == "nt":
        matches += _PERCENT_REF.finditer(value)
    return [(m.group(0), next(g for g in m.groups() if g is not None)) for m in matches]


def server_entries(data: Any) -> Iterator[Tuple[str, dict]]:
    """Yield (server name, entry) for ``mcpServers:`` and the legacy shapes ``load_service_configs`` reads."""
    legacy_items: Any = None
    if isinstance(data, dict):
        legacy_items = data.get("services")
        mcp_servers = data.get("mcpServers")
        if isinstance(mcp_servers, dict):
            for name, entry in mcp_servers.items():
                if isinstance(entry, dict):
                    yield str(name), entry
    elif isinstance(data, list):
        legacy_items = data
    if isinstance(legacy_items, list):
        for item in legacy_items:
            if not isinstance(item, dict):
                continue
            for name, entry in item.items():
                if isinstance(entry, dict):
                    yield str(name), entry


class _Walker:
    """Walks one server entry; records references and, when ``resolve`` is set, resolves them.

    The input is never changed: containers are rebuilt, so a YAML alias shared by several fields
    or entries is read from its original value each time. A container that contains itself is
    returned as it is when it is reached again.
    """

    def __init__(self, resolve: bool) -> None:
        self.resolve = resolve
        self.references: List[str] = []
        self.problems: List[str] = []  # unresolved references that skip the current entry
        self._active: set[int] = set()
        # Copies of containers under paths where nothing resolves, keyed by the input container.
        self._inert_done: dict[int, Any] = {}

    def _record(self, ref: str) -> None:
        if ref not in self.references:
            self.references.append(ref)

    def _warn(self, message: str) -> None:
        if self.resolve:
            logger.warning(message)

    def walk(self, server: str, node: Any, path: FieldPath) -> Any:
        if isinstance(node, (dict, list)):
            if id(node) in self._active:
                return node
            inert = _is_inert(path)
            if inert and id(node) in self._inert_done:
                # Nothing under this path resolves, so an aliased subtree gives the same copy each
                # time; walking it again would double the work at every level of nested aliases.
                return self._inert_done[id(node)]
            self._active.add(id(node))
            try:
                if isinstance(node, dict):
                    result: Any = {
                        key: self.walk(server, value, path + (key,)) for key, value in node.items()
                    }
                else:
                    result = [self.walk(server, item, path + (index,)) for index, item in enumerate(node)]
            finally:
                self._active.discard(id(node))
            if inert:
                self._inert_done[id(node)] = result
            return result
        if isinstance(node, str):
            return self._value(server, node, path)
        return node

    def _value(self, server: str, value: str, path: FieldPath) -> str:
        field = _field_label(path)
        text = value.strip()
        allowed = _is_allowed_field(path)
        if allowed:
            name = _whole_env_name(text)
            if name is not None:
                return self._env_value(server, field, value, name, path)
        if text.startswith(_SECRET_SCHEMES):
            # Resolved by the consumer when first used, never at load.
            self._record(text)
            if not allowed:
                self._warn(
                    f"MCP server '{server}' field '{field}': secret reference '{text}' is only read in "
                    f"{_ALLOWED_FIELDS}; it is left as is"
                )
            return value
        if "env://" in value:
            self._warn(
                f"MCP server '{server}' field '{field}': an env:// reference is only read as the whole "
                f"value of {_ALLOWED_FIELDS}; it is left as is"
            )
        refs = _shell_refs(value)
        if refs and _must_resolve(path) and len(refs) == 1 and refs[0][0] == text:
            self.problems.append(f"field '{field}' is {text}, which is not expanded; use env://{refs[0][1]}")
            return value
        for written, name in refs:
            self._warn(
                f"MCP server '{server}' field '{field}': {written} is not expanded; use a whole-value "
                f"env://{name} in {_ALLOWED_FIELDS}"
            )
        return value

    def _env_value(self, server: str, field: str, value: str, name: str, path: FieldPath) -> str:
        self._record(f"env://{name}")
        if not self.resolve:
            return value
        resolved = os.environ.get(name)
        if resolved is None:
            if _must_resolve(path):
                self.problems.append(f"field '{field}': env var {name} is not set")
            else:
                logger.warning(
                    f"MCP server '{server}' field '{field}': env var {name} is not set; value left as is"
                )
            return value
        # Credentials keep the reference; the consumer resolves it when it is used.
        return value if _resolves_at_use(path) else resolved


def _entry_slots(data: Any) -> Iterator[Tuple[str, dict, Any]]:
    """(server name, container, key) for each entry :func:`server_entries` yields."""
    if isinstance(data, dict):
        mcp_servers = data.get("mcpServers")
        if isinstance(mcp_servers, dict):
            for name, entry in mcp_servers.items():
                if isinstance(entry, dict):
                    yield str(name), mcp_servers, name
        legacy = data.get("services")
    else:
        legacy = data if isinstance(data, list) else None
    if isinstance(legacy, list):
        for item in legacy:
            if isinstance(item, dict):
                for name, entry in item.items():
                    if isinstance(entry, dict):
                        yield str(name), item, name


def resolve_references(data: Any) -> Tuple[Any, List[str]]:
    """Resolve the address references of each server entry. Returns the data and the references used.

    Each entry is replaced by its resolved copy; an entry with an unresolved credential or URL is
    removed, with an error naming the field.
    """
    walker = _Walker(resolve=True)
    seen: set[Tuple[int, Any]] = set()
    for server, container, key in list(_entry_slots(data)):
        # A YAML alias can list the same container twice; its entry is handled (or removed) once.
        if (id(container), key) in seen:
            continue
        seen.add((id(container), key))
        walker.problems = []
        resolved = walker.walk(server, container[key], ())
        if walker.problems:
            logger.error(f"Skipping MCP server '{server}': {'; '.join(walker.problems)}")
            del container[key]
        else:
            container[key] = resolved
    return data, walker.references


def referenced_names(data: Any) -> List[str]:
    """Every reference the file uses, without resolving; env vars are listed as ``env://NAME``."""
    walker = _Walker(resolve=False)
    for server, entry in server_entries(copy.deepcopy(data)):
        walker.walk(server, entry, ())
    return walker.references

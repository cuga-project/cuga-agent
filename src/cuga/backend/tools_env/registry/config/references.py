"""Resolve env var references in a parsed MCP servers file, one value at a time.

Secret-store references (``db://``, ``vault://``, ``aws://``) are only recorded; consumers resolve them.
"""

from __future__ import annotations

import copy
import ntpath
import os
import re
from typing import Any, Iterator, List, Optional, Tuple

from loguru import logger

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_WHOLE_DOLLAR = re.compile(rf"^\$(?:(?P<plain>{_NAME})|\{{(?P<braced>{_NAME})\}})$")
_WHOLE_ENV_SCHEME = re.compile(rf"^env://(?P<name>{_NAME})$")
# The references os.path.expandvars replaces ($name or ${name}).
_EMBEDDED_DOLLAR = re.compile(r"\$(\w+|\{[^}]*\})", re.ASCII)
# Windows expandvars also replaces %name%.
_EMBEDDED_PERCENT = re.compile(r"%(\w+)%", re.ASCII)
_SECRET_SCHEMES = ("db://", "vault://", "aws://")
_ENV_FIELD_KEYS = ("env", "environment")

FieldPath = Tuple[Any, ...]


def _is_allowed_field(path: FieldPath) -> bool:
    if path in (("url",), ("readiness_url",), ("auth", "value"), ("gateway", "instance_url")):
        return True
    return len(path) == 2 and path[0] in _ENV_FIELD_KEYS


def _field_label(path: FieldPath) -> str:
    label = ""
    for part in path:
        if isinstance(part, int):
            label += f"[{part}]"
        else:
            label += f".{part}" if label else str(part)
    return label


def _whole_env_name(value: str) -> Optional[str]:
    match = _WHOLE_DOLLAR.match(value) or _WHOLE_ENV_SCHEME.match(value)
    if not match:
        return None
    return next(group for group in match.groups() if group)


def _embedded_refs(value: str) -> List[Tuple[str, str]]:
    """(as written, name) for each reference the legacy expandvars on this platform would replace."""
    refs = [(m.group(0), m.group(1).strip("{}")) for m in _EMBEDDED_DOLLAR.finditer(value)]
    if os.name == "nt":
        refs += [(m.group(0), m.group(1)) for m in _EMBEDDED_PERCENT.finditer(value)]
    return refs


def _expandvars(value: str) -> str:
    return ntpath.expandvars(value) if os.name == "nt" else os.path.expandvars(value)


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
    """Walks the server entries; records references and, when ``resolve`` is set, resolves them."""

    def __init__(self, resolve: bool) -> None:
        self.resolve = resolve
        self.references: List[str] = []

    def _record(self, ref: str) -> None:
        if ref not in self.references:
            self.references.append(ref)

    def _warn(self, message: str) -> None:
        if self.resolve:
            logger.warning(message)

    def walk(self, server: str, node: Any, path: FieldPath) -> Any:
        if isinstance(node, dict):
            for key in list(node):
                node[key] = self.walk(server, node[key], path + (key,))
            return node
        if isinstance(node, list):
            for index, item in enumerate(node):
                node[index] = self.walk(server, item, path + (index,))
            return node
        if isinstance(node, str):
            return self._value(server, node, path)
        return node

    def _value(self, server: str, value: str, path: FieldPath) -> str:
        field = _field_label(path)
        text = value.strip()
        if _is_allowed_field(path):
            name = _whole_env_name(text)
            if name is not None:
                return self._env_value(server, field, value, name)
            if text.startswith(_SECRET_SCHEMES):
                # Resolved by the consumer when first used, never at load.
                self._record(text)
                return value
        elif text.startswith(_SECRET_SCHEMES):
            self._record(text)
            self._warn(
                f"MCP server '{server}' field '{field}': secret reference '{text}' is only read in "
                "url, auth.value, env, gateway.instance_url and readiness_url; it is left as is"
            )
            return value
        if "env://" in value:
            whole_name = _whole_env_name(text)
            if whole_name is not None:
                self._record(f"env://{whole_name}")
            self._warn(
                f"MCP server '{server}' field '{field}': an env:// reference is only read as the whole "
                "value of url, auth.value, env, gateway.instance_url or readiness_url; it is left as is"
            )
        refs = _embedded_refs(value)
        if not refs:
            return value
        allowed = _is_allowed_field(path)
        for written, name in refs:
            self._record(f"env://{name}")
            where = "inside a longer string" if allowed else "in a field that takes no references"
            state = "" if name in os.environ else " (not set, left as is)"
            self._warn(
                f"MCP server '{server}' field '{field}': {written} is {where}{state}. Expanding it is "
                "deprecated and will become an error in a later release; use a whole-value "
                f"env://{name} in url, auth.value, env, gateway.instance_url or readiness_url"
            )
        return _expandvars(value) if self.resolve else value

    def _env_value(self, server: str, field: str, value: str, name: str) -> str:
        self._record(f"env://{name}")
        if not self.resolve:
            return value
        resolved = os.environ.get(name)
        if resolved is None:
            logger.warning(
                f"MCP server '{server}' field '{field}': env var {name} is not set; value left as is"
            )
            return value
        return resolved


def resolve_references(data: Any) -> Tuple[Any, List[str]]:
    """Resolve env var references in place. Returns the data and the references used, in order."""
    walker = _Walker(resolve=True)
    for server, entry in server_entries(data):
        walker.walk(server, entry, ())
    return data, walker.references


def referenced_names(data: Any) -> List[str]:
    """Every reference the file uses, without resolving; env vars are listed as ``env://NAME``."""
    walker = _Walker(resolve=False)
    for server, entry in server_entries(copy.deepcopy(data)):
        walker.walk(server, entry, ())
    return walker.references

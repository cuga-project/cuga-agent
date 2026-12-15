"""References to env vars and secrets in an MCP servers file, resolved after the YAML is parsed.

An MCP servers file names the env vars and secrets it needs; env or a secret store holds the
values. The file is parsed first, then each server entry is walked one value at a time. A
value never changes the YAML structure, so an env value that contains a newline or ``: ``
stays a plain string.

Allowed reference fields, per server entry: ``url``, ``auth.value``, every value of ``env`` /
``environment``, ``gateway.instance_url`` and ``readiness_url``. In those fields a value that
is exactly ``env://NAME``, ``$NAME`` or ``${NAME}`` is read from the env var when the file
loads. A whole ``db://``, ``vault://`` or ``aws://`` value is kept as the reference and only
recorded: the consumers resolve it through the secret resolver when it is first used (the
auth adapter, the gateway transport and the stdio env), so a plaintext secret is never written
into the loaded config, a rotated secret is picked up, and loading never waits on a secret store.

Legacy, for one release: a ``$NAME`` / ``${NAME}`` inside a longer string, or in a field
outside the allowed list, is still expanded with ``os.path.expandvars`` semantics and logs a
deprecation warning. It will become an error that names the field.

Changes from the old whole-text expansion:

- An expanded value stays a string. Before, the expanded text was parsed again, so
  ``ready_values: [${N}]`` with ``N=200`` gave the number ``200``; it is now ``"200"``.
- Mapping keys (server names, env var names) are not expanded.
"""

from __future__ import annotations

import copy
import os
import re
from typing import Any, Iterator, List, Optional, Tuple

from loguru import logger

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_WHOLE_DOLLAR = re.compile(rf"^\$(?:(?P<plain>{_NAME})|\{{(?P<braced>{_NAME})\}})$")
_WHOLE_ENV_SCHEME = re.compile(rf"^env://(?P<name>{_NAME})$")
# The references os.path.expandvars replaces ($name or ${name}).
_EMBEDDED_DOLLAR = re.compile(r"\$(\w+|\{[^}]*\})", re.ASCII)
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


def _embedded_names(value: str) -> List[str]:
    return [m.group(1).strip("{}") for m in _EMBEDDED_DOLLAR.finditer(value)]


def server_entries(data: Any) -> Iterator[Tuple[str, dict]]:
    """Yield (server name, entry) for each entry of a parsed MCP servers file.

    Covers ``mcpServers:``, legacy ``services:`` (a list of one-key mappings) and a legacy
    list at the root, the same shapes ``load_service_configs`` reads.
    """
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
        names = _embedded_names(value)
        if not names:
            return value
        allowed = _is_allowed_field(path)
        for name in names:
            self._record(f"env://{name}")
            where = "inside a longer string" if allowed else "in a field that takes no references"
            state = "" if name in os.environ else " (not set, left as is)"
            self._warn(
                f"MCP server '{server}' field '{field}': ${name} is {where}{state}. Expanding it is "
                "deprecated and will become an error in a later release; use a whole-value "
                f"env://{name} in url, auth.value, env, gateway.instance_url or readiness_url"
            )
        return os.path.expandvars(value) if self.resolve else value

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
    """Resolve the env var references in a parsed MCP servers file, in place.

    Secret-store references (``db://``, ``vault://``, ``aws://``) are left as they are.

    Returns the data and the references it uses (``env://NAME``, ``db://...``, ...), in the
    order they first appear.
    """
    walker = _Walker(resolve=True)
    for server, entry in server_entries(data):
        walker.walk(server, entry, ())
    return data, walker.references


def referenced_names(data: Any) -> List[str]:
    """Every env var and secret reference a parsed MCP servers file uses, without resolving.

    Env vars are listed as ``env://NAME`` whatever form the file uses (``$NAME``,
    ``${NAME}``, ``env://NAME`` or inside a longer string); secrets as written (``db://...``).
    """
    walker = _Walker(resolve=False)
    for server, entry in server_entries(copy.deepcopy(data)):
        walker.walk(server, entry, ())
    return walker.references

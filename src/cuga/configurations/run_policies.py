"""Per-run workspace policies that ``cuga start`` writes to a file for its child processes.

Env never carries config content (config rule 2), so only the path travels in env.
Keep this module light: the prompt builder imports it.
"""

from __future__ import annotations

import os
import tempfile

from loguru import logger

POLICIES_FILE_ENV = "CUGA_INTERNAL_POLICIES_FILE"
POLICIES_PREFIX = "run_policies_"

# (path, mtime_ns) -> content, so the prompt builder does not re-read the file on every turn.
_cache: dict[tuple[str, int], str] = {}
_warned: set[str] = set()


def _warn_unreadable(path: str, exc: OSError) -> None:
    if path not in _warned:
        _warned.add(path)
        logger.warning(f"Run policies file {path} cannot be read: {exc}")


def write_run_policies(content: str, directory: str) -> str:
    """Write ``content`` to a new per-run file in ``directory``, point the env var at it, return the path.

    Old files are kept: a server from an earlier run may still read its own.
    """
    os.makedirs(directory, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix=f"{POLICIES_PREFIX}{os.getpid()}_", suffix=".md", dir=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    path = os.path.abspath(path)
    os.environ[POLICIES_FILE_ENV] = path
    return path


def run_policies_path() -> str:
    """Path of this run's policies file, or ``""`` when the CLI did not write one."""
    return (os.environ.get("CUGA_INTERNAL_POLICIES_FILE") or "").strip()


def read_run_policies() -> str:
    """Text of this run's policies file, or ``""`` when there is none or it cannot be read."""
    path = run_policies_path()
    if not path:
        return ""
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError as exc:
        _warn_unreadable(path, exc)
        return ""
    cached = _cache.get((path, mtime))
    if cached is not None:
        return cached
    try:
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
    except OSError as exc:
        _warn_unreadable(path, exc)
        return ""
    _cache.clear()
    _cache[(path, mtime)] = content
    return content

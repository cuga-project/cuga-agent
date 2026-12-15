"""Workspace policies that ``cuga start`` builds for one run.

The demo and manager commands build a short policy text (filesystem scope, email
rules) for the server they start. Env never carries config content (config rule 2),
so the CLI writes the text to a file and passes only its path to the child processes
in ``CUGA_INTERNAL_POLICIES_FILE``. The server loads the file into the
``InstructionsManager`` at startup, and the prompt builder uses it when the agent has
no instructions of its own.

The file replaces the removed ``CUGA_POLICIES_CONTENT`` and ``CUGA_LOAD_POLICIES``
env vars (a deprecation warning for them is logged at settings load, see
``cuga.config_aliases.REMOVED_ENV_NAMES``). Keep this module light: the prompt
builder imports it.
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
    """Write ``content`` to a new policies file for this run in ``directory``; point the env var at it.

    Each call creates its own file (``run_policies_<pid>_<random>.md``), so two runs on one
    install never read each other's policies. Child processes started afterwards inherit
    ``CUGA_INTERNAL_POLICIES_FILE``. Returns the path. Old files are left in place: a server
    started by an earlier run may still read its file, and the files are small.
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

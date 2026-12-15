"""Fail when code in ``src/cuga`` reads an env var that is not allowed (config rule 5).

Background
----------
``docs/design/config-simplification.md`` (rule 5): code reads settings through
``settings``, not through ``os.getenv``. Env vars hold only secrets, connection values and
a few documented groups. This test enforces that for new code:

* Every literal env name read in ``src/cuga`` (tests excluded) must be in an
  ``allowlist`` group of ``env_reads_policy.json`` or in its ``baseline``.
* The ``baseline`` holds reads that existed when the check was introduced and have not
  moved to settings yet. A baseline entry that is no longer read fails the test, so the
  baseline only shrinks as areas migrate. Stale allowlist entries do not fail.

What counts as a read
---------------------
With ``os`` imported under any alias, or ``getenv`` / ``environ`` imported from ``os``:

* ``os.getenv("X")``, ``getenv("X")``
* ``os.environ.get("X")``, ``environ.get("X")``
* ``os.environ["X"]`` in a load context (``os.environ["X"] = ...`` and ``del`` are writes)
* ``"X" in os.environ`` / ``"X" not in os.environ``
* ``os.environ.setdefault("X", ...)``: the code honours a value the user set, so it reads it

``os.environ.pop("X")`` is treated as a write (cleanup), not a read.

``import os.path`` binds ``os`` as well, so it is handled like ``import os``.

Known blind spots (the check sees only string literals at the ``os`` call site):

* names built at runtime (``os.getenv(name)``, f-strings, constants defined elsewhere)
* literal names passed to a local helper that wraps the read, for example
  ``_env_truthy("VAULT_SKIP_VERIFY")``: only the helper's own ``os.getenv(name)`` is seen
* aliases such as ``env = os.environ`` followed by ``env.get("X")``
* code inside string templates

Regenerate the baseline after a migration (keeps allowlist groups untouched)::

    uv run python tests/unit/test_env_reads_guard.py --update-baseline
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPO_ROOT / "src" / "cuga"
POLICY_PATH = Path(__file__).with_name("env_reads_policy.json")
REGEN_COMMAND = "uv run python tests/unit/test_env_reads_guard.py --update-baseline"


# --------------------------------------------------------------------------- scanner


def _is_test_file(path: Path) -> bool:
    name = path.name
    if name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py"):
        return True
    return "tests" in path.parts


class _EnvReadVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.os_names: set[str] = set()
        self.getenv_names: set[str] = set()
        self.environ_names: set[str] = set()
        self.reads: list[tuple[str, int]] = []

    # imports -------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "os":
                self.os_names.add(alias.asname or "os")
            elif alias.name.startswith("os.") and alias.asname is None:
                # ``import os.path`` binds ``os`` too.
                self.os_names.add("os")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "os":
            for alias in node.names:
                if alias.name == "getenv":
                    self.getenv_names.add(alias.asname or "getenv")
                elif alias.name == "environ":
                    self.environ_names.add(alias.asname or "environ")

    # helpers -------------------------------------------------------------
    def _is_environ(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.environ_names
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "environ"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.os_names
        )

    def _is_getenv(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.getenv_names
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "getenv"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.os_names
        )

    def _record(self, node: ast.AST | None, line: int) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            self.reads.append((node.value, line))

    # reads ---------------------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        first = node.args[0] if node.args else None
        if first is None:
            for kw in node.keywords:
                if kw.arg in ("key", "k"):
                    first = kw.value
        if self._is_getenv(func):
            self._record(first, node.lineno)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr in ("get", "setdefault")
            and self._is_environ(func.value)
        ):
            self._record(first, node.lineno)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Load) and self._is_environ(node.value):
            self._record(node.slice, node.lineno)
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        left = node.left
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)) and self._is_environ(right):
                self._record(left, node.lineno)
            left = right
        self.generic_visit(node)


def scan_source(source: str) -> list[tuple[str, int]]:
    """Return ``(name, line)`` for every literal env read in ``source``.

    Imports are collected first, so a read above a function-level import still counts.
    """
    tree = ast.parse(source)
    visitor = _EnvReadVisitor()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            visitor.visit_Import(node)
        elif isinstance(node, ast.ImportFrom):
            visitor.visit_ImportFrom(node)
    visitor.visit(tree)
    return visitor.reads


def scan_tree(root: Path = SOURCE_ROOT) -> dict[str, list[str]]:
    """Map each env name read under ``root`` to the ``path:line`` locations that read it."""
    label_root = REPO_ROOT if root.is_relative_to(REPO_ROOT) else root
    found: dict[str, list[str]] = defaultdict(list)
    for path in sorted(root.rglob("*.py")):
        if _is_test_file(path.relative_to(root)):
            continue
        for name, line in scan_source(path.read_text(encoding="utf-8")):
            found[name].append(f"{path.relative_to(label_root)}:{line}")
    return dict(found)


# --------------------------------------------------------------------------- policy


def load_policy(path: Path = POLICY_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def allowlist_group(name: str, allowlist: dict) -> str | None:
    """Return the allowlist group that covers ``name``, or ``None``."""
    for group, spec in allowlist.items():
        for entry in spec["names"]:
            if entry.endswith("*") and name.startswith(entry[:-1]):
                return group
            if entry == name:
                return group
    return None


def check(found: dict[str, list[str]], policy: dict) -> tuple[dict[str, list[str]], list[str]]:
    """Return ``(unexpected reads with locations, stale baseline names)``."""
    allowlist = policy["allowlist"]
    baseline = set(policy["baseline"])
    unexpected = {
        name: locs
        for name, locs in sorted(found.items())
        if name not in baseline and allowlist_group(name, allowlist) is None
    }
    stale = sorted(baseline - set(found))
    return unexpected, stale


def compute_baseline(found: dict[str, list[str]], policy: dict) -> list[str]:
    return sorted(name for name in found if allowlist_group(name, policy["allowlist"]) is None)


def update_baseline(path: Path = POLICY_PATH) -> list[str]:
    policy = load_policy(path)
    policy["baseline"] = compute_baseline(scan_tree(), policy)
    path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")
    return policy["baseline"]


# --------------------------------------------------------------------------- tests


@pytest.mark.unit
def test_no_new_env_reads() -> None:
    unexpected, _ = check(scan_tree(), load_policy())
    if unexpected:
        lines = [f"  {name}: {', '.join(locs)}" for name, locs in unexpected.items()]
        pytest.fail(
            "New env var read in src/cuga (config rule 5, docs/design/config-simplification.md):\n"
            + "\n".join(lines)
            + "\nRead this value through `settings` instead of os.getenv/os.environ. If it really"
            " belongs in env (break-glass switch, read by a library or hosting platform, debug"
            " switch, CUGA_INTERNAL_*, bootstrap path or image fact), add it to the matching"
            f" `allowlist` group in {POLICY_PATH.relative_to(REPO_ROOT)} with a justification."
            " Do not add new names to `baseline`."
        )


@pytest.mark.unit
def test_baseline_has_no_stale_entries() -> None:
    _, stale = check(scan_tree(), load_policy())
    if stale:
        pytest.fail(
            "These baseline env names are no longer read anywhere in src/cuga: "
            + ", ".join(stale)
            + f"\nRemove them from `baseline` in {POLICY_PATH.relative_to(REPO_ROOT)}"
            f" (or run `{REGEN_COMMAND}`)."
        )


@pytest.mark.unit
def test_policy_file_is_well_formed() -> None:
    policy = load_policy()
    assert policy["baseline"] == sorted(set(policy["baseline"])), "baseline must be sorted, no duplicates"
    for name in policy["baseline"]:
        group = allowlist_group(name, policy["allowlist"])
        assert group is None, (
            f"{name} is in baseline and in allowlist group {group!r}; remove it from baseline"
        )
    for group, spec in policy["allowlist"].items():
        assert spec.get("why"), f"allowlist group {group!r} needs a `why`"
        assert spec["names"], f"allowlist group {group!r} is empty"


_SYNTHETIC = '''
import os.path
import os as _os
from os import getenv, environ
from os import getenv as ge, environ as env

a = os.getenv("A_GETENV")
b = os.getenv("B_GETENV_DEFAULT", "x")
c = os.environ.get("C_ENVIRON_GET")
d = os.environ["D_SUBSCRIPT"]
e = "E_IN" in os.environ
f = "F_NOT_IN" not in os.environ
g = os.environ.setdefault("G_SETDEFAULT", "1")
h = getenv("H_FROM_GETENV")
i = environ.get("I_FROM_ENVIRON")
j = ge("J_ALIAS_GETENV")
k = env["K_ALIAS_ENVIRON"]
l = _os.getenv("L_OS_ALIAS")

def late():
    from os import getenv as late_ge
    return late_ge("M_LOCAL_IMPORT")

os.environ["W_ASSIGN"] = "1"
del os.environ["W_DEL"]
os.environ.pop("W_POP", None)
name = "W_DYNAMIC"
os.getenv(name)
os.getenv(f"W_{name}")
other = {}
other.get("W_NOT_ENVIRON")
'''


@pytest.mark.unit
def test_scanner_detects_each_read_form() -> None:
    names = {name for name, _ in scan_source(_SYNTHETIC)}
    assert names == {
        "A_GETENV",
        "B_GETENV_DEFAULT",
        "C_ENVIRON_GET",
        "D_SUBSCRIPT",
        "E_IN",
        "F_NOT_IN",
        "G_SETDEFAULT",
        "H_FROM_GETENV",
        "I_FROM_ENVIRON",
        "J_ALIAS_GETENV",
        "K_ALIAS_ENVIRON",
        "L_OS_ALIAS",
        "M_LOCAL_IMPORT",
    }


@pytest.mark.unit
def test_unused_allowlist_entry_does_not_fail() -> None:
    policy = {
        "allowlist": {"debug": {"why": "x", "names": ["NEVER_READ", "UNUSED_PREFIX_*"]}},
        "baseline": ["READ"],
    }
    assert check({"READ": ["a:1"]}, policy) == ({}, [])


@pytest.mark.unit
def test_scanner_ignores_names_without_os_import() -> None:
    assert scan_source('getenv("X")\nenviron.get("Y")\n') == []


@pytest.mark.unit
def test_scan_tree_skips_test_files(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    for rel in ("mod.py", "tests/helper.py", "test_a.py", "a_test.py", "conftest.py"):
        (tmp_path / rel).write_text(f'import os\nos.getenv("{Path(rel).stem.upper()}")\n')
    assert scan_tree(tmp_path) == {"MOD": ["mod.py:2"]}


@pytest.mark.unit
def test_check_reports_new_and_stale_names() -> None:
    policy = {
        "allowlist": {"debug": {"why": "x", "names": ["CUGA_DEBUG_*", "EXACT"]}},
        "baseline": ["OLD_READ", "STILL_READ"],
    }
    found = {"STILL_READ": ["a:1"], "CUGA_DEBUG_X": ["b:2"], "EXACT": ["c:3"], "NEW_READ": ["d:4"]}
    unexpected, stale = check(found, policy)
    assert unexpected == {"NEW_READ": ["d:4"]}
    assert stale == ["OLD_READ"]
    assert compute_baseline(found, policy) == ["NEW_READ", "STILL_READ"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--update-baseline", action="store_true", help="rewrite baseline from the scan")
    args = parser.parse_args(argv)
    if args.update_baseline:
        baseline = update_baseline()
        print(f"Wrote {len(baseline)} baseline names to {POLICY_PATH.relative_to(REPO_ROOT)}")
        return 0
    unexpected, stale = check(scan_tree(), load_policy())
    for name, locs in unexpected.items():
        print(f"unexpected: {name}: {', '.join(locs)}")
    for name in stale:
        print(f"stale baseline: {name}")
    return 1 if unexpected or stale else 0


if __name__ == "__main__":
    sys.exit(main())

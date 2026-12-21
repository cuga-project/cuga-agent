"""Fail when src/cuga reads an env var that env_reads_policy.json does not allow (config rule 5).

Only literal names, or module-level string constants, at an os.getenv / os.environ call site are seen. Regenerate the baseline after
a migration with: uv run python tests/unit/test_env_reads_guard.py --update-baseline
"""

from __future__ import annotations

import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = Path(__file__).with_name("env_reads_policy.json")
TEST_FILE = ("conftest.py", "test_*", "*_test.py")

pytestmark = pytest.mark.unit


def scan_source(source: str) -> list[tuple[str, int]]:
    """``(name, line)`` for each literal env read; ``environ[...] =``, ``del`` and ``pop`` are writes."""
    tree = ast.parse(source)
    mods, bare = set(), {"getenv": set(), "environ": set()}
    # Module-level NAME = "LITERAL" (or NAME: str = "LITERAL") constants used as the key.
    consts = {
        t.id: node.value.value
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Constant)
        for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(t, ast.Name) and isinstance(node.value.value, str)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {
                a.asname or "os"
                for a in node.names
                if a.name == "os" or (a.name[:3] == "os." and not a.asname)
            }
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for a in node.names:
                bare.get(a.name, set()).add(a.asname or a.name)

    def is_os(node, attr):
        if isinstance(node, ast.Name):
            return node.id in bare[attr]
        return isinstance(node, ast.Attribute) and node.attr == attr and getattr(node.value, "id", 0) in mods

    reads = []
    for node in ast.walk(tree):
        name, func = None, getattr(node, "func", None)
        if isinstance(node, ast.Call) and (
            is_os(func, "getenv")
            or getattr(func, "attr", "") in ("get", "setdefault")
            and is_os(func.value, "environ")
        ):
            name = next(iter(node.args), None) or next(
                (k.value for k in node.keywords if k.arg in ("key", "k")), None
            )
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and is_os(node.value, "environ")
        ):
            name = node.slice
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            name = node.left if is_os(node.comparators[0], "environ") else None
        if isinstance(name, ast.Name) and name.id in consts:
            reads.append((consts[name.id], node.lineno))
        elif isinstance(name, ast.Constant) and isinstance(name.value, str):
            reads.append((name.value, node.lineno))
    return sorted(reads, key=lambda read: read[1])


def scan_tree(root: Path = REPO_ROOT / "src" / "cuga") -> dict[str, list[str]]:
    label_root = REPO_ROOT if root.is_relative_to(REPO_ROOT) else root
    found: dict[str, list[str]] = defaultdict(list)
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if "tests" in rel.parts or any(rel.match(pattern) for pattern in TEST_FILE):
            continue
        for name, line in scan_source(path.read_text(encoding="utf-8")):
            found[name].append(f"{path.relative_to(label_root)}:{line}")
    return dict(found)


def allowed(name: str, allowlist: dict) -> bool:
    entries = [e for spec in allowlist.values() for e in spec["names"]]
    return any(e == name or (e.endswith("*") and name.startswith(e[:-1])) for e in entries)


def check(found: dict[str, list[str]], policy: dict) -> tuple[dict[str, list[str]], list[str]]:
    """``(unexpected reads with locations, stale baseline names)``."""
    known = set(policy["baseline"])
    unexpected = {
        n: at for n, at in sorted(found.items()) if n not in known and not allowed(n, policy["allowlist"])
    }
    return unexpected, sorted(known - set(found))


def test_no_new_env_reads_and_no_stale_baseline():
    policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    assert policy["baseline"] == sorted(set(policy["baseline"])), "baseline must be sorted, no duplicates"
    assert all(spec.get("why") and spec["names"] for spec in policy["allowlist"].values())
    assert not [n for n in policy["baseline"] if allowed(n, policy["allowlist"])], "in baseline and allowlist"
    unexpected, stale = check(scan_tree(), policy)
    assert not unexpected, (
        "New env var read in src/cuga; read it through `settings`, or add it to an `allowlist` group in"
        f" {POLICY_PATH.name} with a reason (never to `baseline`): {unexpected}"
    )
    assert not stale, f"Remove these names from `baseline` in {POLICY_PATH.name}, no longer read: {stale}"


SYNTHETIC = '''
import os.path
import os as _os
from os import getenv, environ
from os import getenv as ge, environ as env
os.getenv("A"); os.getenv("B", "x"); os.environ.get("C"); os.environ["D"]; "E" in os.environ
"F" not in os.environ; os.environ.setdefault("G", "1"); getenv("H"); environ.get("I"); ge("J")
env["K"]; _os.getenv("L")
def late():
    from os import getenv as late_ge
    return late_ge("M")
os.environ["W1"] = "1"; del os.environ["W2"]; os.environ.pop("W3", None); os.getenv(name); {}.get("W4")
N_ENV = "N"
os.environ.get(N_ENV); os.getenv(f"{N_ENV}_X")
O_ENV: str = "O"
os.getenv(O_ENV)
'''


def test_scanner_sees_each_read_form_and_skips_writes_and_tests(tmp_path):
    assert {name for name, _ in scan_source(SYNTHETIC)} == set("ABCDEFGHIJKLMNO")
    assert scan_source('getenv("X")\nenviron.get("Y")\n') == []
    (tmp_path / "tests").mkdir()
    for rel in ("mod.py", "tests/helper.py", "test_a.py", "a_test.py", "conftest.py"):
        (tmp_path / rel).write_text(f'import os\nos.getenv("{Path(rel).stem.upper()}")\n')
    assert scan_tree(tmp_path) == {"MOD": ["mod.py:2"]}
    policy = {
        "allowlist": {"d": {"why": "x", "names": ["DEBUG_*", "EXACT", "UNUSED"]}},
        "baseline": ["OLD", "KEPT"],
    }
    found = {"KEPT": ["a:1"], "DEBUG_X": ["b:2"], "EXACT": ["c:3"], "NEW": ["d:4"]}
    assert check(found, policy) == ({"NEW": ["d:4"]}, ["OLD"])


if __name__ == "__main__" and sys.argv[1:] == ["--update-baseline"]:
    policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    policy["baseline"] = sorted(n for n in scan_tree() if not allowed(n, policy["allowlist"]))
    POLICY_PATH.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")

"""An error that the code of a policy check catches is reported to the trace.

Otherwise a check that failed looks like one that found no policy. This reads the source, because a test that
makes each dependency fail cannot know about an ``except`` that somebody adds later. Limits: it reads only the folders
of the policies, not the embedding service or the model code that they call, and it sees no failure without an ``except``.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

import cuga

pytestmark = pytest.mark.unit

BACKEND = Path(cuga.__file__).parent / "backend"
CHECKS = ("cuga_graph/policy", "cuga_graph/nodes/cuga_agent_core/policy", "storage/policy")

# These load, save and convert policies, and never run during a check.
OTHER_FILES = {
    f"cuga_graph/policy/{name}.py" for name in ("cli", "filesystem_sync", "folder_loader", "utils")
}

_UNUSED = "Nothing in CUGA calls it, so no check runs it."
_NOT_A_CHECK = "Does not run during a check."
_ONLY_ORDER = "The search only sorts the policies, and all of them are still judged."
_ORIGINAL_USED = "The policy still applies, with its original text. The model call has its own span."
_REPORTED_LATER = "The check needs what is missing here, and then reports it."
_REPORTED_OR_ORDER = (
    "A check that needs the embeddings reports that they are missing. The others only sort with them."
)
_DECIDED = "The decision is already in the trace. This only reads its stored form."

# Handlers that may stay silent, and why. A second one of the same type in the same function ends with "(2)".
SILENT = {
    "cuga_graph/policy/agent.py: PolicyAgent._evaluate_natural_language_policies: Exception": _ONLY_ORDER,
    "cuga_graph/policy/agent.py: PolicyAgent._refine_playbook_plan: Exception": _ORIGINAL_USED,
    "cuga_graph/policy/agent.py: PolicyAgent.match_policies_by_type: Exception": _UNUSED,
    "cuga_graph/policy/configurable.py: PolicyConfigurable._initialize: Exception": _REPORTED_LATER,
    "cuga_graph/policy/configurable.py: check_policy_in_node: Exception": _UNUSED,
    "cuga_graph/policy/enactment.py: PolicyEnactment._enact_format_output: Exception": "A normal model call follows. Its error is reported.",
    "cuga_graph/policy/enactment.py: PolicyEnactment._enact_guide_prompt: Exception": _ORIGINAL_USED,
    "cuga_graph/policy/observability.py: _valid_policy_decisions: (TypeError, ValueError)": _DECIDED,
    "cuga_graph/policy/observability.py: decision_from_metadata: (TypeError, ValueError)": _DECIDED,
    "cuga_graph/policy/observability.py: decision_from_metadata: (TypeError, ValueError) (2)": _DECIDED,
    "cuga_graph/policy/output_formatter_utils.py: apply_output_formatter_policies: Exception": "Is around the check, which reports its own errors.",
    "cuga_graph/policy/storage.py: PolicyStorage._generate_policy_embedding: (json.JSONDecodeError, ValueError)": _NOT_A_CHECK,
    "cuga_graph/policy/storage.py: PolicyStorage._initialize_embedding_function: Exception": _REPORTED_OR_ORDER,
    "cuga_graph/policy/storage.py: PolicyStorage.count_policies: Exception": _NOT_A_CHECK,
    "cuga_graph/policy/storage.py: PolicyStorage.get_policy: Exception": _NOT_A_CHECK,
    "cuga_graph/policy/storage.py: PolicyStorage.search_policies: Exception": _ONLY_ORDER,
    "cuga_graph/policy/tool_guard/tool_guard_runtime.py: ToolGuardRuntime._get_or_create_runtime_for_app: Exception": _REPORTED_LATER,
    "cuga_graph/policy/tool_guard/tool_guard_runtime.py: ToolGuardRuntime._reset_state: Exception": _NOT_A_CHECK,
    "cuga_graph/policy/tool_guard/tool_guard_runtime.py: ToolGuardRuntime._type_cast_arguments: Exception": "The guard still runs, with the original arguments.",
    "cuga_graph/policy/tool_guard/tool_guard_runtime.py: ToolGuardRuntime.guard_tool_call: PolicyViolationException": "Not an error: the guard blocks the tool.",
    "cuga_graph/policy/tool_guard/tool_guard_runtime.py: ToolGuardRuntime.shutdown: Exception": _NOT_A_CHECK,
    "cuga_graph/policy/tool_guard/tool_guard_runtime.py: ToolGuardRuntime.shutdown: Exception (2)": _NOT_A_CHECK,
}


def called(node: ast.AST) -> str | None:
    """The name of the function that this expression calls."""
    function = node.func if isinstance(node, ast.Call) else None
    return getattr(function, "attr", getattr(function, "id", None))


def reports(handler: ast.ExceptHandler) -> bool:
    """Always raises or reports. Inside an ``if`` does not count, because the other branch can be silent."""
    return any(
        isinstance(s, ast.Raise) or called(getattr(s, "value", s)) == "policy_failed" for s in handler.body
    )


def silent_handlers(node: ast.AST, place: tuple[str, ...]):
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        place += (node.name,)
    if isinstance(node, ast.ExceptHandler) and not reports(node):
        yield ".".join(place), ast.unparse(node.type) if node.type else "everything"
    elif called(node) == "suppress":
        yield ".".join(place), ", ".join(map(ast.unparse, node.args))
    for child in ast.iter_child_nodes(node):
        yield from silent_handlers(child, place)


def test_no_check_of_the_policies_hides_an_error():
    files = {
        f.relative_to(BACKEND).as_posix(): f
        for d in CHECKS
        for f in (BACKEND / d).rglob("*.py")
        if "tests" not in f.parts
    }
    assert OTHER_FILES <= set(files), "Remove the files that no longer exist from OTHER_FILES."
    found = set()
    for name in set(files) - OTHER_FILES:
        seen = Counter()
        for place in silent_handlers(ast.parse(files[name].read_text(encoding="utf-8")), ()):
            seen[place] += 1
            found.add(": ".join((name, *place)) + (f" ({seen[place]})" if seen[place] > 1 else ""))
    new, old = sorted(found - set(SILENT)), sorted(set(SILENT) - found)
    assert not new, (
        f"The trace does not show the errors caught here (file: function: error): {new}. In the `except`, raise the "
        "error or call policy_failed(e) from cuga.backend.observability.otel.hooks, not inside an `if`. "
        "Only if the check still gives a correct result, add the line to SILENT with the reason."
    )
    assert not old, f"These handlers no longer exist or are not silent now. Remove them from SILENT: {old}"

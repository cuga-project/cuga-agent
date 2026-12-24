"""An alarm: every library that contains OpenTelemetry code must have been reviewed.

CUGA's tracer provider is global, so the spans of such a library leave through CUGA's exporter. When this
test fails, follow docs/contributing/telemetry-libraries.md.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Iterable
from importlib import metadata
from pathlib import Path
from typing import NamedTuple

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]


class Review(NamedTuple):
    writes_spans: bool  # on the global tracer provider, in the way CUGA or an application uses it
    covered_by: tuple[str, ...]  # "file::case": a test function, a key of LEAKS or the id of a parameter
    reason: str


UNIT = "tests/unit/otel/test_export.py::"
COLLECTOR = "tests/e2e/otel/test_native_otel.py::"
_OPENLIT = Review(
    True,
    (),
    "Works only when OpenLit or the application starts it. CUGA refuses openlit next to tracing=otel.",
)

REVIEWED = {
    "a2a-sdk": Review(True, (COLLECTOR + "a2a",), "Writes exception text."),
    "agent-client-protocol": Review(
        True, (COLLECTOR + "test_acp_spans_hold_no_content",), "Writes only the name of the method."
    ),
    "altk-evolve-core": Review(
        True, (), "Read the code: names, counts, outcomes and namespace IDs; no text and no exception text."
    ),
    "fastmcp-slim": Review(
        True, (COLLECTOR + "mcp", COLLECTOR + "mcp_resource"), "Writes exception text and resource addresses."
    ),
    "ibm-watsonx-orchestrate-sdk": Review(
        False, (), "Its tracer creates its own provider and does not make it the global one."
    ),
    "langfuse": Review(
        True,
        (UNIT + "langfuse", COLLECTOR + "langfuse_after_reload"),
        "Writes prompts, answers and user data, also on spans of other libraries.",
    ),
    "langsmith": Review(
        True, (UNIT + "langsmith", COLLECTOR + "langsmith"), "Writes prompts, answers and request headers."
    ),
    "litellm": Review(
        True,
        (
            UNIT + "litellm",
            UNIT + "langtrace callback",
            UNIT + "arize callback",
            UNIT + "test_content_that_litellms_weave_callback_writes_is_removed",
            COLLECTOR + "litellm_active_span",
            COLLECTOR + "litellm_own_span",
        ),
        "Writes prompts, answers, headers and user data, also on the active span of the caller.",
    ),
    "mcp": Review(True, (COLLECTOR + "mcp",), "Writes exception text as the status of the span."),
    "sentry-sdk": Review(
        False, (), "Its OpenTelemetry code reads spans of others, and only when the application turns it on."
    ),
    "openlit": _OPENLIT,
    "opentelemetry-instrumentation-aiohttp-client": _OPENLIT,
    "opentelemetry-instrumentation-asgi": _OPENLIT,
    "opentelemetry-instrumentation-django": _OPENLIT,
    "opentelemetry-instrumentation-falcon": _OPENLIT,
    "opentelemetry-instrumentation-fastapi": _OPENLIT,
    "opentelemetry-instrumentation-flask": _OPENLIT,
    "opentelemetry-instrumentation-httpx": _OPENLIT,
    "opentelemetry-instrumentation-pyramid": _OPENLIT,
    "opentelemetry-instrumentation-requests": _OPENLIT,
    "opentelemetry-instrumentation-starlette": _OPENLIT,
    "opentelemetry-instrumentation-tornado": _OPENLIT,
    "opentelemetry-instrumentation-urllib": _OPENLIT,
    "opentelemetry-instrumentation-urllib3": _OPENLIT,
    "opentelemetry-instrumentation-wsgi": _OPENLIT,
}

MESSAGE = (
    "These packages contain OpenTelemetry code and nobody has reviewed them: {found}. Their spans go through "
    "CUGA's exporter and can carry prompts, tool data or tokens to the trace backend. Follow "
    "docs/contributing/telemetry-libraries.md, then add each package to REVIEWED in "
    "tests/unit/otel/test_reviewed_libraries.py. Do not add it without the review."
)
_IMPORT = re.compile(rb"^[ \t]*(?:from|import)[ \t]+opentelemetry\b", re.MULTILINE)


def _name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_opentelemetry_itself(name: str) -> bool:
    # The API, the SDK and the exporters create no spans. The instrumentations do.
    return name.startswith("opentelemetry-") and not name.startswith("opentelemetry-instrumentation-")


def _telemetry_packages(distributions: Iterable[metadata.Distribution], lock: list[dict]) -> dict[str, str]:
    """name -> "name version (where)", for the packages of uv.lock that contain OpenTelemetry code.

    Installed packages that are not in uv.lock are the developer's own.
    """
    locked = {_name(package["name"]) for package in lock}
    installed, found = set(), {}
    for distribution in distributions:
        name = _name(distribution.metadata["Name"])
        if name not in locked:
            continue
        installed.add(name)
        for file in distribution.files or ():
            if file.suffix == ".py" and (path := Path(file.locate())).is_file():
                if _IMPORT.search(path.read_bytes()):
                    found[name] = f"{name} {distribution.version} ({file})"
                    break
    for package in lock:  # not installed here (another platform, a group): only its dependencies are known
        extras = package.get("optional-dependencies", {}).values()
        needs = [*package.get("dependencies", ()), *(needed for extra in extras for needed in extra)]
        name = _name(package["name"])
        if name not in installed and any(_name(n["name"]).startswith("opentelemetry-") for n in needs):
            found[name] = f"{name} {package.get('version', '')} (uv.lock, not installed)"
    return {n: text for n, text in found.items() if n != "cuga" and not _is_opentelemetry_itself(n)}


def _check(found: dict[str, str]) -> None:
    new = [text for name, text in sorted(found.items()) if name not in REVIEWED]
    assert not new, MESSAGE.format(found=", ".join(new))


def _lock() -> list[dict]:
    return tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]


def test_every_library_with_opentelemetry_code_is_reviewed():
    found = _telemetry_packages(metadata.distributions(), _lock())
    assert {"litellm", "langsmith"} <= set(found), "the scan does not work"
    _check(found)


@pytest.fixture
def site_packages(tmp_path):
    """Two packages: one with OpenTelemetry code inside a ``try``, one that only mentions it."""
    code = {
        "New_Library": "try:\n    from opentelemetry import trace\nexcept ImportError:\n    trace = None\n",
        "plain": "# import opentelemetry\nimport opentelemetry_like_name\n",
    }
    for name, text in code.items():
        info = tmp_path / f"{name}-1.2.dist-info"
        info.mkdir()
        (tmp_path / name).mkdir()
        (tmp_path / name / "tracing.py").write_text(text)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.2\n")
        (info / "RECORD").write_text(f"{name}/tracing.py,,\n{name}-1.2.dist-info/METADATA,,\n")
    return list(metadata.distributions(path=[str(tmp_path)]))


def test_a_new_library_fails_with_the_instructions(site_packages):
    found = _telemetry_packages(site_packages, [{"name": "new-library"}, {"name": "plain"}])
    with pytest.raises(AssertionError) as error:
        _check(found)
    text = str(error.value)
    assert MESSAGE.format(found="new-library 1.2 (New_Library/tracing.py)") in text


def test_a_package_outside_the_lock_file_is_ignored(site_packages):
    assert not _telemetry_packages(site_packages, [{"name": "plain"}])


@pytest.mark.parametrize("key", ["dependencies", "optional-dependencies"])
def test_a_locked_library_that_is_not_installed_is_found(key):
    needs = [{"name": "opentelemetry-api"}]
    package = {
        "name": "elsewhere",
        "version": "3.0",
        key: needs if key == "dependencies" else {"telemetry": needs},
    }
    assert _telemetry_packages([], [package]) == {"elsewhere": "elsewhere 3.0 (uv.lock, not installed)"}


def test_instrumentations_are_libraries_and_the_opentelemetry_sdk_is_not():
    needs = [{"name": "opentelemetry-api"}]
    names = [
        "cuga",
        "opentelemetry-sdk",
        "opentelemetry-instrumentation",
        "opentelemetry-instrumentation-new",
    ]
    found = _telemetry_packages([], [{"name": n, "version": "1", "dependencies": needs} for n in names])
    assert set(found) == {"opentelemetry-instrumentation-new"}


def _cases(file: str) -> set[str]:
    """The test functions of a file, the keys of its LEAKS and the ids of its parameters."""
    cases = set()
    for node in ast.walk(ast.parse((REPO_ROOT / file).read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            cases.add(node.name)
        elif isinstance(node, ast.keyword) and node.arg == "id" and isinstance(node.value, ast.Constant):
            cases.add(node.value.value)
        elif isinstance(node, ast.Assign) and [getattr(t, "id", "") for t in node.targets] == ["LEAKS"]:
            cases.update(ast.literal_eval(node.value))
    return cases


@pytest.mark.parametrize("name", REVIEWED)
def test_every_review_has_a_reason_and_its_cases_exist(name):
    review = REVIEWED[name]
    assert review.reason
    for covered_by in review.covered_by:
        file, _, case = covered_by.partition("::")
        assert case in _cases(file), covered_by

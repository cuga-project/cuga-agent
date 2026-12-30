"""An alarm: every library that contains OpenTelemetry code must have been reviewed.

CUGA's tracer provider is global, so the spans of such a library leave through CUGA's exporter. When this
test fails, follow docs/contributing/telemetry-libraries.md.
"""

from __future__ import annotations

import ast
import re
import tomllib
import warnings
from collections.abc import Iterable
from importlib import metadata
from pathlib import Path
from typing import NamedTuple

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]


class Review(NamedTuple):
    covered_by: tuple[str, ...]  # "file::case": a test function, a key of LEAKS or the id of a parameter
    reason: str


UNIT = "tests/unit/otel/test_export.py::"
COLLECTOR = "tests/e2e/otel/test_native_otel.py::"
_OPENLIT = Review(
    (),
    "Works only when OpenLit or the application starts it. CUGA refuses openlit next to tracing=otel.",
)

REVIEWED = {
    "a2a-sdk": Review((COLLECTOR + "a2a",), "Writes exception text. Allowed list in export.py."),
    "agent-client-protocol": Review(
        (COLLECTOR + "test_acp_spans_hold_no_content",), "Writes only the name of the method."
    ),
    "altk-evolve-core": Review(
        (),
        "Read the code: names, counts, outcomes and namespace IDs; no text and no exception text. Its "
        "module altk_evolve.auto (EVOLVE_AUTO_ENABLED, with Phoenix installed) can register a provider of its own "
        "and start OpenInference instrumentors, which write prompts and answers; CUGA does not import it.",
    ),
    "fastmcp-slim": Review(
        (
            COLLECTOR + "mcp",
            COLLECTOR + "mcp_resource",
            COLLECTOR + "test_a_mounted_mcp_server_leaves_the_address_only_in_a_span_name",
        ),
        "Writes exception text, resource addresses and the OAuth client. Allowed list in export.py.",
    ),
    "ibm-watsonx-orchestrate-sdk": Review(
        (), "Its tracer creates its own provider and does not make it the global one."
    ),
    "langfuse": Review(
        (UNIT + "langfuse", COLLECTOR + "langfuse_after_reload"),
        "Writes prompts, answers and user data, also on spans of other libraries.",
    ),
    "langsmith": Review(
        (UNIT + "langsmith", COLLECTOR + "langsmith"), "Writes prompts, answers and request headers."
    ),
    "litellm": Review(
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
    "mcp": Review(
        (COLLECTOR + "mcp",), "Writes exception text as the status of the span. Allowed list in export.py."
    ),
    "sentry-sdk": Review(
        (), "Its OpenTelemetry code reads spans of others, and only when the application turns it on."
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
# These create no spans, and neither do the exporters. Any other opentelemetry-* package needs a review.
_OPENTELEMETRY_ITSELF = {
    "opentelemetry-api",
    "opentelemetry-instrumentation",
    "opentelemetry-proto",
    "opentelemetry-sdk",
    "opentelemetry-semantic-conventions",
    "opentelemetry-util-http",
}


def _name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_opentelemetry_itself(name: str) -> bool:
    return name in _OPENTELEMETRY_ITSELF or name.startswith("opentelemetry-exporter-")


def _imports_opentelemetry(code: bytes) -> bool:
    if b"opentelemetry" not in code:  # fast: only few files need the parser
        return False
    try:
        with warnings.catch_warnings(action="ignore"):
            tree = ast.parse(code)
    except (SyntaxError, ValueError):  # a template, or code for another Python version
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            modules = [node.module or ""]
        else:
            continue
        if any(module.split(".")[0] == "opentelemetry" for module in modules):
            return True
    return False


def _telemetry_packages(distributions: Iterable[metadata.Distribution], lock: list[dict]) -> dict[str, str]:
    """name -> "name version (where)", for the packages of uv.lock that contain OpenTelemetry code.

    Installed packages that are not in uv.lock are the developer's own.
    """
    locked = {_name(package["name"]) for package in lock}
    scanned, found = set(), {}
    for distribution in distributions:
        name = _name(distribution.metadata["Name"])
        if name not in locked:
            continue
        for file in distribution.files or ():  # None without a RECORD file
            if file.suffix == ".py" and (path := Path(file.locate())).is_file():
                scanned.add(name)
                if _imports_opentelemetry(path.read_bytes()):
                    found[name] = f"{name} {distribution.version} ({file})"
                    break
    for package in lock:  # no code here (not installed, no RECORD file): only its dependencies are known
        extras = package.get("optional-dependencies", {}).values()
        needs = [*package.get("dependencies", ()), *(needed for extra in extras for needed in extra)]
        name = _name(package["name"])
        if name not in scanned and any(_name(n["name"]).startswith("opentelemetry-") for n in needs):
            found[name] = f"{name} {package.get('version', '')} (uv.lock, no code to scan)"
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


@pytest.mark.parametrize(
    "code",
    [
        "import os, opentelemetry",
        "try: import opentelemetry.trace\nexcept ImportError: pass",
        "x = 1; from opentelemetry import trace",
        "from \\\n    opentelemetry import trace",
        "def f():\n    from opentelemetry.trace import get_tracer",
    ],
)
def test_every_form_of_import_is_found(code):
    assert _imports_opentelemetry(code.encode())


@pytest.mark.parametrize(
    "code",
    [
        '"""Usage:\n\nfrom opentelemetry import trace\n"""',
        "from .opentelemetry import x",
        "from opentelemetry import {{ name }}",  # does not parse
    ],
)
def test_other_code_is_not_an_import(code):
    assert not _imports_opentelemetry(code.encode())


def test_a_package_without_a_record_file_is_judged_by_its_dependencies(site_packages, tmp_path):
    (tmp_path / "New_Library-1.2.dist-info" / "RECORD").unlink()
    package = {"name": "new-library", "version": "1.2", "dependencies": [{"name": "opentelemetry-api"}]}
    assert set(_telemetry_packages(site_packages, [package])) == {"new-library"}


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
    assert _telemetry_packages([], [package]) == {"elsewhere": "elsewhere 3.0 (uv.lock, no code to scan)"}


def test_only_the_named_opentelemetry_packages_are_exempt():
    needs = [{"name": "opentelemetry-api"}]
    exempt = ["cuga", *_OPENTELEMETRY_ITSELF, "opentelemetry-exporter-otlp-proto-http"]
    libraries = ["opentelemetry-instrumentation-new", "opentelemetry-util-genai"]
    lock = [{"name": n, "version": "1", "dependencies": needs} for n in exempt + libraries]
    assert set(_telemetry_packages([], lock)) == set(libraries)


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

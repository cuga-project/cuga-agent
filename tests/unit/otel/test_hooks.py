"""The rules for hooks: all tracing logic is in the ``otel`` package, and with tracing off nothing happens."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SOURCE = Path(__file__).resolve().parents[3] / "src" / "cuga"
PACKAGE = SOURCE / "backend" / "observability" / "otel"
# The older backends, which are not part of native OTel.
OTHER_BACKENDS = {SOURCE / "backend" / "observability" / f for f in ("langfuse_sdk.py", "openlit_init.py")}
# What functional code may use of the package. ``mode`` and ``bootstrap`` start and stop it.
ALLOWED = {
    "hooks": None,
    "mode": {"record_startup_tracing", "startup_tracing", "ObservabilityConfigError", "read_setting"},
    "bootstrap": {"init_otel", "flush_otel"},
}


def _imports(tree: ast.AST) -> list[tuple[str, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(alias.name, "") for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            found += [(node.module or "", alias.name) for alias in node.names]
    return found


def test_only_the_package_uses_opentelemetry_and_checks_whether_it_is_on():
    wrong = []
    for path in SOURCE.rglob("*.py"):
        if PACKAGE in path.parents or path in OTHER_BACKENDS or "tests" in path.parts:
            continue
        code = path.read_text(encoding="utf-8")
        if "opentelemetry" not in code and "observability.otel" not in code:
            continue
        for module, name in _imports(ast.parse(code)):
            if module.split(".")[0] == "opentelemetry":
                wrong.append((path.name, module))
            if module.startswith("cuga.backend.observability.otel"):
                part = module.removeprefix("cuga.backend.observability.otel").strip(".") or name
                names = ALLOWED.get(part, set())
                if names is not None and name not in names:
                    wrong.append((path.name, module, name))
    assert not wrong, wrong


@pytest.mark.parametrize("tracing", ["off", "otel"])
def test_the_address_of_a_model_that_exists_before_the_setup(run_python, otel_on, tracing):
    run_python(
        f"""
        import cuga.config
        from cuga.backend.observability.otel import hooks

        assert not hooks.is_enabled()
        assert bool(hooks.model_address("x")) == ({tracing!r} == "otel")
        """,
        env={**otel_on, "DYNACONF_OBSERVABILITY__TRACING": tracing},
    )


def test_hooks_do_nothing_with_tracing_off(run_python):
    run_python(
        """
        import asyncio, sys
        from cuga.backend.observability.otel import hooks
        assert not [m for m in sys.modules if m.startswith(("opentelemetry", "cuga.config"))]

        async def tool(a, b=2):
            return a + b

        @hooks.traced_code
        async def run(code, _locals):
            hooks.code_runs_in("local")
            hooks.code_failed("timeout")
            hooks.code_outcome({"status": "error"})
            return code, _locals

        assert asyncio.run(hooks.call_tool("t", tool, (1,), {"b": 3})) == 4
        assert asyncio.run(run("x", {})) == ("x", {})
        assert hooks.keep_trace(tool) is tool
        assert not [m for m in sys.modules if m.startswith("opentelemetry")]
        """,
        fresh=True,
    )

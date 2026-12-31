import ast
import pathlib
import re

from loguru import logger

METHODS = {"trace", "debug", "info", "success", "warning", "warn", "error", "exception", "critical"}
PCT_SPEC_RE = re.compile(r"%(?:\([^)]+\))?[#0\- +]?(?:\*|\d+)?(?:\.(?:\*|\d+))?[diouxXeEfFgGcrsa]")
SRC_ROOT = pathlib.Path(__file__).resolve().parents[2] / "src"


def _loguru_logger_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "loguru":
            for alias in node.names:
                if alias.name == "logger":
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Name) and node.value.id in names:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            else:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in names:
                        names.discard(target.id)
    return names


def test_no_printf_style_placeholders_in_loguru_calls() -> None:
    offenders: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "loguru" not in source:
            continue
        tree = ast.parse(source, filename=str(path))
        logger_names = _loguru_logger_names(tree)
        if not logger_names:
            continue

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in logger_names
                and node.func.attr in METHODS
                and len(node.args) > 1
            ):
                first = node.args[0]
                if (
                    isinstance(first, ast.Constant)
                    and isinstance(first.value, str)
                    and PCT_SPEC_RE.search(first.value)
                ):
                    offenders.append(f"{path.relative_to(SRC_ROOT.parent)}:{node.lineno}: {first.value!r}")

    assert not offenders, "Found printf-style placeholders in loguru calls:\n" + "\n".join(offenders)


def test_loguru_brace_formatting_interpolates_positional_args() -> None:
    captured: list[str] = []
    sink_id = logger.add(captured.append, format="{message}")
    try:
        logger.warning("Tool guard sync failed: policy {} not found (scope={!r})", "p-1", "prod")
    finally:
        logger.remove(sink_id)

    assert [m.strip() for m in captured] == ["Tool guard sync failed: policy p-1 not found (scope='prod')"]

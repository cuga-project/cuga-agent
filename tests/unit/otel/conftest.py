"""Helpers for native OTel tests.

The tracing value is recorded when ``cuga.config`` is imported, and a global OTel provider can be
set only once per process, so most tests run their code in a process of its own. To import the large libraries
only once, that process is a fork of ``warm_python``, which has them loaded.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# Nothing listens here, so an exporter that a test creates never reaches a collector.
OTEL_ON = {
    "DYNACONF_OBSERVABILITY__TRACING": "otel",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
    "OTEL_EXPORTER_OTLP_TIMEOUT": "1",
}
_SCRUBBED_PREFIXES = ("OTEL_", "LANGFUSE_", "DYNACONF_", "CUGA_")
# The model, its address and its key: CI sets some of them for its real models. CUGA reads most of these, and the
# client libraries read the rest (OPENAI_API_BASE, GROQ_PROXY).
_SCRUBBED_PREFIXES += ("OPENAI_", "AZURE_", "GROQ_", "WATSONX_", "WXO_", "RITS_", "OPENROUTER_", "MINIMAX_")
_SCRUBBED_PREFIXES += ("LITELLM_", "GOOGLE_", "GEMINI_", "ANTHROPIC_", "LLM_")
_SCRUBBED_PREFIXES += ("OLLAMA_", "MISTRAL_", "TOGETHERAI_", "VOYAGE_", "POLICY_", "STORAGE_", "EVOLVE_")
_SCRUBBED_NAMES = (
    "MODEL_NAME",
    "REASONING_EFFORT",
    "SETTINGS_TOML_PATH",
    "EVAL_CONFIG_TOML_PATH",
    "AGENT_SETTING_CONFIG",
    "ENV_FILE",
    "ENV_FILE_PATH",
    "PYTHON_DOTENV_DISABLED",
    "PYTEST_CURRENT_TEST",  # different in every test: no two could share a warm process
    # loguru colors its output with one of these (CI: on GitHub), and the tests read the text.
    "CI",
    "PYCHARM_HOSTED",
)


# For ``run_traced``: the host sets its own providers, so nothing is filtered at export and the test sees all that
# CUGA writes.
RECORDER = """
import asyncio, json
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

memory, reader = InMemorySpanExporter(), InMemoryMetricReader()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(memory))
trace.set_tracer_provider(provider)
metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
host = trace.get_tracer("host")

from cuga.backend.observability.otel import hooks, spans
from cuga.backend.observability.otel.bootstrap import init_otel
assert init_otel() is True

def recorded():
    return [s for s in memory.get_finished_spans()]

def one(name):
    (span,) = [s for s in recorded() if s.name == name]
    return span

def tree():
    # name -> name of the parent, or a list of them when several spans have the name
    names = {s.context.span_id: s.name for s in recorded()}
    found = {}
    for s in recorded():
        found.setdefault(s.name, []).append(names.get(s.parent.span_id, "?") if s.parent else None)
    return {name: parents[0] if len(parents) == 1 else parents for name, parents in found.items()}

def text():
    return "".join(s.to_json() for s in recorded())

def points(name):
    data = reader.get_metrics_data()
    all_metrics = [m for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics] if data else []
    return [p for m in all_metrics if m.name == name for p in m.data.data_points]
"""
_THE_AGENT = ("cuga.sdk", "cuga.backend.cuga_graph.graph")
CAPTURE = {"DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": "true"}


# Reads one request per line and forks for each. The child leaves the loop, so its code runs, fails and exits as that
# of ``python -c``. It is a fork of a second process, which has cuga.config loaded (0.6 s) with the same environment;
# only HOME, the (empty) working directory and the OTEL_ variables can differ. cuga.config does not read the latter.
# ``imports``: what else that process loads.
_WARM_PYTHON = """
import gc, importlib, inspect, json, os, signal, sys, threading
import asyncpg, dynaconf.vendor.dotenv.cli, fastapi, fastmcp.server.auth, ibm_watsonx_ai, langchain_ibm, langchain_openai
import langfuse, langgraph.graph, litellm, nltk, openai, pandas, playwright.async_api, transformers
import opentelemetry.exporter.otlp.proto.http.trace_exporter, opentelemetry.sdk.metrics
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2

def ready_to_fork():
    # A fork gets only one thread. Without freeze() it takes 0.4 s to clean up at its exit.
    assert threading.active_count() == 1, threading.enumerate()
    gc.collect()
    gc.freeze()

def set_env(env):
    os.environ.clear()
    os.environ.update(env)

inspect.stack()  # dynaconf calls it. The first call looks up the files of all these modules, in 0.3 s.

assert not [name for name in sys.modules if name.split(".")[0] == "cuga"]
ready_to_fork()
requests, replies, configured = sys.stdin, sys.stdout, {}
print("ready", file=replies, flush=True)
while line := requests.readline():
    request = json.loads(line)
    if (key := request.get("key")) is not None:
        if key not in configured:
            down, up = os.pipe(), os.pipe()
            if not os.fork():
                requests, replies, configured = os.fdopen(down[0]), os.fdopen(up[1], "w"), {}
                os.close(down[1])
                set_env(request["env"])
                for name in request["imports"]:
                    importlib.import_module(name)
                ready_to_fork()
                continue
            os.close(down[0])
            os.close(up[1])
            configured[key] = os.fdopen(down[1], "w"), os.fdopen(up[0])
        to_child, from_child = configured[key]
        print(json.dumps({**request, "key": None}), file=to_child, flush=True)
        print(from_child.readline().strip(), file=replies, flush=True)
    elif pid := os.fork():
        print(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), file=replies, flush=True)
    else:
        for fd, path in enumerate((os.devnull, request["stdout"], request["stderr"])):
            os.dup2(os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600), fd)
        os.chdir(request["cwd"])
        set_env(request["env"])
        signal.alarm(180)
        # A new __main__, as that of ``python -c``: a name that only this loop has must be missing in the code.
        sys.modules["__main__"] = main = type(sys)("__main__")
        exec(request["code"], main.__dict__)
        break
"""


def _child_env(home: Path) -> dict[str, str]:
    child = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(_SCRUBBED_PREFIXES) and k not in _SCRUBBED_NAMES
    }
    home.mkdir(exist_ok=True)
    child.update(HOME=str(home), ENV_FILE_PATH=os.devnull, OPENAI_API_KEY="sk-test-dummy")
    child["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"  # else litellm loads its price list from the internet
    return child


@pytest.fixture(scope="session")
def warm_python(tmp_path_factory):
    """Runs code in a fork, like ``subprocess.run([sys.executable, "-c", code])``. None on Windows, without fork."""
    if sys.platform == "win32":
        yield None
        return
    folder = tmp_path_factory.mktemp("warm")
    env = {**_child_env(folder / "home"), "ENV_FILE": os.devnull, "PYTHON_DOTENV_DISABLED": "1"}
    parent = subprocess.Popen(
        [sys.executable, "-c", _WARM_PYTHON],
        env=env,
        cwd=folder,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=(folder / "log").open("w"),
        text=True,
    )
    assert parent.stdout.readline() == "ready\n", (folder / "log").read_text()

    def run(
        code: str, env: dict[str, str], cwd: Path, imports: tuple[str, ...]
    ) -> subprocess.CompletedProcess:
        out, err = folder / "stdout", folder / "stderr"
        env = {"no_proxy": "*", **env}  # macOS: asking the system for a proxy crashes a fork
        settings = {k: v for k, v in sorted(env.items()) if k != "HOME" and not k.startswith("OTEL_")}
        key = json.dumps([imports, settings])
        request = {
            "key": key,
            "imports": imports,
            "code": code,
            "env": env,
            "cwd": str(cwd),
            "stdout": str(out),
            "stderr": str(err),
        }
        parent.stdin.write(json.dumps(request) + "\n")
        parent.stdin.flush()
        exit_code = parent.stdout.readline().strip()
        assert exit_code, (folder / "log").read_text()  # no answer: the warm process itself failed
        return subprocess.CompletedProcess([], int(exit_code), out.read_text(), err.read_text())

    yield run
    parent.stdin.close()
    parent.wait(timeout=10)


@pytest.fixture
def otel_on() -> dict[str, str]:
    return dict(OTEL_ON)


@pytest.fixture
def run_python(tmp_path, warm_python):
    """Run code in a process of its own, in ``tmp_path``, without the developer's settings and .env.

    ``env_file``: a file to load as ENV_FILE. ``search_dotenv``: let CUGA search for ``.env``; the
    test must create ``tmp_path/.env``, where the search stops. ``fresh``: with no library loaded before, for a test
    of imports or of a variable that a library reads at its import. ``imports``: slow modules of CUGA that several
    tests with the same ``env`` need.
    """

    def _run(
        code: str,
        env: dict[str, str] | None = None,
        *,
        env_file: Path | None = None,
        search_dotenv: bool = False,
        fresh: bool = False,
        imports: tuple[str, ...] = (),
        exit_code: int = 0,
    ) -> subprocess.CompletedProcess:
        child = _child_env(tmp_path / "home")
        if search_dotenv:
            assert (tmp_path / ".env").is_file()
        else:
            child["ENV_FILE"] = str(env_file or os.devnull)
        if not (search_dotenv or env_file):
            # Third-party packages call load_dotenv() too, and would find the .env above .venv.
            child["PYTHON_DOTENV_DISABLED"] = "1"
        child.update(env or {})
        code = textwrap.dedent(code)
        # A library that is loaded already does not call load_dotenv() again.
        if fresh or search_dotenv or env_file or warm_python is None:
            result = subprocess.run(
                [sys.executable, "-c", code],
                env=child,
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=180,
            )
        else:
            result = warm_python(code, child, tmp_path, ("cuga.config", *imports))
        assert result.returncode == exit_code, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        return result

    return _run


@pytest.fixture
def the_agent() -> tuple[str, ...]:
    """The modules of the agent, for ``imports``."""
    return _THE_AGENT


@pytest.fixture
def run_traced(run_python, otel_on):
    """Run code in a fresh interpreter with native OTel on; ``recorded()``, ``one()`` and ``tree()`` read the spans."""

    def _run(code: str, *, capture: bool = False, env: dict[str, str] | None = None, **options) -> str:
        extra = {**(CAPTURE if capture else {}), **(env or {})}
        return run_python(RECORDER + textwrap.dedent(code), {**otel_on, **extra}, **options).stdout

    return _run

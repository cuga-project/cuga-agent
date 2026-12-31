"""Helpers for native OTel tests.

The tracing value is recorded when ``cuga.config`` is imported, and a global OTel provider can be
set only once per process, so most tests run their code in a process of its own. That process is a fork of
``warm_python``, which has the large libraries loaded, and in most cases also the settings and the agent: each of
these layers is loaded once, and no test sees what another one did.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import certifi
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
# The modules of an agent run: those of the SDK, and those that CUGA loads during the first turn.
_THE_AGENT = (
    "cuga.sdk",
    "cuga.backend.cuga_graph.graph",
    "cuga.backend.server.main",
    "cuga.backend.agent_spawn.runtime",
    "cuga.backend.cuga_graph.nodes.cuga_lite.shortlister",
    "cuga.backend.cuga_graph.nodes.cuga_supervisor.a2a_protocol",
    "cuga.backend.cuga_graph.policy.filesystem_sync",
    "cuga.backend.cuga_graph.policy.output_formatter_utils",
    "cuga.backend.cuga_graph.policy.tool_guard.tool_guard_runtime",
    "cuga.backend.cuga_graph.utils.langfuse_tracing",
    "cuga.backend.evolve.memory",
    "cuga.backend.hooks",
    "cuga.backend.observability.otel.langchain_handler",
    "cuga.backend.observability.otel.spans",
    "cuga.backend.storage.policy",
)
# The policies compute an embedding of each text. The real model takes 0.1 s to load in each process, and comes from the
# internet the first time. No test here depends on which texts are similar.
_NO_EMBEDDING_MODEL = """
from cuga.backend.storage.embedding import embedding_service

class Embedding:
    def embed(self, texts):
        import hashlib, numpy
        for text in texts:
            seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], "big")
            vector = numpy.random.default_rng(seed).normal(size=384)
            yield vector / numpy.linalg.norm(vector)

embedding_service.get_shared_text_embedding = lambda name: Embedding()
"""
CAPTURE = {"DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": "true"}


# CUGA reads these settings when it uses them, not at an import (the two old switches also there, to refuse them next
# to native OTel: a test of that needs ``fresh``). So tests with other values can share the processes
# below: the value is set in the process of the test, read from the text as dynaconf does it for a variable.
_SET_LATER = (
    "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING",
    "DYNACONF_ADVANCED_FEATURES__CUGA_LITE_NL_AUTO_CONTINUE",
    "DYNACONF_ADVANCED_FEATURES__PRE_EXECUTE_VERIFY_ENABLED",
    "DYNACONF_ADVANCED_FEATURES__REFLECTION_ENABLED",
    "DYNACONF_ADVANCED_FEATURES__SANDBOX_EXECUTION_TIMEOUT",
    "DYNACONF_EVOLVE__ENABLED",
    "DYNACONF_OBSERVABILITY__OPENLIT",
    "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT",
    "DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT",
    "DYNACONF_OBSERVABILITY__OTEL__MAX_CONTENT_LENGTH",
    "DYNACONF_OBSERVABILITY__OTEL__METRICS",
    "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME",
    "DYNACONF_POLICY__ENABLED",
    "DYNACONF_SERVICE__INSTANCE_ID",
    "DYNACONF_SERVICE__TENANT_ID",
)

# Reads one request per line and forks for each. The child leaves the loop, so its code runs, fails and exits as that
# of ``python -c``. ``layers`` are modules to load before: each layer is a process with the same loop, a fork of the
# one before it, and stays for the next request with the same key. The first process has only the libraries.
# Requests and replies have pipes of their own: what a module prints at its import goes to the log.
_WARM_PYTHON = """
import atexit, gc, importlib, inspect, json, os, signal, sys, threading, traceback
import a2a.client, asyncpg, browsergym.core, docker, dynaconf.vendor.dotenv.cli, fastapi, fastmcp.client
import fastmcp.server.auth, ibm_watsonx_ai, key_value.aio, langchain.agents, langchain_groq, langchain_ibm
import langchain_litellm, langchain_openai, langfuse.langchain, langgraph.checkpoint.memory, langgraph.graph
import langgraph.prebuilt, litellm, loguru, nltk, openai.lib.streaming.chat, openai.resources, pandas
import playwright.async_api, psycopg, smolagents, sqlite_vec, toolguard.buildtime, transformers
import opentelemetry.exporter.otlp.proto.http.metric_exporter, opentelemetry.exporter.otlp.proto.http.trace_exporter
import opentelemetry.sdk.metrics
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2

def ready_to_fork():
    # A fork gets only one thread. Without freeze() it takes 0.4 s to clean up at its exit.
    assert threading.active_count() == 1, threading.enumerate()
    gc.collect()
    gc.freeze()
    sys.stdout.flush()  # else each fork has this text too, and prints it
    sys.stderr.flush()

def set_env(env):
    os.environ.clear()
    os.environ.update(env)

def reply(**content):
    print(json.dumps(content), file=replies, flush=True)

def ask(key, request):
    # The reply of a layer, as it is. A layer that failed gives its error to every request for it, and to no other one.
    if isinstance(loaded[key], str):
        return json.dumps({"id": request["id"], "error": loaded[key]})
    pid, to_child, from_child = loaded[key]
    try:
        if request["id"] is not None:
            print(json.dumps(request), file=to_child, flush=True)
        line = from_child.readline()
    except BrokenPipeError:
        line = ""
    if not line or json.loads(line).get("layer") == "failed":
        exit_code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        loaded[key] = json.loads(line)["error"] if line else f"The process of {key} ended: {exit_code}"
        return ask(key, request)
    return line.strip()

inspect.stack()  # dynaconf calls it. The first call looks up the files of all these modules, in 0.3 s.

assert not [name for name in sys.modules if name.split(".")[0] == "cuga"]
ready_to_fork()
requests, replies, loaded = os.fdopen(int(sys.argv[1])), os.fdopen(int(sys.argv[2]), "w"), {}
for file in (requests, replies):
    os.set_inheritable(file.fileno(), False)
del sys.argv[1:]
reply(id=None)
while line := requests.readline():
    request = json.loads(line)
    if request["layers"]:
        key, imports = request["layers"].pop(0)
        if key not in loaded:
            down, up = os.pipe(), os.pipe()
            if not (pid := os.fork()):
                requests, replies, loaded = os.fdopen(down[0]), os.fdopen(up[1], "w"), {}
                os.close(down[1])
                os.close(up[0])
                signal.alarm(180)
                try:
                    set_env({name: value for name, value in request["env"].items() if name not in request["later"]})
                    for name in imports:
                        importlib.import_module(name)
                    ready_to_fork()
                except BaseException:
                    reply(layer="failed", error=traceback.format_exc())
                    os._exit(1)
                signal.alarm(0)
                reply(layer="ready")
                continue
            os.close(down[0])
            os.close(up[1])
            loaded[key] = pid, os.fdopen(down[1], "w"), os.fdopen(up[0])
            ask(key, {"id": None})  # wait until it is ready
        print(ask(key, request), file=replies, flush=True)
    elif pid := os.fork():
        reply(id=request["id"], exit_code=os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
    else:
        # The code of the test cannot reach the pipes.
        for file in (requests, replies, *(f for layer in loaded.values() if type(layer) is tuple for f in layer[1:])):
            file.close()
        for fd, path in enumerate((os.devnull, request["stdout"], request["stderr"])):
            os.dup2(os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600), fd)
        os.chdir(request["cwd"])
        set_env(request["env"])
        for name in request["later"]:
            path = name.removeprefix("DYNACONF_").replace("__", ".")
            sys.modules["cuga.config"].settings.set(path, os.environ[name], tomlfy=True)
        signal.alarm(180)
        # A new __main__, as that of ``python -c``: a name that only this loop has must be missing in the code.
        sys.modules["__main__"] = main = type(sys)("__main__")
        exec(request["code"], main.__dict__)
        # The end of a Python process: the threads, then atexit. Not the last step, which takes 0.06 s: to take each
        # module apart. After an exception, the process ends as any other.
        threading._shutdown()
        atexit._run_exitfuncs()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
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
    child["PYTHONIOENCODING"] = "utf-8"  # CUGA prints an emoji
    child["CUGA_DBS_DIR"] = "."  # the empty working directory of the test
    # One certificate, not all: each client of a model reads this file, also when it never connects.
    authorities = Path(certifi.where()).read_text(encoding="utf-8")
    end = "-----END CERTIFICATE-----\n"
    (home / "authority.pem").write_text(authorities.partition(end)[0] + end, encoding="utf-8")
    child["SSL_CERT_FILE"] = "home/authority.pem"  # in the working directory
    return child


@pytest.fixture(scope="session")
def warm_python(tmp_path_factory):
    """Runs code in a fork, like ``subprocess.run([sys.executable, "-c", code])``. None on Windows, without fork."""
    if sys.platform == "win32":
        yield None
        return
    with start_warm_python(tmp_path_factory.mktemp("warm"), _WARM_PYTHON) as run:
        yield run


@contextlib.contextmanager
def start_warm_python(folder: Path, program: str):
    env = {**_child_env(folder / "home"), "ENV_FILE": os.devnull, "PYTHON_DOTENV_DISABLED": "1"}
    log = folder / "log"
    (requests_in, requests_out), (replies_in, replies_out) = os.pipe(), os.pipe()
    with log.open("w") as output:
        parent = subprocess.Popen(
            [sys.executable, "-c", program, str(requests_in), str(replies_out)],
            env=env,
            cwd=folder,
            pass_fds=(requests_in, replies_out),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
        )
    os.close(requests_in)
    os.close(replies_out)
    requests, replies = os.fdopen(requests_out, "w"), os.fdopen(replies_in)
    ids, broken = itertools.count(), []

    def read_reply(expected: int | None) -> dict:
        """After a wrong reply the next ones could belong to other requests, so all of them fail."""
        if not broken:
            line = replies.readline()
            try:
                reply = json.loads(line)
                if reply["id"] == expected:
                    return reply
            except (ValueError, TypeError, KeyError):
                pass
            broken.append(f"The warm process gave {line!r} as the reply to request {expected}. Its log:")
        pytest.fail(f"{broken[0]}\n{_end_of(log)}", pytrace=False)

    read_reply(None)

    def run(
        code: str, env: dict[str, str], cwd: Path, layers: list[tuple[str, ...]], later: tuple[str, ...]
    ) -> subprocess.CompletedProcess:
        out, err = folder / "stdout", folder / "stderr"
        env = {"no_proxy": "*", **env}  # macOS: asking the system for a proxy crashes a fork
        later = [name for name in later if name in env]
        # The home, the (empty) working directory and the OTEL_ variables can differ: no import reads the latter.
        fixed = {
            k: v for k, v in sorted(env.items()) if k not in ("HOME", *later) and not k.startswith("OTEL_")
        }
        request = {
            "id": next(ids),
            "layers": [(json.dumps([imports, fixed]), imports) for imports in layers],
            "later": later,
            "code": code,
            "env": env,
            "cwd": str(cwd),
            "stdout": str(out),
            "stderr": str(err),
        }
        try:
            print(json.dumps(request), file=requests, flush=True)
        except BrokenPipeError:
            pass  # read_reply() says it
        reply = read_reply(request["id"])
        if "error" in reply:
            pytest.fail(f"{layers} cannot be loaded:\n{reply['error']}\n{_end_of(log)}", pytrace=False)
        texts = (path.read_text(encoding="utf-8") for path in (out, err))
        return subprocess.CompletedProcess([], reply["exit_code"], *texts)

    yield run
    with contextlib.suppress(BrokenPipeError):
        requests.close()
    parent.wait(timeout=30)
    replies.close()


def _end_of(log: Path) -> str:
    return log.read_text(encoding="utf-8", errors="replace")[-10_000:]


@pytest.fixture
def otel_on() -> dict[str, str]:
    return dict(OTEL_ON)


@pytest.fixture
def run_python(tmp_path, python_in):
    """Run code in a process of its own, in ``tmp_path``, without the developer's settings and .env.

    ``env_file``: a file to load as ENV_FILE. ``search_dotenv``: let CUGA search for ``.env``; the
    test must create ``tmp_path/.env``, where the search stops. ``fresh``: with no library loaded before, for a test
    of imports. ``env_at_import``: CUGA reads all of ``env`` itself, see ``_SET_LATER``. ``imports``: slow modules of
    CUGA that several tests need.
    """
    return python_in(tmp_path)


@pytest.fixture(scope="session")
def python_in(warm_python):
    """``python_in(folder)`` is ``run_python`` for that folder: for a fixture that several tests share."""
    return lambda folder: _python_in(folder, warm_python)


def _python_in(folder: Path, warm_python):
    def _run(
        code: str,
        env: dict[str, str] | None = None,
        *,
        env_file: Path | None = None,
        search_dotenv: bool = False,
        fresh: bool = False,
        env_at_import: bool = False,
        imports: tuple[str, ...] = (),
        exit_code: int = 0,
    ) -> subprocess.CompletedProcess:
        child = _child_env(folder / "home")
        if search_dotenv:
            assert (folder / ".env").is_file()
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
                cwd=folder,
                capture_output=True,
                encoding="utf-8",
                timeout=180,
            )
        else:
            layers = [("cuga.config",), *([imports] if imports else [])]
            result = warm_python(code, child, folder, layers, () if env_at_import else _SET_LATER)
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
        code = (_NO_EMBEDDING_MODEL if options.get("imports") else "") + textwrap.dedent(code)
        return run_python(RECORDER + code, {**otel_on, **extra}, **options).stdout

    return _run

"""Tests for the shared runtime tool-injection orchestrator.

Two concerns, kept separate:

1. ``resolve_runtime_backends`` must take its answer from
   ``ExecutionRouter.resolve`` (the only resolver), with the agent's stored
   ``enable_filesystem_tools`` flag as a per-run override.
2. ``build_runtime_tools`` only *orchestrates* the existing
   ``create_filesystem_tools`` + shell ``create_sandbox_tools`` packages —
   it must not re-implement any tool. We assert the wiring (which backend,
   which executor, prompt vs execution namespace) with fakes.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

import cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem.factory as fs_factory
from cuga.backend.cuga_graph.nodes.cuga_agent_core.tools.runtime_tools import (
    RuntimeBackends,
    ToolBundle,
    build_runtime_tools,
    prompt_tool_dicts,
    resolve_runtime_backends,
)

pytestmark = pytest.mark.unit


# ─── prompt_tool_dicts (Phase 5: expose runtime tools in Supervisor prompt) ──


class _PT:
    def __init__(self, name, description, args):
        self.name = name
        self.description = description
        self.args = args


def test_prompt_tool_dicts_shape_for_supervisor_template():
    out = prompt_tool_dicts([_PT("read_file", "Read a file.", {"path": {}, "start": {}})])
    assert out == [
        {
            "name": "read_file",
            "description": "Read a file.",
            "params_str": "path, start",
            "params_doc": "- path\n- start",
            "response_doc": "",
        }
    ]


def test_prompt_tool_dicts_no_args_and_empty_list():
    assert prompt_tool_dicts([]) == []
    out = prompt_tool_dicts([_PT("run_command", "", {})])
    assert out[0]["params_str"] == ""
    assert out[0]["params_doc"] == "No parameters required"
    assert out[0]["description"] == ""


def test_prompt_tool_dicts_survives_bad_args():
    class Bad:
        name = "x"
        description = "d"

        @property
        def args(self):
            raise RuntimeError("schema build failed")

    out = prompt_tool_dicts([Bad()])
    assert out[0]["params_str"] == ""
    assert out[0]["name"] == "x"


def _settings(
    *,
    sandbox="native",
    shell_backend="none",
    python_backend="",
    filesystem_backend="",
    workspace_root="",
    **adv,
):
    defaults = dict(enable_filesystem_tools=False)
    defaults.update(adv)
    return SimpleNamespace(
        advanced_features=SimpleNamespace(**defaults),
        execution=SimpleNamespace(
            sandbox=sandbox,
            shell_backend=shell_backend,
            python_backend=python_backend,
            filesystem_backend=filesystem_backend,
            workspace_root=workspace_root,
        ),
    )


# ─── resolve_runtime_backends: the router's answer ──────────────────────────


def test_defaults_inject_nothing():
    b = resolve_runtime_backends(_settings(), {})
    assert b == RuntimeBackends(filesystem="none", shell="none")


def test_fs_only_uses_host_backend():
    b = resolve_runtime_backends(_settings(enable_filesystem_tools=True), {})
    assert b.filesystem == "host"
    assert b.shell == "none"


def test_configurable_override_enables_fs():
    b = resolve_runtime_backends(_settings(enable_filesystem_tools=False), {"enable_filesystem_tools": True})
    assert b.filesystem == "host"


def test_shell_native_when_enabled():
    b = resolve_runtime_backends(_settings(shell_backend="sandbox", sandbox="native"), {})
    assert b.shell == "native"


def test_shell_local_when_enabled():
    b = resolve_runtime_backends(_settings(shell_backend="sandbox", sandbox="local"), {})
    assert b.shell == "local"


def test_shell_opensandbox_needs_only_the_sandbox_setting():
    """execution.sandbox = "opensandbox" alone means OpenSandbox (no separate flag)."""
    b = resolve_runtime_backends(_settings(shell_backend="sandbox", sandbox="opensandbox"), {})
    assert b.shell == "opensandbox"


def test_e2b_sandbox_agrees_with_the_router():
    """sandbox = "e2b" used to give no shell here and an e2b shell in the router.

    There is no E2B shell executor, so both now say "none" (and the workspace
    stays on the host rather than in OpenSandbox).
    """
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import ExecutionRouter

    s = _settings(shell_backend="sandbox", enable_filesystem_tools=True, sandbox="e2b")
    plan = ExecutionRouter.resolve(s)
    b = resolve_runtime_backends(s, {})
    assert b == RuntimeBackends(filesystem="host", shell="none")
    assert (plan.filesystem_backend, plan.shell_backend) == (b.filesystem, b.shell)


@pytest.mark.parametrize("sandbox", ["native", "local", "opensandbox", "e2b", "execd"])
@pytest.mark.parametrize("shell", ["none", "sandbox", "local"])
@pytest.mark.parametrize("fs", [False, True])
def test_runtime_backends_always_match_the_router(monkeypatch, sandbox, shell, fs):
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import ExecutionRouter
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import connection

    monkeypatch.setattr(connection, "is_enabled", lambda: False)
    s = _settings(shell_backend=shell, enable_filesystem_tools=fs, sandbox=sandbox)
    plan = ExecutionRouter.resolve(s)
    b = resolve_runtime_backends(s, {})
    assert (b.filesystem, b.shell) == (plan.filesystem_backend, plan.shell_backend)
    # The agent's stored flag overrides the global one in both.
    off = resolve_runtime_backends(s, {"enable_filesystem_tools": False})
    assert (
        off.filesystem
        == ExecutionRouter.resolve(s, enable_filesystem_tools=False).filesystem_backend
        == "none"
    )


def test_explicit_filesystem_backend_picks_where_the_runtime_tools_run():
    """execution.filesystem_backend picks where; it never turns tools on for an agent whose flag is off."""
    on = _settings(filesystem_backend="sandbox_remote")
    assert resolve_runtime_backends(on, {"enable_filesystem_tools": True}).filesystem == "sandbox_remote"
    assert resolve_runtime_backends(on, {"enable_filesystem_tools": False}).filesystem == "none"
    assert resolve_runtime_backends(on, {}).filesystem == "none"  # global flag off
    globally_on = _settings(filesystem_backend="sandbox_remote", enable_filesystem_tools=True)
    assert resolve_runtime_backends(globally_on, {}).filesystem == "sandbox_remote"
    assert resolve_runtime_backends(globally_on, {"enable_filesystem_tools": False}).filesystem == "none"
    # "none" turns them off.
    off = _settings(filesystem_backend="none", enable_filesystem_tools=True)
    assert resolve_runtime_backends(off, {"enable_filesystem_tools": True}).filesystem == "none"
    assert resolve_runtime_backends(_settings(filesystem_backend=""), {}).filesystem == "none"


@pytest.mark.parametrize("sandbox", ["native", "local", "opensandbox", "execd"])
def test_shell_backend_sandbox_follows_execution_sandbox(sandbox):
    assert resolve_runtime_backends(_settings(shell_backend="sandbox", sandbox=sandbox), {}).shell == sandbox


def test_shell_backend_none_gives_no_shell_and_an_explicit_backend_wins():
    assert (
        resolve_runtime_backends(_settings(shell_backend="none", sandbox="opensandbox"), {}).shell == "none"
    )
    explicit = _settings(shell_backend="local", sandbox="opensandbox")
    assert resolve_runtime_backends(explicit, {}).shell == "local"


def test_fs_uses_sandbox_remote_only_with_opensandbox_shell():
    remote = resolve_runtime_backends(
        _settings(
            enable_filesystem_tools=True,
            shell_backend="sandbox",
            sandbox="opensandbox",
        ),
        {},
    )
    host = resolve_runtime_backends(
        _settings(enable_filesystem_tools=True, shell_backend="sandbox", sandbox="native"),
        {},
    )
    assert remote.filesystem == "sandbox_remote"
    assert host.filesystem == "host"


# ─── build_runtime_tools: orchestration only ────────────────────────────────


class _FakeTool:
    def __init__(self, name, coroutine=None, func=None):
        self.name = name
        self.coroutine = coroutine
        self.func = func


@pytest.fixture
def patch_packages(monkeypatch):
    created = {}

    def fake_create_fs(thread_id=None, *, backend=None):
        created["fs_thread_id"] = thread_id
        created["fs_backend"] = backend

        async def _rf():
            return "x"

        return [_FakeTool("read_file", coroutine=_rf), _FakeTool("write_file", func=lambda: None)]

    class FakeRemoteBackend:
        def __init__(self, thread_id=None):
            created["remote_thread_id"] = thread_id

    import cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem as fs_pkg

    monkeypatch.setattr(fs_pkg, "create_filesystem_tools", fake_create_fs)
    # The sandbox backend is now chosen in one place; this is that seam.
    monkeypatch.setattr(fs_factory, "sandbox_workspace_backend", FakeRemoteBackend)

    class FakeShellExecutor:
        def __init__(self, label):
            self.label = label

        def create_sandbox_tools(self, thread_id=None):
            created["shell_thread_id"] = thread_id
            created["shell_label"] = self.label

            def _rc():
                return "ran"

            return [_FakeTool("run_command", func=_rc)]

    from cuga.backend.cuga_graph.nodes.cuga_lite.executors import CodeExecutor

    monkeypatch.setattr(
        CodeExecutor, "_get_native_executor", classmethod(lambda cls: FakeShellExecutor("native"))
    )
    monkeypatch.setattr(
        CodeExecutor,
        "_get_local_sandbox_executor",
        classmethod(lambda cls: FakeShellExecutor("local")),
    )
    monkeypatch.setattr(
        CodeExecutor,
        "_get_opensandbox_executor",
        classmethod(lambda cls: FakeShellExecutor("opensandbox")),
    )
    return created


def test_none_none_produces_empty_bundle(patch_packages):
    bundle = build_runtime_tools(thread_id="t1", backends=RuntimeBackends("none", "none"))
    assert isinstance(bundle, ToolBundle)
    assert bundle.prompt_tools == []
    assert bundle.execution_callables == {}
    assert bundle.app_definitions == []


def test_an_unknown_shell_backend_is_not_routed_to_opensandbox(patch_packages):
    """Only "opensandbox" gets the OpenSandbox executor; anything else is an error."""
    with pytest.raises(ValueError, match="e2b"):
        build_runtime_tools(thread_id="t1", backends=RuntimeBackends("none", "e2b"))  # type: ignore[arg-type]
    assert "shell_label" not in patch_packages


def test_host_fs_orchestrates_create_filesystem_tools(patch_packages):
    bundle = build_runtime_tools(thread_id="t1", backends=RuntimeBackends("host", "none"))
    assert patch_packages["fs_backend"] is None  # host default
    assert {t.name for t in bundle.prompt_tools} == {"read_file", "write_file"}
    assert set(bundle.execution_callables) == {"read_file", "write_file"}
    assert [a.name for a in bundle.app_definitions] == ["filesystem"]


@pytest.mark.parametrize("choice", ["sandbox_remote", "sandbox_execd"])
def test_sandbox_fs_asks_the_factory_for_the_backend(patch_packages, choice):
    """Both sandbox-backed choices go through one factory, bound to the thread."""
    build_runtime_tools(thread_id="t9", backends=RuntimeBackends(choice, "none"))
    assert patch_packages["fs_backend"] is not None
    assert patch_packages["remote_thread_id"] == "t9"


def test_shell_native_uses_native_executor_only(patch_packages):
    bundle = build_runtime_tools(thread_id="t1", backends=RuntimeBackends("none", "native"))
    assert patch_packages["shell_label"] == "native"
    assert set(bundle.execution_callables) == {"run_command"}
    assert bundle.app_definitions == []  # shell-only: no filesystem app def


def test_callable_is_coroutine_or_func_and_skips_empty(patch_packages):
    bundle = build_runtime_tools(thread_id="t1", backends=RuntimeBackends("host", "none"))
    # write_file had only .func, read_file had .coroutine — both captured
    assert callable(bundle.execution_callables["read_file"])
    assert callable(bundle.execution_callables["write_file"])


def test_execution_callables_are_always_awaitable(patch_packages):
    bundle = build_runtime_tools(thread_id="t1", backends=RuntimeBackends("host", "native"))
    assert set(bundle.execution_callables) == {"read_file", "write_file", "run_command"}
    assert all(inspect.iscoroutinefunction(fn) for fn in bundle.execution_callables.values())
    assert asyncio.run(bundle.execution_callables["read_file"]()) == "x"
    assert asyncio.run(bundle.execution_callables["write_file"]()) is None
    assert asyncio.run(bundle.execution_callables["run_command"]()) == "ran"


# ─── Skills parity: prompt_tool_dicts on real StructuredTool (Supervisor) ────


def test_skill_tool_is_prompt_dict_compatible():
    """Real StructuredTool from create_skill_tools must survive prompt_tool_dicts
    and produce a load_skill dict with the correct keys for Supervisor's template.

    This is the integration seam the skills-parity wiring uses:
      create_skill_tools(registry) → prompt_tool_dicts(tools) → agent_tools_for_prompt
    """
    from cuga.backend.skills.registry import SkillEntry, SkillRegistry
    from cuga.backend.skills.tools import create_skill_tools

    entry = SkillEntry(name="demo", description="A demo skill.", body="# demo", source="test")
    registry = SkillRegistry([entry])
    skill_tools = create_skill_tools(registry)

    dicts = prompt_tool_dicts(skill_tools)

    assert len(dicts) == 1
    d = dicts[0]
    assert d["name"] == "load_skill"
    assert "name" in d["params_str"]
    assert d["description"] != ""


@pytest.mark.asyncio
async def test_skill_tool_func_is_awaitable_via_make_tool_awaitable():
    """Skill tools use .func (sync) — make_tool_awaitable must wrap it so
    Supervisor's execute_agent_tool can ``await load_skill(...)`` in code blocks."""
    from cuga.backend.skills.registry import SkillEntry, SkillRegistry
    from cuga.backend.skills.tools import create_skill_tools
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import make_tool_awaitable

    entry = SkillEntry(name="my_skill", description="Test.", body="instructions", source="t")
    registry = SkillRegistry([entry])
    skill_tools = create_skill_tools(registry)

    load_skill_tool = skill_tools[0]
    wrapped = make_tool_awaitable(load_skill_tool.func)

    result = await wrapped(name="my_skill")
    assert "instructions" in result


# ─── execd: the sandbox holds the workspace, so the tools must follow it ────


def test_shell_execd_when_enabled():
    b = resolve_runtime_backends(_settings(shell_backend="sandbox", sandbox="execd"), {})
    assert b.shell == "execd"


def test_execd_filesystem_is_sandbox_backed_without_the_shell_tool():
    """The coherence rule that motivates the whole execd wiring.

    Under execd the agent's Python already runs in the sandbox and writes to
    its workspace there. Host-backed files would mean generated code writes a
    file that ``read_file`` cannot find — and whether the shell tool happens to
    be enabled has nothing to do with where those files live.
    """
    b = resolve_runtime_backends(
        _settings(enable_filesystem_tools=True, shell_backend="none", sandbox="execd"), {}
    )
    assert b.filesystem == "sandbox_execd"
    assert b.shell == "none"


def test_opensandbox_filesystem_gating_is_unchanged():
    """Guard against the execd branch leaking into the opensandbox path."""
    b = resolve_runtime_backends(
        _settings(enable_filesystem_tools=True, shell_backend="none", sandbox="opensandbox"),
        {},
    )
    assert b.filesystem == "host"


def test_filesystem_execution_callables_carry_app_name_tag(patch_packages):
    """Filesystem callables must be tagged _cuga_app_name='filesystem'.

    E2BExecutor._serialize_tools reads this attribute to emit the correct
    call_api("filesystem", ...) stub.  Without it the fallback splits on "_"
    and guesses "write" / "read" / "list", producing HTTP 404s at runtime.
    """
    bundle = build_runtime_tools(thread_id="t1", backends=RuntimeBackends("host", "none"))
    for name in ("read_file", "write_file"):
        fn = bundle.execution_callables[name]
        assert getattr(fn, "_cuga_app_name", None) == "filesystem", (
            f"execution_callable '{name}' missing _cuga_app_name='filesystem'"
        )

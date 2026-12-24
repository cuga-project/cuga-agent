"""Each reader takes its value from settings, not env; old env names do nothing at runtime."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
import tomllib
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi import FastAPI
from langchain_core.prompts import PromptTemplate

import cuga.config as config
from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph
from cuga.backend.cuga_graph.nodes.chat.chat_agent import chat_agent
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import paths
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.local import local_sandbox_executor as sandbox
from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt
from cuga.backend.cuga_graph.policy import configurable
from cuga.backend.knowledge import mcp_server
from cuga.backend.llm import context_window
from cuga.backend.llm.models import LLMManager, get_current_llm_override, set_current_llm_override
from cuga.backend.secrets import seed
from cuga.backend.server import main, run_routes
from cuga.backend.server.demo_setup_utils.registry_tools import custom_registry_tools
from cuga.backend.server.manage_routes import apply
from cuga.backend.utils.settings_flags import as_flag
from cuga.cli import knowledge_cmds
from cuga.cli import main as cli
from cuga.config import settings
from cuga.configurations import instructions_manager, run_policies
from cuga.demo_tools.docs_mcp import docs_mcp_server
from cuga.supervisor_utils.roster_seed import roster_path, seed_roster

pytestmark = pytest.mark.unit

ROLE = {"platform": "openai", "model_name": "file-model", "max_tokens": 100, "temperature": 0.1}
PUBLISHED = {"provider": "openai", "model": "published-model", "temperature": 0.42, "disable_ssl": True}
TEMPLATE = PromptTemplate.from_template("[{{ special_instructions }}]", template_format="jinja2")


class Stop(BaseException):
    """Ends the code under test at a chosen point; no ``except Exception`` catches it."""


def put(mp, **sections):
    for section, values in sections.items():
        for key, value in values.items():
            mp.setitem(getattr(settings, section), key, value)


def role_model() -> dict:
    return LLMManager().get_model(dict(ROLE)).settings


@pytest.fixture
def llm(monkeypatch):
    mgr = LLMManager()
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)
    put(monkeypatch, llm={"model_name": "", "reasoning_effort": ""}, connections={"disable_ssl": None})
    put(monkeypatch, secrets={"force_env": False, "mode": "local"})
    # The main loop's platform comes from the model file in local mode; pin it to ROLE's platform
    # so the tests don't depend on DYNACONF_LLM__MODEL_FILE (CI loads settings.watsonx.toml).
    monkeypatch.setitem(settings.agent.code.model, "platform", ROLE["platform"])
    monkeypatch.delenv("OPENAI_SSL_VERIFY", raising=False)
    yield mgr
    mgr._models.clear()
    set_current_llm_override(None)


@pytest.fixture
def created(llm, monkeypatch):
    calls: list[dict] = []  # resolved settings of every LLM the manager creates

    def create(self, model_settings):
        resolved = dict(getattr(model_settings, "to_dict", lambda: model_settings)())
        resolved["model"] = self._get_model_name(model_settings, model_settings.get("platform"))
        calls.append(resolved)
        return MagicMock(settings=resolved, model_name=resolved["model"], model_kwargs=None)

    monkeypatch.setattr(LLMManager, "_create_llm_instance", create)
    return calls


@pytest.mark.parametrize(
    ("model_settings", "platform", "setting", "expected"),
    [
        ({**ROLE, "model": "agent-model"}, "openai", "settings-model", "agent-model"),
        (ROLE, "openai", "settings-model", "settings-model"),
        (ROLE, "openai", "", "file-model"),
        ({}, "groq", "", "openai/gpt-oss-20b"),
        ({}, "rits", "", None),
    ],
)
def test_model_name_precedence(llm, monkeypatch, model_settings, platform, setting, expected):
    monkeypatch.setenv("MODEL_NAME", "env-model")
    put(monkeypatch, llm={"model_name": setting})
    if expected is None:
        with pytest.raises(ValueError, match="llm.model_name"):
            llm._get_model_name(model_settings, platform)
    else:
        assert llm._get_model_name(model_settings, platform) == expected


@pytest.mark.parametrize("effort", ["high", ""])
def test_reasoning_effort_reaches_the_rits_client(llm, monkeypatch, effort):
    monkeypatch.setenv("REASONING_EFFORT", "low")
    put(monkeypatch, llm={"reasoning_effort": effort})
    with patch("cuga.backend.llm.models._get_reasoning_chat_openai") as factory:
        llm._create_llm_instance({"platform": "rits", "model_name": "m", "max_tokens": 1, "url": "http://r"})
    assert factory.return_value.call_args.kwargs.get("reasoning_effort") == (effort or None)


@pytest.mark.parametrize(
    ("model_settings", "disable", "bundle", "openai_verify", "expected"),
    [
        ({}, None, None, None, True),
        *[({}, value, None, None, False) for value in ("true", "TRUE", "1", "yes", " Yes ", True)],
        *[({}, value, None, None, True) for value in ("false", "0", "no", "", "off")],
        ({"ssl_ca_bundle": "/m.pem"}, "true", "/c.pem", None, False),
        ({"disable_ssl": True}, None, "/c.pem", None, False),
        ({"disable_ssl": "false"}, None, None, None, True),
        ({"disable_ssl": False}, "true", None, None, False),
        ({}, None, " /c.pem ", None, "/c.pem"),
        ({"ssl_ca_bundle": "/m.pem"}, None, "/c.pem", None, "/m.pem"),
        ({"ssl_ca_bundle": "  "}, None, "/c.pem", None, "/c.pem"),
        ({}, None, "/c.pem", "false", False),
        ({}, None, "vault://cuga/ca#path", None, "/stored-ca.pem"),  # store references resolve at use
        ({}, "db://tls-off", "/c.pem", None, False),
        ({"ssl_ca_bundle": "aws://cuga/ca"}, None, "/c.pem", None, "/stored-model-ca.pem"),
        ({}, None, "vault://missing", None, True),
    ],
)
def test_tls_verify_order(monkeypatch, model_settings, disable, bundle, openai_verify, expected):
    stored = {
        "vault://cuga/ca#path": "/stored-ca.pem",
        "db://tls-off": "true",
        "aws://cuga/ca": "/stored-model-ca.pem",
    }
    monkeypatch.setattr("cuga.backend.secrets.secret_resolver.resolve_secret", stored.get)
    monkeypatch.setenv("OPENAI_SSL_VERIFY", openai_verify or "true")
    connections = NS(disable_ssl=disable, ssl_ca_bundle=bundle)
    assert context_window.resolve_ssl_verify(model_settings, connections) == expected


def test_tls_verify_reads_the_store_only_for_values_it_needs(monkeypatch):
    looked_up: list[str] = []
    monkeypatch.setattr(
        "cuga.backend.secrets.secret_resolver.resolve_secret", lambda ref: looked_up.append(ref)
    )
    monkeypatch.setenv("OPENAI_SSL_VERIFY", "true")
    connections = NS(disable_ssl=None, ssl_ca_bundle="vault://cuga/ca#path")
    assert context_window.resolve_ssl_verify({"disable_ssl": True}, connections) is False
    assert context_window.resolve_ssl_verify({"ssl_ca_bundle": "/m.pem"}, connections) == "/m.pem"
    monkeypatch.setenv("OPENAI_SSL_VERIFY", "false")
    assert context_window.resolve_ssl_verify({}, connections) is False
    assert looked_up == []


def test_a_run_override_disabling_tls_reaches_the_http_clients(llm):
    set_current_llm_override({"disable_ssl": True})
    with (
        patch("cuga.backend.llm.models._get_reasoning_chat_openai"),
        patch("httpx.Client") as client,
        patch("httpx.AsyncClient") as async_client,
        patch.object(LLMManager, "_get_auth_headers", return_value={"Authorization": "Bearer x"}),
        patch.object(LLMManager, "_configure_context_window"),
    ):
        llm.get_model({"platform": "openai", "model": "gpt-4o-mini", "max_tokens": 100, "temperature": 0.1})
    client.assert_called_once_with(verify=False)
    async_client.assert_called_once_with(verify=False)


@pytest.mark.parametrize("entry", ["published", "patch", "draft"])
@pytest.mark.parametrize(("force_env", "ambient"), [(False, "ambient"), (True, "ambient"), (False, None)])
async def test_applying_an_llm_config_never_touches_env(llm, monkeypatch, entry, force_env, ambient):
    names = ("MODEL_NAME", "MODEL_TEMPERATURE", "CUGA_DISABLE_SSL")
    put(monkeypatch, secrets={"force_env": force_env})
    monkeypatch.delenv("CUGA_INTERNAL_MANAGER_MODE", raising=False)
    for name in names:
        monkeypatch.setenv(name, ambient) if ambient else monkeypatch.delenv(name, raising=False)
    apply_sync = apply.apply_llm_to_state if entry == "patch" else apply.apply_llm_to_draft_state
    for llm_config in (PUBLISHED, {"provider": "openai"}):
        state = NS(agent=None, policy_system=None, current_llm="old")
        with patch("cuga.backend.llm.models.create_llm_from_config", return_value="new-llm"):
            if entry == "published":
                await apply.apply_published_config(state, {"llm": llm_config})
            else:
                apply_sync(state, llm_config)
        assert {n: os.environ.get(n) for n in names} == dict.fromkeys(names, ambient)


async def test_published_config_reaches_llm_creation_and_each_run(created):
    assert apply.llm_override_for_run(PUBLISHED) == {
        "model": "published-model",
        "disable_ssl": True,
        "provider": "openai",
    }
    assert apply.llm_override_for_run({"model": "  ", "disable_ssl": False}) is None
    assert apply.llm_override_for_run(None) is None
    await apply.apply_published_config(NS(agent=None, policy_system=None), {"llm": PUBLISHED})
    assert created[-1]["model"] == "published-model" and created[-1]["temperature"] == 0.42
    assert created[-1]["disable_ssl"] is True
    draft = NS(agent=None, policy_system=None)  # startup applies the draft after the published config
    await apply.apply_published_config(draft, {"llm": {"provider": "openai", "model": "draft-model"}})
    apply.apply_llm_to_draft_state(draft, {"provider": "openai", "model": "draft-model-2"})
    assert role_model()["model"] == "file-model"
    apply.apply_run_llm_override(NS(llm_config=PUBLISHED))  # what event_stream does for the run's agent
    role = role_model()
    assert role["model"] == "published-model" and role["disable_ssl"] is True and role["temperature"] == 0.1
    apply.apply_run_llm_override(NS(llm_config=None))
    assert get_current_llm_override() is None


async def test_event_stream_runs_with_the_run_agents_model(created, monkeypatch):
    def agent_loop(**kwargs):  # the run's roles are built inside the loop
        raise Stop(role_model()["model"])

    monkeypatch.setattr("cuga.backend.cuga_graph.utils.agent_loop.AgentLoop", agent_loop)
    for name in ("_assert_run_thread_access", "_rehydrate_citation_ledger", "_dispatch_slash_for_stream"):
        monkeypatch.setattr(main, name, AsyncMock(return_value=None))
    graph = Mock(aget_state=AsyncMock(return_value=NS(values={}, next=())))
    run_agent = NS(graph=graph, policy_system=None, llm_config={"model": "run-agent-model"})
    set_current_llm_override({"model": "draft-model"})
    with pytest.raises(Stop, match="^run-agent-model$"):
        async for _ in main.event_stream("hi", api_mode=True, agent=run_agent):
            pass


async def test_force_env_keeps_the_environment_model(created, monkeypatch):
    put(monkeypatch, secrets={"force_env": True}, llm={"model_name": "deployment-model"})
    state = NS(agent=None, policy_system=None, current_llm="old")
    await apply.apply_published_config(state, {"llm": PUBLISHED})
    apply.apply_llm_to_state(state, PUBLISHED)
    assert state.current_llm is None
    assert apply.apply_run_llm_override(NS(llm_config={"model": "agent-model"})) is None
    assert role_model()["model"] == "deployment-model"


def test_a_role_on_another_platform_keeps_its_model_and_tls(created, monkeypatch):
    def role_for(llm_config: dict) -> dict:
        set_current_llm_override(apply.llm_override_for_run(llm_config))
        return role_model()  # ROLE is an openai role

    # Local mode: the main loop runs on the model file's platform, whatever provider was saved.
    put(monkeypatch, agent={"code": {"model": {"platform": "groq"}}})
    role = role_for({"provider": "openai", "model": "published-model", "disable_ssl": True})
    assert role["model"] == "file-model" and not role.get("disable_ssl")
    put(monkeypatch, agent={"code": {"model": {"platform": "OpenAI"}}})
    assert role_for({"provider": "groq", "model": "published-model"})["model"] == "published-model"
    # Other modes: the saved provider is what the main loop uses.
    put(monkeypatch, secrets={"mode": "vault"})
    role = role_for({"provider": "groq", "model": "groq-model", "disable_ssl": True})
    assert role["model"] == "file-model" and not role.get("disable_ssl")
    role = role_for({"provider": "openai", "model": "same-provider", "disable_ssl": True})
    assert role["model"] == "same-provider" and role["disable_ssl"] is True
    # The agent's own endpoint is not copied to the roles, so its model is not either.
    assert (
        apply.llm_override_for_run({"provider": "openai", "model": "m", "base_url": "https://gw/v1"}) is None
    )


async def test_concurrent_runs_keep_their_own_models(created):
    first, second = asyncio.Event(), asyncio.Event()

    async def run(model, mine, other):
        set_current_llm_override(apply.llm_override_for_run({"model": model}))
        mine.set()
        await other.wait()
        return role_model()["model"]

    assert await asyncio.gather(run("a", first, second), run("b", second, first)) == ["a", "b"]


async def test_session_model_endpoint_sets_the_setting_not_env(llm, cfg):
    body = {"provider": "openai", "model": "session-model", "temperature": 0.3}
    await main.save_model_config(NS(json=AsyncMock(return_value=body)), current_user=None)
    assert settings.llm.model_name == "session-model"
    assert "MODEL_NAME" not in os.environ and "MODEL_TEMPERATURE" not in os.environ


async def test_graph_roles_get_the_agents_model_and_the_outer_override_is_restored(created, monkeypatch):
    # The graph roles come from the loaded model file; the main loop runs on the same platform.
    platform = settings.agent.planner.model.platform
    monkeypatch.setitem(settings.agent.code.model, "platform", platform)
    CugaEntryGraph(None, supervisor_enabled=False)
    assert created and "published-model" not in {c["model"] for c in created}
    created.clear()
    CugaEntryGraph(None, llm_config={"model": "published-model"}, supervisor_enabled=False)
    assert created and {c["model"] for c in created} == {"published-model"}
    assert get_current_llm_override() is None
    seen = []
    add_nodes = AsyncMock(side_effect=lambda graph: seen.append(get_current_llm_override()))
    monkeypatch.setattr(CugaEntryGraph, "add_nodes", add_nodes)
    monkeypatch.setattr(CugaEntryGraph, "add_edges", lambda self, graph: None)
    monkeypatch.setattr("langgraph.graph.StateGraph.compile", lambda self, **kwargs: object())
    graph = CugaEntryGraph(None, llm_config={"model": "draft-model"}, supervisor_enabled=False)
    set_current_llm_override(outer := {"model": "outer-run-model"})
    await graph.build_graph()
    assert seen == [{"model": "draft-model", "provider": platform}] and get_current_llm_override() is outer


def test_cuga_folder_reaches_the_skill_registry_and_the_executor(monkeypatch):
    seen: list = []
    put(monkeypatch, policy={"cuga_folder": "/tmp/cuga-folder"})
    for target in ("cuga.backend.skills.discover_skills", "cuga.backend.skills.loader.discover_skills"):
        monkeypatch.setattr(target, lambda folder=None: seen.append(folder) or [])
    monkeypatch.setattr(main, "_skills_effective_enabled", lambda: True)
    main._build_slash_skill_registry()
    executor = sandbox.LocalSandboxExecutor.__new__(sandbox.LocalSandboxExecutor)
    executor._copy_skills_to_workspace("t", skills_enabled=True)
    executor._copy_skills_to_workspace("t", cuga_folder="/explicit", skills_enabled=True)
    assert seen == ["/tmp/cuga-folder", "/tmp/cuga-folder", "/explicit"]


async def test_embedding_settings_reach_both_policy_storages(monkeypatch):
    embedding = {
        "provider": "openai",
        "model": "m-1",
        "api_key": "key-1",  # pragma: allowlist secret
        "base_url": "https://emb.example",
    }
    for key, value in embedding.items():
        monkeypatch.setitem(settings.storage.embedding, key, value)
    starts = {"configurable": lambda: configurable.create_agent_policy_system("a")}
    starts["storage"] = main._initialize_default_draft_policy_system
    for target, start in starts.items():
        storage = Mock(side_effect=Stop)
        monkeypatch.setattr(f"cuga.backend.cuga_graph.policy.{target}.PolicyStorage", storage)
        with pytest.raises(Stop):
            await start()
        assert {k: storage.call_args.kwargs[f"embedding_{k}"] for k in embedding} == embedding, target


def test_internal_token_does_not_publish_the_backend_url(cfg, monkeypatch):
    cfg.mp.setenv("PORT", "8123")
    put(monkeypatch, auth={"require_https": True}, service_urls={"backend_url": None})
    state = NS(internal_token=None)
    main._mint_internal_token(state)
    token_file = os.environ["CUGA_INTERNAL_TOKEN_FILE"]
    assert "CUGA_BACKEND_URL" not in os.environ and open(token_file).read() == state.internal_token
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert mcp_server._backend_url() == "https://localhost:8123"


def test_readiness_checks_call_the_host_the_servers_bind(cfg, monkeypatch):
    probed: list[tuple[int, str]] = []
    cfg.mp.setattr(cli, "_exported_host", None)
    monkeypatch.setattr(cli, "wait_for_server", lambda port, name, host, **_: probed.append((port, host)))
    manager = cli._make_app_manager()
    registry, demo = int(settings.server_ports.registry), cli._demo_port()
    for host, expected in (("127.0.0.2", "127.0.0.2"), ("0.0.0.0", "127.0.0.1"), ("::1", "[::1]")):
        cli._export_bind_host(host)
        probed.clear()
        for port in (registry, demo, 8999):
            manager._wait_http(port, "server")
        assert probed == [(registry, expected), (demo, expected), (8999, "127.0.0.1")], host


def test_cli_hands_host_to_children_and_reads_the_sandbox_domain(cfg, monkeypatch):
    cfg.mp.setattr(cli, "_exported_host", None)
    cli._export_bind_host("10.1.2.3")
    assert os.environ["DYNACONF_SERVER__HOST"] == "10.1.2.3" and "CUGA_HOST" not in os.environ
    put(monkeypatch, skills={"opensandbox_domain": None})
    assert cli._opensandbox_host_port() == ("localhost", 8080)
    put(monkeypatch, skills={"opensandbox_domain": "sandbox.example:9000"})
    assert cli._opensandbox_host_port() == ("sandbox.example", 9000)
    stored = {"db://sandbox-address": "stored.example:9100"}
    monkeypatch.setattr("cuga.backend.secrets.secret_resolver.resolve_secret", stored.get)
    put(monkeypatch, skills={"opensandbox_domain": "db://sandbox-address"})
    assert cli._opensandbox_host_port() == ("stored.example", 9100)
    put(monkeypatch, skills={"opensandbox_domain": "db://missing"})
    assert cli._opensandbox_host_port() == ("localhost", 8080)
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.opensandbox import opensandbox_executor as sandbox

    # Stub the SDK module: other tests replace it with a mock, and it is an optional extra.
    monkeypatch.setitem(
        sys.modules, "opensandbox.config", NS(ConnectionConfig=lambda domain: NS(domain=domain))
    )
    monkeypatch.setattr(sandbox, "_cfg", lambda: NS(opensandbox_domain="db://sandbox-address"))
    config = asyncio.run(sandbox.OpenSandboxExecutor._get_connection_config(None))
    assert config.domain == "stored.example:9100"


@pytest.mark.parametrize(
    ("backend_url", "require_https", "port", "expected"),
    [
        ("https://backend.example:9443/", False, None, "https://backend.example:9443"),
        (None, False, None, "http://localhost:7860"),
        (None, True, "8080", "https://localhost:8080"),
        ("CUGA_BACKEND_URL", False, None, "http://localhost:7860"),  # the registry's unresolved value
        ("db://cuga-url", False, None, "https://stored.example"),  # a store reference resolves at use
        ("vault://missing", False, None, "http://localhost:7860"),  # not found: the default
    ],
)
def test_knowledge_backend_url(cfg, monkeypatch, backend_url, require_https, port, expected):
    stored = {"db://cuga-url": "https://stored.example/"}
    monkeypatch.setattr("cuga.backend.secrets.secret_resolver.resolve_secret", stored.get)
    put(monkeypatch, auth={"require_https": require_https}, service_urls={"backend_url": backend_url})
    if port:
        cfg.mp.setenv("PORT", port)
    assert mcp_server._backend_url() == expected


def test_knowledge_mcp_entry_point(monkeypatch):
    put(monkeypatch, knowledge={"mcp": {"transport": "http", "port": 9300}})
    calls: list[tuple] = []
    monkeypatch.setattr(mcp_server, "run_http", lambda host, port: calls.append(("http", host, port)))
    monkeypatch.setattr(mcp_server.mcp, "run", lambda transport: calls.append((transport,)))
    for argv in ([], ["--transport", "http"], ["--transport", "http", "--port", "9001"]):
        mcp_server.main(argv)
    assert calls == [("stdio",), ("http", "127.0.0.1", 9300), ("http", "127.0.0.1", 9001)]
    put(monkeypatch, knowledge={"mcp": {}})
    assert mcp_server._parse_args([]).port == 8113


@pytest.mark.parametrize(
    ("api_base", "host", "port", "expected"),
    [
        (None, "127.0.0.1", 7860, "http://127.0.0.1:7860"),
        ("https://cuga.example:8443/", "10.0.0.5", 9999, "https://cuga.example:8443"),
        (None, "10.0.0.5", 7999, "http://10.0.0.5:7999"),
        *[(None, host, 7860, "http://127.0.0.1:7860") for host in ("0.0.0.0", "::", "[::]", "", None)],
        *[(None, host, 7860, "http://[::1]:7860") for host in ("::1", "[::1]")],
        ("db://cuga-api", "10.0.0.5", 7860, "https://stored.example"),
    ],
)
def test_knowledge_cli_server_address(monkeypatch, api_base, host, port, expected):
    stored = {"db://cuga-api": "https://stored.example/"}
    monkeypatch.setattr("cuga.backend.secrets.secret_resolver.resolve_secret", stored.get)
    put(monkeypatch, service_urls={"api_base": api_base}, server={"host": host}, server_ports={"demo": port})
    assert knowledge_cmds._cuga_server_base_url() == expected


def test_policies_go_to_a_file_per_run_and_env_carries_only_its_path(cfg, tmp_path):
    cfg.mp.setattr(config, "DBS_DIR", str(tmp_path / "dbs"))
    path = cli._write_workspace_policies(str(tmp_path / "ws"), include_email=True)
    assert os.environ[run_policies.POLICIES_FILE_ENV] == path and path.startswith(str(tmp_path / "dbs"))
    assert open(path).read() == cli._build_workspace_policies(str(tmp_path / "ws"), include_email=True)
    assert not any("## Plan" in value for value in os.environ.values())
    first = run_policies.write_run_policies("first run", os.path.dirname(path))  # same folder, new file
    assert first != path and os.path.basename(first).startswith(f"run_policies_{os.getpid()}_")
    assert run_policies.read_run_policies() == "first run"
    cfg.mp.setenv(run_policies.POLICIES_FILE_ENV, str(tmp_path / "gone.md"))
    assert run_policies.read_run_policies() == ""


def test_server_startup_loads_the_run_policies_file(cfg, tmp_path):
    for lifespan in (main._app_lifespan, main.lifespan):
        assert isinstance(lifespan(FastAPI()), AbstractAsyncContextManager), lifespan
    run_policies.write_run_policies("## Plan\nfrom the run file", str(tmp_path))
    received = Mock(side_effect=Stop)
    manager = instructions_manager.InstructionsManager
    cfg.mp.setattr(manager, "set_instructions_from_one_file", lambda self, text=None: received(text))
    cfg.mp.setattr(seed, "seed_secrets_from_env", AsyncMock(return_value=None))

    async def start():
        async with main._app_lifespan(FastAPI()):
            pass

    with pytest.raises(Stop):
        asyncio.run(start())
    received.assert_called_once_with("## Plan\nfrom the run file")


def test_prompt_uses_the_run_policies_and_ignores_the_removed_env_vars(cfg, tmp_path):
    received = Mock()
    manager = instructions_manager.InstructionsManager
    cfg.mp.setattr(manager, "set_instructions_from_one_file", lambda self, text=None: received(text))
    cfg.mp.setenv("CUGA_POLICIES_CONTENT", "## Plan\nfrom env")
    cfg.mp.setenv("CUGA_LOAD_POLICIES", "true")
    main._load_run_policies()
    received.assert_not_called()

    def prompt(special=""):
        return create_mcp_prompt([], prompt_template=TEMPLATE, special_instructions=special)

    assert prompt() == "[]"
    run_policies.write_run_policies("Write files only in /ws", str(tmp_path))
    assert (prompt(), prompt("mine")) == ("[Write files only in /ws]", "[mine]")


@pytest.mark.parametrize(
    ("env", "supervisor", "roster"),  # supervisor None: the packaged supervisor.config_path
    [
        ({}, None, ""),
        ({"DYNACONF_SUPERVISOR__CONFIG_PATH": "/sup.yaml"}, "/sup.yaml", ""),  # supervisor mode is no roster
        ({"DYNACONF_SUPERVISOR__ROSTER_PATH": "/r.yaml"}, None, "/r.yaml"),
    ],
)
async def test_roster_path_and_supervisor_config_path_stay_apart(cfg, env, supervisor, roster):
    packaged = tomllib.loads(open(os.path.join(config.PACKAGE_ROOT, "settings.toml")).read())["supervisor"]
    cfg.mp.delenv("MCP_SERVERS_FILE", raising=False)
    cfg.load(**env)
    assert settings.supervisor.config_path == (supervisor or packaged["config_path"])
    readers = (roster_path(), run_routes._supervisor_roster_path(), custom_registry_tools())
    assert readers == (roster, roster, [] if roster else None)
    assert roster or await seed_roster() == (0, {})


def test_thread_workspace_seed_reads_the_internal_name(monkeypatch):
    monkeypatch.setenv("CUGA_INTERNAL_THREAD_WORKSPACE_SEED", "crm, ci")
    assert paths._seed_modes() == frozenset({"crm", "ci"})


def test_switch_values():
    assert {as_flag(v, False) for v in (True, 1, "TRUE", " Yes ", "true # on")} == {True}
    assert {as_flag(v, True) for v in (False, 0, "off", "NO")} == {False}
    assert [as_flag(v, d) for v in ("maybe", 2, None) for d in (True, False)] == [True, False] * 3


@pytest.mark.parametrize(("value", "branch"), [(True, "legacy"), (False, "mcp")])
async def test_chat_agent_reads_use_legacy_execution_from_settings(monkeypatch, value, branch):
    monkeypatch.setenv("USE_LEGACY_EXECUTION", str(not value).lower())
    put(monkeypatch, advanced_features={"use_legacy_execution": value})
    monkeypatch.setattr(chat_agent, "check_sse_availability", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_agent, "llm_manager", Mock(get_model=Mock(side_effect=Stop("legacy"))))
    monkeypatch.setattr(chat_agent, "MCPAdapter", Mock(side_effect=Stop("mcp")))
    with pytest.raises(Stop, match=branch):
        await chat_agent.ChatAgent().setup()


@pytest.fixture
def instructions(tmp_path, monkeypatch):
    for name, text in {"default": "default answer", "concise": "Be concise."}.items():
        (tmp_path / "configurations" / "instructions" / name).mkdir(parents=True)
        (tmp_path / "configurations" / "instructions" / name / "answer.md").write_text(f"\n{text}\n")
    monkeypatch.setattr(instructions_manager, "root_dir", tmp_path)
    manager = instructions_manager.InstructionsManager()
    monkeypatch.setattr(manager, "_in_memory_cache", {})
    return manager


def test_instructions_come_from_final_answer_settings(instructions, monkeypatch):
    assert instructions.get_instructions("answer") == "default answer"
    assert instructions.get_instructions("plan") == ""
    assert instructions.get_all_instruction_keys() == ["plan", "answer"]
    put(monkeypatch, final_answer={"instruction_set": "concise"})
    assert instructions.get_instructions("FinalAnswerAgent") == "Be concise."
    instructions.set_instructions_from_one_file("## Answer\nOverride answer.")
    assert instructions.get_instructions("answer") == "Override answer."
    instructions.set_instructions_from_one_file(None)
    assert instructions.get_instructions("answer") == "Be concise."
    assert instructions.add_key_mapping("alias", "answer") and instructions.remove_key_mapping("alias")
    assert not instructions.add_key_mapping("bad", "missing") and not instructions.remove_key_mapping("alias")


@pytest.mark.parametrize("where", ["instruction_set=../../..", "path=..", "path={up}", "path=../{sib}"])
def test_outside_instruction_paths_are_rejected(instructions, monkeypatch, tmp_path, logged, where):
    sibling = f"{tmp_path.name}_evil"
    for folder in (tmp_path.parent, tmp_path.parent / "default", tmp_path.parent / sibling / "default"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "answer.md").write_text("outside")
    where = where.replace("path=", "instructions_base_path=").format(up=tmp_path.parent, sib=sibling)
    key, value = where.split("=", 1)
    put(monkeypatch, final_answer={key: value})
    assert instructions.get_instructions("answer") == ""
    assert any("outside config directory" in m for m in logged)


@pytest.fixture
def docs(monkeypatch):
    monkeypatch.setattr(docs_mcp_server, "LARGE_PAGE_CHARS", docs_mcp_server.DEFAULT_LARGE_PAGE_CHARS)
    monkeypatch.setattr(docs_mcp_server, "TIMEOUT_S", docs_mcp_server.DEFAULT_TIMEOUT_S)
    return docs_mcp_server


def test_docs_server_arguments(docs):
    assert (docs.LARGE_PAGE_CHARS, docs.TIMEOUT_S) == (100_000, 15)
    for argv, expected in (([], (100_000, 15)), (["--large-page-chars", "50", "--timeout", "30"], (50, 30))):
        args = docs.parse_args(argv)
        docs.configure(large_page_chars=args.large_page_chars, timeout=args.timeout)
        assert (docs.LARGE_PAGE_CHARS, docs.TIMEOUT_S) == expected
    for bad in ("0", "-3", "abc"):
        with pytest.raises(SystemExit):
            docs.parse_args(["--timeout", bad])
    result = subprocess.run([sys.executable, docs.__file__, "--help"], capture_output=True, text=True)
    assert result.returncode == 0 and "--large-page-chars" in result.stdout, result.stderr

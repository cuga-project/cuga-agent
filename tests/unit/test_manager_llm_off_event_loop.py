"""The manager builds a model off the event loop, so a slow provider does not stop other requests."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from cryptography.fernet import Fernet

from cuga.backend.llm import models
from cuga.backend.llm.model_build import model_build_workers, run_model_build
from cuga.backend.server.manage_routes import apply, draft_routes
from cuga.backend.storage import secrets_store
from cuga.backend.storage.relational.local import LocalRelationalStore
from cuga.config import settings

pytestmark = pytest.mark.unit

SLOW_BUILD_S = 0.3


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _slow_build(calls: list):
    def build(llm_cfg):
        calls.append(_on_event_loop())
        time.sleep(SLOW_BUILD_S)  # a provider client that blocks on a network call while it is built
        return SimpleNamespace(model=llm_cfg.get("model"))

    return build


async def _ticks_while(coro) -> int:
    """How often another task ran on the event loop while *coro* was running."""
    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        await coro
    finally:
        done.set()
        await task
    return ticks


@pytest.mark.asyncio
async def test_patch_draft_llm_does_not_block_the_event_loop(monkeypatch):
    calls: list = []
    llm = {"provider": "openai", "model": "draft-model"}
    monkeypatch.setattr("cuga.backend.llm.models.create_llm_from_config", _slow_build(calls))
    monkeypatch.setattr("cuga.backend.server.agent_registry.is_agent_registry_enabled", lambda: False)
    monkeypatch.setattr("cuga.backend.server.config_store.load_draft", AsyncMock(return_value={"llm": llm}))
    monkeypatch.setattr(draft_routes, "save_draft_section_unlocked", AsyncMock(return_value={"llm": llm}))
    draft_agent = SimpleNamespace(llm_config=None)
    state = SimpleNamespace(current_llm=None, agent=draft_agent)
    request = SimpleNamespace(
        json=AsyncMock(return_value={"llm": llm}),
        app=SimpleNamespace(state=SimpleNamespace(draft_app_state=state)),
    )

    ticks = await _ticks_while(draft_routes.patch_draft_llm(request, agent_id=None))

    assert calls == [False]
    assert ticks >= 3
    assert state.current_llm.model == "draft-model"
    assert draft_agent.llm_config == llm


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older_route", "newer_route"), [("llm", "llm"), ("full", "llm"), ("tools", "llm"), ("full", "full")]
)
async def test_slower_draft_build_cannot_replace_a_newer_model(older_route, newer_route, monkeypatch):
    from cuga.backend.server import agent_registry, config_store, main

    old_config = {"model": "older"}
    new_config = {"model": "newer"}
    saved = {"llm": old_config}

    async def save_draft(config, agent_id):
        saved.clear()
        saved.update(config)

    monkeypatch.setattr(config_store, "load_draft", AsyncMock(side_effect=lambda agent_id: dict(saved)))
    monkeypatch.setattr(config_store, "save_draft", save_draft)
    monkeypatch.setattr(agent_registry, "is_agent_registry_enabled", lambda: False)
    monkeypatch.setattr(agent_registry, "supervisor_graph_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "warm_shortlister_catalogue", AsyncMock())
    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"}))
    monkeypatch.setattr(draft_routes.httpx, "AsyncClient", lambda: async_client(transport=transport))

    loop = asyncio.get_running_loop()
    older_started = asyncio.Event()
    release_older = threading.Event()

    def build(config):
        if config["model"] == "older":
            loop.call_soon_threadsafe(older_started.set)
            if not release_older.wait(5):
                raise TimeoutError("older test build was not released")
        return SimpleNamespace(model=config["model"])

    monkeypatch.setattr(models, "create_llm_from_config", build)
    agent = SimpleNamespace(llm_config=None, build_graph=AsyncMock())
    state = SimpleNamespace(agent=agent, current_llm=None)

    def request(data):
        return SimpleNamespace(
            json=AsyncMock(return_value=data),
            app=SimpleNamespace(state=SimpleNamespace(draft_app_state=state)),
        )

    async def save(route, config, tool):
        if route == "llm":
            return await draft_routes.patch_draft_llm(request({"llm": config}))
        tools = [{"name": "crm", "include": [tool]}]
        if route == "full":
            return await draft_routes.save_manage_config_draft(
                request({"config": {"llm": config, "tools": tools}})
            )
        return await draft_routes.patch_draft_tools(request({"tools": tools}))

    async with model_build_workers():
        older = asyncio.create_task(save(older_route, old_config, "older_tool"))
        try:
            await asyncio.wait_for(older_started.wait(), 3)
            response = await asyncio.wait_for(save(newer_route, new_config, "newer_tool"), 3)
            assert response.status_code == 200
        finally:
            release_older.set()
            assert (await older).status_code == 200

    assert saved["llm"] == agent.llm_config == new_config
    assert state.current_llm.model == "newer"
    assert agent.build_graph.await_count == sum(route != "llm" for route in (older_route, newer_route))
    if newer_route == "full":
        assert state.tools_include_by_app == {"crm": ["newer_tool"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during", ["commit", "build"])
async def test_cancelled_draft_patch_still_installs_saved_model(cancel_during, monkeypatch):
    llm = {"model": "saved-model"}
    saved = {}
    monkeypatch.setattr("cuga.backend.server.agent_registry.is_agent_registry_enabled", lambda: False)
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_draft", AsyncMock(side_effect=lambda agent_id: dict(saved))
    )
    started = asyncio.Event()
    release_commit = asyncio.Event()
    release_build = threading.Event()
    loop = asyncio.get_running_loop()

    async def save_draft(config, agent_id):
        if cancel_during == "commit":
            started.set()
            await release_commit.wait()
        saved.update(config)

    def build(config):
        if cancel_during == "build":
            loop.call_soon_threadsafe(started.set)
            assert release_build.wait(5)
        return SimpleNamespace(model=config["model"])

    monkeypatch.setattr("cuga.backend.server.config_store.save_draft", save_draft)
    monkeypatch.setattr(models, "create_llm_from_config", build)
    state = SimpleNamespace(current_llm=None, agent=SimpleNamespace(llm_config=None))
    request = SimpleNamespace(
        json=AsyncMock(return_value={"llm": llm}),
        app=SimpleNamespace(state=SimpleNamespace(draft_app_state=state)),
    )
    async with model_build_workers():
        patch = asyncio.create_task(draft_routes.patch_draft_llm(request))
        try:
            await asyncio.wait_for(started.wait(), 3)
            patch.cancel()
            await asyncio.sleep(0)
            patch.cancel()
        finally:
            release_commit.set()
            release_build.set()
        with pytest.raises(asyncio.CancelledError):
            await patch
    assert state.current_llm.model == "saved-model"
    assert state.agent.llm_config == saved["llm"] == llm


@pytest.mark.asyncio
async def test_draft_patch_cancelled_before_the_lock_does_not_write(monkeypatch):
    monkeypatch.setattr("cuga.backend.server.agent_registry.is_agent_registry_enabled", lambda: False)
    save = AsyncMock()
    monkeypatch.setattr(draft_routes, "save_draft_section_unlocked", save)
    parsed = asyncio.Event()

    async def read_body():
        parsed.set()
        return {"llm": {"model": "never-saved"}}

    request = SimpleNamespace(json=read_body, app=SimpleNamespace(state=SimpleNamespace()))
    async with draft_routes.agent_draft_lock("cuga-default"):
        patch = asyncio.create_task(draft_routes.patch_draft_llm(request))
        await asyncio.wait_for(parsed.wait(), 3)
        patch.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await patch
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_publish_does_not_block_the_event_loop(monkeypatch):
    calls: list = []
    monkeypatch.setattr("cuga.backend.llm.models.create_llm_from_config", _slow_build(calls))
    monkeypatch.setattr(
        "cuga.config.settings", SimpleNamespace(secrets=SimpleNamespace(mode="local", force_env=False))
    )
    monkeypatch.setattr(apply, "reload_manager_registry", AsyncMock())
    for name in ("MODEL_NAME", "MODEL_TEMPERATURE", "CUGA_DISABLE_SSL"):
        monkeypatch.delenv(name, raising=False)
    app_state = SimpleNamespace(agent=None, policy_system=None, current_llm=None)

    ticks = await _ticks_while(
        apply.apply_published_config(app_state, {"llm": {"provider": "openai", "model": "published-model"}})
    )

    assert calls == [False]
    assert ticks >= 3
    assert app_state.current_llm.model == "published-model"


@pytest.mark.asyncio
async def test_publish_runtime_and_graph_build_use_workers(monkeypatch):
    from cuga.backend.cuga_graph import entry_graph
    from cuga.backend.server import config_store
    from cuga.backend.server.manage_routes import config_routes

    calls = []
    slow_build = _slow_build(calls)
    monkeypatch.setattr(models, "create_llm_from_config", slow_build)
    monkeypatch.setattr(entry_graph, "create_llm_from_config", slow_build)
    monkeypatch.setattr(settings.secrets, "force_env", False)
    monkeypatch.setattr(models.LLMManager, "get_model", MagicMock())
    monkeypatch.setattr(apply, "reload_manager_registry", AsyncMock())
    monkeypatch.setattr(config_store, "save_draft", AsyncMock())
    monkeypatch.setattr(config_store, "save_config", AsyncMock(return_value=2))
    config = {"agent": {"name": "Default"}, "llm": {"provider": "openai", "model": "published-model"}}
    monkeypatch.setattr(config_store, "load_config", AsyncMock(return_value=(config, 2)))

    # Keep the real publish, runtime preparation and graph model build. Stub
    # graph wiring because tools, policies and providers are tested elsewhere.
    async def build_graph(self, checkpointer):
        self.model, _, _ = await self._build_model_and_config()

    monkeypatch.setattr(entry_graph.CugaEntryGraph, "build_graph", build_graph)
    current = SimpleNamespace(aclose=AsyncMock())
    state = SimpleNamespace(agent_id="cuga-default", agent=current, checkpointer=None, policy_system=None)
    request = SimpleNamespace(
        json=AsyncMock(return_value={"config": config}),
        app=SimpleNamespace(state=SimpleNamespace(app_state=state)),
    )
    async with model_build_workers():
        ticks = await _ticks_while(config_routes.save_manage_config_publish(request, agent_id="cuga-default"))

    assert calls == [False, False]
    assert ticks >= 6
    assert state.agent is not current
    assert state.agent.model.model == state.current_llm.model == "published-model"


@pytest.mark.asyncio
async def test_graph_fallback_build_runs_off_loop_and_rebinds_clients(monkeypatch):
    from cuga.backend.cuga_graph import entry_graph

    def unavailable(config):
        raise TimeoutError("provider timed out")

    calls = []
    rebinds = []
    monkeypatch.setattr(entry_graph, "create_llm_from_config", unavailable)
    monkeypatch.setattr(models.LLMManager, "get_model", lambda self, config: _slow_build(calls)(config))
    monkeypatch.setattr(
        models.LLMManager,
        "_rebind_watsonx_async_client",
        lambda self, model, loop: rebinds.append(_on_event_loop()),
    )
    agent = entry_graph.CugaEntryGraph.__new__(entry_graph.CugaEntryGraph)
    agent.llm_config = {"model": "saved-model"}
    async with model_build_workers():
        model, config, _ = await agent._build_model_and_config()

    assert calls == [False]
    assert rebinds == [True]
    assert model.model == config.get("model")
    assert agent.llm_config == {"model": "saved-model"}


@pytest.mark.asyncio
async def test_cache_clear_during_model_build_keeps_the_replacement(monkeypatch):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    old_model, new_model = object(), object()
    builds = iter((old_model, new_model))
    manager = models.LLMManager()
    monkeypatch.setattr(manager, "_models", {})
    monkeypatch.setattr(manager, "_pre_instantiated_model", None)
    # Patch the class, not the singleton: undoing an instance patch leaves the real bound method in
    # the instance dict, and it would hide class patches in later tests.
    monkeypatch.setattr(models.LLMManager, "_update_model_parameters", lambda self, model, **kwargs: model)
    monkeypatch.setattr(models, "is_mock_llm_enabled", lambda: False)

    def construct(self, config):
        model = next(builds)
        if model is old_model:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        return model

    monkeypatch.setattr(models.LLMManager, "_create_llm_instance", construct)
    config = {"platform": "openai", "model": "cache-model", "max_tokens": 128}
    async with model_build_workers():
        older = asyncio.create_task(run_model_build(manager.get_model, config))
        try:
            await asyncio.wait_for(started.wait(), 3)
            manager.clear_cached_models()
            assert await run_model_build(manager.get_model, config) is new_model
        finally:
            release.set()
            assert await older is old_model
        assert manager.get_model(config) is new_model


@pytest.mark.asyncio
async def test_cancelled_worker_shutdown_waits_for_constructor():
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    draining = asyncio.Event()
    release = threading.Event()

    def build(config):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return config

    workers = []

    async def serve():
        async with model_build_workers():
            workers.append(asyncio.create_task(run_model_build(build, {})))
            await started.wait()
            draining.set()

    server = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(draining.wait(), 3)
        server.cancel()
        await asyncio.sleep(0)
        server.cancel()
        await asyncio.sleep(0)
        assert not server.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await server
        assert await workers[0] == {}


# --- The real secret lookup on a worker thread (DB secrets on, local SQLite config store) ---


@pytest.fixture
def db_secret_store(monkeypatch, tmp_path):
    """DB secrets on, read from a local SQLite config store in a temp dir."""
    monkeypatch.setenv("CUGA_SECRET_KEY", Fernet.generate_key().decode())
    store = LocalRelationalStore(str(tmp_path / "config.db"))
    monkeypatch.setattr(secrets_store, "_get_store", lambda: store)
    yield store
    store.close_sync()


@contextlib.contextmanager
def _running_loop_as_server_loop():
    """What the server's lifespan does: record the loop the requests run on."""
    loop = asyncio.get_running_loop()
    secrets_store.set_server_loop(loop)
    try:
        yield
    finally:
        secrets_store.clear_server_loop(loop)


async def _hold_store_lock(store: LocalRelationalStore, release: asyncio.Event) -> None:
    """A request on the server loop that holds the store's lock until *release* is set."""
    async with store._lock:
        await release.wait()


def _signal_when_called(fn, called: threading.Event):
    def wrapper(*args, **kwargs):
        called.set()
        return fn(*args, **kwargs)

    return wrapper


async def _set_soon_after(called: threading.Event, release: asyncio.Event, delay_s: float = 0.2) -> None:
    """Set *release* shortly after the lookup started, so the lookup always finds the lock held."""
    while not called.is_set():
        await asyncio.sleep(0.01)
    await asyncio.sleep(delay_s)
    release.set()


async def _call_on_worker_thread(fn, *args, limit_s: float) -> tuple[dict, float]:
    """Call *fn* on a thread with no event loop, as ``asyncio.to_thread`` does, and keep the loop running.

    A daemon thread instead of ``asyncio.to_thread``: if the call never returns, the test fails after
    *limit_s* instead of hanging when the loop shuts its executor down.
    """
    out: dict = {}

    def run():
        try:
            out["value"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - the test checks the error
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    started = time.monotonic()
    thread.start()
    while thread.is_alive() and time.monotonic() - started < limit_s:
        await asyncio.sleep(0.02)
    assert not thread.is_alive(), f"the call on the worker thread did not return within {limit_s} s"
    return out, time.monotonic() - started


@pytest.mark.asyncio
async def test_worker_thread_lookup_waits_for_the_store_lock_held_on_the_server_loop(db_secret_store):
    await secrets_store.set_secret("api-key-a", "value-from-db")
    lookup_started = threading.Event()
    lookup = _signal_when_called(secrets_store.get_secret_sync, lookup_started)
    release = asyncio.Event()
    with _running_loop_as_server_loop():
        holder = asyncio.create_task(_hold_store_lock(db_secret_store, release))
        releaser = asyncio.create_task(_set_soon_after(lookup_started, release))
        await asyncio.sleep(0.05)

        out, _ = await _call_on_worker_thread(lookup, "api-key-a", limit_s=3)
        await holder
        await releaser

    assert out == {"value": "value-from-db"}


@pytest.mark.asyncio
async def test_worker_thread_lookup_times_out_while_the_store_lock_stays_held(db_secret_store, monkeypatch):
    monkeypatch.setattr(secrets_store, "SYNC_LOOKUP_TIMEOUT_S", 0.3)
    await secrets_store.set_secret("api-key-a", "value-from-db")
    release = asyncio.Event()
    with _running_loop_as_server_loop():
        holder = asyncio.create_task(_hold_store_lock(db_secret_store, release))
        await asyncio.sleep(0.05)

        out, elapsed = await _call_on_worker_thread(secrets_store.get_secret_sync, "api-key-a", limit_s=3)
        release.set()
        await holder

        assert isinstance(out.get("error"), TimeoutError)
        assert elapsed < 2
        # The lock was only ever used on the server loop, so the store still works there.
        assert await secrets_store.get_secret("api-key-a") == "value-from-db"


@pytest.mark.asyncio
async def test_lookup_on_the_server_loop_thread_does_not_wait_on_its_own_loop(db_secret_store):
    await secrets_store.set_secret("api-key-a", "value-from-db")
    with _running_loop_as_server_loop():
        started = time.monotonic()
        value = secrets_store.get_secret_sync("api-key-a")

    assert value == "value-from-db"
    assert time.monotonic() - started < 2


@pytest.mark.asyncio
async def test_real_build_on_a_worker_thread_reads_its_key_from_the_db(db_secret_store, monkeypatch):
    """create_llm_from_config itself (no fake) resolves its key through the store while the lock is held."""
    monkeypatch.setattr(settings.secrets, "force_env", False)
    monkeypatch.setattr(settings.secrets, "mode", "local")
    monkeypatch.setattr(settings.agent.code, "model", {"platform": "openai", "model": "model-a"})
    monkeypatch.delenv("CUGA_MOCK_LLM", raising=False)
    monkeypatch.delenv("LLM_AUTH_HEADER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "value-from-env")
    await secrets_store.set_secret("openai-api-key", "value-from-db")
    lookup_started = threading.Event()
    monkeypatch.setattr(
        "cuga.backend.secrets.backends.db_backend.get_secret_sync",
        _signal_when_called(secrets_store.get_secret_sync, lookup_started),
    )
    models._get_reasoning_chat_openai()  # import the provider package before the timed part
    # api_key names an env variable; the DB secret "openai-api-key" overrides it
    llm_cfg = {
        "provider": "openai",
        "model": "model-a",
        "api_key": "OPENAI_API_KEY",  # pragma: allowlist secret
    }
    release = asyncio.Event()
    with _running_loop_as_server_loop():
        holder = asyncio.create_task(_hold_store_lock(db_secret_store, release))
        releaser = asyncio.create_task(_set_soon_after(lookup_started, release))
        await asyncio.sleep(0.05)

        out, _ = await _call_on_worker_thread(models.create_llm_from_config, llm_cfg, limit_s=10)
        await holder
        await releaser

    assert "error" not in out, out
    assert out["value"].default_headers["Authorization"] == "Bearer value-from-db"


@pytest.mark.asyncio
async def test_model_build_leaves_default_executor_available_for_sqlite(db_secret_store, monkeypatch):
    monkeypatch.setattr(settings.secrets, "force_env", False)
    monkeypatch.setattr(settings.secrets, "mode", "local")
    monkeypatch.setattr(settings.agent.code, "model", {"platform": "openai", "model": "model-a"})
    monkeypatch.setattr(secrets_store, "SYNC_LOOKUP_TIMEOUT_S", 1)
    monkeypatch.delenv("CUGA_MOCK_LLM", raising=False)
    monkeypatch.delenv("LLM_AUTH_HEADER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "value-from-env")
    await secrets_store.set_secret("openai-api-key", "value-from-db")
    models._get_reasoning_chat_openai()
    config = {
        "provider": "openai",
        "model": "model-a",
        "api_key": "OPENAI_API_KEY",  # pragma: allowlist secret
    }

    # With one default worker, a constructor on that worker would starve its
    # own SQLite lookup. The production build helper leaves the worker free.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    with _running_loop_as_server_loop():
        async with model_build_workers():
            model = await run_model_build(models.create_llm_from_config, config)

    assert model.default_headers["Authorization"] == "Bearer value-from-db"


def test_concurrent_first_builds_define_one_reasoning_class(monkeypatch):
    """Builds run on worker threads now, so two first builds can race in the lazy class factory."""

    class SlowChatOpenAI:
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__(**kwargs)
            time.sleep(0.05)  # widen the window between the cache check and the cache write

    monkeypatch.setattr("langchain_openai.ChatOpenAI", SlowChatOpenAI)
    monkeypatch.setattr(models._get_reasoning_chat_openai, "_cls", None)
    start = threading.Barrier(4)
    classes = []

    def first_build():
        start.wait()
        classes.append(models._get_reasoning_chat_openai())

    threads = [threading.Thread(target=first_build) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert len(classes) == 4
    assert len(set(classes)) == 1

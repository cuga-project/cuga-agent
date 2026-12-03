"""The manager builds a model off the event loop, so a slow provider does not stop other requests."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from cuga.backend.llm import models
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
    monkeypatch.setattr("cuga.backend.server.config_store.load_draft", AsyncMock(return_value={}))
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

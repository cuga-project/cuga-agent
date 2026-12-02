"""The manager builds a model off the event loop, so a slow provider does not stop other requests."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cuga.backend.server.manage_routes import apply, draft_routes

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

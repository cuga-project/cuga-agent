"""Unit tests: a failed knowledge warmup at server start is retried, not final.

The MCP registry withholds the agent's ``knowledge_*`` tools until
``/health/readiness?subsystem=knowledge`` reports ``ready``. A warmup that failed once
(for example ONNX Runtime's CoreML provider raising ``Failed to create MLModel``) used to
leave the subsystem ``failed`` for the whole server run, so the agent never got the tools.

These tests drive the production ``warm_knowledge_engine`` / ``run_knowledge_warmup``
helpers with a fake engine; no real model is loaded and nothing really sleeps.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from loguru import logger

from cuga.backend.server import main as server_main
from cuga.backend.server.main import run_knowledge_warmup, warm_knowledge_engine

_WARMUP_RESULT = {"embeddings_initialized": True, "docling_prewarmed": False}


class _FakeAppState:
    """Records every status change so a test can see what a reader would have seen."""

    def __init__(self, engine: Any = None):
        self.knowledge_engine = engine
        self.subsystem_statuses: dict[str, dict] = {}
        self.history: list[str] = []

    def set_subsystem_status(
        self, name: str, state: str, message: str = "", details: dict | None = None
    ) -> None:
        self.subsystem_statuses[name] = {"state": state, "message": message, "details": details or {}}
        if name == "knowledge":
            self.history.append(state)

    def get_subsystem_status(self, name: str) -> dict:
        return self.subsystem_statuses.get(name, {"state": "unknown", "message": "", "details": {}})

    def get_subsystem_statuses(self) -> dict[str, dict]:
        return {name: dict(status) for name, status in self.subsystem_statuses.items()}


class _FakeEngine:
    """``warmup()`` raises or returns each scripted outcome in turn; the last one repeats."""

    def __init__(self, outcomes: list[Any]):
        self._outcomes = outcomes
        self.calls = 0

    async def warmup(self) -> dict[str, Any]:
        outcome = self._outcomes[min(self.calls, len(self._outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _Sleeps:
    """Replaces ``asyncio.sleep`` so backoff costs no time; remembers what each wait looked like."""

    def __init__(self, app_state: _FakeAppState):
        self._app_state = app_state
        self._real_sleep = asyncio.sleep
        self.delays: list[float] = []
        self.status_while_waiting: list[dict] = []

    async def __call__(self, delay: float, *args: Any) -> None:
        self.delays.append(delay)
        self.status_while_waiting.append(dict(self._app_state.get_subsystem_status("knowledge")))
        await self._real_sleep(0)


def _no_real_sleep(monkeypatch: pytest.MonkeyPatch, app_state: _FakeAppState) -> _Sleeps:
    sleeps = _Sleeps(app_state)
    monkeypatch.setattr(asyncio, "sleep", sleeps)
    return sleeps


@pytest.mark.unit
class TestWarmupRetry:
    def test_warmup_failing_once_then_succeeding_ends_ready(self, monkeypatch):
        engine = _FakeEngine([RuntimeError("Failed to create MLModel"), _WARMUP_RESULT])
        app_state = _FakeAppState(engine)
        sleeps = _no_real_sleep(monkeypatch, app_state)

        asyncio.run(warm_knowledge_engine(app_state, engine))

        assert engine.calls == 2
        status = app_state.get_subsystem_status("knowledge")
        assert status["state"] == "ready"
        assert status["details"] == _WARMUP_RESULT
        # While it waited the subsystem was "starting" (never "failed") and said why.
        assert "failed" not in app_state.history
        assert len(sleeps.status_while_waiting) == 1
        waiting = sleeps.status_while_waiting[0]
        assert waiting["state"] == "starting"
        assert "retry" in waiting["message"].lower()
        assert "Failed to create MLModel" in waiting["message"]
        assert waiting["details"]["error"] == "Failed to create MLModel"

    def test_registry_readiness_probe_opens_after_the_retry(self, monkeypatch):
        """The MCP registry shows the ``knowledge`` tools only once its probe sees ``ready``."""
        from cuga.backend.tools_env.registry.config.config_loader import ServiceConfig
        from cuga.backend.tools_env.registry.mcp_manager import mcp_manager as mcp_manager_module

        engine = _FakeEngine([RuntimeError("Failed to create MLModel"), _WARMUP_RESULT])
        app_state = _FakeAppState(engine)
        monkeypatch.setattr(server_main, "app_state", app_state)

        async def serve_readiness(request: httpx.Request) -> httpx.Response:
            response = await server_main.readiness(subsystem="knowledge")
            return httpx.Response(200, json=json.loads(response.body))

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            mcp_manager_module.httpx,
            "AsyncClient",
            lambda **kwargs: real_client(transport=httpx.MockTransport(serve_readiness), **kwargs),
        )
        # Same probe settings api_registry_server.py gives the knowledge MCP service.
        service = ServiceConfig(
            type="mcp_server",
            readiness_url="http://127.0.0.1:7860/health/readiness?subsystem=knowledge",
            readiness_path="status",
            ready_values=["ready"],
            readiness_timeout_seconds=2.0,
        )

        async def scenario() -> tuple[list[bool], bool]:
            manager = mcp_manager_module.MCPManager(config={})
            probed_while_waiting: list[bool] = []
            real_sleep = asyncio.sleep

            async def probe_then_yield(delay: float, *args: Any) -> None:
                probed_while_waiting.append((await manager._check_service_readiness("knowledge", service))[0])
                await real_sleep(0)

            monkeypatch.setattr(asyncio, "sleep", probe_then_yield)
            await warm_knowledge_engine(app_state, engine)
            monkeypatch.setattr(asyncio, "sleep", real_sleep)
            ready_after, _ = await manager._check_service_readiness("knowledge", service)
            return probed_while_waiting, ready_after

        probed_while_waiting, ready_after = asyncio.run(scenario())

        assert probed_while_waiting == [False]
        assert ready_after is True

    def test_each_failed_attempt_is_logged_once_at_warning(self, monkeypatch):
        engine = _FakeEngine([RuntimeError("Failed to create MLModel"), _WARMUP_RESULT])
        app_state = _FakeAppState(engine)
        _no_real_sleep(monkeypatch, app_state)
        records: list[Any] = []
        sink = logger.add(lambda message: records.append(message.record), level="DEBUG")
        try:
            asyncio.run(warm_knowledge_engine(app_state, engine))
        finally:
            logger.remove(sink)

        about_the_failure = [r for r in records if "Failed to create MLModel" in r["message"]]
        assert [r["level"].name for r in about_the_failure] == ["WARNING"]

    def test_gives_up_after_the_attempt_budget_and_marks_failed(self, monkeypatch):
        engine = _FakeEngine([RuntimeError("model download interrupted")])
        app_state = _FakeAppState(engine)
        sleeps = _no_real_sleep(monkeypatch, app_state)

        asyncio.run(warm_knowledge_engine(app_state, engine))

        attempts = server_main.KNOWLEDGE_WARMUP_MAX_ATTEMPTS
        assert attempts > 1
        assert engine.calls == attempts
        status = app_state.get_subsystem_status("knowledge")
        assert status["state"] == "failed"
        assert status["details"]["error"] == "model download interrupted"
        assert status["details"]["attempts"] == attempts
        # "failed" is only ever set at the very end; every wait before it was "starting".
        assert app_state.history.count("failed") == 1 and app_state.history[-1] == "failed"
        assert {s["state"] for s in sleeps.status_while_waiting} == {"starting"}
        # Bounded exponential backoff: grows, never exceeds the cap.
        assert len(sleeps.delays) == attempts - 1
        assert sleeps.delays == sorted(sleeps.delays)
        assert sleeps.delays[0] == server_main.KNOWLEDGE_WARMUP_INITIAL_DELAY_S
        assert sleeps.delays[1] == 2 * sleeps.delays[0]
        assert max(sleeps.delays) <= server_main.KNOWLEDGE_WARMUP_MAX_DELAY_S

    @pytest.mark.parametrize(
        "config_error",
        [
            ValueError("Unknown embedding provider: nope. Supported: fastembed, huggingface"),
            ModuleNotFoundError("No module named 'sentence_transformers'"),
        ],
        ids=["invalid-config", "missing-optional-dependency"],
    )
    def test_error_that_can_never_succeed_is_not_retried(self, monkeypatch, config_error):
        engine = _FakeEngine([config_error])
        app_state = _FakeAppState(engine)
        sleeps = _no_real_sleep(monkeypatch, app_state)

        asyncio.run(warm_knowledge_engine(app_state, engine))

        assert engine.calls == 1
        assert sleeps.delays == []
        status = app_state.get_subsystem_status("knowledge")
        assert status["state"] == "failed"
        assert str(config_error) in status["details"]["error"]

    def test_cancelling_during_backoff_stops_the_retry(self, monkeypatch):
        engine = _FakeEngine([RuntimeError("Failed to create MLModel")])
        app_state = _FakeAppState(engine)

        async def scenario() -> asyncio.Task:
            waiting, never = asyncio.Event(), asyncio.Event()

            async def sleep_until_cancelled(delay: float, *args: Any) -> None:
                waiting.set()
                await never.wait()

            monkeypatch.setattr(asyncio, "sleep", sleep_until_cancelled)
            task = asyncio.ensure_future(warm_knowledge_engine(app_state, engine))
            reached_backoff = asyncio.ensure_future(waiting.wait())
            await asyncio.wait({task, reached_backoff}, return_when=asyncio.FIRST_COMPLETED, timeout=5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            reached_backoff.cancel()
            return task

        task = asyncio.run(scenario())

        assert task.cancelled()
        assert engine.calls == 1
        assert "failed" not in app_state.history

    def test_demo_seed_runs_after_a_retried_warmup_succeeds(self, monkeypatch):
        engine = _FakeEngine([RuntimeError("Failed to create MLModel"), _WARMUP_RESULT])
        app_state = _FakeAppState(engine)
        _no_real_sleep(monkeypatch, app_state)
        seen_states: list[str] = []

        async def fake_seed(state: Any) -> None:
            seen_states.append(state.get_subsystem_status("knowledge")["state"])

        monkeypatch.setattr(
            "cuga.backend.server.demo_manage_setup.seed_demo_knowledge_oobe_pdf_via_engine_if_needed",
            fake_seed,
        )

        asyncio.run(run_knowledge_warmup(app_state, engine))

        assert seen_states == ["ready"]

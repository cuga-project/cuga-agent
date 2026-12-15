"""The model choice comes from settings, and publish passes the LLM config as state.

Publish used to write MODEL_NAME, MODEL_TEMPERATURE and CUGA_DISABLE_SSL into
``os.environ``, and LLM creation read MODEL_NAME on every call. That was process-wide:
the draft applied at startup, or any agent's config, changed the model every other
agent's roles saw. Now the model name is ``settings.llm.model_name`` and a run's own
``llm_config`` reaches LLM creation through a task-local override.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from cuga.backend.llm.models import (
    LLMManager,
    get_current_llm_override,
    set_current_llm_override,
)
from cuga.backend.server.manage_routes import apply
from cuga.config import settings

pytestmark = pytest.mark.unit

_ENV_NAMES = ("MODEL_NAME", "MODEL_TEMPERATURE", "CUGA_DISABLE_SSL")
# A role's model settings as a model file gives them: no "model", a per-role model_name.
_ROLE_SETTINGS = {"platform": "openai", "model_name": "file-model", "max_tokens": 100, "temperature": 0.1}


class _FakeModel(MagicMock):
    """A model stand-in: roles chain it (``|``, ``with_structured_output``) but never invoke it."""

    def __init__(self, model_settings):
        super().__init__()
        raw = model_settings.to_dict() if hasattr(model_settings, "to_dict") else model_settings
        self.settings = dict(raw)
        self.model_name = self.settings.get("model") or self.settings.get("model_name") or ""
        self.model_kwargs = None
        self.temperature = self.settings.get("temperature")
        self.max_tokens = self.settings.get("max_tokens")

    def _get_child_mock(self, **kwargs):
        return MagicMock(**kwargs)


@pytest.fixture(autouse=True)
def _clean_llm_state(monkeypatch):
    mgr = LLMManager()
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)
    monkeypatch.setitem(settings.llm, "model_name", "")
    monkeypatch.setitem(settings.llm, "reasoning_effort", "")
    monkeypatch.setattr(settings.secrets, "force_env", False)
    monkeypatch.setattr(settings.secrets, "mode", "local")
    yield
    mgr._models.clear()
    set_current_llm_override(None)


@pytest.fixture
def created(monkeypatch):
    """Record the resolved model settings of every LLM instance LLMManager creates."""
    calls: list[dict] = []

    def _create(self, model_settings):
        model = _FakeModel(model_settings)
        model.settings["model"] = self._get_model_name(model_settings, model_settings.get("platform"))
        model.model_name = model.settings["model"]
        calls.append(model.settings)
        return model

    monkeypatch.setattr(LLMManager, "_create_llm_instance", _create)
    return calls


def _env_snapshot() -> dict:
    return {name: os.environ.get(name) for name in _ENV_NAMES}


# --- model name precedence -------------------------------------------------------------------


class TestModelNamePrecedence:
    def test_agent_config_model_wins_over_settings_and_model_file(self, monkeypatch):
        monkeypatch.setitem(settings.llm, "model_name", "settings-model")
        assert LLMManager()._get_model_name({**_ROLE_SETTINGS, "model": "agent-model"}, "openai") == (
            "agent-model"
        )

    def test_settings_model_name_wins_over_model_file(self, monkeypatch):
        monkeypatch.setitem(settings.llm, "model_name", "settings-model")
        assert LLMManager()._get_model_name(_ROLE_SETTINGS, "openai") == "settings-model"

    def test_empty_settings_model_name_uses_model_file(self):
        assert LLMManager()._get_model_name(_ROLE_SETTINGS, "openai") == "file-model"

    def test_platform_default_when_nothing_names_a_model(self):
        assert LLMManager()._get_model_name({}, "groq") == "openai/gpt-oss-20b"

    def test_rits_without_any_model_name_raises_naming_the_setting(self):
        with pytest.raises(ValueError, match="llm.model_name"):
            LLMManager()._get_model_name({}, "rits")

    def test_model_name_env_var_is_not_read_at_call_time(self, monkeypatch):
        """The deprecated MODEL_NAME is an alias applied when settings load, not a live read."""
        monkeypatch.setenv("MODEL_NAME", "env-model")
        assert LLMManager()._get_model_name(_ROLE_SETTINGS, "openai") == "file-model"


# --- reasoning effort ------------------------------------------------------------------------


def _rits_kwargs() -> dict:
    with patch("cuga.backend.llm.models._get_reasoning_chat_openai") as factory:
        factory.return_value.return_value = object()
        LLMManager()._create_llm_instance(
            {"platform": "rits", "model_name": "m", "max_tokens": 10, "url": "http://rits.test/v1"}
        )
    return factory.return_value.call_args.kwargs


class TestReasoningEffortFromSettings:
    def test_settings_reasoning_effort_reaches_rits_client(self, monkeypatch):
        monkeypatch.setitem(settings.llm, "reasoning_effort", "high")
        assert _rits_kwargs()["reasoning_effort"] == "high"

    def test_empty_reasoning_effort_is_not_sent(self, monkeypatch):
        monkeypatch.setenv("REASONING_EFFORT", "high")  # deprecated env name: no live read
        assert "reasoning_effort" not in _rits_kwargs()


# --- publish passes the LLM config as state, not env -----------------------------------------

_PUBLISHED = {"provider": "openai", "model": "published-model", "temperature": 0.42, "disable_ssl": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("ambient", [None, "ambient"])
@pytest.mark.parametrize("entry", ["published", "patch", "draft"])
@pytest.mark.parametrize("force_env", [False, True])
async def test_applying_llm_config_never_touches_env(monkeypatch, ambient, entry, force_env):
    monkeypatch.setattr(settings.secrets, "force_env", force_env)
    monkeypatch.delenv("CUGA_INTERNAL_MANAGER_MODE", raising=False)
    for name in _ENV_NAMES:
        if ambient is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, ambient)
    for llm in (_PUBLISHED, {"provider": "openai"}):
        before = _env_snapshot()
        state = SimpleNamespace(agent=None, policy_system=None, current_llm="old")
        with patch("cuga.backend.llm.models.create_llm_from_config", return_value="new-llm"):
            if entry == "published":
                await apply.apply_published_config(state, {"llm": llm})
            elif entry == "patch":
                apply.apply_llm_to_state(state, llm)
            else:
                apply.apply_llm_to_draft_state(state, llm)
        assert _env_snapshot() == before


@pytest.mark.asyncio
async def test_published_model_temperature_and_disable_ssl_reach_llm_creation(created):
    state = SimpleNamespace(agent=None, policy_system=None)
    await apply.apply_published_config(state, {"llm": _PUBLISHED})

    main = created[-1]
    assert isinstance(state.current_llm, _FakeModel)
    assert (main["model"], main["temperature"], main["disable_ssl"]) == ("published-model", 0.42, True)

    # Roles that build their model from settings get the agent's model and disable_ssl for its run.
    set_current_llm_override(apply.llm_override_for_run(_PUBLISHED))
    LLMManager().get_model(dict(_ROLE_SETTINGS))
    role = created[-1]
    assert role["model"] == "published-model"
    assert role["disable_ssl"] is True
    assert role["temperature"] == _ROLE_SETTINGS["temperature"]  # MODEL_TEMPERATURE was never read


def test_llm_override_for_run_contents():
    assert apply.llm_override_for_run(_PUBLISHED) == {"model": "published-model", "disable_ssl": True}
    assert apply.llm_override_for_run({"model": "  ", "disable_ssl": False}) is None
    assert apply.llm_override_for_run(None) is None


@pytest.mark.asyncio
async def test_draft_config_does_not_change_the_published_agents_roles(created):
    """Startup applies the published config, then the draft one. The draft must not leak."""
    published_state = SimpleNamespace(agent=None, policy_system=None)
    draft_state = SimpleNamespace(agent=None, policy_system=None)
    await apply.apply_published_config(published_state, {"llm": _PUBLISHED})
    published_llm = published_state.current_llm
    await apply.apply_published_config(draft_state, {"llm": {"provider": "openai", "model": "draft-model"}})
    apply.apply_llm_to_draft_state(draft_state, {"provider": "openai", "model": "draft-model-2"})

    assert published_state.current_llm is published_llm
    assert LLMManager().get_model(dict(_ROLE_SETTINGS)).model_name == "file-model"
    set_current_llm_override(apply.llm_override_for_run(_PUBLISHED))
    assert LLMManager().get_model(dict(_ROLE_SETTINGS)).model_name == "published-model"


@pytest.mark.asyncio
async def test_force_env_keeps_the_environment_model(monkeypatch, created):
    monkeypatch.setattr(settings.secrets, "force_env", True)
    monkeypatch.setitem(settings.llm, "model_name", "deployment-model")
    state = SimpleNamespace(agent=None, policy_system=None, current_llm="old")

    await apply.apply_published_config(state, {"llm": _PUBLISHED})
    apply.apply_llm_to_state(state, _PUBLISHED)

    assert state.current_llm is None
    assert apply.llm_override_for_run(_PUBLISHED) is None
    set_current_llm_override(apply.llm_override_for_run(_PUBLISHED))
    model = LLMManager().get_model(dict(_ROLE_SETTINGS))
    assert model.model_name == "deployment-model"
    assert not model.settings.get("disable_ssl")


@pytest.mark.asyncio
async def test_two_agents_running_at_once_keep_their_own_models(created):
    """The override is task-local: one agent's run never changes another agent's model."""
    first_set = asyncio.Event()
    second_set = asyncio.Event()

    async def run(llm_config, set_event, wait_event):
        set_current_llm_override(apply.llm_override_for_run(llm_config))
        set_event.set()
        await wait_event.wait()
        return LLMManager().get_model(dict(_ROLE_SETTINGS)).model_name

    sales, support = await asyncio.gather(
        asyncio.create_task(run({"model": "sales-model"}, first_set, second_set)),
        asyncio.create_task(run({"model": "support-model"}, second_set, first_set)),
    )

    assert (sales, support) == ("sales-model", "support-model")
    assert get_current_llm_override() is None


@pytest.mark.asyncio
async def test_session_model_endpoint_sets_the_setting_not_env(monkeypatch):
    from cuga.backend.server import main

    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.delenv("MODEL_TEMPERATURE", raising=False)
    for name in ("MODEL_PROVIDER", "MODEL_MAX_TOKENS", "MODEL_TOP_P"):
        monkeypatch.delenv(name, raising=False)

    class _Request:
        async def json(self):
            return {"provider": "openai", "model": "session-model", "temperature": 0.3}

    try:
        await main.save_model_config(_Request(), current_user=None)
        assert settings.llm.model_name == "session-model"
        assert "MODEL_NAME" not in os.environ
        assert "MODEL_TEMPERATURE" not in os.environ
    finally:
        for name in ("MODEL_PROVIDER", "MODEL_MAX_TOKENS", "MODEL_TOP_P"):
            os.environ.pop(name, None)


# --- graph construction: roles that create their model when the graph is built ----------------


def test_roles_created_with_the_graph_get_the_agents_model(created):
    """FinalAnswer, BrowserPlanner, Action and QA create their model in CugaEntryGraph.__init__."""
    from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph

    graph = CugaEntryGraph(None, llm_config={"model": "published-model"}, supervisor_enabled=False)

    assert graph.llm_config == {"model": "published-model"}
    assert created, "the roles built at construction must create their models"
    assert {call["model"] for call in created} == {"published-model"}
    assert get_current_llm_override() is None  # the scope is reset after construction


def test_roles_created_without_llm_config_use_the_model_file(created):
    from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph

    CugaEntryGraph(None, supervisor_enabled=False)

    assert "published-model" not in {call["model"] for call in created}


@pytest.mark.asyncio
async def test_build_graph_applies_the_agents_override_and_restores_the_outer_one(monkeypatch):
    from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph

    seen = []

    async def _add_nodes(self, graph):
        seen.append(get_current_llm_override())

    monkeypatch.setattr(CugaEntryGraph, "add_nodes", _add_nodes)
    monkeypatch.setattr(CugaEntryGraph, "add_edges", lambda self, graph: None)
    monkeypatch.setattr("langgraph.graph.StateGraph.compile", lambda self, **kwargs: object())
    graph = CugaEntryGraph(None, llm_config={"model": "draft-model"}, supervisor_enabled=False)
    outer = {"model": "outer-run-model"}
    set_current_llm_override(outer)

    await graph.build_graph()

    assert seen == [{"model": "draft-model"}]
    assert get_current_llm_override() is outer


# --- the event_stream wiring --------------------------------------------------------------------


def test_run_override_comes_from_the_running_agents_llm_config(created):
    """event_stream calls apply_run_llm_override(run_agent) before the agent loop starts."""
    run_agent = SimpleNamespace(llm_config={"model": "agent-model", "disable_ssl": True})

    apply.apply_run_llm_override(run_agent)

    model = LLMManager().get_model(dict(_ROLE_SETTINGS))
    assert model.model_name == "agent-model"
    assert model.settings["disable_ssl"] is True


def test_run_override_is_cleared_for_an_agent_without_llm_config():
    set_current_llm_override({"model": "previous-run-model"})

    apply.apply_run_llm_override(SimpleNamespace(llm_config=None))

    assert get_current_llm_override() is None


def test_run_override_is_none_under_force_env(monkeypatch):
    monkeypatch.setattr(settings.secrets, "force_env", True)

    assert apply.apply_run_llm_override(SimpleNamespace(llm_config={"model": "agent-model"})) is None
    assert get_current_llm_override() is None


def test_event_stream_sets_the_run_override_from_run_agent():
    """Pin the call site: event_stream must apply the run override from run_agent."""
    import inspect

    from cuga.backend.server import main

    source = inspect.getsource(main.event_stream)
    assert "apply_run_llm_override(run_agent)" in source
    assert source.index("apply_run_llm_override(run_agent)") < source.index("AgentLoop(")

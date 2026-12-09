"""Agent code finds the server's app state only when the server is already loaded."""

from __future__ import annotations

import importlib
import inspect
import sys
from types import ModuleType, SimpleNamespace

import pytest

from cuga.backend.server.loaded_app import SERVER_MODULE, loaded_server_app, loaded_server_app_state

pytestmark = pytest.mark.unit


def _fake_server(monkeypatch: pytest.MonkeyPatch, app_state: object | None) -> object:
    server = ModuleType(SERVER_MODULE)
    server.app = SimpleNamespace(state=SimpleNamespace(app_state=app_state))
    monkeypatch.setitem(sys.modules, SERVER_MODULE, server)
    return server.app


def test_lookup_does_not_import_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, SERVER_MODULE, raising=False)

    assert loaded_server_app() is None
    assert loaded_server_app_state() is None
    assert SERVER_MODULE not in sys.modules


def test_lookup_returns_the_loaded_app_and_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    app_state = SimpleNamespace(agent_id="server-agent")
    app = _fake_server(monkeypatch, app_state)

    assert loaded_server_app() is app
    assert loaded_server_app_state() is app_state


@pytest.mark.parametrize(
    ("server_loaded", "expected_agent_id"), [(False, "cuga-default"), (True, "server-agent")]
)
def test_sdk_knowledge_client_does_not_load_the_server(
    monkeypatch: pytest.MonkeyPatch, server_loaded: bool, expected_agent_id: str
) -> None:
    from cuga import sdk
    from cuga.backend.knowledge import client, engine, sources
    import cuga.backend.knowledge_llm_bridge as bridge

    monkeypatch.delitem(sys.modules, SERVER_MODULE, raising=False)
    if server_loaded:
        _fake_server(monkeypatch, SimpleNamespace(agent_id="server-agent"))

    class _FakeClient:
        def __init__(self, engine: object, default_agent_id: str) -> None:
            self.default_agent_id = default_agent_id

    monkeypatch.setattr(engine, "KnowledgeEngine", lambda config, chat_generator: object())
    monkeypatch.setattr(bridge, "CugaChatGenerator", lambda: object())
    monkeypatch.setattr(client, "KnowledgeClient", _FakeClient)
    monkeypatch.setattr(sources, "set_agent_citations_lookup", lambda lookup: None)

    agent = sdk.CugaAgent.__new__(sdk.CugaAgent)
    agent._enable_citations = None
    agent._citation_check = None
    agent._citation_strict = None
    agent._knowledge_client = None

    assert agent.knowledge.default_agent_id == expected_agent_id
    assert (SERVER_MODULE in sys.modules) is server_loaded


@pytest.mark.parametrize(
    "module_name",
    [
        "cuga.sdk",
        "cuga.backend.knowledge.awareness",
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.prepare_node",
        "cuga.backend.cuga_graph.nodes.chat.chat_agent.chat_agent",
    ],
)
def test_agent_code_never_imports_the_server_for_its_app(module_name: str) -> None:
    source = inspect.getsource(importlib.import_module(module_name))
    assert f"from {SERVER_MODULE} import app" not in source
    assert f'sys.modules.get("{SERVER_MODULE}")' not in source

"""Tests for configurable LLM HTTP timeout in LLMManager."""

from unittest.mock import patch

import pytest

from cuga.config import settings
from cuga.backend.llm.models import (
    LLMManager,
    _DEFAULT_LLM_HTTP_TIMEOUT,
    set_current_llm_override,
)

BASE_MODEL_SETTINGS = {
    "platform": "openai",
    "model": "gpt-4o-mini",
    "max_tokens": 100,
    "temperature": 0.1,
}


pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_llm_state(monkeypatch):
    mgr = LLMManager()
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)
    monkeypatch.setitem(settings.connections, "llm_http_timeout", None)
    yield
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)


class TestGetHttpTimeout:
    def test_default_timeout(self):
        mgr = LLMManager()
        assert mgr._get_http_timeout({}) == _DEFAULT_LLM_HTTP_TIMEOUT

    def test_model_settings_timeout(self):
        mgr = LLMManager()
        assert mgr._get_http_timeout({"timeout": 120}) == 120.0

    def test_model_settings_timeout_beats_settings(self, monkeypatch):
        monkeypatch.setitem(settings.connections, "llm_http_timeout", 180)
        mgr = LLMManager()
        assert mgr._get_http_timeout({"timeout": 90}) == 90.0

    def test_connections_setting_not_env(self, monkeypatch):
        monkeypatch.setitem(settings.connections, "llm_http_timeout", 180)
        monkeypatch.setenv("CUGA_LLM_HTTP_TIMEOUT", "333")  # deprecated: mapped at load only
        mgr = LLMManager()
        assert mgr._get_http_timeout({}) == 180.0

    def test_invalid_timeout_values_fall_back_to_default(self, monkeypatch):
        mgr = LLMManager()
        for invalid in ("not-a-number", 0, -5, "NaN", "inf", "Infinity"):
            assert mgr._get_http_timeout({"timeout": invalid}) == _DEFAULT_LLM_HTTP_TIMEOUT
        for configured in ("NaN", "inf", 0):
            monkeypatch.setitem(settings.connections, "llm_http_timeout", configured)
            assert mgr._get_http_timeout({}) == _DEFAULT_LLM_HTTP_TIMEOUT


class TestHttpTimeoutPassedToClients:
    def test_openai_client_receives_timeout(self):
        mock_cls = patch("cuga.backend.llm.models._get_reasoning_chat_openai")
        with mock_cls as mock_factory:
            with patch.object(LLMManager, "_get_auth_headers", return_value={"Authorization": "Bearer x"}):
                mock_openai = mock_factory.return_value
                mock_openai.return_value = object()
                mgr = LLMManager()
                mgr._create_llm_instance({**BASE_MODEL_SETTINGS, "timeout": 120})

        assert mock_openai.call_args.kwargs["timeout"] == 120.0

    def test_openrouter_client_receives_timeout(self):
        with patch("cuga.backend.llm.models.resolve_secret", return_value="dummy"):
            with patch("cuga.backend.llm.models._get_reasoning_chat_openai") as mock_factory:
                mock_openai = mock_factory.return_value
                mock_openai.return_value = object()
                mgr = LLMManager()
                mgr._create_llm_instance(
                    {
                        **BASE_MODEL_SETTINGS,
                        "platform": "openrouter",
                        "model": "anthropic/claude-3.5-sonnet",
                        "timeout": 200,
                    }
                )

        assert mock_openai.call_args.kwargs["timeout"] == 200.0

    def test_azure_client_receives_timeout(self):
        with patch("langchain_openai.AzureChatOpenAI") as mock_azure:
            mock_azure.return_value = object()
            mgr = LLMManager()
            mgr._create_llm_instance(
                {
                    **BASE_MODEL_SETTINGS,
                    "platform": "azure",
                    "model": "gpt-4o",
                    "api_version": "2024-08-06",
                    "timeout": 300,
                }
            )

        assert mock_azure.call_args.kwargs["timeout"] == 300.0

    def test_litellm_client_receives_timeout(self):
        with patch("cuga.backend.llm.models.resolve_secret", return_value="dummy"):
            with patch("cuga.backend.llm.models._get_reasoning_chat_litellm") as mock_factory:
                mock_lite = mock_factory.return_value
                mock_lite.return_value = object()
                mgr = LLMManager()
                mgr._create_llm_instance(
                    {
                        **BASE_MODEL_SETTINGS,
                        "platform": "litellm",
                        "model": "gpt-4o-mini",
                        "api_key": "dummy",
                        "url": "http://localhost:4000",
                        "timeout": 180,
                    }
                )

        assert mock_lite.call_args.kwargs["request_timeout"] == 180.0

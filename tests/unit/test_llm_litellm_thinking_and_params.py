"""Unit tests for LiteLLM extended thinking, thinking_blocks, cache counts, and request_params (#1227)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import BaseModel

from cuga.backend.llm.models import LLMManager, _get_reasoning_chat_litellm
from cuga.backend.llm.request_params import (
    THINKING_EFFORT_MIN_MAX_TOKENS,
    ThinkingConfig,
    get_dropped_request_params,
    load_thinking_config,
    resolve_thinking_params,
    validate_llm_request_params,
)
from cuga.backend.llm.resilience import ResilienceConfig
from cuga.config import settings


class _FakePromptTokensDetails(BaseModel):
    cached_tokens: int | None = None
    cache_creation_tokens: int | None = None


class _FakeThinkingBlock(BaseModel):
    type: str = "thinking"
    thinking: str
    signature: str


@pytest.mark.unit
class TestThinkingConfig:
    def test_defaults_off(self) -> None:
        assert settings.llm.thinking.enabled is False
        assert settings.llm.thinking.effort == ""
        assert settings.llm.thinking.budget_tokens == 0
        cfg = load_thinking_config(settings)
        assert cfg == ThinkingConfig(enabled=False, effort="", budget_tokens=0)

    def test_disabled_does_not_raise_max_tokens_or_add_kwargs(self) -> None:
        cfg = ThinkingConfig(enabled=False, effort="high", budget_tokens=10000)
        kwargs, effective_max, suppress_temp = resolve_thinking_params(cfg, configured_max_tokens=400)
        assert kwargs == {}
        assert effective_max == 400
        assert suppress_temp is False

    def test_budget_tokens_sends_thinking_dict_and_raises_max_tokens(self) -> None:
        cfg = ThinkingConfig(enabled=True, effort="", budget_tokens=10000)
        kwargs, effective_max, suppress_temp = resolve_thinking_params(cfg, configured_max_tokens=16000)
        assert kwargs == {"thinking": {"type": "enabled", "budget_tokens": 10000}}
        assert effective_max == 26000
        assert suppress_temp is True

    def test_effort_sends_reasoning_effort_and_raises_small_max_tokens(self) -> None:
        cfg = ThinkingConfig(enabled=True, effort="high", budget_tokens=0)
        kwargs, effective_max, suppress_temp = resolve_thinking_params(cfg, configured_max_tokens=400)
        assert kwargs == {"reasoning_effort": "high"}
        assert effective_max == THINKING_EFFORT_MIN_MAX_TOKENS
        # LiteLLM turns reasoning_effort into Anthropic thinking, which rejects temperature != 1.
        assert suppress_temp is True

        # Already larger than floor: keep configured value
        _, large_max, _ = resolve_thinking_params(cfg, configured_max_tokens=48000)
        assert large_max == 48000


@pytest.mark.unit
class TestRequestParamsDropLists:
    def test_valid_profiles_pass_validation(self) -> None:
        fake_settings = {
            "llm": {
                "request_params": {
                    "litellm": {"drop": {"my-gateway-alias": ["temperature", "top_p"]}},
                    "default": {"drop": ["frequency_penalty"]},
                }
            }
        }
        validate_llm_request_params(fake_settings)

    @pytest.mark.parametrize("bad_profile", ["litelm", "open_ai", "claude", "unknown-provider", "openai"])
    def test_unsupported_profile_fails_startup_validation(self, bad_profile: str) -> None:
        fake_settings = {
            "llm": {
                "request_params": {
                    bad_profile: {"drop": {"my-model": ["temperature"]}},
                }
            }
        }
        with pytest.raises(ValueError, match="Unknown \\[llm\\.request_params"):
            validate_llm_request_params(fake_settings)

    def test_unknown_key_inside_profile_fails_validation(self) -> None:
        fake_settings = {
            "llm": {
                "request_params": {
                    "litellm": {"drops": {"my-model": ["temperature"]}},
                }
            }
        }
        with pytest.raises(ValueError, match="Unknown key"):
            validate_llm_request_params(fake_settings)

    def test_malformed_drop_value_fails_validation(self) -> None:
        fake_settings = {
            "llm": {
                "request_params": {
                    "litellm": {"drop": {"my-model": "temperature"}},
                }
            }
        }
        with pytest.raises(ValueError, match="must be a list"):
            validate_llm_request_params(fake_settings)

    def test_get_dropped_request_params_matches_exact_suffix_wildcard_and_default(self) -> None:
        fake_settings = {
            "llm": {
                "request_params": {
                    "default": {"drop": {"*": ["presence_penalty"]}},
                    "litellm": {
                        "drop": {
                            "my-custom-alias": ["temperature"],
                            "provider/exact-model": ["top_p"],
                        }
                    },
                }
            }
        }
        assert get_dropped_request_params("litellm", "azure/my-custom-alias", fake_settings) == (
            "presence_penalty",
            "temperature",
        )
        assert get_dropped_request_params("litellm", "provider/exact-model", fake_settings) == (
            "presence_penalty",
            "top_p",
        )
        assert get_dropped_request_params("litellm", "other-model", fake_settings) == ("presence_penalty",)
        assert get_dropped_request_params("openai", "other-model", fake_settings) == ()


@pytest.mark.unit
class TestReasoningChatLiteLLMThinkingAndCache:
    @pytest.mark.parametrize(
        ("model_extra", "drop_thinking", "expected_limit", "expected_thinking"),
        [
            pytest.param({}, False, 12000, {"type": "enabled", "budget_tokens": 8000}, id="default"),
            pytest.param({}, True, 12000, None, id="dropped"),
            pytest.param(
                {"thinking": {"type": "enabled", "budget_tokens": 20000}},
                False,
                24000,
                {"type": "enabled", "budget_tokens": 20000},
                id="larger-model-budget",
            ),
            pytest.param(
                {"model_kwargs": {"thinking": {"type": "enabled", "budget_tokens": 2000}}},
                False,
                6000,
                {"type": "enabled", "budget_tokens": 2000},
                id="smaller-model-budget",
            ),
            pytest.param(
                {"thinking": {"type": "disabled"}}, False, 4000, {"type": "disabled"}, id="disabled"
            ),
        ],
    )
    def test_gateway_serializes_thinking_and_signed_tool_history(
        self,
        monkeypatch: pytest.MonkeyPatch,
        model_extra: dict,
        drop_thinking: bool,
        expected_limit: int,
        expected_thinking: dict | None,
    ) -> None:
        signed_block = {"type": "thinking", "thinking": "Call the tool.", "signature": "test-signature"}
        tool_call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": "{}"},
        }
        requests = []

        class GatewayHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                turn1 = len(requests) == 1
                message = {"role": "assistant", "content": "It is sunny."}
                if turn1:
                    message.update(content="", thinking_blocks=[signed_block], tool_calls=[tool_call])
                body = json.dumps(
                    {
                        "id": "test-completion",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "my-claude-alias",
                        "choices": [
                            {
                                "index": 0,
                                "message": message,
                                "finish_reason": "tool_calls" if turn1 else "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        drops = ("top_p", "thinking") if drop_thinking else ("top_p",)
        monkeypatch.setattr(
            "cuga.backend.llm.request_params.load_thinking_config",
            lambda: ThinkingConfig(enabled=True, budget_tokens=8000),
        )
        monkeypatch.setattr("cuga.backend.llm.request_params.get_dropped_request_params", lambda *_: drops)
        manager = LLMManager()
        with ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                model_settings = {
                    "platform": "litellm",
                    "model": "my-claude-alias",
                    "url": f"http://127.0.0.1:{server.server_port}",
                    "api_key": "test-key",  # pragma: allowlist secret
                    "max_tokens": 4000,
                    "temperature": 0.4,
                    "timeout": 5,
                    "extra_params": model_extra,
                }
                model = manager.get_model(model_settings)
                messages = [HumanMessage(content="What is the weather?")]
                extra_body = {"top_p": 0.5}
                if drop_thinking:
                    extra_body["thinking"] = {"type": "enabled", "budget_tokens": 8000}
                reply = model.invoke(messages, extra_body=extra_body)
                assert reply.additional_kwargs["thinking_blocks"] == [signed_block]
                followup = [*messages, reply, ToolMessage(content="Sunny", tool_call_id="call_1")]
                reused_model = manager.get_model(model_settings)
                assert reused_model is model
                assert (
                    asyncio.run(reused_model.ainvoke(followup, extra_body=extra_body)).content
                    == "It is sunny."
                )
            finally:
                server.shutdown()
                thread.join()
                manager.clear_models()

        assert len(requests) == 2
        for request in requests:
            assert request["max_tokens"] == expected_limit
            if expected_thinking == {"type": "disabled"}:
                assert request["temperature"] == 0.4
            else:
                assert "temperature" not in request
            assert "top_p" not in request
            if drop_thinking or expected_thinking == {"type": "disabled"}:
                # A disabled override is not moved into the gateway body, so nothing is sent.
                assert "thinking" not in request
            else:
                assert request["thinking"] == expected_thinking
        assert requests[1]["messages"][1]["thinking_blocks"] == [signed_block]

    def test_thinking_blocks_preserved_and_sent_back_on_next_turn(self) -> None:
        cls = _get_reasoning_chat_litellm()
        assert cls is not None

        model = cls(
            model="anthropic/claude-sonnet-4-5",
            max_retries=0,
            resilience_config=ResilienceConfig(deadline_s=30, max_backoff_s=1, base_backoff_s=0.01),
        )
        signed_block = _FakeThinkingBlock(
            type="thinking",
            thinking="Let me call the weather tool first.",
            signature="sig_abc123",
        )
        turn1_response = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "thinking_blocks": [signed_block],
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city": "NYC"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
        turn2_response = {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "It is 72F in NYC."},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 150, "completion_tokens": 12},
        }
        sync_mock = MagicMock(side_effect=[turn1_response, turn2_response])
        model.client = SimpleNamespace(completion=sync_mock, acompletion=AsyncMock())

        # Turn 1: thinking_blocks are preserved as dicts on AIMessage.additional_kwargs
        ai_msg = model.invoke([HumanMessage(content="What is the weather in NYC?")])
        assert isinstance(ai_msg, AIMessage)
        assert ai_msg.additional_kwargs["thinking_blocks"] == [
            {
                "type": "thinking",
                "thinking": "Let me call the weather tool first.",
                "signature": "sig_abc123",
            }
        ]

        # Turn 2: thinking_blocks are sent back on the assistant message dict
        model.invoke(
            [
                HumanMessage(content="What is the weather in NYC?"),
                ai_msg,
                ToolMessage(content="72F sunny", tool_call_id="call_1"),
            ]
        )
        sent_messages = sync_mock.call_args.kwargs["messages"]
        assistant_dicts = [m for m in sent_messages if m.get("role") == "assistant"]
        assert len(assistant_dicts) == 1
        assert assistant_dicts[0]["thinking_blocks"] == [
            {
                "type": "thinking",
                "thinking": "Let me call the weather tool first.",
                "signature": "sig_abc123",
            }
        ]

    def test_nested_prompt_tokens_details_pydantic_restores_cache_counts(self) -> None:
        cls = _get_reasoning_chat_litellm()
        assert cls is not None
        model = cls(model="openai/gpt-4o", max_retries=0)

        response = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 50,
                "prompt_tokens_details": _FakePromptTokensDetails(
                    cached_tokens=800,
                    cache_creation_tokens=120,
                ),
            },
        }
        chat_result = model._create_chat_result(response)
        msg = chat_result.generations[0].message
        assert isinstance(msg, AIMessage)
        assert msg.usage_metadata is not None
        assert msg.usage_metadata["input_token_details"]["cache_read"] == 800
        assert msg.usage_metadata["input_token_details"]["cache_creation"] == 120

    def test_dropped_params_removed_from_sync_and_async_calls(self) -> None:
        cls = _get_reasoning_chat_litellm()
        assert cls is not None
        model = cls(
            model="custom-gateway-alias",
            temperature=0.7,
            dropped_params=("temperature", "top_p"),
            max_retries=0,
            resilience_config=ResilienceConfig(deadline_s=30, max_backoff_s=1, base_backoff_s=0.01),
        )
        fake_response = {
            "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        sync_mock = MagicMock(return_value=fake_response)
        async_mock = AsyncMock(return_value=fake_response)
        model.client = SimpleNamespace(completion=sync_mock, acompletion=async_mock)

        model.invoke([HumanMessage(content="hi")], top_p=0.9)
        assert "temperature" not in sync_mock.call_args.kwargs
        assert "top_p" not in sync_mock.call_args.kwargs

        asyncio.run(model.ainvoke([HumanMessage(content="hi")], top_p=0.9))
        assert "temperature" not in async_mock.call_args.kwargs
        assert "top_p" not in async_mock.call_args.kwargs

    def test_llm_manager_wires_thinking_and_drop_list_and_preserves_floor(self) -> None:
        mgr = LLMManager()
        mgr.clear_models()
        try:
            with (
                patch("cuga.backend.llm.models.resolve_secret", return_value="test-key"),
                patch(
                    "cuga.backend.llm.request_params.load_thinking_config",
                    return_value=ThinkingConfig(enabled=True, budget_tokens=8000),
                ),
                patch(
                    "cuga.backend.llm.request_params.get_dropped_request_params",
                    return_value=("top_p",),
                ),
            ):
                model = mgr.get_model(
                    {
                        "platform": "litellm",
                        "model": "anthropic/claude-sonnet-4-5",
                        "max_tokens": 4000,
                        "temperature": 0.2,
                        "top_p": 0.9,
                        "api_key": "test-key",  # pragma: allowlist secret
                        "url": "http://localhost:4000",
                    }
                )
            assert model.max_tokens == 12000  # 4000 + 8000 preserved through _update_model_parameters
            assert model.temperature is None  # suppressed for Anthropic thinking and not re-added
            assert model.model_kwargs["thinking"] == {"type": "enabled", "budget_tokens": 8000}
            assert "temperature" in model.dropped_params
            assert "top_p" in model.dropped_params
        finally:
            mgr.clear_models()

    def test_effort_mode_sends_extra_params_reasoning_effort_and_no_temperature(self) -> None:
        """A per-model reasoning_effort in extra_params is sent through model_kwargs, not dropped."""
        mgr = LLMManager()
        mgr.clear_models()
        try:
            with (
                patch("cuga.backend.llm.models.resolve_secret", return_value="test-key"),
                patch(
                    "cuga.backend.llm.request_params.load_thinking_config",
                    return_value=ThinkingConfig(enabled=True, effort="high"),
                ),
            ):
                model = mgr.get_model(
                    {
                        "platform": "litellm",
                        "model": "anthropic/claude-sonnet-4-5",
                        "max_tokens": 400,
                        "temperature": 0.1,
                        "api_key": "test-key",  # pragma: allowlist secret
                        "extra_params": {"reasoning_effort": "low"},
                    }
                )
            assert model.model_kwargs["reasoning_effort"] == "low"
            assert "reasoning_effort" not in model._default_params or model._default_params.get(
                "reasoning_effort"
            ) in (None, "low")
            assert model.max_tokens == THINKING_EFFORT_MIN_MAX_TOKENS
            assert model.temperature is None
        finally:
            mgr.clear_models()

    def test_effort_mode_request_carries_reasoning_effort(self) -> None:
        """The request LiteLLM builds for effort mode carries reasoning_effort and no temperature."""
        import litellm

        cfg = ThinkingConfig(enabled=True, effort="high")
        kwargs, max_tokens, suppress_temp = resolve_thinking_params(
            cfg, configured_max_tokens=400, existing_extra={"reasoning_effort": "low"}
        )
        assert kwargs == {"reasoning_effort": "low"}
        assert suppress_temp is True
        built = litellm.utils.get_optional_params(
            model="my-gateway-alias",
            custom_llm_provider="openai",
            drop_params=True,
            max_tokens=max_tokens,
            **kwargs,
        )
        assert built.get("reasoning_effort") == "low"
        assert "temperature" not in built

    def test_gateway_thinking_from_model_kwargs_is_not_sent_while_thinking_is_off(self) -> None:
        """With [llm.thinking] off, a model's own thinking value behaves as before: the gateway route drops it."""
        mgr = LLMManager()
        mgr.clear_models()
        try:
            with (
                patch("cuga.backend.llm.models.resolve_secret", return_value="test-key"),
                patch(
                    "cuga.backend.llm.request_params.load_thinking_config",
                    return_value=ThinkingConfig(enabled=False),
                ),
            ):
                model = mgr.get_model(
                    {
                        "platform": "litellm",
                        "model": "my-claude-alias",
                        "max_tokens": 1000,
                        "temperature": 0.1,
                        "api_key": "test-key",  # pragma: allowlist secret
                        "url": "http://gateway.invalid:4000",
                        "extra_params": {
                            "model_kwargs": {"thinking": {"type": "enabled", "budget_tokens": 2048}}
                        },
                    }
                )
            assert model.thinking_from_config is False
            params = model._completion_params(
                {
                    "thinking": {"type": "enabled", "budget_tokens": 2048},
                    "custom_llm_provider": "openai",
                    "api_base": "http://gateway.invalid:4000",
                }
            )
            assert "extra_body" not in params
        finally:
            mgr.clear_models()

    @pytest.mark.parametrize(
        ("global_cfg", "model_extra", "expected_kwargs", "expected_max", "expected_suppress"),
        [
            pytest.param(
                ThinkingConfig(enabled=True, effort="high"),
                {"thinking": {"type": "disabled"}},
                {"thinking": {"type": "disabled"}},
                400,
                False,
                id="effort-mode-model-disables-thinking",
            ),
            pytest.param(
                ThinkingConfig(enabled=True, budget_tokens=8000),
                {"reasoning_effort": "low"},
                {"reasoning_effort": "low"},
                THINKING_EFFORT_MIN_MAX_TOKENS,
                True,
                id="budget-mode-model-uses-effort",
            ),
            pytest.param(
                ThinkingConfig(enabled=True, budget_tokens=8000),
                {"thinking": {"type": "adaptive"}},
                {"thinking": {"type": "adaptive"}},
                400,
                True,
                id="adaptive-thinking-is-on",
            ),
            pytest.param(
                ThinkingConfig(enabled=True, effort="high"),
                {"reasoning_effort": "none"},
                {"reasoning_effort": "none"},
                400,
                False,
                id="effort-none-is-off",
            ),
        ],
    )
    def test_per_model_override_of_either_kind_wins(
        self,
        global_cfg: ThinkingConfig,
        model_extra: dict,
        expected_kwargs: dict,
        expected_max: int,
        expected_suppress: bool,
    ) -> None:
        kwargs, max_tokens, suppress = resolve_thinking_params(
            global_cfg, configured_max_tokens=400, existing_extra=model_extra
        )
        assert kwargs == expected_kwargs
        assert max_tokens == expected_max
        assert suppress is expected_suppress

    def test_lazy_imports_preserved(self) -> None:
        """Importing models, resilience, and request_params must not eagerly import litellm."""
        code = (
            "import sys; "
            "import cuga.backend.llm.resilience; "
            "import cuga.backend.llm.request_params; "
            "import cuga.backend.llm.models; "
            "assert 'litellm' not in sys.modules, 'litellm eagerly imported'; "
            "assert 'langchain_litellm' not in sys.modules, 'langchain_litellm eagerly imported'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr

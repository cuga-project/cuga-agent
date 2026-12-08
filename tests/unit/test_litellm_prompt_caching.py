"""Unit tests for LiteLLM prompt-caching breakpoints and settings gating."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from cuga.backend.llm.litellm_caching import (
    MAX_CACHE_BREAKPOINTS,
    build_cache_control_injection_points,
    supports_litellm_prompt_caching,
)
from cuga.backend.llm.models import (
    LLMManager,
    _get_reasoning_chat_litellm,
    create_llm_from_config,
    set_current_llm_override,
)


@pytest.fixture(autouse=True)
def _no_base_url_from_environment(monkeypatch):
    # A base URL in the environment routes LiteLLM to a custom endpoint, which changes what these tests check.
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("LITELLM_API_BASE", raising=False)


@pytest.fixture(autouse=True)
def _reset_llm_manager():
    mgr = LLMManager()
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)
    yield
    mgr._models.clear()
    mgr._pre_instantiated_model = None
    set_current_llm_override(None)


@pytest.mark.unit
@pytest.mark.parametrize(
    "model_name, expected",
    [
        ("claude-sonnet-4-5", True),
        ("anthropic/claude-3-7-sonnet-20250219", True),
        ("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0", True),
        ("bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0", True),
        ("bedrock/amazon.nova-pro-v1:0", True),
        ("amazon.nova-lite-v1:0", True),
        ("ibm-granite/granite-4.0-1b", False),
        ("openai/gpt-4.1", False),
        ("openai/claude-sonnet-4-5", False),
        ("claude-local-alias", False),
        ("bedrock/amazon.nova-sonic-v1:0", False),
        ("gpt-oss-120b", False),
        ("meta-llama/llama-3.3-70b-instruct", False),
        ("", False),
        (None, False),
    ],
)
def test_supports_litellm_prompt_caching(model_name, expected):
    assert supports_litellm_prompt_caching(model_name) is expected


@pytest.mark.unit
def test_breakpoints_system_tools_and_two_history_points():
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First answer"},
        {"role": "user", "content": "Second question"},
        {"role": "assistant", "content": "Second answer"},
    ]
    points = build_cache_control_injection_points(messages, has_tools=True)

    assert len(points) == MAX_CACHE_BREAKPOINTS
    assert points == [
        {"location": "message", "index": 0},
        {"location": "tool_config"},
        {"location": "message", "index": 3},
        {"location": "message", "index": 4},
    ]


@pytest.mark.unit
def test_breakpoints_without_tools_omits_tool_config():
    messages = [
        {"role": "system", "content": "System prompt"},
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    points = build_cache_control_injection_points(messages, has_tools=False)

    assert points == [
        {"location": "message", "index": 0},
        {"location": "message", "index": 2},
        {"location": "message", "index": 3},
    ]


@pytest.mark.unit
def test_breakpoints_uses_end_of_system_prompt_when_multiple_system_messages():
    messages = [
        {"role": "system", "content": "System part 1"},
        {"role": "system", "content": "System part 2"},
        {"role": "user", "content": "Hello"},
    ]
    points = build_cache_control_injection_points(messages, has_tools=False)

    assert points == [
        {"location": "message", "index": 1},
        {"location": "message", "index": 2},
    ]


@pytest.mark.unit
def test_breakpoints_never_marks_tool_results_or_thinking_blocks():
    messages = [
        {"role": "system", "content": "System prompt"},
        {"role": "user", "content": "Run a tool"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "foo"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "tool output"},
        {"role": "assistant", "content": "Got the first output"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "internal thoughts"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c2", "content": "raw result"}]},
        {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "..."}]},
        {"role": "user", "content": "Execution output:\nA CodeAct result"},
        {"role": "user", "content": "Tool result (lookup):\nA replayed native result"},
    ]
    points = build_cache_control_injection_points(messages, has_tools=True)

    marked_indices = [p["index"] for p in points if p["location"] == "message"]
    assert marked_indices == [0, 1, 4]
    assert {"location": "tool_config"} in points
    assert len(points) <= MAX_CACHE_BREAKPOINTS


@pytest.mark.unit
def test_breakpoints_allows_mixed_thinking_followed_by_text_but_skips_trailing_thinking():
    messages = [
        {"role": "system", "content": "System"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "step 1"},
                {"type": "text", "text": "Visible answer"},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Partial"},
                {"type": "thinking", "thinking": "trailing thought"},
            ],
        },
    ]
    points = build_cache_control_injection_points(messages, has_tools=False)
    assert points == [
        {"location": "message", "index": 0},
        {"location": "message", "index": 1},
    ]


@pytest.mark.unit
def test_reasoning_chat_litellm_caching_off_by_default():
    cls = _get_reasoning_chat_litellm()
    if cls is None:
        pytest.skip("langchain_litellm not installed")

    model = cls(model="anthropic/claude-sonnet-4-5")
    assert model.prompt_caching_enabled is False

    fake_client = MagicMock()
    fake_client.completion.return_value = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    model.client = fake_client

    model.completion_with_retry(
        messages=[
            {"role": "system", "content": "System"},
            {"role": "user", "content": "Hi"},
        ]
    )
    sent_kwargs = fake_client.completion.call_args.kwargs
    assert "cache_control_injection_points" not in sent_kwargs


@pytest.mark.unit
def test_reasoning_chat_litellm_injects_breakpoints_sync_and_async():
    cls = _get_reasoning_chat_litellm()
    if cls is None:
        pytest.skip("langchain_litellm not installed")

    model = cls(model="anthropic/claude-sonnet-4-5", prompt_caching_enabled=True)
    fake_client = MagicMock()
    fake_client.completion.return_value = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    fake_client.acompletion = AsyncMock(
        return_value={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    )
    model.client = fake_client

    msgs = [
        {"role": "system", "content": "System"},
        {"role": "user", "content": "Hi"},
    ]
    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]

    model.completion_with_retry(messages=msgs, tools=tools)
    sent_sync = fake_client.completion.call_args.kwargs
    assert sent_sync["cache_control_injection_points"] == [
        {"location": "message", "index": 0},
        {"location": "tool_config"},
        {"location": "message", "index": 1},
    ]

    import asyncio

    asyncio.run(model.acompletion_with_retry(messages=msgs, tools=tools))
    sent_async = fake_client.acompletion.call_args.kwargs
    assert sent_async["cache_control_injection_points"] == sent_sync["cache_control_injection_points"]


@pytest.mark.unit
def test_reasoning_chat_litellm_skips_unsupported_model_even_when_flag_true():
    cls = _get_reasoning_chat_litellm()
    if cls is None:
        pytest.skip("langchain_litellm not installed")

    model = cls(model="ibm-granite/granite-4.0-1b", prompt_caching_enabled=True)
    fake_client = MagicMock()
    fake_client.completion.return_value = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    model.client = fake_client

    model.completion_with_retry(messages=[{"role": "user", "content": "Hi"}])
    assert "cache_control_injection_points" not in fake_client.completion.call_args.kwargs


@pytest.mark.unit
def test_llm_manager_litellm_prompt_caching_gated_by_setting_and_model():
    mgr = LLMManager()
    base_cfg = {
        "platform": "litellm",
        "model": "anthropic/claude-sonnet-4-5",
        "max_tokens": 1024,
        "temperature": 0.1,
        "api_key": "test-key",  # pragma: allowlist secret
    }

    # Off by default
    with patch("cuga.backend.llm.models._get_reasoning_chat_litellm") as mock_factory:
        mock_cls = mock_factory.return_value
        mock_cls.return_value = MagicMock()
        with patch.object(LLMManager, "_get_auth_headers", return_value={}):
            with patch("cuga.backend.llm.models.settings") as mock_settings:
                mock_settings.advanced_features.litellm_prompt_caching = False
                mgr._create_llm_instance(base_cfg)
        assert "prompt_caching_enabled" not in mock_cls.call_args.kwargs

    # On for known caching model
    with patch("cuga.backend.llm.models._get_reasoning_chat_litellm") as mock_factory:
        mock_cls = mock_factory.return_value
        mock_cls.return_value = MagicMock()
        with patch.object(LLMManager, "_get_auth_headers", return_value={}):
            with patch("cuga.backend.llm.models.settings") as mock_settings:
                mock_settings.advanced_features.litellm_prompt_caching = True
                mgr._create_llm_instance(base_cfg)
        assert mock_cls.call_args.kwargs["prompt_caching_enabled"] is True

    # On in settings, but unsupported model (e.g. strict OpenAI-compatible server) -> not enabled
    with patch("cuga.backend.llm.models._get_reasoning_chat_litellm") as mock_factory:
        mock_cls = mock_factory.return_value
        mock_cls.return_value = MagicMock()
        with patch.object(LLMManager, "_get_auth_headers", return_value={}):
            with patch("cuga.backend.llm.models.settings") as mock_settings:
                mock_settings.advanced_features.litellm_prompt_caching = True
                mgr._create_llm_instance({**base_cfg, "model": "ibm-granite/granite-4.0-1b"})
        assert "prompt_caching_enabled" not in mock_cls.call_args.kwargs


@pytest.mark.unit
@pytest.mark.parametrize("first_enabled", [False, True])
def test_llm_manager_caches_the_effective_prompt_caching_setting(first_enabled, monkeypatch):
    monkeypatch.delenv("LITELLM_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    manager = LLMManager()
    config = {"platform": "litellm", "model": "anthropic/claude-sonnet-4-5", "max_tokens": 1024}
    with (
        patch.object(manager, "_get_auth_headers", return_value={}),
        patch("cuga.backend.llm.models.settings") as cfg,
    ):
        cfg.advanced_features.litellm_prompt_caching = first_enabled
        first = manager.get_model(config)
        assert manager.get_model({**config, "prompt_caching": first_enabled}) is first
        cfg.advanced_features.litellm_prompt_caching = not first_enabled
        second = manager.get_model(config)
        assert manager.get_model({**config, "prompt_caching": not first_enabled}) is second
    assert first is not second
    assert first.prompt_caching_enabled is first_enabled
    assert second.prompt_caching_enabled is not first_enabled


@pytest.mark.unit
@pytest.mark.parametrize("model_id", ["amazon.nova-pro-v1:0", "amazon.nova-2-lite-v1:0"])
def test_nova_tool_requests_cache_only_system_and_messages(model_id):
    from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig

    model = _get_reasoning_chat_litellm()(model=f"bedrock/{model_id}", prompt_caching_enabled=True)
    fake_client = MagicMock()
    model.client = fake_client
    tools = [{"type": "function", "function": {"name": "example", "parameters": {"type": "object"}}}]
    messages = [{"role": "system", "content": "System"}, {"role": "user", "content": "Task"}]
    model.completion_with_retry(messages=messages, tools=tools)
    points = fake_client.completion.call_args.kwargs["cache_control_injection_points"]
    assert points == [{"location": "message", "index": 0}, {"location": "message", "index": 1}]
    request = AmazonConverseConfig().transform_request(
        model=model_id,
        messages=messages,
        optional_params={"tools": tools, "cache_control_injection_points": points},
        litellm_params={"drop_params": True},
        headers={},
    )
    assert all("cachePoint" not in tool for tool in request["toolConfig"]["tools"])


@pytest.mark.unit
@pytest.mark.parametrize("explicit_opt_in", [False, True])
@pytest.mark.parametrize(
    "base_url", ["https://gateway.example.invalid/v1", "https://gateway.example.invalid/v1/"]
)
def test_custom_endpoint_only_receives_cache_controls_with_explicit_opt_in(explicit_opt_in, base_url):
    config = {"provider": "litellm", "model": "claude-sonnet-4-5", "max_tokens": 1024, "base_url": base_url}
    if explicit_opt_in:
        config["prompt_caching"] = True
    with (
        patch.object(LLMManager, "_get_auth_headers", return_value={}),
        patch("cuga.backend.llm.models.settings") as cfg,
    ):
        cfg.secrets = None
        cfg.advanced_features.litellm_prompt_caching = True
        model = create_llm_from_config(config)

    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "response",
                "created": 0,
                "object": "chat.completion",
                "model": model.model,
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
            },
        )

    transport = httpx.MockTransport(respond)
    with openai.OpenAI(
        base_url=base_url,
        api_key="test-key",  # pragma: allowlist secret
        http_client=httpx.Client(transport=transport),
    ) as client:
        model.completion_with_retry(
            model=model.model,
            custom_llm_provider=model.custom_llm_provider,
            api_base=model.api_base,
            messages=[{"role": "system", "content": "System"}, {"role": "user", "content": "Task"}],
            client=client,
            drop_params=True,
        )

    assert len(sent) == 1
    assert any("cache_control" in message for message in sent[0]["messages"]) is explicit_opt_in


@pytest.mark.unit
def test_managed_litellm_config_can_opt_out_of_native_prompt_caching(monkeypatch):
    monkeypatch.delenv("LITELLM_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    config = {"provider": "litellm", "model": "anthropic/claude-sonnet-4-5", "max_tokens": 1024}
    with (
        patch.object(LLMManager, "_get_auth_headers", return_value={}),
        patch("cuga.backend.llm.models.settings") as cfg,
    ):
        cfg.secrets = None
        cfg.advanced_features.litellm_prompt_caching = True
        assert create_llm_from_config(config).prompt_caching_enabled
        assert not create_llm_from_config({**config, "prompt_caching": False}).prompt_caching_enabled

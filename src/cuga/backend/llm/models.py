import asyncio
import math
import re
import threading
import weakref
from datetime import date
from typing import Dict, Any, Optional, Mapping, TYPE_CHECKING
from urllib.parse import urlsplit
import hashlib
import json
import os

import httpx
import openai
from langchain_core.language_models.chat_models import BaseChatModel
from loguru import logger

if TYPE_CHECKING:
    from langchain_core.outputs import ChatResult

from cuga.backend.cuga_graph.utils.token_counter import ensure_model_context_profile
from cuga.backend.llm.load_test_mock import clone_load_test_mock_chat_model, is_mock_llm_enabled
from cuga.backend.secrets import resolve_secret
from cuga.backend.utils.consts import LOCAL_ORCHESTRATE_URL
from cuga.config import DEFAULT_LLM_HTTP_TIMEOUT, settings

# weakref.ref(loop) on watsonx APIClient for the loop the async httpx client is for.
_CUGA_ASYNC_LOOP_REF = "_cuga_async_loop_ref"


def _get_reasoning_chat_openai():
    """Lazy-load and return the ReasoningChatOpenAI class (cached after first call).

    No lock is needed: all callers run on the asyncio event loop (no OS threads
    reach ``_create_llm_instance``). The cooperative scheduler cannot context-switch
    in the middle of the synchronous ``class`` statement, so the double-checked
    cache read/write is safe.
    """
    if _get_reasoning_chat_openai._cls is not None:
        return _get_reasoning_chat_openai._cls

    from langchain_openai import ChatOpenAI
    from langchain_core.messages import AIMessage

    class ReasoningChatOpenAI(ChatOpenAI):
        """ChatOpenAI subclass that preserves non-standard reasoning fields.

        LangChain's _convert_dict_to_message only forwards function_call, tool_calls,
        and audio into additional_kwargs. Models that return reasoning_content (e.g.
        DeepSeek-style or self-hosted reasoning models) have that field silently
        dropped. This subclass rescues it by post-processing the raw response dict.
        """

        def _create_chat_result(
            self,
            response: "dict | openai.BaseModel",
            generation_info: "dict | None" = None,
        ) -> "ChatResult":
            result = super()._create_chat_result(response, generation_info)
            response_dict = response if isinstance(response, dict) else response.model_dump()
            choices = response_dict.get("choices") or []
            for i, res in enumerate(choices):
                if i >= len(result.generations):
                    break
                raw_msg = res.get("message") or {}
                # Providers disagree on the field name: DeepSeek-style endpoints use
                # ``reasoning_content``, Mistral on RITS uses ``reasoning``. Accept
                # either, or the trace is silently lost.
                reasoning = raw_msg.get("reasoning_content") or raw_msg.get("reasoning")
                if reasoning and isinstance(result.generations[i].message, AIMessage):
                    result.generations[i].message.additional_kwargs.setdefault("reasoning_content", reasoning)
            return result

    _get_reasoning_chat_openai._cls = ReasoningChatOpenAI
    return ReasoningChatOpenAI


_get_reasoning_chat_openai._cls = None  # type: ignore[attr-defined]


def _get_reasoning_chat_litellm():
    """Lazy-load and return the ReasoningChatLiteLLM class, or None if langchain_litellm is missing.

    No lock is needed: same reasoning as ``_get_reasoning_chat_openai`` — all callers
    are on the asyncio event loop with no OS-thread exposure to this path.
    """
    if _get_reasoning_chat_litellm._loaded:
        return _get_reasoning_chat_litellm._cls

    try:
        from langchain_litellm import ChatLiteLLM as _ChatLiteLLMBase
        from langchain_core.messages import AIMessage
        from cuga.backend.llm.resilience import (
            ResilienceConfig,
            execute_with_retry_async,
            execute_with_retry_sync,
            load_resilience_config,
        )

        class ReasoningChatLiteLLM(_ChatLiteLLMBase):
            """LiteLLM chat model with retry resilience, thinking blocks, cache counts, and param drops.

            - Applies exponential backoff + jitter + ``Retry-After`` + total deadline
              to both sync and async completion calls.
            - Preserves ``reasoning_content`` and signed ``thinking_blocks`` on AIMessage
              and forwards ``thinking_blocks`` back on subsequent turns (required by
              Anthropic extended thinking with tool use).
            - Restores nested ``prompt_tokens_details`` cache counts when LiteLLM returns
              them as a Pydantic model rather than a dict.
            - Drops configured per-model request parameters before calling LiteLLM.
            - Optionally injects LiteLLM ``cache_control_injection_points`` when
              ``prompt_caching_enabled`` is True and the model supports caching.
            """

            resilience_config: Optional[ResilienceConfig] = None
            dropped_params: tuple[str, ...] = ()
            min_max_tokens: Optional[int] = None
            prompt_caching_enabled: bool = False
            prompt_caching_opt_in_api_base: Optional[str] = None
            # True when [llm.thinking] resolved the thinking parameter for this model.
            thinking_from_config: bool = False

            def _resolved_resilience_config(self) -> ResilienceConfig:
                if self.resilience_config is not None:
                    return self.resilience_config
                return load_resilience_config()

            def _strip_dropped_params(self, params: Dict[str, Any]) -> None:
                if not self.dropped_params:
                    return
                for key in self.dropped_params:
                    params.pop(key, None)
                extra_body = params.get("extra_body")
                if isinstance(extra_body, Mapping):
                    params["extra_body"] = {
                        key: value for key, value in extra_body.items() if key not in self.dropped_params
                    }

            def _completion_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
                self._strip_dropped_params(params)
                if (
                    self.thinking_from_config
                    and params.get("custom_llm_provider") == "openai"
                    and params.get("api_base")
                ):
                    # The OpenAI-compatible LiteLLM route filters Anthropic's top-level
                    # thinking parameter. Send it as a gateway-specific body field, but only
                    # when [llm.thinking] set it; otherwise LiteLLM drops it, as before.
                    thinking = params.pop("thinking", None)
                    if thinking is not None and "extra_body" not in self.dropped_params:
                        extra_body = dict(params.get("extra_body") or {})
                        extra_body.setdefault("thinking", thinking)
                        params["extra_body"] = extra_body
                params.setdefault("num_retries", 0)
                return params

            def _inject_cache_control_points(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
                if not self.prompt_caching_enabled:
                    return kwargs
                if "cache_control_injection_points" in kwargs:
                    return kwargs
                from cuga.backend.llm.litellm_caching import (
                    build_cache_control_injection_points,
                    litellm_prompt_caching_capabilities,
                )

                api_base = kwargs.get("base_url") or kwargs.get("api_base") or self.api_base
                include_tools = False
                if api_base:
                    # A custom endpoint must opt in to the message cache-control format.
                    if api_base.rstrip("/") != self.prompt_caching_opt_in_api_base:
                        return kwargs
                else:
                    model_id = kwargs.get("model") or self.model_name or self.model
                    capabilities = litellm_prompt_caching_capabilities(model_id)
                    if capabilities is None:
                        return kwargs
                    provider, supports_tool_breakpoint = capabilities
                    requested_provider = kwargs.get("custom_llm_provider") or self.custom_llm_provider
                    if requested_provider and requested_provider != provider:
                        return kwargs
                    include_tools = supports_tool_breakpoint and bool(kwargs.get("tools"))

                points = build_cache_control_injection_points(
                    kwargs.get("messages") or [],
                    has_tools=include_tools,
                )
                if not points:
                    return kwargs
                return {**kwargs, "cache_control_injection_points": points}

            def completion_with_retry(self, run_manager: Any = None, **kwargs: Any) -> Any:
                # Cache points are added once, outside the retry loop, so every attempt sends the same request.
                kwargs = self._inject_cache_control_points(kwargs)
                return execute_with_retry_sync(
                    self.client.completion,
                    config=self._resolved_resilience_config(),
                    kwargs=self._completion_params(kwargs),
                )

            async def acompletion_with_retry(self, run_manager: Any = None, **kwargs: Any) -> Any:
                kwargs = self._inject_cache_control_points(kwargs)
                return await execute_with_retry_async(
                    self.client.acompletion,
                    config=self._resolved_resilience_config(),
                    kwargs=self._completion_params(kwargs),
                )

            def _create_message_dicts(
                self, messages: Any, stop: Optional[list[str]]
            ) -> tuple[list[Dict[str, Any]], Dict[str, Any]]:
                message_dicts, params = super()._create_message_dicts(messages, stop)
                for msg, msg_dict in zip(messages, message_dicts):
                    if isinstance(msg, AIMessage):
                        thinking_blocks = msg.additional_kwargs.get("thinking_blocks")
                        if thinking_blocks:
                            msg_dict["thinking_blocks"] = thinking_blocks
                self._strip_dropped_params(params)
                return message_dicts, params

            def _create_chat_result(self, response: Mapping[str, Any]) -> "ChatResult":
                result = super()._create_chat_result(response)
                choices = (
                    response.get("choices")
                    if isinstance(response, Mapping)
                    else getattr(response, "choices", None)
                ) or []
                for i, res in enumerate(choices):
                    if i >= len(result.generations):
                        break
                    raw_msg = (
                        res.get("message") if isinstance(res, Mapping) else getattr(res, "message", None)
                    ) or {}
                    gen_msg = result.generations[i].message
                    if not isinstance(gen_msg, AIMessage):
                        continue
                    reasoning = (
                        raw_msg.get("reasoning_content")
                        if isinstance(raw_msg, Mapping)
                        else getattr(raw_msg, "reasoning_content", None)
                    )
                    if reasoning:
                        gen_msg.additional_kwargs.setdefault("reasoning_content", reasoning)
                    raw_thinking_blocks = (
                        raw_msg.get("thinking_blocks")
                        if isinstance(raw_msg, Mapping)
                        else getattr(raw_msg, "thinking_blocks", None)
                    )
                    if raw_thinking_blocks:
                        normalized_blocks = [
                            blk.model_dump()
                            if hasattr(blk, "model_dump")
                            else dict(blk)
                            if isinstance(blk, Mapping)
                            else blk
                            for blk in raw_thinking_blocks
                        ]
                        gen_msg.additional_kwargs["thinking_blocks"] = normalized_blocks

                # Restore nested prompt_tokens_details cache counts when LiteLLM returns
                # a Pydantic model instead of a plain dict (langchain_litellm skips non-dicts).
                token_usage = (
                    response.get("usage")
                    if isinstance(response, Mapping)
                    else getattr(response, "usage", None)
                )
                if token_usage is not None:
                    prompt_details = (
                        token_usage.get("prompt_tokens_details")
                        if isinstance(token_usage, Mapping)
                        else getattr(token_usage, "prompt_tokens_details", None)
                    )
                    if prompt_details is not None:
                        cached_tokens = (
                            prompt_details.get("cached_tokens")
                            if isinstance(prompt_details, Mapping)
                            else getattr(prompt_details, "cached_tokens", None)
                        )
                        cache_creation_tokens = (
                            prompt_details.get("cache_creation_tokens")
                            if isinstance(prompt_details, Mapping)
                            else getattr(prompt_details, "cache_creation_tokens", None)
                        )
                        if cached_tokens is not None or cache_creation_tokens is not None:
                            for gen in result.generations:
                                if (
                                    not isinstance(gen.message, AIMessage)
                                    or gen.message.usage_metadata is None
                                ):
                                    continue
                                details = dict(gen.message.usage_metadata.get("input_token_details") or {})
                                if cached_tokens is not None and "cache_read" not in details:
                                    details["cache_read"] = int(cached_tokens)
                                if cache_creation_tokens is not None and "cache_creation" not in details:
                                    details["cache_creation"] = int(cache_creation_tokens)
                                if details:
                                    gen.message.usage_metadata["input_token_details"] = details
                return result

        _get_reasoning_chat_litellm._cls = ReasoningChatLiteLLM
    except ImportError:
        _get_reasoning_chat_litellm._cls = None

    _get_reasoning_chat_litellm._loaded = True
    return _get_reasoning_chat_litellm._cls


_get_reasoning_chat_litellm._loaded = False  # type: ignore[attr-defined]
_get_reasoning_chat_litellm._cls = None  # type: ignore[attr-defined]


def _get_chat_wxo():
    """Lazy-load and return the ChatWxO class, or None if ibm_watsonx_orchestrate_sdk is missing.

    No lock is needed: same reasoning as ``_get_reasoning_chat_openai`` — all callers
    are on the asyncio event loop with no OS-thread exposure to this path.
    """
    if _get_chat_wxo._loaded:
        return _get_chat_wxo._cls

    try:
        from ibm_watsonx_orchestrate_sdk.langchain import ChatWxO

        _get_chat_wxo._cls = ChatWxO
    except ImportError:
        _get_chat_wxo._cls = None

    _get_chat_wxo._loaded = True
    return _get_chat_wxo._cls


_get_chat_wxo._loaded = False  # type: ignore[attr-defined]
_get_chat_wxo._cls = None  # type: ignore[attr-defined]

_ENV_REF_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_DEFAULT_LLM_HTTP_TIMEOUT = DEFAULT_LLM_HTTP_TIMEOUT


def _parse_timeout(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return None
    if timeout <= 0 or not math.isfinite(timeout):
        return None
    return timeout


def _normalize_secret(val: Optional[str]) -> Optional[str]:
    """If val looks like an env var ref (e.g. GROQ_API_KEY), resolve from os.environ.
    Prevents literal env names from being sent as credentials when resolve_secret
    returns a raw ref (e.g. plain scheme).
    """
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if _ENV_REF_PATTERN.match(s):
        actual = os.environ.get(s)
        return actual if actual else None
    return s


# Keys that must never be injected via Manage ``extra_params`` (auth / transport).
_BLOCKED_EXTRA_PARAM_KEYS = frozenset(
    {
        "api_key",
        "openai_api_key",
        "groq_api_key",
        "api_base",
        "openai_api_base",
        "base_url",
        "url",
        "default_headers",
        "http_client",
        "http_async_client",
        "client",
        "async_client",
        "headers",
        "authorization",
        "auth_type",
        "auth_header_name",
        "platform",
        "model",
        "model_name",
        "apikey_name",
    }
)

_OPTIONAL_SAMPLING_KEYS = (
    "top_p",
    "top_k",
    "frequency_penalty",
    "presence_penalty",
    "stop",
)


def _is_blocked_extra_key(key: str) -> bool:
    return key in _BLOCKED_EXTRA_PARAM_KEYS or key.lower() in _BLOCKED_EXTRA_PARAM_KEYS


def _sanitize_extra_value(value: Any) -> Any:
    """Recursively strip blocked auth/transport keys from nested extra_params values."""
    if isinstance(value, dict):
        return _safe_extra_params(value)
    if isinstance(value, list):
        return [_sanitize_extra_value(item) for item in value]
    return value


def _safe_extra_params(extra: Any) -> Dict[str, Any]:
    if not isinstance(extra, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, value in extra.items():
        if not isinstance(key, str):
            continue
        if _is_blocked_extra_key(key):
            continue
        out[key] = _sanitize_extra_value(value)
    return out


def _merge_optional_sampling(
    target: Dict[str, Any],
    model_settings: Mapping[str, Any],
    *,
    keys: tuple[str, ...] = ("top_p", "frequency_penalty", "presence_penalty", "stop"),
    include_extra: bool = True,
) -> None:
    """Copy explicitly set sampling knobs into client kwargs. Unset keys are skipped."""
    for key in keys:
        if key in model_settings and model_settings[key] is not None:
            target[key] = model_settings[key]
    if include_extra and model_settings.get("extra_params") is not None:
        target.update(_safe_extra_params(model_settings.get("extra_params")))


_WXO_LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def _is_local_wxo_url(url: Optional[str]) -> bool:
    """True only for an exact loopback host on the canonical local ADK port.

    Uses urllib.parse rather than string prefixes: "http://localhost.example.com"
    starts with "http://localhost" but is a different, real, remote host that a
    naive prefix check would misclassify as local — letting a keyless call
    reach it. Requires an exact hostname match, http scheme, and the same port
    as LOCAL_ORCHESTRATE_URL, not just "some port on a local-looking host".
    """
    if not url:
        return False
    try:
        parsed = urlsplit(url)
        canonical_port = urlsplit(LOCAL_ORCHESTRATE_URL).port
        return (
            parsed.scheme == "http"
            and parsed.hostname in _WXO_LOCAL_HOSTNAMES
            and parsed.port == canonical_port
        )
    except ValueError:
        return False


def _coerce_settings_dict(model_settings: Any) -> Dict[str, Any]:
    if isinstance(model_settings, dict):
        return model_settings
    to_dict = getattr(model_settings, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    return dict(model_settings)


def _resolve_max_tokens_from_llm_cfg(llm_cfg: Mapping[str, Any], toml_default: int) -> int:
    """Prefer Manage ``max_tokens`` when set; otherwise keep TOML/provider default."""
    if "max_tokens" not in llm_cfg or llm_cfg.get("max_tokens") is None:
        return toml_default
    try:
        value = int(llm_cfg["max_tokens"])
    except (TypeError, ValueError):
        return toml_default
    if value <= 0:
        return toml_default
    return value


_current_llm_override: Optional[Dict[str, Any]] = None


def get_current_llm_override() -> Optional[Dict[str, Any]]:
    return _current_llm_override


def set_current_llm_override(override: Optional[Dict[str, Any]]) -> None:
    global _current_llm_override
    _current_llm_override = override


class _ModelSettingsWrap:
    def __init__(self, d: dict):
        self._d = d

    def get(self, k: str, default: Any = None) -> Any:
        return self._d.get(k, default)

    def __contains__(self, k: object) -> bool:
        return k in self._d

    def __getitem__(self, k: str) -> Any:
        return self._d[k]

    def to_dict(self) -> dict:
        return self._d.copy()


class LLMManager:
    """Singleton class to manage LLM instances based on agent name and settings"""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self._models: Dict[str, Any] = {}
            self._pre_instantiated_model: Optional[BaseChatModel] = None
            self._initialized = True

    def convert_dates_to_strings(self, obj):
        if isinstance(obj, dict):
            return {k: self.convert_dates_to_strings(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self.convert_dates_to_strings(item) for item in obj]
        elif isinstance(obj, date):
            return obj.isoformat()
        else:
            return obj

    def set_llm(self, model: BaseChatModel) -> None:
        """Set a pre-instantiated model to use for all tasks

        Args:
            model: Pre-instantiated ChatOpenAI or BaseChatModel instance
        """
        if not isinstance(model, BaseChatModel):
            raise ValueError("Model must be an instance of BaseChatModel or its subclass")

        self._pre_instantiated_model = model
        logger.info(f"Pre-instantiated model set: {type(model).__name__}")

    def _update_model_parameters(
        self,
        model: BaseChatModel,
        temperature: float = 0.1,
        max_tokens: int = 1000,
        max_completion_tokens: Optional[int] = None,
    ) -> BaseChatModel:
        """Update model parameters (temperature, max_tokens, and max_completion_tokens) for the task

        Args:
            model: The model to update
            temperature: Temperature setting (default: 0.1)
            max_tokens: Maximum tokens for the task
            max_completion_tokens: Maximum completion tokens for the task (defaults to max_tokens if not provided)

        Returns:
            Updated model with new parameters
        """
        model_kwargs = {}
        if hasattr(model, 'model_kwargs') and model.model_kwargs is not None:
            model_kwargs = model.model_kwargs.copy()

        # Check if this is a reasoning model or drops temperature via request_params
        model_name = getattr(model, 'model_name', '') or getattr(model, 'model', '')
        is_reasoning = self._is_reasoning_model(model_name)
        dropped_params = getattr(model, 'dropped_params', ()) or ()
        drop_temperature = 'temperature' in dropped_params

        # Update temperature only for non-reasoning models that do not drop temperature
        if not is_reasoning and not drop_temperature:
            if hasattr(model, 'temperature'):
                logger.debug(f"Updating model temperature: {temperature}")
                if hasattr(model, 'model_kwargs') and model.model_kwargs is not None:
                    logger.debug(f"Model keys: {model.model_kwargs.keys()}")
                logger.debug(f"Model instance: {type(model)}")
                model.temperature = temperature
            elif 'temperature' in model_kwargs:
                model_kwargs['temperature'] = temperature
        else:
            logger.debug(f"Skipping temperature update for reasoning/dropped-param model: {model_name}")

        # Honor any thinking-raised output floor so get_model() does not shrink max_tokens back down.
        min_max_tokens = getattr(model, 'min_max_tokens', None)
        if isinstance(min_max_tokens, int) and min_max_tokens > max_tokens:
            max_tokens = min_max_tokens

        # Set max_completion_tokens (defaults to max_tokens if not provided)
        completion_tokens = max_completion_tokens if max_completion_tokens is not None else max_tokens
        if isinstance(min_max_tokens, int) and min_max_tokens > completion_tokens:
            completion_tokens = min_max_tokens

        # Update max_tokens
        if hasattr(model, 'max_tokens'):
            model.max_tokens = max_tokens
        elif 'max_tokens' in model_kwargs:
            model_kwargs['max_tokens'] = max_tokens

        # Update max_completion_tokens
        if hasattr(model, 'max_completion_tokens'):
            model.max_completion_tokens = completion_tokens
        elif 'max_completion_tokens' in model_kwargs:
            model_kwargs['max_completion_tokens'] = completion_tokens

        # Update model_kwargs if it exists
        if hasattr(model, 'model_kwargs') and model.model_kwargs is not None:
            model.model_kwargs = model_kwargs

        # ChatWatsonx sends nested params to the API, not the top-level pydantic fields.
        try:
            from langchain_ibm import ChatWatsonx

            if isinstance(model, ChatWatsonx):
                params = dict(model.params or {})
                if not is_reasoning:
                    params["temperature"] = temperature
                params["max_completion_tokens"] = completion_tokens
                model.params = params
        except ImportError:
            pass

        logger.debug(
            f"Updated model parameters: temperature={temperature}, max_tokens={max_tokens}, max_completion_tokens={completion_tokens}"
        )
        return model

    def clear_models(self) -> None:
        """Drop cached LLM instances (e.g. between pytest event loops)."""
        self._models.clear()
        self._pre_instantiated_model = None

    def clear_pre_instantiated_model(self) -> None:
        """Clear the pre-instantiated model and return to normal model creation"""
        self._pre_instantiated_model = None
        logger.info("Pre-instantiated model cleared, returning to normal model creation")

    @staticmethod
    def _watsonx_api_client(model: Any) -> Any:
        client = getattr(model, "watsonx_client", None)
        if client is not None:
            return client
        watsonx_model = getattr(model, "watsonx_model", None)
        return getattr(watsonx_model, "_client", None) if watsonx_model is not None else None

    @classmethod
    def _replace_watsonx_async_client(
        cls,
        client: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        old_owning_loop: Optional[asyncio.AbstractEventLoop],
    ) -> bool:
        try:
            from ibm_watsonx_ai._wrappers.httpx_wrapper import _get_async_httpx_client
        except ImportError:
            logger.debug("ibm_watsonx_ai httpx wrapper unavailable; cannot rebind async client")
            return False

        old_async = getattr(client, "_async_httpx_client", None)
        # Assign directly — the property setter schedules aclose via create_task on
        # the *current* loop, which fails when the previous pytest loop is closed.
        client._async_httpx_client = _get_async_httpx_client(client)
        setattr(client, _CUGA_ASYNC_LOOP_REF, weakref.ref(loop))
        cls._best_effort_aclose_async_client(old_async, old_owning_loop)
        return True

    @classmethod
    def _rebind_watsonx_async_client(cls, model: Any, loop: asyncio.AbstractEventLoop) -> bool:
        """Replace ChatWatsonx async httpx client if it was bound to another loop.

        Keeps the authenticated APIClient (avoids IAM re-auth). Returns True when
        a rebind happened.
        """
        try:
            from langchain_ibm import ChatWatsonx
        except ImportError:
            return False
        if not isinstance(model, ChatWatsonx):
            return False
        client = cls._watsonx_api_client(model)
        if client is None:
            return False

        async_client = getattr(client, "_async_httpx_client", None)
        client_closed = async_client is None or getattr(async_client, "is_closed", False)
        loop_ref = getattr(client, _CUGA_ASYNC_LOOP_REF, None)
        bound_loop = loop_ref() if loop_ref is not None else None

        if not client_closed and bound_loop is loop:
            return False

        if not client_closed and loop_ref is None:
            # First sighting under a running loop — tag without recreating.
            setattr(client, _CUGA_ASYNC_LOOP_REF, weakref.ref(loop))
            return False

        # Closed client (e.g. after fixture teardown aclose) or different/dead loop.
        if cls._replace_watsonx_async_client(client, loop, old_owning_loop=bound_loop):
            logger.debug("Rebound watsonx async httpx client for new event loop")
            return True
        return False

    @staticmethod
    def _best_effort_aclose_async_client(
        async_client: Any, owning_loop: Optional[asyncio.AbstractEventLoop]
    ) -> None:
        """Close a displaced AsyncClient on its owning loop when that loop is still open."""
        if async_client is None:
            return
        if owning_loop is None or owning_loop.is_closed():
            return
        try:
            if owning_loop.is_running():
                owning_loop.call_soon_threadsafe(lambda: owning_loop.create_task(async_client.aclose()))
            else:
                owning_loop.run_until_complete(async_client.aclose())
        except Exception as exc:
            logger.debug("Could not aclose displaced watsonx async httpx client: {}", exc)

    async def aclose_watsonx_async_clients(self) -> int:
        """Await-close cached watsonx async clients on the running loop (fixture teardown).

        After close, installs a fresh open client and clears the loop tag so the next
        test's rebind does not reuse a closed httpx client.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return 0

        closed = 0
        models = list(self._models.values())
        if self._pre_instantiated_model is not None:
            models.append(self._pre_instantiated_model)
        try:
            from langchain_ibm import ChatWatsonx
        except ImportError:
            return 0
        for model in models:
            if not isinstance(model, ChatWatsonx):
                continue
            client = self._watsonx_api_client(model)
            if client is None:
                continue
            loop_ref = getattr(client, _CUGA_ASYNC_LOOP_REF, None)
            bound = loop_ref() if loop_ref is not None else None
            if bound is not None and bound is not loop:
                continue
            async_client = getattr(client, "_async_httpx_client", None)
            if async_client is None:
                continue
            try:
                if not getattr(async_client, "is_closed", False):
                    await async_client.aclose()
                    closed += 1
            except Exception as exc:
                logger.debug("Could not aclose watsonx async httpx client on teardown: {}", exc)
            # Leave an open replacement; next test will tag it to its loop.
            try:
                from ibm_watsonx_ai._wrappers.httpx_wrapper import _get_async_httpx_client

                client._async_httpx_client = _get_async_httpx_client(client)
            except ImportError:
                pass
            if hasattr(client, _CUGA_ASYNC_LOOP_REF):
                delattr(client, _CUGA_ASYNC_LOOP_REF)
        return closed

    def rebind_async_clients_to_running_loop(self) -> int:
        """Rebind loop-bound async HTTP clients on cached models to the running loop.

        ChatWatsonx / ibm_watsonx_ai keep an ``httpx.AsyncClient`` that must not be
        reused across pytest-asyncio function-scoped loops. Prefer this over
        :meth:`clear_models` so IAM tokens stay cached.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return 0

        rebound = 0
        for model in list(self._models.values()):
            if self._rebind_watsonx_async_client(model, loop):
                rebound += 1
        if self._pre_instantiated_model is not None:
            if self._rebind_watsonx_async_client(self._pre_instantiated_model, loop):
                rebound += 1
        return rebound

    @staticmethod
    def _litellm_prompt_caching_enabled(
        model_settings: Dict[str, Any], model_name: str, base_url: str | None
    ) -> bool:
        explicit = model_settings.get("prompt_caching")
        if base_url:
            return explicit is True
        enabled = explicit
        if enabled is None:
            advanced = getattr(settings, "advanced_features", None)
            enabled = getattr(advanced, "litellm_prompt_caching", False)
        if enabled is not True:
            return False
        from cuga.backend.llm.litellm_caching import supports_litellm_prompt_caching

        return supports_litellm_prompt_caching(model_name)

    def _create_cache_key(self, model_settings: Dict[str, Any]) -> str:
        """Create a unique cache key from model settings including resolved values"""
        to_dict = getattr(model_settings, "to_dict", None)
        raw = to_dict() if callable(to_dict) else model_settings
        d = self.convert_dates_to_strings(raw)
        keys_to_delete = [key for key in d if "prompt" in key]

        for key in keys_to_delete:
            del d[key]

        # Add resolved values to ensure cache key reflects actual configuration
        platform = model_settings.get('platform')
        if platform:
            resolved_model_name = self._get_model_name(model_settings, platform)
            d['resolved_model_name'] = resolved_model_name
            d['resolved_api_version'] = self._get_api_version(model_settings, platform)
            d['resolved_base_url'] = self._get_base_url(model_settings, platform)
            d['resolved_http_timeout'] = self._get_http_timeout(model_settings)
            if platform == "litellm":
                from cuga.backend.llm.request_params import get_dropped_request_params, load_thinking_config

                d["resolved_prompt_caching"] = self._litellm_prompt_caching_enabled(
                    model_settings, d["resolved_model_name"], d["resolved_base_url"]
                )
                d["resolved_dropped_params"] = list(get_dropped_request_params(platform, resolved_model_name))
                thinking_cfg = load_thinking_config()
                d["resolved_thinking"] = {
                    "enabled": thinking_cfg.enabled,
                    "effort": thinking_cfg.effort,
                    "budget_tokens": thinking_cfg.budget_tokens,
                }

        settings_str = json.dumps(d, sort_keys=True)
        # CodeQL reports this line under the rule py/weak-sensitive-data-hashing,
        # as alert #170. That alert has been dismissed as a false positive rather
        # than fixed, because none of the available fixes is an improvement.
        # Recording the reasoning here so it does not have to be worked out again:
        #
        # * The rule is asking for a password-hashing function that is slow on
        #   purpose, such as bcrypt, scrypt, argon2 or PBKDF2. SHA-256 does not
        #   satisfy it, and neither did MD5, so changing the algorithm does not
        #   help. This was checked by running CodeQL locally.
        # * A slow password-hashing function is the wrong tool here. This runs
        #   every time a model is requested, and those functions take upwards of
        #   100 milliseconds by design. They also need a random value mixed in,
        #   which would change the result on every call, so the cache would never
        #   find anything.
        # * Passing usedforsecurity=False, which normally tells tools that a hash
        #   is not being used for security, has no effect: CodeQL does not read
        #   that argument in any language. See github/codeql issue 13637, open
        #   since 2023.
        # * Removing the credential from the data before hashing does not work
        #   either. CodeQL follows values held in a dictionary by their key, and
        #   it does not treat assigning to a key that is worked out at runtime as
        #   replacing what was there, so it still considers the credential
        #   present. Also checked by running CodeQL locally.
        #
        # The report is a false positive in terms of what it would let someone do.
        # This value is only used as a key in the self._models dictionary. It is
        # never saved, never sent anywhere, and never compared against a stored
        # value, and it is held in the same memory as the credential it was made
        # from, so anyone able to read it can already read the credential itself.
        #
        # SHA-256 is used in place of MD5 simply because there is no reason to
        # prefer MD5. It changes nothing that can be observed: the cache only
        # exists while the program is running and is rebuilt on every start.
        return hashlib.sha256(settings_str.encode()).hexdigest()

    def _get_model_name(self, model_settings: Dict[str, Any], platform: str) -> str:
        """Get model name: config (JSON) first, then env, then TOML."""
        config_model = model_settings.get("model")
        if config_model and str(config_model).strip():
            return str(config_model).strip()
        toml_model_name = model_settings.get('model_name')

        if platform == "openai":
            # For OpenAI, check environment variables
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                # Default fallback
                default_model = "gpt-4o"
                logger.info(f"No model_name specified, using default: {default_model}")
                return default_model
        elif platform == "groq":
            # For Groq, check environment variables
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for Groq: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                # Default fallback
                default_model = "openai/gpt-oss-20b"
                logger.info(f"No model_name specified, using default: {default_model}")
                return default_model
        elif platform == "wxo":
            # For watsonx Orchestrate, check environment variables
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for wxO: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                # Default fallback
                default_model = "watsonx/openai/gpt-oss-120b"
                logger.info(f"No model_name specified, using default: {default_model}")
                return default_model
        elif platform == "watsonx":
            # For WatsonX, check environment variables
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for WatsonX: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                # Default fallback for WatsonX
                default_model = "meta-llama/llama-4-maverick-17b-128e-instruct-fp8"
                logger.info(f"No model_name specified for WatsonX, using default: {default_model}")
                return default_model
        elif platform == "azure":
            # For Azure, check environment variables
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for Azure: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                # Default fallback for Azure
                default_model = "gpt-4o"
                logger.info(f"No model_name specified for Azure, using default: {default_model}")
                return default_model
        elif platform == "google-genai":
            # For Google GenAI, check environment variables
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for Google GenAI: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                # Default fallback for Google GenAI
                default_model = "gemini-1.5-pro"
                logger.info(f"No model_name specified for Google GenAI, using default: {default_model}")
                return default_model
        elif platform == "openrouter":
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for OpenRouter: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                default_model = "anthropic/claude-3.5-sonnet"
                logger.info(f"No model_name specified for OpenRouter, using default: {default_model}")
                return default_model
        elif platform == "minimax":
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for MiniMax: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                default_model = "MiniMax-M3"
                logger.info(f"No model_name specified for MiniMax, using default: {default_model}")
                return default_model
        elif platform == "litellm":
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for LiteLLM: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML: {toml_model_name}")
                return toml_model_name
            else:
                default_model = "gpt-4o"
                logger.info(f"No model_name specified for LiteLLM, using default: {default_model}")
                return default_model
        elif platform == "rits":
            env_model_name = os.environ.get('MODEL_NAME')
            if env_model_name:
                logger.info(f"Using MODEL_NAME from environment for RITS: {env_model_name}")
                return env_model_name
            elif toml_model_name:
                logger.debug(f"Using model_name from TOML for RITS: {toml_model_name}")
                return toml_model_name
            else:
                raise ValueError(
                    "model_name must be specified for platform rits "
                    "(set MODEL_NAME env var or model_name in the TOML)"
                )
        else:
            # For other platforms, use TOML or default
            if toml_model_name:
                return toml_model_name
            else:
                raise ValueError(f"model_name must be specified for platform: {platform}")

    def _get_api_version(self, model_settings: Dict[str, Any], platform: str) -> str:
        """Get API version with environment variable override support"""
        if platform == "litellm":
            return ""
        if platform == "openai":
            # Check environment variable first
            env_api_version = os.environ.get('OPENAI_API_VERSION')
            if env_api_version:
                logger.info(f"Using OPENAI_API_VERSION from environment: {env_api_version}")
                return env_api_version

            # Check TOML settings
            toml_api_version = model_settings.get('api_version')
            if toml_api_version:
                # Validate if it's a date type and transform to string
                if isinstance(toml_api_version, date):
                    toml_api_version = toml_api_version.isoformat()
                    logger.debug(f"Converted date to string: {toml_api_version}")
                logger.debug(f"Using api_version from TOML: {toml_api_version}")
                return toml_api_version

            return None
        else:
            # For other platforms, use TOML or default
            api_version = model_settings.get('api_version', "2024-08-06")
            # Validate if it's a date type and transform to string
            if isinstance(api_version, date):
                api_version = api_version.isoformat()
                logger.debug(f"Converted date to string: {api_version}")
            return api_version

    def _get_auth_headers(self, model_settings: Dict[str, Any], platform: str) -> Dict[str, str]:
        """Build auth headers for openai platform. Supports Bearer token and custom header-based auth.

        Config options:
        - auth_token: env var name; value used as Bearer token (Authorization: Bearer <value>)
        - api_key: env var name (alias for auth_token)
        - auth_header: env var name; value is full header value (e.g. "Bearer xyz")
        - default_headers: dict of header_name -> value; values starting with $ are env var names
        Env override: LLM_AUTH_HEADER (full header value, e.g. "Bearer <token>")
        """
        if platform != "openai":
            return {}

        headers: Dict[str, str] = {}
        to_dict = getattr(model_settings, "to_dict", lambda: model_settings)
        d = to_dict() if callable(to_dict) else model_settings

        config_api_key = d.get("api_key")
        if config_api_key and isinstance(config_api_key, str):
            val = _normalize_secret(resolve_secret(config_api_key))
            if val:
                headers["Authorization"] = val if val.lower().startswith("bearer ") else f"Bearer {val}"
                return headers

        if os.environ.get("LLM_AUTH_HEADER"):
            val = _normalize_secret(resolve_secret("LLM_AUTH_HEADER"))
            if val:
                headers["Authorization"] = val if val.lower().startswith("bearer ") else f"Bearer {val}"
                return headers

        token_env = d.get("auth_token") or d.get("api_key") or d.get("apikey_name")
        if token_env:
            token = _normalize_secret(resolve_secret(token_env))
            if token:
                headers["Authorization"] = f"Bearer {token}"
                return headers

        auth_header_env = d.get("auth_header")
        if isinstance(auth_header_env, str):
            val = _normalize_secret(resolve_secret(auth_header_env))
            if val:
                headers["Authorization"] = (
                    val if val.strip().lower().startswith("bearer ") else f"Bearer {val}"
                )
                return headers

        default_headers = d.get("default_headers")
        if isinstance(default_headers, dict):
            for k, v in default_headers.items():
                if isinstance(v, str) and v.startswith("$"):
                    v = _normalize_secret(resolve_secret(v[1:].strip())) or ""
                if v:
                    headers[k] = str(v)

        return headers

    def _get_base_url(self, model_settings: Dict[str, Any], platform: str) -> str:
        """Get base URL: config (JSON) first, then env, then TOML.

        Groq uses its own fixed endpoint — never apply a base URL for it.
        """
        # Groq SDK manages its own endpoint; any URL in config is ignored
        if platform == "groq":
            return None

        # wxO: let WXO_INSTANCE_URL env override the TOML so the tenant instance can be
        # swapped from .env without editing every per-role TOML block. Falls back to the
        # local ADK dev server (same port CUGA already knows as LOCAL_ORCHESTRATE_URL).
        if platform == "wxo":
            env_instance_url = os.environ.get('WXO_INSTANCE_URL')
            if env_instance_url and env_instance_url.strip():
                logger.info(f"Using WXO_INSTANCE_URL from environment: {env_instance_url.strip()}")
                return env_instance_url.strip()
            toml_url = (
                model_settings.get("instance_url")
                or model_settings.get("base_url")
                or model_settings.get("url")
            )
            if toml_url and str(toml_url).strip():
                logger.debug(f"Using instance_url from TOML for wxO: {toml_url}")
                return str(toml_url).strip()
            logger.info(f"No instance_url specified for wxO, defaulting to local: {LOCAL_ORCHESTRATE_URL}")
            return LOCAL_ORCHESTRATE_URL

        # RITS: let RITS_BASE_URL env override the TOML so model/endpoint can be
        # swapped from .env without editing every per-role TOML block.
        if platform == "rits":
            env_base_url = os.environ.get('RITS_BASE_URL')
            if env_base_url:
                logger.info(f"Using RITS_BASE_URL from environment: {env_base_url}")
                return env_base_url
            toml_url = model_settings.get("base_url") or model_settings.get("url")
            if toml_url and str(toml_url).strip():
                logger.debug(f"Using url from TOML for RITS: {toml_url}")
                return str(toml_url).strip()
            return None

        config_url = model_settings.get("base_url") or model_settings.get("url")
        if config_url and str(config_url).strip():
            return str(config_url).strip()
        if platform == "openai":
            # Check environment variable first
            env_base_url = os.environ.get('OPENAI_BASE_URL')
            if env_base_url:
                logger.info(f"Using OPENAI_BASE_URL from environment: {env_base_url}")
                return env_base_url

            # Check TOML settings (for litellm compatibility)
            toml_url = model_settings.get('url')
            if toml_url:
                logger.debug(f"Using url from TOML: {toml_url}")
                return toml_url

            # Default to None (uses OpenAI's default endpoint)
            logger.debug("No base URL specified, using OpenAI default endpoint")
            return None
        elif platform == "openrouter":
            env_base_url = os.environ.get('OPENROUTER_BASE_URL')
            if env_base_url:
                logger.info(f"Using OPENROUTER_BASE_URL from environment: {env_base_url}")
                return env_base_url

            # Check TOML settings
            toml_url = model_settings.get('url')
            if toml_url:
                logger.debug(f"Using url from TOML: {toml_url}")
                return toml_url

            # Default to None (will raise error later if not set)
            default_openrouter = "https://openrouter.ai/api/v1"
            logger.debug(
                f"No base URL specified for OpenRouter, will raise error if not set, falling back to: {default_openrouter}"
            )
            return default_openrouter
        elif platform == "minimax":
            env_base_url = os.environ.get('MINIMAX_BASE_URL')
            if env_base_url:
                logger.info(f"Using MINIMAX_BASE_URL from environment: {env_base_url}")
                return env_base_url

            # MiniMax exposes separate OpenAI-compatible endpoints for the
            # global English and China Chinese regions.  Keep the global
            # endpoint as the default while allowing deployments to select
            # the China endpoint explicitly.
            region = os.environ.get("MINIMAX_REGION", "global_en").lower()
            if region in {"cn", "cn_zh", "china"}:
                return "https://api.minimaxi.com/v1"

            # Check TOML settings
            toml_url = model_settings.get('url')
            if toml_url:
                logger.debug(f"Using url from TOML: {toml_url}")
                return toml_url

            default_minimax = "https://api.minimax.io/v1"
            logger.debug(f"No base URL specified for MiniMax, falling back to: {default_minimax}")
            return default_minimax
        elif platform == "litellm":
            env_base_url = os.environ.get('OPENAI_BASE_URL') or os.environ.get('LITELLM_API_BASE')
            if env_base_url:
                logger.info(f"Using base URL from environment for LiteLLM: {env_base_url}")
                return env_base_url
            toml_url = model_settings.get('url')
            if toml_url:
                logger.debug(f"Using url from TOML: {toml_url}")
                return toml_url
            return None
        else:
            # For other platforms, use TOML settings
            return model_settings.get('url')

    def _get_ssl_verify(self, model_settings: Dict[str, Any]) -> "bool | str":
        """Return the ssl verify value for httpx / litellm clients.

        Priority:
        1. disable_ssl flag (model_settings or CUGA_DISABLE_SSL env) → False
        2. ssl_ca_bundle in model_settings → cert path string
        3. CUGA_SSL_CA_BUNDLE env var → cert path string
        4. settings.connections.ssl_ca_bundle (TOML) → cert path string
        5. OPENAI_SSL_VERIFY=false env var → False
        6. Default → True
        """
        disable_ssl = model_settings.get("disable_ssl") or os.environ.get("CUGA_DISABLE_SSL", "").lower() in (
            "true",
            "1",
            "yes",
        )
        if disable_ssl:
            return False

        # Explicit verify=false via legacy env var
        if os.environ.get("OPENAI_SSL_VERIFY", "true").lower() in ("false", "0", "no"):
            return False

        # Per-model CA bundle from config dict
        ca_bundle = model_settings.get("ssl_ca_bundle")
        if ca_bundle and str(ca_bundle).strip():
            return str(ca_bundle).strip()

        # Global env var override
        env_bundle = os.environ.get("CUGA_SSL_CA_BUNDLE", "").strip()
        if env_bundle:
            return env_bundle

        # Global TOML setting via dynaconf
        try:
            toml_bundle = settings.connections.ssl_ca_bundle
            if toml_bundle and str(toml_bundle).strip():
                return str(toml_bundle).strip()
        except Exception:
            pass

        return True

    def _get_http_timeout(self, model_settings: Dict[str, Any]) -> float:
        """Return HTTP timeout (seconds) for OpenAI, Azure, OpenRouter, and LiteLLM clients.

        Other platforms (groq, watsonx, rits, google-genai) ignore this
        setting until wired separately.

        Priority:
        1. timeout in model_settings (per-agent TOML)
        2. CUGA_LLM_HTTP_TIMEOUT env var
        3. LLM_HTTP_TIMEOUT env var
        4. settings.connections.llm_http_timeout (TOML)
        5. Default (_DEFAULT_LLM_HTTP_TIMEOUT)
        """
        per_model = _parse_timeout(model_settings.get("timeout"))
        if per_model is not None:
            return per_model

        for env_var in ("CUGA_LLM_HTTP_TIMEOUT", "LLM_HTTP_TIMEOUT"):
            env_val = _parse_timeout(os.environ.get(env_var))
            if env_val is not None:
                logger.debug(f"Using {env_var} from environment: {env_val}")
                return env_val

        try:
            toml_timeout = _parse_timeout(settings.connections.llm_http_timeout)
            if toml_timeout is not None:
                return toml_timeout
        except (AttributeError, TypeError) as exc:
            logger.debug(f"Could not read connections.llm_http_timeout from settings: {exc}")

        return _DEFAULT_LLM_HTTP_TIMEOUT

    def _is_reasoning_model(self, model_name: str) -> bool:
        """Check if model is a reasoning model that doesn't support temperature.

        OpenAI reasoning models (o1/o3/o4, gpt-5*) reject non-default temperature.
        LiteLLM/Azure names often look like ``azure/gpt-5.6-terra`` — strip the
        provider prefix before matching.
        """
        if not model_name:
            return False
        name = model_name.strip().lower()
        if "/" in name:
            name = name.rsplit("/", 1)[-1]
        return name.startswith(("o1", "o3", "o4", "gpt-5"))

    def _create_llm_instance(self, model_settings: Dict[str, Any]):
        """Create LLM instance based on platform and settings"""
        model_settings = _coerce_settings_dict(model_settings)
        platform = model_settings.get('platform')
        temperature = model_settings.get('temperature', 0.7)
        max_tokens = model_settings.get('max_tokens')
        assert max_tokens is not None, "max_tokens must be specified"
        # Handle environment variable overrides
        model_name = self._get_model_name(model_settings, platform)
        api_version = self._get_api_version(model_settings, platform)
        base_url = self._get_base_url(model_settings, platform)
        http_timeout = self._get_http_timeout(model_settings)
        # Compute effective sampling values *after* reasoning-model suppression and
        # platform-specific overrides, so the INFO log reflects what is actually sent.
        is_reasoning = self._is_reasoning_model(model_name)
        effective_temperature = None if is_reasoning else temperature
        effective_top_p = (
            None
            if is_reasoning
            else (0.95 if platform == "rits-restricted" else model_settings.get('top_p', 1.0))
        )
        logger.info(
            f"Sampling config for {platform}/{model_name}: "
            f"temperature={effective_temperature}, top_p={effective_top_p}, "
            f"max_tokens={max_tokens}"
        )
        if platform == "azure":
            from langchain_openai import AzureChatOpenAI

            api_version = str(model_settings.get('api_version'))
            is_reasoning = self._is_reasoning_model(model_name)

            if is_reasoning:
                logger.debug(f"Creating AzureChatOpenAI reasoning model: {model_name} (no temperature)")
                llm = AzureChatOpenAI(
                    model_version=api_version,
                    timeout=http_timeout,
                    api_version="2025-04-01-preview",
                    azure_deployment=model_name + "-" + api_version,
                    max_completion_tokens=max_tokens,
                )
            else:
                logger.debug(f"Creating AzureChatOpenAI model: {model_name} - {api_version}")
                llm = AzureChatOpenAI(
                    timeout=http_timeout,
                    azure_deployment=model_name + "-" + api_version,
                    temperature=temperature,
                    top_p=model_settings.get('top_p', 1.0),
                    max_tokens=max_tokens,
                )
        elif platform == "openai":
            is_reasoning = self._is_reasoning_model(model_name)

            openai_params: Dict[str, Any] = {
                "model_name": model_name,
                "max_tokens": max_tokens,
                "timeout": http_timeout,
            }

            if not is_reasoning:
                openai_params["temperature"] = temperature
                # Only send top_p when explicitly configured. Some Bedrock Claude
                # models (e.g. opus-4-5/4-6, sonnet-4-5) reject requests that
                # specify both temperature and top_p.
                _merge_optional_sampling(
                    openai_params,
                    model_settings,
                    keys=("top_p", "frequency_penalty", "presence_penalty", "stop"),
                )
            else:
                logger.debug(f"Skipping temperature for reasoning model: {model_name}")
                _merge_optional_sampling(
                    openai_params,
                    model_settings,
                    keys=("stop",),
                    include_extra=True,
                )

            auth_headers = self._get_auth_headers(model_settings, platform)
            if auth_headers:
                openai_params["default_headers"] = auth_headers
                openai_params["openai_api_key"] = "dummy"
            else:
                apikey_ref = model_settings.get("api_key")
                if apikey_ref:
                    openai_params["openai_api_key"] = _normalize_secret(
                        resolve_secret(apikey_ref)
                    ) or os.environ.get(apikey_ref)
                else:
                    apikey_name = model_settings.get("apikey_name")
                    if apikey_name:
                        openai_params["openai_api_key"] = _normalize_secret(
                            resolve_secret(apikey_name)
                        ) or os.environ.get(apikey_name)

            if base_url:
                openai_params["openai_api_base"] = base_url

            ssl_verify = self._get_ssl_verify(model_settings)
            if ssl_verify is not True:
                openai_params["http_client"] = httpx.Client(verify=ssl_verify)
                openai_params["http_async_client"] = httpx.AsyncClient(verify=ssl_verify)

            llm = _get_reasoning_chat_openai()(**openai_params)
        elif platform == "groq":
            from langchain_groq import ChatGroq

            api_key = None
            apikey_ref = model_settings.get("api_key")
            if apikey_ref:
                api_key = _normalize_secret(resolve_secret(apikey_ref)) or os.environ.get(apikey_ref)
            if not api_key:
                api_key = _normalize_secret(resolve_secret("GROQ_API_KEY")) or os.environ.get("GROQ_API_KEY")
            logger.debug(f"Creating Groq model: {model_name}")
            groq_params: Dict[str, Any] = {
                "groq_api_key": api_key,
                "max_tokens": max_tokens,
                "model": model_name,
                "temperature": temperature,
            }
            # Groq supports top_p; skip OpenAI-style penalties that it rejects.
            _merge_optional_sampling(
                groq_params,
                model_settings,
                keys=("top_p", "stop"),
                include_extra=True,
            )
            llm = ChatGroq(**groq_params)
        elif platform == "wxo":
            ChatWxO = _get_chat_wxo()
            if ChatWxO is None:
                raise ImportError(
                    "platform 'wxo' requires the watsonx Orchestrate SDK: "
                    "pip install 'cuga[wxo]' (needs Python >= 3.11)"
                )

            api_key = None
            apikey_ref = model_settings.get("api_key")
            if apikey_ref:
                api_key = _normalize_secret(resolve_secret(apikey_ref)) or os.environ.get(apikey_ref)
            if not api_key:
                api_key = _normalize_secret(resolve_secret("WXO_API_KEY")) or os.environ.get("WXO_API_KEY")

            is_local = _is_local_wxo_url(base_url)
            if not api_key and not is_local:
                raise ValueError(
                    "wxO requires an API key for a remote instance. Set WXO_API_KEY "
                    "(Settings -> API details -> Generate API key in watsonx Orchestrate), "
                    "or point WXO_INSTANCE_URL at a local ADK dev server."
                )

            logger.debug(f"Creating wxO model: {model_name} (instance_url={base_url})")
            is_reasoning = self._is_reasoning_model(model_name)
            wxo_params: Dict[str, Any] = {
                "model": model_name,
                "instance_url": base_url,
                "api_key": api_key,
                "max_tokens": max_tokens,
                "timeout": http_timeout,
            }
            if not is_reasoning:
                wxo_params["temperature"] = temperature
                _merge_optional_sampling(
                    wxo_params,
                    model_settings,
                    keys=("top_p", "frequency_penalty", "presence_penalty", "stop"),
                )
            else:
                logger.debug(f"Skipping temperature for reasoning model: {model_name}")
                _merge_optional_sampling(
                    wxo_params,
                    model_settings,
                    keys=("stop",),
                )

            ssl_verify = self._get_ssl_verify(model_settings)
            if ssl_verify is not True:
                wxo_params["verify"] = ssl_verify
                # ChatWxO only builds a *sync* httpx.Client for `verify`; without an
                # explicit async client CUGA's async invoke/stream path would silently
                # ignore a disabled/custom CA.
                wxo_params["http_async_client"] = httpx.AsyncClient(verify=ssl_verify)

            llm = ChatWxO(**wxo_params)
        elif platform == "watsonx":
            from langchain_ibm import ChatWatsonx

            wx_gen_params: Dict[str, Any] = {
                "temperature": temperature,
                "max_completion_tokens": max_tokens,
            }
            # Watsonx generation params (not OpenAI penalty fields).
            _merge_optional_sampling(
                wx_gen_params,
                model_settings,
                keys=("top_p", "top_k", "stop"),
                include_extra=True,
            )
            watsonx_params: Dict[str, Any] = {"params": wx_gen_params}

            watsonx_url = model_settings.get("url")
            if watsonx_url:
                watsonx_params["url"] = watsonx_url

            deployment_id = model_settings.get("deployment_id")
            if deployment_id:
                # Deployment id is model-specific configuration representing
                # the id of a deployed model in production
                watsonx_params["deployment_id"] = deployment_id
            else:
                # model id is not used when using a deployment id
                watsonx_params["model_id"] = model_name

            space_id = os.getenv("WATSONX_SPACE_ID")
            project_id = os.getenv("WATSONX_PROJECT_ID")

            if space_id:
                watsonx_params["space_id"] = space_id
            elif project_id:
                watsonx_params["project_id"] = project_id
            else:
                raise ValueError("WatsonX requires WATSONX_SPACE_ID or WATSONX_PROJECT_ID to be set.")

            # LangChain masks the address in what it reports, so tell it to native OTel.
            watsonx_params["metadata"] = {"cuga_model_url": watsonx_url or os.getenv("WATSONX_URL")}
            llm = ChatWatsonx(**watsonx_params)
        elif platform == "rits":
            apikey_name = model_settings.get("apikey_name")
            api_key = _normalize_secret(resolve_secret(apikey_name)) if apikey_name else None
            if not api_key and apikey_name:
                api_key = os.environ.get(apikey_name)
            # RITS authenticates via the custom RITS_API_KEY header, not
            # Authorization: Bearer. Pass a dummy api_key so ChatOpenAI does not
            # also send the real key on the Authorization header — matches the
            # `openai` branch's pattern when auth_headers are in play.
            rits_params: Dict[str, Any] = {
                "api_key": "dummy" if api_key else None,
                "base_url": base_url,
                "max_tokens": max_tokens,
                "model": model_name,
                "seed": 42,
                "default_headers": {"RITS_API_KEY": api_key} if api_key else None,
            }
            if not is_reasoning:
                rits_params["temperature"] = temperature
                rits_params["top_p"] = model_settings.get('top_p', 1.0)
            # extra_params carries provider knobs the client has no field for —
            # notably reasoning_effort, which RITS honours per model. Without this
            # the TOML setting is silently dropped and the request runs at the
            # provider default (no reasoning).
            _merge_optional_sampling(
                rits_params,
                model_settings,
                keys=("frequency_penalty", "presence_penalty", "stop"),
                include_extra=True,
            )
            # REASONING_EFFORT env override, mirroring MODEL_NAME/RITS_BASE_URL:
            # lets a run switch effort without editing the profile. Supported
            # values differ per model — RITS rejects an unsupported level with a
            # 400 naming the ones it accepts.
            env_effort = os.environ.get("REASONING_EFFORT")
            if env_effort:
                rits_params["reasoning_effort"] = env_effort
                logger.info(f"Using REASONING_EFFORT from environment: {env_effort}")
            # Reasoning-preserving subclass, as the openai/openrouter/minimax
            # branches use: plain ChatOpenAI discards the provider's reasoning
            # field during message conversion.
            llm = _get_reasoning_chat_openai()(**rits_params)
        elif platform == "rits-restricted":
            from langchain_openai import ChatOpenAI

            api_key = _normalize_secret(resolve_secret("RITS_API_KEY_RESTRICT")) or os.environ.get(
                "RITS_API_KEY_RESTRICT"
            )
            llm = ChatOpenAI(
                api_key=api_key,
                base_url="http://nocodeui.sl.cloud9.ibm.com:4001",
                max_tokens=max_tokens,
                model=model_name,
                top_p=0.95,
                temperature=temperature,
                seed=42,
            )
        elif platform == "google-genai":
            from langchain_google_genai import ChatGoogleGenerativeAI

            logger.debug(f"Creating Google GenAI model: {model_name}")
            # Build ChatGoogleGenerativeAI parameters

            # Add API key if specified
            # apikey_name = model_settings.get("apikey_name")
            # if apikey_name:
            #     google_params["api_key"] = os.environ.get(apikey_name)

            llm = ChatGoogleGenerativeAI(
                api_key=_normalize_secret(resolve_secret("GOOGLE_API_KEY"))
                or os.environ.get("GOOGLE_API_KEY"),
                model=model_name,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        elif platform == "openrouter":
            logger.debug(f"Creating OpenRouter model: {model_name}")
            is_reasoning = self._is_reasoning_model(model_name)

            api_key = _normalize_secret(resolve_secret("OPENROUTER_API_KEY")) or os.environ.get(
                "OPENROUTER_API_KEY"
            )
            if not api_key:
                raise ValueError("OPENROUTER_API_KEY environment variable not set")

            openrouter_params: Dict[str, Any] = {
                "model_name": model_name,
                "max_tokens": max_tokens,
                "timeout": http_timeout,
                "openai_api_key": api_key,
                "openai_api_base": base_url,
            }

            if not is_reasoning:
                openrouter_params["temperature"] = temperature
                # Only send top_p when explicitly set (Bedrock/Claude via OpenAI-compatible).
                _merge_optional_sampling(
                    openrouter_params,
                    model_settings,
                    keys=("top_p", "frequency_penalty", "presence_penalty", "stop"),
                )
            else:
                logger.debug(f"Skipping temperature for reasoning model: {model_name}")
                _merge_optional_sampling(
                    openrouter_params,
                    model_settings,
                    keys=("stop",),
                )

            default_headers = {}
            site_url = model_settings.get("site_url") or os.environ.get("OPENROUTER_SITE_URL")
            app_name = model_settings.get("app_name") or os.environ.get("OPENROUTER_APP_NAME")
            if site_url:
                default_headers["HTTP-Referer"] = site_url
            if app_name:
                default_headers["X-Title"] = app_name
            if default_headers:
                openrouter_params["default_headers"] = default_headers

            llm = _get_reasoning_chat_openai()(**openrouter_params)
        elif platform == "minimax":
            logger.debug(f"Creating MiniMax model: {model_name}")
            is_reasoning = self._is_reasoning_model(model_name)

            api_key = _normalize_secret(resolve_secret("MINIMAX_API_KEY")) or os.environ.get(
                "MINIMAX_API_KEY"
            )
            if not api_key:
                raise ValueError("MINIMAX_API_KEY environment variable not set")

            minimax_params: Dict[str, Any] = {
                "model_name": model_name,
                "max_tokens": max_tokens,
                "timeout": http_timeout,
                "openai_api_key": api_key,
                "openai_api_base": base_url,
            }

            if not is_reasoning:
                minimax_params["temperature"] = temperature
                # Only send top_p when explicitly set (Bedrock/Claude via OpenAI-compatible).
                _merge_optional_sampling(
                    minimax_params,
                    model_settings,
                    keys=("top_p", "frequency_penalty", "presence_penalty", "stop"),
                )
            else:
                logger.debug(f"Skipping temperature for reasoning model: {model_name}")
                _merge_optional_sampling(
                    minimax_params,
                    model_settings,
                    keys=("stop",),
                )

            llm = _get_reasoning_chat_openai()(**minimax_params)
        elif platform == "litellm" and _get_reasoning_chat_litellm() is not None:
            logger.debug(f"Creating LiteLLM model: {model_name}")
            ssl_verify = self._get_ssl_verify(model_settings)

            import litellm
            from cuga.backend.llm.request_params import (
                get_dropped_request_params,
                load_thinking_config,
                resolve_thinking_params,
            )

            litellm.drop_params = True
            if ssl_verify is not True:
                litellm.ssl_verify = ssl_verify

            is_reasoning = self._is_reasoning_model(model_name)
            dropped_params = get_dropped_request_params("litellm", model_name)
            thinking_cfg = load_thinking_config()
            thinking_kwargs, effective_max_tokens, suppress_temp = resolve_thinking_params(
                thinking_cfg,
                configured_max_tokens=max_tokens,
                existing_extra=_safe_extra_params(model_settings.get("extra_params")),
            )
            effective_dropped_params = (
                tuple(sorted(set(dropped_params) | {"temperature"})) if suppress_temp else dropped_params
            )

            litellm_params: Dict[str, Any] = {
                "model": model_name,
                "max_tokens": effective_max_tokens,
                "drop_params": True,
                "request_timeout": http_timeout,
                "max_retries": 0,
            }
            if effective_max_tokens > max_tokens:
                litellm_params["min_max_tokens"] = effective_max_tokens
            if "thinking" in thinking_kwargs and suppress_temp:
                # Only thinking that is on is moved into the gateway body; a disabled override
                # stays a top-level parameter, which the OpenAI-compatible route drops as before.
                litellm_params["thinking_from_config"] = True
            if effective_dropped_params:
                litellm_params["dropped_params"] = effective_dropped_params

            if not is_reasoning and not suppress_temp and "temperature" not in effective_dropped_params:
                litellm_params["temperature"] = temperature
                # Only send top_p when explicitly set (Bedrock/Claude via OpenAI-compatible).
                _merge_optional_sampling(
                    litellm_params,
                    model_settings,
                    keys=("top_p", "frequency_penalty", "presence_penalty", "stop", "top_k"),
                )
            else:
                logger.debug(
                    f"Skipping temperature for reasoning/thinking/dropped-param model (litellm): {model_name}"
                )
                _merge_optional_sampling(
                    litellm_params,
                    model_settings,
                    keys=("stop",),
                )
            if thinking_kwargs:
                # ChatLiteLLM ignores unknown top-level keys, so an extra_params value copied
                # there would never be sent; the resolved value travels in model_kwargs.
                for key in thinking_kwargs:
                    litellm_params.pop(key, None)
                merged_model_kwargs = dict(litellm_params.get("model_kwargs") or {})
                merged_model_kwargs.update(thinking_kwargs)
                litellm_params["model_kwargs"] = merged_model_kwargs
            for dropped_key in effective_dropped_params:
                litellm_params.pop(dropped_key, None)
                if isinstance(litellm_params.get("model_kwargs"), dict):
                    litellm_params["model_kwargs"].pop(dropped_key, None)
            # Tell litellm to use the OpenAI-compatible code path without parsing
            # a provider from the model name (e.g. "ibm-granite/granite-4.0-1b"
            # would otherwise be misread as provider=ibm-granite).
            if base_url:
                litellm_params["custom_llm_provider"] = "openai"
            if base_url:
                litellm_params["api_base"] = base_url.rstrip("/")
            auth_headers = self._get_auth_headers(model_settings, "openai")
            if auth_headers and "Authorization" in auth_headers:
                val = auth_headers["Authorization"]
                litellm_params["api_key"] = (
                    val.replace("Bearer ", "", 1) if val.lower().startswith("bearer ") else val
                )
            else:
                apikey_ref = model_settings.get("api_key")
                if apikey_ref:
                    api_key = _normalize_secret(resolve_secret(apikey_ref)) or os.environ.get(apikey_ref)
                else:
                    apikey_name = model_settings.get("apikey_name")
                    api_key = _normalize_secret(resolve_secret(apikey_name)) if apikey_name else None
                    if not api_key:
                        api_key = _normalize_secret(resolve_secret("OPENAI_API_KEY")) or os.environ.get(
                            "OPENAI_API_KEY"
                        )
                    if apikey_name and not api_key:
                        api_key = os.environ.get(apikey_name)
                if api_key:
                    litellm_params["api_key"] = api_key
            if self._litellm_prompt_caching_enabled(model_settings, model_name, base_url):
                litellm_params["prompt_caching_enabled"] = True
                if base_url:
                    litellm_params["prompt_caching_opt_in_api_base"] = litellm_params["api_base"]
            llm = _get_reasoning_chat_litellm()(**litellm_params)
        else:
            raise ValueError(f"Unsupported platform: {platform}")

        self._configure_context_window(llm, model_settings)
        return llm

    def _configure_context_window(self, model: Any, model_settings: Dict[str, Any]) -> None:
        from cuga.backend.llm.context_window import set_context_window_override, set_context_window_tls

        set_context_window_tls(model, self._get_ssl_verify(model_settings))
        context_window = model_settings.get("context_window")
        if context_window not in (None, ""):
            set_context_window_override(model, context_window)
        if context_window not in (None, "") or model_settings.get("platform") in ("watsonx", "wxo"):
            ensure_model_context_profile(model, model_settings.get("model_name"))

    def get_model(self, model_settings: Dict[str, Any]):
        """Get or create LLM instance for the given model settings

        Args:
            model_settings: Model configuration dictionary (must contain max_tokens)
        """
        override = get_current_llm_override()
        if override:
            to_dict = getattr(model_settings, "to_dict", None)
            d = (to_dict() if callable(to_dict) else dict(model_settings)).copy()
            d.update({k: v for k, v in override.items() if v is not None})
            model_settings = _ModelSettingsWrap(d)

        max_tokens = model_settings.get('max_tokens')
        assert max_tokens is not None, "max_tokens must be specified in model_settings"

        if is_mock_llm_enabled():
            mock = clone_load_test_mock_chat_model()
            return self._update_model_parameters(
                mock,
                temperature=model_settings.get('temperature', 0.1),
                max_tokens=max_tokens,
                max_completion_tokens=max_tokens,
            )

        # Check if pre-instantiated model is available
        if self._pre_instantiated_model is not None:
            logger.debug(f"Using pre-instantiated model: {type(self._pre_instantiated_model).__name__}")
            self.rebind_async_clients_to_running_loop()
            # Update parameters for the task
            updated_model = self._update_model_parameters(
                self._pre_instantiated_model,
                temperature=model_settings.get('temperature', 0.1),
                max_tokens=max_tokens,
            )
            self._configure_context_window(updated_model, model_settings)
            return updated_model

        # Get resolved values for logging and cache key
        platform = model_settings.get('platform', 'unknown')
        model_name = self._get_model_name(model_settings, platform)
        api_version = self._get_api_version(model_settings, platform)
        base_url = self._get_base_url(model_settings, platform)

        cache_key = self._create_cache_key(model_settings)

        if cache_key in self._models:
            logger.debug(
                f"Returning cached model: {platform}/{model_name} (api_version={api_version}, base_url={base_url})"
            )
            cached_model = self._models[cache_key]
            self.rebind_async_clients_to_running_loop()
            updated_model = self._update_model_parameters(
                cached_model,
                temperature=model_settings.get('temperature', 0.1),
                max_tokens=max_tokens,
                max_completion_tokens=max_tokens,
            )
            return updated_model

        # Create new model instance
        logger.debug(
            f"Creating new model: {platform}/{model_name} (api_version={api_version}, base_url={base_url})"
        )
        model = self._create_llm_instance(model_settings)
        self._models[cache_key] = model
        self.rebind_async_clients_to_running_loop()

        # Update parameters for the task
        updated_model = self._update_model_parameters(
            model,
            temperature=model_settings.get('temperature', 0.1),
            max_tokens=max_tokens,
        )
        return updated_model


def create_llm_from_config(llm_cfg: dict) -> BaseChatModel:
    """Create a fresh LLM instance directly from a UI llm_cfg dict.
    No caching. Used by manage_routes after publish/draft-save.
    When force_env is true or mode is "local", db:// and vault:// refs are ignored so env vars are used.
    In local mode, provider/platform is taken from settings.agent.code.model (e.g. settings.groq.toml).

    Raises ValueError if the LLM cannot be instantiated (e.g. API key unresolvable).
    Callers should catch this and fall back to env/TOML settings.
    """
    if not llm_cfg:
        llm_cfg = {}
    mgr = LLMManager()
    try:
        toml_max_tokens = settings.agent.code.model.get("max_tokens", 16000)
    except Exception:
        toml_max_tokens = 16000
    if not isinstance(toml_max_tokens, int):
        toml_max_tokens = 16000
    max_tokens = _resolve_max_tokens_from_llm_cfg(llm_cfg, toml_max_tokens)

    if is_mock_llm_enabled():
        mock = clone_load_test_mock_chat_model()
        return mgr._update_model_parameters(
            mock, temperature=0.1, max_tokens=max_tokens, max_completion_tokens=max_tokens
        )

    api_key = llm_cfg.get("api_key") or None
    _secrets = getattr(settings, "secrets", None)
    use_env = _secrets and (
        getattr(_secrets, "force_env", False) or getattr(_secrets, "mode", "local") == "local"
    )
    if (
        use_env
        and api_key
        and isinstance(api_key, str)
        and (api_key.startswith("db://") or api_key.startswith("vault://") or api_key.startswith("aws://"))
    ):
        api_key = None
    platform = llm_cfg.get("provider") or "openai"
    model = llm_cfg.get("model") or None
    toml_default_headers = None
    if use_env:
        try:
            code_model = settings.agent.code.model
            if code_model:
                toml_platform = (
                    code_model.get("platform")
                    if hasattr(code_model, "get")
                    else getattr(code_model, "platform", None)
                )
                toml_model = (
                    code_model.get("model")
                    if hasattr(code_model, "get")
                    else getattr(code_model, "model", None)
                )
                if toml_platform:
                    platform = toml_platform
                if toml_model:
                    model = toml_model
                # Auth and User-Agent headers are set in the TOML, not in llm_cfg
                toml_headers = (
                    code_model.get("default_headers")
                    if hasattr(code_model, "get")
                    else getattr(code_model, "default_headers", None)
                )
                if toml_platform and isinstance(toml_headers, dict):
                    toml_default_headers = dict(toml_headers)
                logger.debug(
                    f"create_llm_from_config: using agent.code from TOML (local mode) — provider={platform} model={model}"
                )
        except Exception:
            pass

    # For non-local/non-force_env modes (e.g. vault), verify the API key is actually
    # resolvable before attempting to instantiate. Providers like openai require a key
    # and will raise at construction time if it is missing — which would crash startup.
    if not use_env and platform in ("openai", "azure", "openrouter"):
        apikey_ref = api_key or llm_cfg.get("apikey_name")
        resolved_key = _normalize_secret(resolve_secret(apikey_ref)) if apikey_ref else None
        if not resolved_key:
            # Use platform-specific fallback
            fallback_key = "OPENROUTER_API_KEY" if platform == "openrouter" else "OPENAI_API_KEY"
            resolved_key = _normalize_secret(resolve_secret(fallback_key)) or os.environ.get(fallback_key)
        if not resolved_key:
            raise ValueError(
                f"create_llm_from_config: cannot resolve API key for provider '{platform}' "
                f"(ref={apikey_ref!r}). Ensure the secret is stored in the configured backend."
            )

    settings_dict = {
        "platform": platform,
        "model": model,
        "url": llm_cfg.get("base_url") or None,
        "api_key": api_key,
        "temperature": llm_cfg.get("temperature", 0.1),
        "disable_ssl": llm_cfg.get("disable_ssl", False),
        "ssl_ca_bundle": llm_cfg.get("ssl_ca_bundle") or None,
        "auth_type": llm_cfg.get("auth_type"),
        "auth_header_name": llm_cfg.get("auth_header_name"),
        "max_tokens": max_tokens,
        "streaming": False,
    }
    if toml_default_headers:
        settings_dict["default_headers"] = toml_default_headers
    if platform == "litellm" and "prompt_caching" in llm_cfg:
        settings_dict["prompt_caching"] = llm_cfg["prompt_caching"]
    for key in _OPTIONAL_SAMPLING_KEYS:
        if key in llm_cfg and llm_cfg[key] is not None:
            settings_dict[key] = llm_cfg[key]
    extra = llm_cfg.get("extra_params")
    if isinstance(extra, dict) and extra:
        settings_dict["extra_params"] = extra
    wrap = _ModelSettingsWrap(settings_dict)
    model = mgr._create_llm_instance(wrap)
    return mgr._update_model_parameters(
        model, temperature=settings_dict["temperature"], max_tokens=max_tokens
    )

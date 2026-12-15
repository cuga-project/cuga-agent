"""Provider-neutral helpers for reading finish/stop reasons from LLM responses."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Optional

_FINISH_REASON_KEYS = ("finish_reason", "stop_reason", "stopReason")
_LENGTH_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens", "token_limit"})


def extract_finish_reason(response: Any) -> Optional[str]:
    """Return the normalized finish/stop reason from a LangChain message, or ``None``.

    Checks ``response_metadata`` first (OpenAI/LiteLLM ``finish_reason``,
    Anthropic ``stop_reason``, Bedrock ``stopReason``, Gemini ``finish_reason``,
    WatsonX ``finish_reason``, OpenAI Responses ``incomplete_details.reason``),
    then falls back to ``additional_kwargs``.
    """
    for attr in ("response_metadata", "additional_kwargs"):
        container = getattr(response, attr, None)
        if not isinstance(container, Mapping):
            continue
        for key in _FINISH_REASON_KEYS:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        details = container.get("incomplete_details")
        if container.get("status") == "incomplete" and isinstance(details, Mapping):
            reason = details.get("reason")
            if isinstance(reason, str) and reason.strip():
                return reason.strip()
    return None


def is_length_finish_reason(reason: Optional[str]) -> bool:
    """Return ``True`` when *reason* indicates the model hit its output token limit."""
    return bool(reason) and reason.strip().lower() in _LENGTH_FINISH_REASONS


def is_response_truncated(response: Any) -> bool:
    """Return ``True`` when *response* was cut off by the model's output token limit."""
    return is_length_finish_reason(extract_finish_reason(response))

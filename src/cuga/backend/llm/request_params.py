"""Extended thinking configuration and per-model request-parameter drop lists for LiteLLM (#1227).

Kept free of top-level ``litellm`` / ``langchain_litellm`` imports so importing
this module preserves CUGA's lazy-import cold-start budget.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

# Minimum output limit for every LiteLLM agent while effort-only thinking is enabled.
# Reasoning and the visible answer share max_tokens, so a small per-agent limit
# (for example action = 400) would leave no room for the answer.
THINKING_EFFORT_MIN_MAX_TOKENS = 32000

# Both profiles apply to requests made through the LiteLLM platform.
VALID_REQUEST_PARAM_PROFILES = frozenset({"default", "litellm"})

_VALID_PROFILE_KEYS = frozenset({"drop"})


@dataclass(frozen=True)
class ThinkingConfig:
    """Configuration for LiteLLM extended thinking / reasoning effort."""

    enabled: bool = False
    effort: str = ""
    budget_tokens: int = 0


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off", ""):
            return False
    return bool(value)


def _as_non_negative_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if parsed >= 0 else default


def _get_llm_subsection(settings_obj: Any, name: str) -> Any:
    if settings_obj is None:
        return None
    llm_section = getattr(settings_obj, "llm", None)
    if llm_section is None and isinstance(settings_obj, Mapping):
        llm_section = settings_obj.get("llm")
    if llm_section is None:
        return None
    if isinstance(llm_section, Mapping):
        return llm_section.get(name)
    return getattr(llm_section, name, None)


def _to_plain_mapping(obj: Any) -> Optional[dict[str, Any]]:
    if obj is None:
        return None
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        raw = to_dict()
        return raw if isinstance(raw, dict) else None
    if isinstance(obj, Mapping):
        return dict(obj)
    return None


def load_thinking_config(settings_obj: Any = None) -> ThinkingConfig:
    """Load ``[llm.thinking]`` settings (off by default)."""
    if settings_obj is None:
        from cuga.config import settings as settings_obj

    section = _get_llm_subsection(settings_obj, "thinking")
    if section is None:
        return ThinkingConfig()

    def _read(key: str) -> Any:
        if isinstance(section, Mapping):
            return section.get(key)
        return getattr(section, key, None)

    enabled = _as_bool(_read("enabled"), default=False)
    raw_effort = _read("effort")
    effort = str(raw_effort).strip() if raw_effort is not None else ""
    budget_tokens = _as_non_negative_int(_read("budget_tokens"), default=0)
    return ThinkingConfig(enabled=enabled, effort=effort, budget_tokens=budget_tokens)


def resolve_thinking_params(
    thinking: ThinkingConfig,
    *,
    configured_max_tokens: int,
    existing_extra: Optional[Mapping[str, Any]] = None,
) -> tuple[dict[str, Any], int, bool]:
    """Resolve LiteLLM thinking kwargs, effective ``max_tokens``, and temperature suppression.

    Returns ``(thinking_kwargs, effective_max_tokens, suppress_temperature)``.

    Output-limit policy:
    - When ``thinking.enabled`` is False: ``max_tokens`` is never raised.
    - A per-model ``thinking`` or ``reasoning_effort`` in ``extra_params`` (top level or
      ``model_kwargs``) wins over the global mode, whichever kind it is.
    - Budget mode (``budget_tokens > 0``) or a per-model ``thinking``: thinking is on for
      every type except ``"disabled"``; add its ``budget_tokens`` to ``max_tokens`` and
      suppress ``temperature``. A disabled override keeps the configured limit and temperature.
    - When ``thinking.enabled`` is True and ``effort`` is set (with ``budget_tokens == 0``):
      send ``reasoning_effort`` (``"none"`` or empty turns it off), raise ``max_tokens`` to at
      least ``THINKING_EFFORT_MIN_MAX_TOKENS`` (32000) so reasoning tokens do not exhaust
      small budgets, and suppress ``temperature``: LiteLLM turns ``reasoning_effort`` into
      extended thinking for Anthropic models, which reject a temperature other than 1.
    """
    if not thinking.enabled:
        return {}, configured_max_tokens, False

    extra = existing_extra or {}
    model_kwargs = extra.get("model_kwargs")
    model_kwargs = model_kwargs if isinstance(model_kwargs, Mapping) else {}

    def override(key: str) -> tuple[bool, Any]:
        """A per-model value in extra_params (top level first, then model_kwargs)."""
        if key in extra:
            return True, extra[key]
        if key in model_kwargs:
            return True, model_kwargs[key]
        return False, None

    has_thinking, thinking_value = override("thinking")
    has_effort, effort_value = override("reasoning_effort")
    if not has_thinking and not has_effort:
        if thinking.budget_tokens > 0:
            has_thinking, thinking_value = True, {"type": "enabled", "budget_tokens": thinking.budget_tokens}
        elif thinking.effort:
            has_effort, effort_value = True, thinking.effort

    if has_thinking:
        # Any thinking type except "disabled" (for example "enabled" or "adaptive") is on.
        is_on = isinstance(thinking_value, Mapping) and thinking_value.get("type") != "disabled"
        if not is_on:
            return {"thinking": thinking_value}, configured_max_tokens, False
        budget = _as_non_negative_int(thinking_value.get("budget_tokens"))
        return {"thinking": thinking_value}, configured_max_tokens + budget, True

    if has_effort and effort_value and str(effort_value).strip().lower() != "none":
        effective_max_tokens = max(configured_max_tokens, THINKING_EFFORT_MIN_MAX_TOKENS)
        return {"reasoning_effort": effort_value}, effective_max_tokens, True
    if has_effort:
        # An explicit "none" or empty per-model effort turns thinking off for this model.
        return {"reasoning_effort": effort_value} if effort_value else {}, configured_max_tokens, False

    return {}, configured_max_tokens, False


def validate_llm_request_params(settings_obj: Any) -> None:
    """Validate ``[llm.request_params.<profile>]`` configuration at startup.

    Raises ``ValueError`` immediately when a profile name is misspelled or when
    the ``drop`` configuration is malformed.
    """
    raw_section = _get_llm_subsection(settings_obj, "request_params")
    if raw_section is None:
        return

    profiles = _to_plain_mapping(raw_section)
    if profiles is None:
        raise ValueError(
            f"[llm.request_params] must be a mapping of profile sections, got {type(raw_section).__name__}"
        )

    valid_list = ", ".join(sorted(VALID_REQUEST_PARAM_PROFILES))
    for profile_name, profile_val in profiles.items():
        if not isinstance(profile_name, str) or profile_name.lower() not in VALID_REQUEST_PARAM_PROFILES:
            raise ValueError(
                f"Unknown [llm.request_params.{profile_name}] profile {profile_name!r}. "
                f"Valid profiles: {valid_list}"
            )
        profile_map = _to_plain_mapping(profile_val)
        if profile_map is None:
            raise ValueError(
                f"[llm.request_params.{profile_name}] must be a table, got {type(profile_val).__name__}"
            )

        unknown_keys = {
            k for k in profile_map if not isinstance(k, str) or k.lower() not in _VALID_PROFILE_KEYS
        }
        if unknown_keys:
            raise ValueError(
                f"Unknown key(s) in [llm.request_params.{profile_name}]: {sorted(unknown_keys)}. "
                f"Allowed keys: {sorted(_VALID_PROFILE_KEYS)}"
            )

        drop_val = None
        for k, v in profile_map.items():
            if isinstance(k, str) and k.lower() == "drop":
                drop_val = v
                break
        if drop_val is None:
            continue

        _validate_drop_spec(profile_name, drop_val)


def _validate_drop_spec(profile_name: str, drop_val: Any) -> None:
    if isinstance(drop_val, list):
        for item in drop_val:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"[llm.request_params.{profile_name}].drop list entries must be non-empty strings, "
                    f"got {item!r}"
                )
        return

    drop_map = _to_plain_mapping(drop_val)
    if drop_map is not None:
        for model_key, param_list in drop_map.items():
            if not isinstance(model_key, str) or not model_key.strip():
                raise ValueError(
                    f"[llm.request_params.{profile_name}].drop model keys must be non-empty strings, "
                    f"got {model_key!r}"
                )
            if not isinstance(param_list, list):
                raise ValueError(
                    f"[llm.request_params.{profile_name}].drop[{model_key!r}] must be a list of parameter "
                    f"names, got {type(param_list).__name__}"
                )
            for item in param_list:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(
                        f"[llm.request_params.{profile_name}].drop[{model_key!r}] entries must be "
                        f"non-empty strings, got {item!r}"
                    )
        return

    raise ValueError(
        f"[llm.request_params.{profile_name}].drop must be a model-keyed table of lists or a list of "
        f"parameter names, got {type(drop_val).__name__}"
    )


def _model_key_matches(pattern: str, model_name: str) -> bool:
    norm_pattern = pattern.strip().lower()
    if norm_pattern == "*":
        return True
    norm_model = model_name.strip().lower()
    if not norm_model:
        return False
    if norm_pattern == norm_model:
        return True
    if "/" in norm_model and norm_model.rsplit("/", 1)[-1] == norm_pattern:
        return True
    return False


def get_dropped_request_params(
    platform: str,
    model_name: str,
    settings_obj: Any = None,
) -> tuple[str, ...]:
    """Return sorted parameter names to drop for a LiteLLM model."""
    if platform.strip().lower() != "litellm":
        return ()
    if settings_obj is None:
        from cuga.config import settings as settings_obj

    raw_section = _get_llm_subsection(settings_obj, "request_params")
    profiles = _to_plain_mapping(raw_section)
    if not profiles:
        return ()

    # Apply the shared LiteLLM defaults and then the LiteLLM profile.
    by_lower = {k.lower(): v for k, v in profiles.items() if isinstance(k, str)}

    dropped: set[str] = set()
    for prof_key in ("default", "litellm"):
        prof_map = _to_plain_mapping(by_lower.get(prof_key))
        if not prof_map:
            continue
        drop_val = None
        for k, v in prof_map.items():
            if isinstance(k, str) and k.lower() == "drop":
                drop_val = v
                break
        if drop_val is None:
            continue

        if isinstance(drop_val, list):
            for item in drop_val:
                if isinstance(item, str) and item.strip():
                    dropped.add(item.strip())
            continue

        drop_map = _to_plain_mapping(drop_val)
        if drop_map is not None:
            for model_key, param_list in drop_map.items():
                if not isinstance(model_key, str) or not isinstance(param_list, list):
                    continue
                if _model_key_matches(model_key, model_name):
                    for item in param_list:
                        if isinstance(item, str) and item.strip():
                            dropped.add(item.strip())

    return tuple(sorted(dropped))

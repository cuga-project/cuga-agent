"""Apply published/draft config to runtime app state (LLM, tools, policies)."""

import os
from contextlib import nullcontext
from typing import Any

import httpx
from loguru import logger

from cuga.backend.llm.model_build import run_model_build
from cuga.backend.server.manage_routes.draft_ops import agent_rebuild_lock
from cuga.backend.server.manage_routes.helpers import agent_draft_lock, policies_list_from_config


async def apply_published_config(app_state: Any, config: dict[str, Any]) -> None:
    tools_list = (config or {}).get("tools") or []
    app_state.tools_include_by_app = {
        t["name"]: t["include"]
        for t in tools_list
        if t.get("name") and isinstance(t.get("include"), list) and len(t["include"]) > 0
    } or None
    llm_cfg = (config or {}).get("llm") or {}
    if isinstance(llm_cfg, dict):
        try:
            from cuga.backend.llm.models import LLMManager, create_llm_from_config
            from cuga.config import settings

            _secrets = getattr(settings, "secrets", None)
            secrets_mode = getattr(_secrets, "mode", "local") or "local"
            force_env = bool(getattr(_secrets, "force_env", False))
        except Exception as _e:
            logger.debug(f"Failed to get secrets settings: {_e}")
            secrets_mode = "local"
            force_env = False

        if force_env:
            # Environment-owned deployments must not lose their configured model
            # when a roster/default config has no editor LLM block.
            try:
                LLMManager().clear_cached_models()
            except Exception as _e:
                logger.debug(f"Failed to clear LLM cache (force_env): {_e}")
            app_state.current_llm = None
        else:
            try:
                # off the event loop: a provider client may block on network calls while it is built
                app_state.current_llm = await run_model_build(create_llm_from_config, llm_cfg)
                logger.info(
                    "Applied LLM from config (mode=%s): provider=%s model=%s",
                    secrets_mode,
                    llm_cfg.get("provider"),
                    llm_cfg.get("model"),
                )
            except Exception as _e:
                logger.warning(
                    "Failed to create LLM from saved config (provider=%s model=%s): %s — "
                    "will use env/TOML settings at request time",
                    llm_cfg.get("provider"),
                    llm_cfg.get("model"),
                    _e,
                )
                app_state.current_llm = None
            if llm_cfg.get("model"):
                os.environ["MODEL_NAME"] = str(llm_cfg["model"])
            else:
                os.environ.pop("MODEL_NAME", None)
            if llm_cfg.get("temperature") is not None:
                os.environ["MODEL_TEMPERATURE"] = str(llm_cfg["temperature"])
            else:
                os.environ.pop("MODEL_TEMPERATURE", None)
            if llm_cfg.get("disable_ssl"):
                os.environ["CUGA_DISABLE_SSL"] = "true"
            else:
                os.environ.pop("CUGA_DISABLE_SSL", None)
    from cuga.backend.server.agent_registry import agent_special_instructions

    special_instructions = agent_special_instructions(config or {})
    agent = getattr(app_state, "agent", None)
    if agent is not None:
        agent.special_instructions = special_instructions

    raw_policies = (config or {}).get("policies")
    policies_list = policies_list_from_config(raw_policies)
    if raw_policies is not None and app_state.policy_system and app_state.policy_system.storage:
        try:
            from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage

            await apply_policies_data_to_storage(
                app_state.policy_system.storage,
                policies_list,
                clear_existing=True,
                filesystem_sync=app_state.policy_filesystem_sync,
            )
            await app_state.policy_system.initialize()
            logger.info(f"Applied {len(policies_list)} policies from saved config")
        except Exception as policy_err:
            logger.warning(f"Failed to apply policies from config: {policy_err}")
    await reload_manager_registry()


async def reload_manager_registry() -> None:
    """Refresh manager tool connections before a replacement graph reads them."""
    from cuga.backend.tools_env.registry.utils.api_utils import get_registry_base_url

    if os.getenv("CUGA_MANAGER_MODE", "").lower() in ("true", "1", "yes", "on"):
        try:
            registry_url = get_registry_base_url()
            async with httpx.AsyncClient() as client:
                r = await client.post(f"{registry_url}/reload", timeout=10.0)
                r.raise_for_status()
        except Exception as reload_err:
            logger.warning(f"Manager mode: write YAML/reload failed: {reload_err}")


def apply_llm_to_state(state: Any, llm_cfg: dict) -> None:
    """Apply only LLM config to app state (current_llm, env vars). No tools or policies."""
    if not isinstance(llm_cfg, dict):
        return
    try:
        from cuga.backend.llm.models import LLMManager, create_llm_from_config
        from cuga.config import settings

        _secrets = getattr(settings, "secrets", None)
        force_env = bool(getattr(_secrets, "force_env", False))
    except Exception as _e:
        logger.debug(f"Failed to get secrets settings: {_e}")
        force_env = False

    if force_env:
        try:
            LLMManager().clear_cached_models()
        except Exception as _e:
            logger.debug(f"Failed to clear LLM cache (force_env): {_e}")
        state.current_llm = None
    else:
        try:
            state.current_llm = create_llm_from_config(llm_cfg)
            logger.info(
                "Applied LLM from PATCH (provider=%s model=%s)",
                llm_cfg.get("provider"),
                llm_cfg.get("model"),
            )
        except Exception as _e:
            logger.warning(f"Failed to create LLM from PATCH: {_e}")
            state.current_llm = None
        if llm_cfg.get("model"):
            os.environ["MODEL_NAME"] = str(llm_cfg["model"])
        else:
            os.environ.pop("MODEL_NAME", None)
        if llm_cfg.get("temperature") is not None:
            os.environ["MODEL_TEMPERATURE"] = str(llm_cfg["temperature"])
        else:
            os.environ.pop("MODEL_TEMPERATURE", None)
        if llm_cfg.get("disable_ssl"):
            os.environ["CUGA_DISABLE_SSL"] = "true"
        else:
            os.environ.pop("CUGA_DISABLE_SSL", None)


def mark_draft_llm_update(state: Any) -> object:
    """Record a new draft model revision while holding the agent's draft lock."""
    revision = object()
    state.llm_revision = revision
    return revision


async def apply_llm_to_draft_state(state: Any, agent_id: str, llm_cfg: Any, revision: object) -> None:
    """Build without locks, then install the model and its config on the event loop."""
    from cuga.backend.server.config_store import load_draft

    if state.llm_revision is not revision:
        return

    model = None
    if isinstance(llm_cfg, dict):
        from cuga.backend.llm.models import create_llm_from_config

        try:
            model = await run_model_build(create_llm_from_config, llm_cfg)
        except Exception as exc:
            logger.warning("Failed to create LLM for draft state: {}", exc)

    draft_agent = getattr(state, "agent", None)
    # Graph rebuilds also read the draft agent's llm_config.
    rebuild_lock = agent_rebuild_lock(draft_agent) if draft_agent is not None else nullcontext()
    async with rebuild_lock, agent_draft_lock(agent_id):
        if state.llm_revision is not revision:
            return
        # Publish can also replace the stored draft.
        latest_draft = await load_draft(agent_id) or {}
        if (latest_draft.get("llm") or {}) != llm_cfg:
            return
        state.current_llm = model
        if draft_agent is not None:
            draft_agent.llm_config = llm_cfg if isinstance(llm_cfg, dict) and llm_cfg else None


async def rebuild_production_agent(app_state: Any, config: dict[str, Any], config_version: Any) -> None:
    """Build and install a complete default runtime without mutating active graphs."""
    from cuga.backend.server.main import _replace_default_runtime

    if getattr(app_state, "agent", None) is not None:
        # Re-read under the replacement lock so overlapping publishes cannot
        # install an older configuration than the stored published version.
        await _replace_default_runtime(app_state, config, config_version, reread=True)

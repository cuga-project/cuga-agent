"""Draft save and section PATCH endpoints."""

import asyncio
from contextvars import ContextVar
from functools import wraps
from typing import Any, Optional

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger

from cuga.backend.server import agent_registry
from cuga.backend.server.manage_routes.router import router

from cuga.backend.server.manage_routes.apply import apply_llm_to_draft_state, mark_draft_llm_update
from cuga.backend.server.manage_routes.draft_ops import rebuild_agent_from_config
from cuga.backend.server.manage_routes.helpers import (
    agent_draft_lock,
    invalidate_agent_graph_cache,
    is_default_agent,
    is_secret_field_name,
    load_and_patch_draft,
    policies_list_from_config,
    resolve_registered_agent_id,
    save_draft_section_unlocked,
)
from cuga.backend.utils.async_utils import finish_on_cancel

_draft_write_started: ContextVar[asyncio.Event] = ContextVar("draft_write_started")


def _finish_draft_write(handler):
    @wraps(handler)
    async def wrapped(request: Request, agent_id: Optional[str] = None) -> JSONResponse:
        started = asyncio.Event()
        token = _draft_write_started.set(started)
        try:
            # Let the caller cancel before the write. A SQLite commit can finish
            # after its await is cancelled, so finish applying writes once started.
            return await finish_on_cancel(handler(request, agent_id), started=started)
        finally:
            _draft_write_started.reset(token)

    return wrapped


def _strict_save_seq(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=400, detail="saveSeq must be an integer")
    return value


def _supervisor_seq(supervisor: Any) -> int:
    if not isinstance(supervisor, dict):
        return 0
    seq = supervisor.get("_saveSeq")
    if seq is None or isinstance(seq, bool) or not isinstance(seq, int):
        return 0
    return seq


def _preserved_supervisor(stored: Any, incoming: Any) -> Any:
    if not isinstance(incoming, dict):
        return incoming
    stored_seq = _supervisor_seq(stored)
    incoming_seq = _supervisor_seq(incoming)
    if stored_seq > incoming_seq:
        return stored
    merged = {k: v for k, v in incoming.items() if k != "_saveSeq"}
    merged["_saveSeq"] = incoming_seq if incoming_seq else stored_seq
    return merged


@router.post("/config/draft")
@_finish_draft_write
async def save_manage_config_draft(request: Request, agent_id: Optional[str] = None):
    """Auto-save current form to draft (version stays 'draft'). Updates draft agent tools and triggers registry reload."""
    agent_id = await resolve_registered_agent_id(agent_id)

    try:
        from cuga.backend.server.config_store import save_draft
        from cuga.backend.tools_env.registry.utils.api_utils import get_registry_base_url

        data = await request.json()
        config = data.get("config", data)
        incoming = dict(config) if isinstance(config, dict) else {}
        policy_errors = {}
        apply_shared_draft = is_default_agent(agent_id)
        state_to_update = getattr(request.app.state, "draft_app_state", None)
        revision = None

        async with agent_draft_lock(agent_id):
            from cuga.backend.server.config_store import load_draft

            existing = await load_draft(agent_id) or {}
            if "supervisor" in incoming:
                incoming["supervisor"] = _preserved_supervisor(
                    existing.get("supervisor"), incoming.get("supervisor")
                )
            _draft_write_started.get().set()
            await save_draft(incoming, agent_id)
            if apply_shared_draft and state_to_update:
                revision = mark_draft_llm_update(state_to_update)

            if not apply_shared_draft:
                # Named agents: replace config and policies under the same lock so a
                # concurrent policy PATCH cannot interleave with the full draft save.
                raw_policies = incoming.get("policies")
                if raw_policies is not None:
                    try:
                        from cuga.backend.cuga_graph.policy.configurable import create_agent_policy_system

                        policies_list = policies_list_from_config(raw_policies)
                        await create_agent_policy_system(
                            agent_id=agent_id,
                            draft=True,
                            policies_data=policies_list,
                        )
                    except Exception as policy_err:
                        logger.warning(f"Failed to seed draft policy collection for {agent_id}: {policy_err}")
                        policy_errors = {"policy_errors": [str(policy_err)]}
        config = incoming

        if apply_shared_draft and state_to_update and config:
            tools_list = (config or {}).get("tools") or []

            state_to_update.tools_include_by_app = {
                t["name"]: t["include"]
                for t in tools_list
                if t.get("name") and isinstance(t.get("include"), list) and len(t["include"]) > 0
            } or None

            current_version = getattr(state_to_update, "tools_include_version", 0)
            if isinstance(current_version, str):
                current_version = int(current_version) if current_version.isdigit() else 0
            state_to_update.tools_include_version = current_version + 1

            raw_policies = (config or {}).get("policies")
            policies_list = policies_list_from_config(raw_policies)
            if (
                raw_policies is not None
                and state_to_update.policy_system
                and state_to_update.policy_system.storage
            ):
                try:
                    from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage

                    result = await apply_policies_data_to_storage(
                        state_to_update.policy_system.storage,
                        policies_list,
                        clear_existing=True,
                        filesystem_sync=state_to_update.policy_filesystem_sync,
                    )

                    await state_to_update.policy_system.initialize()

                    if result.get("errors"):
                        policy_errors = {"policy_errors": result["errors"]}
                        logger.warning(f"Policy application had {len(result['errors'])} errors")

                    logger.info(f"Applied {result.get('count', 0)} policies to draft from saved config")
                except Exception as policy_err:
                    logger.warning(f"Failed to apply policies to draft from config: {policy_err}")
                    policy_errors = {"policy_errors": [str(policy_err)]}

        tool_errors = {}
        try:
            from cuga.backend.server.config_store import _parse_agent_id

            base_agent_id = _parse_agent_id(str(agent_id))
            registry_url = get_registry_base_url()
            draft_agent_id = f"{base_agent_id}--draft"
            reload_url = f"{registry_url}/reload?agent_id={draft_agent_id}"

            async with httpx.AsyncClient() as client:
                r = await client.post(reload_url, timeout=10.0)
                r.raise_for_status()
                reload_data = r.json()
                logger.info(f"Registry reloaded for {draft_agent_id} agent: {reload_data}")

                if reload_data.get("status") == "partial" and "errors" in reload_data:
                    tool_errors = reload_data["errors"]
                    logger.warning(f"Tool initialization errors: {tool_errors}")

        except Exception as reload_err:
            logger.warning(f"Failed to reload registry for {str(agent_id)}: {reload_err}")

        if revision is not None:
            await apply_llm_to_draft_state(state_to_update, agent_id, config.get("llm") or {}, revision)

        if apply_shared_draft:
            try:
                draft_agent = getattr(state_to_update, "agent", None)
                if draft_agent:
                    await rebuild_agent_from_config(draft_agent, config or {}, use_draft=True)
                else:
                    logger.warning("No draft agent found in state, skipping rebuild")
            except Exception as rebuild_err:
                logger.error(f"Failed to rebuild draft agent graph: {rebuild_err}")

        has_errors = bool(tool_errors or policy_errors)
        response_data = {
            "status": "partial" if has_errors else "success",
            "version": "draft",
            "agent_id": str(agent_id),
        }

        error_messages = []
        if tool_errors:
            response_data["tool_errors"] = tool_errors
            error_messages.append(f"{len(tool_errors)} tool(s) failed to initialize")

        if policy_errors:
            response_data.update(policy_errors)
            if "policy_errors" in policy_errors:
                error_messages.append(f"{len(policy_errors['policy_errors'])} policy/policies failed to load")

        if error_messages:
            response_data["message"] = "; ".join(error_messages)

        await invalidate_agent_graph_cache(request, str(agent_id), draft=True, published=False)

        return JSONResponse(response_data)
    except Exception as e:
        logger.error(f"Failed to save draft: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/config/draft/llm")
@_finish_draft_write
async def patch_draft_llm(request: Request, agent_id: Optional[str] = None):
    """Update only the LLM section of the draft. No registry reload or agent rebuild."""
    agent_id = await resolve_registered_agent_id(agent_id)
    try:
        from cuga.backend.server.config_store import load_draft

        data = await request.json()
        if not isinstance(data, dict):
            raise HTTPException(status_code=422, detail="Request body must be a JSON object")
        llm = data.get("llm", data)
        if not isinstance(llm, dict):
            llm = {}
        default_agent = is_default_agent(agent_id)
        state = getattr(request.app.state, "draft_app_state", None) if default_agent else None
        revision = None
        async with agent_draft_lock(agent_id):
            existing_draft = await load_draft(agent_id) or {}
            existing_llm = existing_draft.get("llm") or {}
            if not isinstance(existing_llm, dict):
                existing_llm = {}
            for k in list(llm.keys()):
                if is_secret_field_name(k) and llm[k] == "":
                    llm.pop(k, None)
            merged_llm = {**existing_llm, **llm}
            _draft_write_started.get().set()
            full_draft = await save_draft_section_unlocked(agent_id, "llm", merged_llm)
            if state:
                revision = mark_draft_llm_update(state)
        if revision is not None:
            await apply_llm_to_draft_state(state, agent_id, full_draft.get("llm") or {}, revision)
        elif not default_agent:
            await invalidate_agent_graph_cache(request, agent_id, draft=True, published=False)
        return JSONResponse({"status": "success", "version": "draft", "agent_id": agent_id})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to patch draft LLM: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/config/draft/tools")
@_finish_draft_write
async def patch_draft_tools(request: Request, agent_id: Optional[str] = None):
    """Update only the tools section of the draft. Triggers registry reload and agent rebuild."""
    agent_id = await resolve_registered_agent_id(agent_id)
    try:
        from cuga.backend.server.config_store import _parse_agent_id
        from cuga.backend.tools_env.registry.utils.api_utils import get_registry_base_url

        data = await request.json()
        tools = data.get("tools", data)
        tools_list = tools if isinstance(tools, list) else []
        state = getattr(request.app.state, "draft_app_state", None)
        apply_shared_draft = is_default_agent(agent_id)
        revision = None

        if not apply_shared_draft or not state:
            full_draft = await load_and_patch_draft(agent_id, "tools", tools_list)
        else:
            async with agent_draft_lock(agent_id):
                _draft_write_started.get().set()
                full_draft = await save_draft_section_unlocked(agent_id, "tools", tools_list)
                revision = mark_draft_llm_update(state)
            state.tools_include_by_app = {
                t["name"]: t["include"]
                for t in tools_list
                if isinstance(t, dict)
                and t.get("name")
                and isinstance(t.get("include"), list)
                and len(t["include"]) > 0
            } or None
            current_version = getattr(state, "tools_include_version", 0)
            if isinstance(current_version, str):
                current_version = int(current_version) if current_version.isdigit() else 0
            state.tools_include_version = current_version + 1

        tool_errors = {}
        # Bound before the try so the shortlister re-warm below can reference it
        # even if the reload path fails early.
        draft_agent_id = None
        try:
            base_agent_id = _parse_agent_id(str(agent_id))
            draft_agent_id = f"{base_agent_id}--draft"
            registry_url = get_registry_base_url()
            async with httpx.AsyncClient() as client:
                r = await client.post(f"{registry_url}/reload?agent_id={draft_agent_id}", timeout=10.0)
                r.raise_for_status()
                reload_data = r.json()
                if reload_data.get("status") == "partial" and "errors" in reload_data:
                    tool_errors = reload_data["errors"]
        except Exception as reload_err:
            logger.warning(f"Failed to reload registry for PATCH tools: {reload_err}")

        if revision is not None:
            await apply_llm_to_draft_state(state, agent_id, full_draft.get("llm") or {}, revision)
            try:
                draft_agent = getattr(state, "agent", None)
                if draft_agent:
                    await rebuild_agent_from_config(draft_agent, full_draft, use_draft=True)
            except Exception as rebuild_err:
                logger.error(f"Failed to rebuild draft agent graph after PATCH tools: {rebuild_err}")
        else:
            await invalidate_agent_graph_cache(request, agent_id, draft=True, published=False)

        try:
            from cuga.backend.server.main import warm_shortlister_catalogue

            await warm_shortlister_catalogue(agent_id=draft_agent_id)
        except Exception as warm_err:
            logger.warning(f"Shortlister re-warm after PATCH tools skipped: {warm_err}")

        response_data = {
            "status": "partial" if tool_errors else "success",
            "version": "draft",
            "agent_id": agent_id,
        }
        if tool_errors:
            response_data["tool_errors"] = tool_errors
        return JSONResponse(response_data)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to patch draft tools: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/config/draft/agent")
async def patch_draft_agent(request: Request, agent_id: Optional[str] = None):
    """Update only the agent (name, description) section of the draft."""
    agent_id = await resolve_registered_agent_id(agent_id)
    try:
        data = await request.json()
        agent_meta = data.get("agent", data)
        if isinstance(agent_meta, dict):
            name = agent_meta.get("name")
            if not name or not str(name).strip():
                raise HTTPException(status_code=400, detail="Agent name is required")
            await load_and_patch_draft(agent_id, "agent", agent_meta)
            await invalidate_agent_graph_cache(request, agent_id, draft=True, published=False)
        return JSONResponse({"status": "success", "version": "draft", "agent_id": agent_id})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to patch draft agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/config/draft/supervisor")
async def patch_draft_supervisor(request: Request, agent_id: Optional[str] = None):
    """Update only the supervisor (subAgents, planApproval) section of the draft."""
    if not agent_registry.is_agent_registry_enabled():
        raise HTTPException(status_code=404, detail="Agent registry is disabled")
    agent_id = await resolve_registered_agent_id(agent_id)
    try:
        data = await request.json()
        supervisor = data.get("supervisor", data)
        if not isinstance(supervisor, dict):
            raise HTTPException(status_code=400, detail="supervisor must be a dict")
        save_seq = data.get("saveSeq")
        to_store = {k: v for k, v in supervisor.items() if k != "_saveSeq"}
        async with agent_draft_lock(agent_id):
            from cuga.backend.server.config_store import load_draft

            existing = await load_draft(agent_id) or {}
            stored = existing.get("supervisor") if isinstance(existing.get("supervisor"), dict) else {}
            try:
                stored_seq = int(stored.get("_saveSeq") or 0)
            except (TypeError, ValueError):
                stored_seq = 0
            if save_seq is not None:
                incoming_seq = _strict_save_seq(save_seq)
                if incoming_seq <= stored_seq:
                    raise HTTPException(
                        status_code=409,
                        detail={"message": "Stale supervisor update", "saveSeq": stored_seq},
                    )
                to_store["_saveSeq"] = incoming_seq
            else:
                to_store["_saveSeq"] = stored_seq + 1
            await save_draft_section_unlocked(agent_id, "supervisor", to_store)
        await invalidate_agent_graph_cache(request, agent_id, draft=True, published=False)
        return JSONResponse({"status": "success", "version": "draft", "agent_id": agent_id})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to patch draft supervisor: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/config/draft/policies")
async def patch_draft_policies(request: Request, agent_id: Optional[str] = None):
    """Update only the policies section of the draft. No registry reload or agent rebuild."""
    agent_id = await resolve_registered_agent_id(agent_id)
    try:
        data = await request.json()
        policies = data.get("policies", data)
        if is_default_agent(agent_id):
            full_draft = await load_and_patch_draft(agent_id, "policies", policies)
            state = getattr(request.app.state, "draft_app_state", None)
            if state and state.policy_system and state.policy_system.storage:
                raw_policies = full_draft.get("policies")
                policies_list = policies_list_from_config(raw_policies)
                try:
                    from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage
                    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import (
                        invalidate_toolguard_provider,
                    )

                    await apply_policies_data_to_storage(
                        state.policy_system.storage,
                        policies_list,
                        clear_existing=True,
                        filesystem_sync=state.policy_filesystem_sync,
                    )
                    await state.policy_system.initialize()

                    # Invalidate the ToolGuard runtime cache so the next tool call
                    # re-initialises with the updated policy (e.g. guards_enabled toggle).
                    draft_agent = getattr(state, "agent", None)
                    if draft_agent:
                        tp = getattr(draft_agent, "tool_provider", None)
                        if tp is not None:
                            invalidate_toolguard_provider(tp)
                except Exception as policy_err:
                    logger.warning(f"Failed to apply policies from PATCH: {policy_err}")
        else:
            # Hold the lock across both the config-store write and the policy-collection
            # replacement so a concurrent save cannot produce a diverged state: the
            # collection is always populated from the exact draft that was just persisted.
            async with agent_draft_lock(agent_id):
                full_draft = await save_draft_section_unlocked(agent_id, "policies", policies)
                raw_policies = full_draft.get("policies")
                policies_list = policies_list_from_config(raw_policies)
                try:
                    from cuga.backend.cuga_graph.policy.configurable import create_agent_policy_system

                    await create_agent_policy_system(
                        agent_id=agent_id,
                        draft=True,
                        policies_data=policies_list,
                    )
                except Exception as policy_err:
                    logger.warning(f"Failed to apply non-default agent policies from PATCH: {policy_err}")
            await invalidate_agent_graph_cache(request, agent_id, draft=True, published=False)
        return JSONResponse({"status": "success", "version": "draft", "agent_id": agent_id})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to patch draft policies: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/config/draft/special_instructions")
async def patch_draft_special_instructions(request: Request, agent_id: Optional[str] = None):
    """Persist special_instructions to draft config."""
    agent_id = await resolve_registered_agent_id(agent_id)
    try:
        body = await request.json()
        value = body.get("special_instructions", "") or ""
        await load_and_patch_draft(agent_id, "special_instructions", value)
        if is_default_agent(agent_id):
            draft_state = getattr(request.app.state, "draft_app_state", None)
            draft_agent = getattr(draft_state, "agent", None) if draft_state is not None else None
            if draft_agent is not None:
                draft_agent.special_instructions = value or None
        else:
            await invalidate_agent_graph_cache(request, agent_id, draft=True, published=False)
        return JSONResponse({"status": "success", "version": "draft", "agent_id": agent_id})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to patch draft special_instructions: {e}")
        raise HTTPException(status_code=500, detail=str(e))

from __future__ import annotations

import asyncio
import datetime
import platform
import re
import shutil
import os
import subprocess
import tempfile
import uuid
import yaml
import httpx
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, List, Dict, Any, Union, Optional

if TYPE_CHECKING:
    from cuga.backend.activity_tracker.tracker import ActivityTracker
    from cuga.backend.browser_env.browser.extension_env_async import ExtensionEnv
    from cuga.backend.browser_env.browser.gym_env_async import BrowserEnvGymAsync
    from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph as DynamicAgentGraph
    from cuga.backend.cuga_graph.state.agent_state import AgentState
    from cuga.backend.cuga_graph.utils.agent_loop import OutputFormat
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse
    from cuga.backend.storage.checkpoint import CheckpointerHandle
    from langgraph.checkpoint.base import BaseCheckpointSaver

from pathlib import Path
import traceback
from pydantic import BaseModel, ValidationError
from fastapi import Depends, FastAPI, Request, HTTPException, Query, File, UploadFile
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse, RedirectResponse, Response
from fastapi.middleware.cors import CORSMiddleware

# Import openlit_init BEFORE any other Cuga imports.
# This triggers process-level initialization of OpenLit observability (if enabled).
# The module sets OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES at import time,
# ensuring whichever library creates the OTel TracerProvider first (e.g. Langfuse)
# picks up the correct resource attributes (agent.id, service.version, etc.).
# The module also calls init_openlit() at import time to set up instrumentation.
import cuga.backend.observability.openlit_init as _openlit_init  # noqa: F401

from loguru import logger

from cuga.backend.server.error_responses import (
    log_error_ref,
    safe_error_payload,
    safe_error_response,
)
from cuga.config import (
    get_app_name_from_url,
    get_user_data_path,
    settings,
    PACKAGE_ROOT,
    LOGGING_DIR,
    TRACES_DIR,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem.paths import (
    assert_resolved_path_under,
)
from cuga.backend.server import agent_registry
from cuga.backend.server import agents_routes
from cuga.backend.server import manage_routes
from cuga.backend.server import secrets_routes
from cuga.backend.server.workspace_upload import (
    MAX_UPLOAD_BYTES,
    delete_thread_uploads,
    fetch_host_workspace_tree,
    format_upload_context,
    resolve_host_workspace_path,
    sanitize_upload_filename,
    upload_workspace_bytes,
    validate_upload_content,
)
from cuga.backend.server.workspace_sandbox import (
    NATIVE_WORKSPACE_ROOT,
    SANDBOX_WORKSPACE_ROOT,
    fetch_native_workspace_tree,
    fetch_sandbox_workspace_tree,
    native_workspace_text_preview,
    read_native_workspace_bytes,
    read_sandbox_workspace_bytes,
    sandbox_text_preview,
    workspace_tree_is_native_backed,
    workspace_tree_is_sandbox_backed,
)
from cuga.backend.server.auth import require_auth, require_chat_access, require_manage_access
from cuga.backend.server.auth.dependencies import _auth_enabled, _authorization_enabled, has_manage_access
from cuga.backend.server.auth.models import TokenResponse, UserInfo
from cuga.backend.server.tool_guard_generation import (
    build_tool_guard_generation_agent,
    generate_tool_guards_for_policy,
)
from cuga.backend.server.conversation_history import ThreadOwnershipError, get_conversation_db
from cuga.backend.server.runtime_refresh import runtime_stream

# Default user ID for conversation history
DEFAULT_USER_ID = "default_user"
_RUNTIME_LLM_UNSET = object()


def _workspace_thread_id(request: Request, query_thread_id: Optional[str]) -> Optional[str]:
    tid = (query_thread_id or "").strip() or (request.headers.get("x-thread-id") or "").strip()
    return tid or None


def _canonical_thread_id(thread_id: str) -> str:
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise HTTPException(status_code=400, detail="thread_id is required")
    return thread_id.strip()


def _runtime_agent_id(request: Request) -> Optional[str]:
    """Normalize explicit agent IDs while allowing controls to use the bound agent."""
    if not agent_registry.is_agent_registry_enabled():
        return "cuga-default"
    return request.headers.get("X-Agent-ID") or None


async def _assert_thread_access(
    thread_id: str, user_id: str, agent_id: Optional[str] = None, *, create: bool = True
) -> Optional[str]:
    """Check ownership; only mutations reserve unused thread IDs."""
    thread_id = _canonical_thread_id(thread_id)
    try:
        return await get_conversation_db().claim_thread(thread_id, user_id, agent_id, create=create)
    except ThreadOwnershipError as exc:
        # Same response as an unknown thread, so a caller cannot probe which IDs exist (#774).
        raise HTTPException(status_code=404, detail="Conversation not found") from exc
    except Exception as exc:
        logger.error(f"Thread ownership unavailable: {exc}")
        raise _conversation_unavailable() from exc


class _LeaseLost(Exception):
    """A long operation noticed it no longer holds the conversation's lease."""


def _conversation_unavailable() -> HTTPException:
    """A storage failure: retryable, and not a sign that the conversation is gone (#774).

    The response does not depend on the thread ID, so it reveals nothing about which IDs exist.
    """
    return HTTPException(
        status_code=503, detail="Conversation temporarily unavailable", headers={"Retry-After": "2"}
    )


def _checkpoint_thread_id(thread_id: str, user_id: str, agent_id: str, entry: str = "web") -> str:
    from cuga.backend.server.thread_scope import checkpoint_thread_id

    return checkpoint_thread_id(thread_id, user_id, agent_id, entry)


def _workspace_user_id(current_user: Optional[UserInfo]) -> str:
    return current_user.sub if current_user else DEFAULT_USER_ID


async def _assert_run_thread_access(
    thread_id: str, user_id: str, agent_id: Optional[str] = None, *, create: bool = True
) -> None:
    """Authorize the source thread before loading state or issuing capabilities.

    ``create=False`` checks ownership without reserving an unused ID, for chats that are never
    continued (preview, draft) and for a new chat before its conversation record exists.
    """
    provider = getattr(app_state, "knowledge_provider", None)
    if user_id and user_id != DEFAULT_USER_ID and provider is not None:
        # Do not reserve runtime ownership for a caller denied by existing
        # knowledge ownership, or the real owner could be locked out.
        if not provider.check_session_access(thread_id.strip(), user_id):
            raise HTTPException(status_code=403, detail="access denied to session")
    if agent_id is not None:
        await _assert_thread_access(thread_id, user_id, agent_id, create=create)
    if not user_id or user_id == DEFAULT_USER_ID:
        return
    thread_id = thread_id.strip()
    if agent_id is None:
        await _assert_thread_access(thread_id, user_id, create=create)
    # Disabling knowledge must not release existing ownership: conversation
    # cleanup still reaches its collections and remaining workspace data.
    if provider is not None or _knowledge_enabled_for_app_state(app_state):
        from cuga.backend.knowledge.auth import ensure_session_access

        ensure_session_access(thread_id, user_id, provider)


async def _require_workspace_thread_access(
    request: Request,
    thread_id: Optional[str],
    current_user: Optional[UserInfo],
) -> Optional[str]:
    tid = _workspace_thread_id(request, thread_id)
    if tid:
        owner_agent = await _assert_thread_access(tid, _workspace_user_id(current_user), create=False)
        if owner_agent is None:
            raise HTTPException(status_code=404, detail="Thread not found")
    return tid


def _strip_redundant_cuga_workspace_prefix(user_path: str) -> str:
    """Older tree API used paths like ``cuga_workspace/foo``; normalize to ``foo``."""
    p = (user_path or "").strip().replace("\\", "/")
    while p.startswith("cuga_workspace/"):
        p = p[len("cuga_workspace/") :]
    if p == "cuga_workspace":
        p = ""
    return p.strip() or "."


def _resolve_path_under_cuga_workspace(user_path: str) -> Path:
    """Resolve user_path to an absolute path; must stay under cuga_workspace."""
    user_path = _strip_redundant_cuga_workspace_prefix(user_path)
    workspace_path = (Path(os.getcwd()) / "cuga_workspace").resolve()
    ws = os.fspath(workspace_path)
    if os.path.isabs(user_path):
        resolved = os.path.abspath(user_path)
    else:
        resolved = os.path.abspath(os.path.join(ws, user_path))
    candidate = Path(resolved)
    try:
        candidate.relative_to(workspace_path)
    except (ValueError, RuntimeError) as e:
        raise ValueError("Path outside workspace") from e
    return candidate


def _session_knowledge_collection(thread_id: str) -> str:
    from cuga.backend.knowledge.session_provider import session_collection_name

    return session_collection_name(thread_id)


async def _release_sandbox_thread(thread_id: str, agent_id: str) -> None:
    """Free the thread's kernel in sandbox-api when the execd sandbox is on."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import connection

    if connection.execd_active():
        from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import ExecdExecutor

        await ExecdExecutor.release_thread(thread_id, agent_id=agent_id)


async def _delete_session_knowledge_for_thread(app_state: "AppState", thread_id: str) -> None:
    from cuga.backend.knowledge.sources import drop_ledger

    drop_ledger(thread_id)

    if not app_state:
        return

    engine = getattr(app_state, "knowledge_engine", None)
    if engine:
        await engine.drop_collection(_session_knowledge_collection(thread_id))

    provider = getattr(app_state, "knowledge_provider", None)
    if provider:
        provider.clear_session(thread_id)


async def _delete_child_checkpoints(
    *,
    saver: Any,
    agent_id: str,
    conversation_id: str,
    user_id: str,
) -> None:
    """Delete the conversation-scoped supervisor child checkpoints of one conversation.

    Read both legacy IDs in ``service_scope`` and the durable registry in the parent's
    reserved namespace. The latter survives stops and errors before a node returns its
    state update. Called before parent deletion; read/delete failures remain retriable.
    """
    from cuga.backend.storage.checkpoint.children import recorded_child_ids

    parent_key = _checkpoint_thread_id(conversation_id, user_id, agent_id)
    last = await saver.aget_tuple({"configurable": {"thread_id": parent_key}})
    scope = ((last.checkpoint or {}).get("channel_values") or {}).get("service_scope") if last else None
    children = list(scope.get("child_checkpoint_ids") or []) if isinstance(scope, dict) else []
    children.extend(await recorded_child_ids(saver, parent_key))
    for child_key in dict.fromkeys(child for child in children if isinstance(child, str) and child):
        await saver.adelete_thread(child_key)


def _knowledge_config(app_state: "AppState" | None):
    engine = getattr(app_state, "knowledge_engine", None) if app_state else None
    return getattr(engine, "_config", None) if engine else None


def _knowledge_enabled_for_app_state(app_state: "AppState" | None) -> bool:
    config = _knowledge_config(app_state)
    return bool(config and getattr(config, "enabled", False))


def _knowledge_scope_enabled_for_app_state(app_state: "AppState" | None, scope: str) -> bool:
    config = _knowledge_config(app_state)
    if not config or not getattr(config, "enabled", False):
        return False
    if scope == "session":
        return bool(getattr(config, "session_level_enabled", True))
    return bool(getattr(config, "agent_level_enabled", True))


def _knowledge_citations_enabled_for_app_state(app_state: "AppState" | None) -> bool:
    config = _knowledge_config(app_state)
    if not config or not getattr(config, "enabled", False):
        return False
    return bool(getattr(config, "citations_enabled", True))


async def _rollback_partial_knowledge_engine(app_state) -> None:
    """Tear down a partially initialized knowledge engine before clearing it."""
    engine = getattr(app_state, "knowledge_engine", None)
    if engine is None:
        return
    try:
        await engine.aclose()
    except Exception as e:
        logger.debug(f"Knowledge engine aclose during failed init: {e}")
    try:
        engine.shutdown()
    except Exception as e:
        logger.debug(f"Knowledge engine shutdown during failed init: {e}")
    app_state.knowledge_engine = None


async def warm_shortlister_catalogue(agent_id: Optional[str] = None) -> int:
    """Embed the current tool catalogue for cosine shortlisting.

    Called at startup and whenever the registry reloads. Returns the number of
    documents embedded — 0 when the default LLM strategy is configured, which is
    the common case, so this costs nothing unless cosine is switched on.

    Deliberately swallows everything: neither boot nor a tools update should
    fail because an embedding model is unavailable.
    """
    try:
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.registry import ToolRegistryProvider
        from cuga.backend.cuga_graph.nodes.cuga_lite.shortlister import warm_tool_vectors

        provider = ToolRegistryProvider(agent_id=agent_id)
        tools = await provider.get_all_tools()
        return await warm_tool_vectors(tools)
    except Exception as e:
        logger.warning(f"Shortlister catalogue warm-up skipped: {e}")
        return 0


async def wait_for_saved_knowledge_config(app_state, timeout_s: float = 120.0) -> None:
    """Wait until startup has applied the saved knowledge config, so warmup loads the agent's model.

    The engine starts with the settings' model and the saved config switches it seconds later.
    Warming first loads a model the agent may not use, and fails offline when only the agent's
    model is cached; a failed warmup keeps the agent's knowledge tools out of the registry.
    """
    applied = getattr(app_state, "knowledge_startup_config_applied", None)
    if applied is None:  # not started by the server lifespan: nothing is pending
        return
    try:
        await asyncio.wait_for(applied.wait(), timeout_s)
    except asyncio.TimeoutError:
        logger.warning(
            f"Saved knowledge config not applied within {timeout_s:g}s; warming the settings' model"
        )


async def run_knowledge_startup(app_state, kb_config, *, init_fn) -> None:
    """Lifespan knowledge boot: isolate init failures so the server still starts."""
    if kb_config.enabled:
        try:
            await init_fn(app_state, kb_config)
        except Exception as e:
            logger.warning(f"Failed to initialize knowledge engine: {e}")
            await _rollback_partial_knowledge_engine(app_state)
            app_state.set_subsystem_status(
                "knowledge",
                "failed",
                "Knowledge subsystem failed to initialize",
                {"error": str(e)},
            )
    else:
        app_state.knowledge_engine = None
        logger.info("Knowledge features disabled (knowledge.enabled=false)")
        app_state.set_subsystem_status("knowledge", "disabled", "Knowledge subsystem disabled")


def _format_sources_footer(sources: list[dict]) -> str:
    """Build a plain-text sources footer for WXO-mode answers."""
    lines = []
    for s in sources:
        page = f" p.{s['page']}" if s.get("page") is not None else ""
        lines.append(f"[{s['n']}] {s['filename']}{page}")
    return "\n\nSources:\n" + "\n".join(lines)


async def _rehydrate_citation_ledger(
    app_state: "AppState",
    thread_id: str,
    user_id: str,
    is_resume: bool = False,
    agent_id: Optional[str] = None,
) -> None:
    """Prepare the citation ledger at the start of a NEW user turn.

    Two jobs:
    1. Rehydrate: after a restart the in-memory ledger is gone, so restore
       cite_ids from the on-disk conversation to keep them collision-free.
       Only runs when the ledger is absent.
    2. begin_turn: scope citations to THIS turn's retrieval, so an id from an
       earlier turn resolves in this turn's answer only if the citation check
       verifies it.

    A HITL resume (tool approval, clarifying answer) re-enters ``event_stream``
    but is a CONTINUATION of the same logical turn — the pre-interrupt search
    node does not re-run, so its cite_ids must stay in scope. On resume we do
    nothing: the ledger already exists and begin_turn() would wrongly wipe this
    turn's retrieval scope and strip legitimate citations from the answer.

    WXO-mode Answer events are raw text (not JSON) and are intentionally
    skipped by the ``isinstance(payload, dict)`` guard below.

    Must never break the turn — every failure mode is swallowed.
    """
    if not thread_id:
        return
    # Gate on the SAME session-aware predicate that stamping and resolution use
    # (citations_enabled_for), not the agent-only flag — otherwise a thread with
    # a per-session override diverges: rehydration is skipped while writes still
    # register, so the fresh ledger re-issues colliding cite_ids after a restart.
    from cuga.backend.knowledge.sources import citations_enabled_for

    config = _knowledge_config(app_state)
    if not config or not getattr(config, "enabled", False):
        return
    if not citations_enabled_for(config, thread_id):
        return
    try:
        from cuga.backend.knowledge.sources import get_ledger as _get_ledger

        _ledger = _get_ledger(thread_id, create=False)
        if _ledger is None:
            conversation_db = get_conversation_db()
            stream_history = await conversation_db.get_stream_events(
                agent_id or app_state.agent_id, thread_id, user_id
            )
            events_list = stream_history.events if stream_history else []
            # Create even when there is no history, so begin_turn() below always
            # has a ledger to scope — a fresh conversation's first turn included.
            _ledger = _get_ledger(thread_id)  # create
            for ev in events_list:
                if ev.event_name != "Answer":
                    continue
                try:
                    payload = json.loads(ev.event_data)
                    if not isinstance(payload, dict):
                        # WXO-mode Answer events are raw text — skip intentionally
                        continue
                    for snap in payload.get("sources", []) or []:
                        _ledger.restore(snap)
                except Exception:
                    logger.debug(
                        "Citation ledger rehydration: skipped event for thread %s",
                        thread_id,
                    )
                    continue
        # Scope citations to THIS turn's retrieval — but only on a genuinely new
        # turn. A HITL resume is a continuation of the same turn, so begin_turn()
        # would wipe the pre-interrupt search scope and strip legitimate
        # citations. Rehydration above still runs on resume, so a restart during
        # an interrupt (which wipes the in-memory ledger) is recovered.
        if not is_resume:
            _ledger.begin_turn()
    except Exception as e:
        logger.debug("Citation ledger rehydration skipped for thread %s: %s", thread_id, e)


def _skills_effective_enabled() -> bool:
    return getattr(settings.skills, "enabled", False)


async def _initialize_default_draft_policy_system():
    from cuga.backend.cuga_graph.policy.configurable import (
        PolicyConfigurable,
        get_agent_policy_collection_name,
    )
    from cuga.backend.cuga_graph.policy.storage import PolicyStorage
    from cuga.backend.storage.embedding import get_embedding_config

    draft_collection = get_agent_policy_collection_name(draft=True)
    emb_cfg = get_embedding_config()
    draft_storage = PolicyStorage(
        collection_name=draft_collection,
        embedding_provider=os.getenv("STORAGE_EMBEDDING_PROVIDER")
        or os.getenv("POLICY_EMBEDDING_PROVIDER")
        or emb_cfg["provider"],
        embedding_model=os.getenv("STORAGE_EMBEDDING_MODEL")
        or os.getenv("POLICY_EMBEDDING_MODEL")
        or emb_cfg["model"],
        embedding_base_url=os.getenv("STORAGE_EMBEDDING_BASE_URL")
        or os.getenv("POLICY_EMBEDDING_BASE_URL")
        or emb_cfg["base_url"],
        embedding_api_key=os.getenv("STORAGE_EMBEDDING_API_KEY")
        or os.getenv("POLICY_EMBEDDING_API_KEY")
        or emb_cfg["api_key"],
    )
    await draft_storage.initialize_async()
    policy_system = PolicyConfigurable(storage=draft_storage)
    await policy_system.initialize()
    return policy_system, draft_collection


try:
    from langfuse.langchain import CallbackHandler
except ImportError:
    try:
        from langfuse.callback.langchain import LangchainCallbackHandler as CallbackHandler
    except ImportError:
        CallbackHandler = None

# Import embedded assets with feature flag
USE_EMBEDDED_ASSETS = os.getenv("USE_EMBEDDED_ASSETS", "false").lower() in ("true", "1", "yes", "on")

if USE_EMBEDDED_ASSETS:
    try:
        from .embedded_assets import embedded_assets

        print("✅ Using embedded assets (enabled via USE_EMBEDDED_ASSETS)")
    except ImportError:
        USE_EMBEDDED_ASSETS = False
        print("❌ Embedded assets enabled but not found, falling back to file system")
else:
    print("📁 Using file system assets (embedded assets disabled)")

try:
    from agent_analytics.instrumentation.configs import OTLPCollectorConfig
    from agent_analytics.instrumentation import agent_analytics_sdk
except ImportError as e:
    logger.warning(f"Failed to import agent_analytics: {e}")
    OTLPCollectorConfig = None
    agent_analytics_sdk = None

# Moved to top of file

# Path constants
TRACE_LOG_PATH = os.path.join(TRACES_DIR, "trace.log")
FRONTEND_DIST_DIR = os.path.join(PACKAGE_ROOT, "frontend", "dist")
EXTENSION_DIR = os.path.join(PACKAGE_ROOT, "..", "frontend_workspaces", "extension", "releases", "chrome-mv3")
STATIC_DIR_FLOWS_PATH = os.path.join(PACKAGE_ROOT, "backend", "server", "flows")

# Create logging directory
if settings.advanced_features.tracker_enabled:
    os.makedirs(LOGGING_DIR, exist_ok=True)


class AppState:
    """A class to hold and manage all application state variables."""

    def __init__(self):
        from cuga.backend.cuga_graph.utils.agent_loop import OutputFormat

        # Initializing all state variables to None or default values.
        self.tracker: Optional[ActivityTracker] = None
        self.env: Optional[BrowserEnvGymAsync | ExtensionEnv] = None
        self.agent: Optional[DynamicAgentGraph] = (
            None  # Replace Any with your Agent's class type if available
        )
        self.policy_system: Optional[Any] = None  # PolicyConfigurable instance
        self.policy_filesystem_sync: Optional[Any] = None  # PolicyFilesystemSync instance
        # Per-thread cancellation events for concurrent user support
        # Using asyncio.Event for thread-safe cancellation signaling
        self.stop_events: Dict[str, asyncio.Event] = {}
        self.output_format: OutputFormat = (
            OutputFormat.WXO if settings.advanced_features.wxo_integration else OutputFormat.DEFAULT
        )
        self.package_dir: str = PACKAGE_ROOT

        # Set up static directories - use embedded assets if available
        if USE_EMBEDDED_ASSETS:
            try:
                frontend_path, extension_path = embedded_assets.extract_assets()
                self.STATIC_DIR_HTML: Optional[str] = str(frontend_path)
                self.EXTENSION_PATH: Optional[str] = str(extension_path)
                print(f"✅ Using embedded frontend: {self.STATIC_DIR_HTML}")
                print(f"✅ Using embedded extension: {self.EXTENSION_PATH}")
            except Exception as e:
                print(f"❌ Failed to extract embedded assets: {e}")
                self.static_dirs: List[str] = [FRONTEND_DIST_DIR]
                self.STATIC_DIR_HTML: Optional[str] = next(
                    (d for d in self.static_dirs if os.path.exists(d)), None
                )
                self.EXTENSION_PATH: Optional[str] = EXTENSION_DIR
        else:
            self.static_dirs: List[str] = [FRONTEND_DIST_DIR]
            self.STATIC_DIR_HTML: Optional[str] = next(
                (d for d in self.static_dirs if os.path.exists(d)), None
            )
            self.EXTENSION_PATH: Optional[str] = EXTENSION_DIR
        self.STATIC_DIR_FLOWS: str = STATIC_DIR_FLOWS_PATH
        self.agent_id: str = "cuga-default"
        self.config_version: Optional[int] = None
        # Session/agent knowledge state provider (initialized lazily)
        self.knowledge_provider: Optional[Any] = None
        self.tools_include_by_app: Optional[Dict[str, List[str]]] = None
        self.tools_include_version: int = 0
        self.current_llm: Optional[Any] = None
        self.background_tasks: List[asyncio.Task] = []
        self.subsystem_statuses: Dict[str, Dict[str, Any]] = {}
        # Per-(agent_id, draft|published) built graph cache for non-default agents
        # (issue #101 supervisor registry). Keyed by (agent_id, use_draft); invalidated by
        # manage_routes on draft-save/publish for that agent_id. cuga-default is unaffected —
        # it keeps using self.agent / draft_app_state.agent directly, never this cache.
        self.agent_graphs_cache: Dict[Any, Any] = {}
        self.agent_graph_build_locks: Dict[Any, Any] = {}
        self.agent_graph_generations: Dict[str, int] = {}
        # LangGraph checkpointer shared by the published graphs (issue #774). Owned by
        # lifespan(): created before any published graph is built, closed after every
        # graph owner and background task is gone. Close and probe the handle, never
        # ``graph.checkpointer`` (a strict-msgpack compile swaps in a clone).
        self.checkpointer_handle: Optional["CheckpointerHandle"] = None
        self.initialize_sdk()

    @property
    def checkpointer(self) -> Optional["BaseCheckpointSaver"]:
        """The shared saver (``checkpointer_handle.saver``), or ``None`` before startup."""
        handle = self.checkpointer_handle
        return handle.saver if handle is not None else None

    def set_subsystem_status(
        self, name: str, state: str, message: str = "", details: Optional[Dict[str, Any]] = None
    ) -> None:
        payload = {
            "state": state,
            "message": message,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if details:
            payload["details"] = details
        else:
            payload["details"] = {}
        self.subsystem_statuses[name] = payload

    def get_subsystem_status(self, name: str) -> Dict[str, Any]:
        return self.subsystem_statuses.get(
            name,
            {
                "state": "unknown",
                "message": "",
                "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "details": {},
            },
        )

    def get_subsystem_statuses(self) -> Dict[str, Dict[str, Any]]:
        return {name: status.copy() for name, status in self.subsystem_statuses.items()}

    def initialize_sdk(self):
        """Initializes the analytics SDK and logging."""
        logs_dir_path = TRACES_DIR

        if agent_analytics_sdk is not None and OTLPCollectorConfig is not None:
            os.makedirs(logs_dir_path, exist_ok=True)
            agent_analytics_sdk.initialize_logging(
                tracer_type=agent_analytics_sdk.SUPPORTED_TRACER_TYPES.LOG,
                logs_dir_path=logs_dir_path,
                log_filename="trace",
                config=OTLPCollectorConfig(
                    endpoint="",
                    app_name='cuga',
                ),
            )


class DraftAppState:
    """State for the draft agent (Manage chat). Isolated from published app_state."""

    def __init__(self):
        self.tools_include_by_app: Optional[Dict[str, List[str]]] = None
        self.tools_include_version: int = 0
        self.current_llm: Optional[Any] = None
        self.agent: Optional[DynamicAgentGraph] = None
        self.policy_system: Optional[Any] = None
        self.policy_filesystem_sync: Optional[Any] = None  # PolicyFilesystemSync instance for draft
        self.draft_knowledge_config: Optional[Any] = None  # Legacy singular — kept for back-compat
        # Per-agent draft knowledge configs (multi-tenant safe). Key: base
        # agent_id (without "--draft" suffix). Readers should prefer this
        # dict and only fall back to the singular attr above.
        self.draft_knowledge_configs: Dict[str, Any] = {}


# Create a single instance of the AppState class to be used throughout the application.
app_state = AppState()
draft_app_state = DraftAppState()


class ChatRequest(BaseModel):
    messages: List[Dict[str, Any]]
    stream: bool = False


class AttachmentSnapshotItem(BaseModel):
    knowledge_filename: str
    display_name: str
    mime_type: Optional[str] = None
    size_bytes: Optional[int] = None
    scope: str = "session"


def format_time_custom():
    """Formats the current time as HH-MM-SS."""
    now = datetime.datetime.now()
    return f"{now.hour:02d}-{now.minute:02d}-{now.second:02d}"


async def _open_checkpointer() -> None:
    """Create the shared checkpointer handle from ``settings.storage`` (issue #774).

    Never falls back to memory: a durable saver that cannot be opened fails startup.
    """
    from cuga.backend.storage.checkpoint import create_checkpointer

    storage = settings.storage
    try:
        app_state.checkpointer_handle = await create_checkpointer(storage)
    except Exception as exc:
        # Type name only: driver errors can echo connection details.
        logger.error(
            "Startup aborted: could not open the checkpointer (storage.checkpointer={}, storage.mode={}): {}. "
            "Check the [storage] settings, or set storage.checkpointer=memory.",
            getattr(storage, "checkpointer", None),
            getattr(storage, "mode", None) or "local",
            type(exc).__name__,
        )
        raise


async def _close_checkpointer() -> None:
    """Close the shared checkpointer handle; never raises."""
    handle = app_state.checkpointer_handle
    if handle is None:
        return
    app_state.checkpointer_handle = None
    try:
        await handle.aclose()
        logger.info("Checkpointer closed (kind={})", handle.kind)
    except Exception as exc:
        logger.warning("Closing the checkpointer failed (kind={}): {}", handle.kind, type(exc).__name__)


async def _build_published_default_agent(
    *,
    tool_provider: Any,
    startup_config: Optional[Dict[str, Any]],
    startup_llm_cfg: Optional[Dict[str, Any]],
    startup_version: Optional[int] = None,
    langfuse_handler: Any = None,
    runtime_state: Any = None,
) -> "DynamicAgentGraph":
    """Build the published cuga-default graph at startup (``app_state.agent``).

    It compiles on the shared lifespan saver, so a publish rebuild keeps conversations
    (issue #774). The draft graph is built separately and keeps its own MemorySaver.
    """
    from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph as DynamicAgentGraph
    from cuga.backend.server.manage_routes import _extract_agent_feature_overrides

    from cuga.backend.server.config_fingerprint import compute_published_fingerprint

    fingerprint = await compute_published_fingerprint(startup_config) if startup_config is not None else None
    from cuga.backend.server.runtime_refresh import prepare_runtime

    state = runtime_state
    if state is None:
        state = await prepare_runtime(app_state, startup_config or {}, keep_store_when_list_empty=True)
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.combined import CombinedToolProvider

    if isinstance(tool_provider, CombinedToolProvider):
        tool_provider.get_include_by_app = lambda: (state.tools_include_by_app, startup_version or 0)
    overrides = _extract_agent_feature_overrides(startup_config or {})
    agent = DynamicAgentGraph(
        None,
        langfuse_handler=langfuse_handler,
        policy_system=state.policy_system,
        tool_provider=tool_provider,
        llm_config=startup_llm_cfg or None,
        enable_todos=overrides.get("enable_todos"),
        reflection_enabled=overrides.get("reflection_enabled"),
        shortlisting_tool_threshold=overrides.get("shortlisting_tool_threshold"),
        cuga_lite_max_steps=overrides.get("cuga_lite_max_steps"),
        enable_filesystem_tools=overrides.get("enable_filesystem_tools"),
        special_instructions=agent_registry.agent_special_instructions(startup_config or {}),
        supervisor_id=state.agent_id,
        **await agent_registry.supervisor_graph_overrides(
            startup_config or {}, checkpointer=state.checkpointer
        ),
    )
    await agent.build_graph(checkpointer=state.checkpointer)
    agent._checkpoint_config_version = str(startup_version or 0)
    if startup_config is not None:
        agent._config_fingerprint = fingerprint
    agent._runtime_policy_snapshot = state.runtime_policy_snapshot
    agent._runtime_llm = state.current_llm
    agent._runtime_config = startup_config or {}
    return agent


async def _refresh_published_graph(agent_id: str, config: Dict[str, Any], version: int | None) -> Any:
    """Build a complete replacement under a stable lock, then install it."""
    if agent_id != app_state.agent_id:
        app_state.agent_graphs_cache.pop((agent_id, False), None)
        return await _resolve_stream_agent(None, agent_id, False)
    return await _replace_default_runtime(app_state, config, version, reread=True)


async def _replace_default_runtime(
    state: Any, config: dict, version: Any, *, reread: bool = False, force: bool = False
) -> Any:
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.combined import CombinedToolProvider
    from cuga.backend.server.config_fingerprint import compute_published_fingerprint
    from cuga.backend.server.runtime_refresh import prepare_runtime, close_retired_runtime

    lock = getattr(state, "published_runtime_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        state.published_runtime_lock = lock
    async with lock:
        if reread:
            from cuga.backend.server.config_store import load_config

            config, version = await load_config(None, getattr(state, "agent_id", "cuga-default"))
            if not config:
                raise ValueError("Published configuration unavailable")
        fingerprint = await compute_published_fingerprint(config)
        current = state.agent
        # ``force`` rebuilds an unchanged configuration, for policy changes made
        # outside the published config (for example a generated tool guard).
        if (
            not force
            and getattr(current, "_config_fingerprint", None) == fingerprint
            and getattr(current, "_checkpoint_config_version", None) == str(version or 0)
        ):
            return current
        from cuga.backend.server.manage_routes.apply import reload_manager_registry

        await reload_manager_registry()
        prepared = await prepare_runtime(state, config, keep_store_when_list_empty=force)
        try:
            graph = await _build_published_default_agent(
                tool_provider=CombinedToolProvider(
                    get_include_by_app=lambda: (prepared.tools_include_by_app, version or 0),
                    agent_id=prepared.agent_id,
                    app_names=agent_registry.configured_tool_apps(config),
                ),
                startup_config=config,
                startup_llm_cfg=config.get("llm") or {},
                startup_version=version,
                langfuse_handler=getattr(current, "langfuse_handler", None),
                runtime_state=prepared,
            )
        except BaseException:
            if prepared.runtime_policy_snapshot is not None:
                await prepared.runtime_policy_snapshot.disconnect()
            raise
        # A forced rebuild exists for policy changes made outside the published config (a generated
        # tool guard). Copying the published policies over the shared store would delete that change.
        if (
            not force
            and config.get("policies") is not None
            and getattr(state, "policy_system", None) is not None
        ):
            from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage
            from cuga.backend.server.manage_routes.helpers import policies_list_from_config

            try:
                result = await apply_policies_data_to_storage(
                    state.policy_system.storage,
                    policies_list_from_config(config["policies"]),
                    clear_existing=True,
                    filesystem_sync=getattr(state, "policy_filesystem_sync", None),
                )
                if result["errors"]:
                    raise ValueError("Could not persist all published policies")
            except BaseException:
                graph._runtime_retired = True
                await close_retired_runtime(graph)
                raise
        # No await between assignments: requests observe a complete old or new runtime.
        state.current_llm = prepared.current_llm
        state.tools_include_by_app = prepared.tools_include_by_app
        state.config_version = version
        state.tools_include_version = int(version or 0)
        state.agent = graph
        current._runtime_retired = True
        await close_retired_runtime(current)
        return graph


async def _initialize_conversation_storage() -> None:
    """Schema errors must fail deployment, before any request or background work."""
    from cuga.backend.server.thread_lease import get_thread_lease

    try:
        await get_conversation_db().initialize_schema()
        await get_thread_lease().initialize_schema()
    except BaseException:
        from cuga.backend.storage.facade import get_storage

        try:
            await asyncio.shield(get_storage().close_relational_stores())
        except Exception as exc:
            logger.error("Could not close relational stores after schema failure: {}", type(exc).__name__)
        raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown.

    The checkpointer handle wraps the whole app lifespan: it is opened before any
    published graph is built (so every startup path and every later rebuild sees
    it) and closed only after ``_app_lifespan``'s shutdown has closed the graph
    owners, cancelled the background tasks and closed the stores. It is also closed
    when startup fails after it was opened (aiosqlite runs a non-daemon thread).
    """
    from cuga.backend.observability.otel.bootstrap import flush_otel, init_otel

    init_otel()  # does nothing unless observability.tracing is "otel"
    await _open_checkpointer()
    try:
        await _initialize_conversation_storage()
        async with _app_lifespan(app):
            yield
    finally:
        try:
            await _close_checkpointer()
        finally:
            # After SIGTERM, uvicorn ends the process without exit handlers, so OTel would not send the rest itself.
            # `cuga start` kills the process 8 s after SIGTERM: when a step before this one hangs, the data is lost.
            await flush_otel()


@asynccontextmanager
async def _app_lifespan(app: FastAPI):
    """Asynchronous context manager for application startup and shutdown."""
    logger.info("Application is starting up...")
    app_state.set_subsystem_status("policy", "starting", "Initializing policy subsystem")
    app_state.set_subsystem_status("knowledge", "starting", "Initializing knowledge subsystem")

    try:
        from cuga.backend.secrets.seed import seed_secrets_from_env

        await seed_secrets_from_env()
    except Exception as _seed_err:
        logger.debug("secrets seed skipped: {}", _seed_err)

    # Import the roster YAML into the agent config store, when one is configured. This is what makes
    # CUGA_SUPERVISOR_ROSTER work without a second runtime path: /run reads the store like the
    # Manage UI does, and the YAML is only ever an import format. Idempotent, so a restart that
    # changes nothing writes nothing; a missing or malformed file degrades to "no supervisor"
    # rather than blocking startup.
    try:
        from cuga.backend.server import events_bridge as _eb
        from cuga.supervisor_utils.roster_seed import seed_roster

        # Behind the master switch: importing a roster is an events-layer behaviour, and a stray
        # CUGA_SUPERVISOR_ROSTER should not rewrite this instance's agent config store.
        if _eb.events_enabled():
            await seed_roster()
    except Exception as _roster_err:  # noqa: BLE001 — seeding must never stop the server booting
        logger.warning("roster seed skipped: {}", _roster_err)

    # Load hardcoded policies if configured via environment variable
    if os.getenv("CUGA_LOAD_POLICIES", "false").lower() in ("true", "1", "yes", "on"):
        try:
            policies_content = os.getenv("CUGA_POLICIES_CONTENT", "")
            if policies_content:
                from cuga.configurations.instructions_manager import InstructionsManager

                logger.info("Loading hardcoded policies")
                instructions_manager = InstructionsManager()
                instructions_manager.set_instructions_from_one_file(policies_content)
                logger.success("✅ Policies loaded successfully")
        except Exception as e:
            logger.error(f"Failed to load policies: {e}")

    async def _init_policy() -> None:
        # Initialize policy system (only if enabled)
        if settings.policy.enabled:
            try:
                from cuga.backend.cuga_graph.policy.configurable import PolicyConfigurable
                from cuga.backend.cuga_graph.policy.filesystem_sync import PolicyFilesystemSync
                from cuga.backend.cuga_graph.policy.folder_loader import load_policies_from_folder

                app_state.set_subsystem_status("policy", "starting", "Initializing policy system")
                app_state.policy_system = PolicyConfigurable.get_instance()
                await app_state.policy_system.initialize()
                logger.info("✅ Policy system initialized")

                # Get .cuga folder path from environment or settings
                cuga_folder = os.getenv("CUGA_FOLDER", settings.policy.cuga_folder)

                # Check if filesystem sync is enabled (can be disabled globally in settings)
                filesystem_sync_enabled = settings.policy.filesystem_sync
                auto_load_enabled = settings.policy.auto_load_policies

                if not filesystem_sync_enabled:
                    logger.info("Filesystem sync disabled in settings")
                    app_state.policy_filesystem_sync = None
                else:
                    app_state.policy_filesystem_sync = PolicyFilesystemSync(cuga_folder=cuga_folder)
                    logger.info(f"✅ Filesystem sync enabled for {cuga_folder}")

                    if not auto_load_enabled:
                        logger.info("Auto-load policies disabled in settings")
                    elif os.path.exists(cuga_folder):
                        logger.info(f"Loading policies from {cuga_folder}...")
                        try:
                            result = await load_policies_from_folder(
                                folder_path=cuga_folder,
                                storage=app_state.policy_system.storage,
                                clear_existing=False,
                            )
                            await app_state.policy_system.initialize()  # Reinitialize after loading
                            logger.info(f"✅ Loaded {result['count']} policies from {cuga_folder}")

                            # Validate and sync: ensure filesystem and storage are in sync
                            try:
                                sync_result = await validate_and_sync_policies(
                                    app_state.policy_system.storage, app_state.policy_filesystem_sync
                                )
                                if sync_result['removed'] or sync_result['added_to_filesystem']:
                                    logger.info(
                                        f"📊 Sync validation: "
                                        f"removed from storage={sync_result['removed']}, "
                                        f"added to filesystem={sync_result['added_to_filesystem']}"
                                    )
                            except Exception as e:
                                logger.warning(f"Failed to validate and sync policies: {e}")
                        except Exception as e:
                            logger.error(f"Failed to load policies from {cuga_folder}: {e}")
                    else:
                        logger.info(f"Policy folder {cuga_folder} not found, skipping auto-load")

                app_state.set_subsystem_status("policy", "ready", "Policy subsystem ready")

            except Exception as e:
                logger.warning(f"Failed to initialize policy system: {e}")
                app_state.policy_system = None
                app_state.policy_filesystem_sync = None
                app_state.set_subsystem_status(
                    "policy",
                    "failed",
                    "Policy subsystem failed to initialize",
                    {"error": str(e)},
                )
        else:
            logger.info("Policy system disabled in settings")
            app_state.policy_system = None
            app_state.policy_filesystem_sync = None
            app_state.set_subsystem_status("policy", "disabled", "Policy subsystem disabled")

    # -------------------------------------------------------------------
    # Knowledge engine — in-process LangChain + vector store (storage_local / pgvector / …)
    # -------------------------------------------------------------------
    from cuga.backend.knowledge.config import KnowledgeConfig
    from cuga.backend.knowledge.engine import KnowledgeEngine

    async def initialize_knowledge_engine(app_state, kb_config: "KnowledgeConfig") -> None:
        """Start the knowledge engine, session provider, MCP server, and warmup.

        Can be called at startup or on-demand (e.g. when user enables knowledge via UI publish).
        Safe to call when engine is already running (no-op).
        """
        if getattr(app_state, "knowledge_engine", None) is not None:
            return  # Already running

        app_state.set_subsystem_status("knowledge", "starting", "Initializing knowledge engine")
        from cuga.backend.knowledge_llm_bridge import CugaChatGenerator

        # Inject cuga's LLM for optional query transformation (multi_query / HyDE).
        # Lazy + inert unless a profile enables search_query_transform.
        app_state.knowledge_engine = KnowledgeEngine(kb_config, chat_generator=CugaChatGenerator())

        # Initialize session provider for ownership enforcement
        from cuga.backend.knowledge.session_provider import PersistentSessionProvider

        if not getattr(app_state, "knowledge_provider", None):
            # Session ownership lives in this file, so it must survive restarts.
            # Deployments that mount persistent storage set CUGA_DBS_DIR (the
            # Helm chart points it at the PVC); local runs keep using .cuga/.
            _kb_state_dir = os.environ.get("CUGA_DBS_DIR")
            _kb_state_path = (
                Path(_kb_state_dir) if _kb_state_dir else Path.cwd() / ".cuga"
            ) / "session_knowledge.json"
            app_state.knowledge_provider = PersistentSessionProvider(_kb_state_path)

        # Wire per-session citation overrides into the knowledge sources module
        # so citations_enabled_for() can honor session-level toggles.
        from cuga.backend.knowledge import sources as knowledge_sources

        def _session_overrides_lookup(thread_id: str):
            provider = getattr(app_state, "knowledge_provider", None)
            if provider is None:
                return None
            session = provider.get_session(thread_id)
            return session.overrides if session else None

        knowledge_sources.set_session_override_lookup(_session_overrides_lookup)

        # Wire the agent-level citations flag the same way, reading the LIVE
        # engine config each call (apply_knowledge_config can replace it at
        # runtime). Engine absent means "no gating info" -> enabled, so
        # SDK/edge paths keep resolving citations.
        def _agent_citations_lookup() -> bool:
            engine = getattr(app_state, "knowledge_engine", None)
            config = getattr(engine, "_config", None) if engine is not None else None
            if config is None:
                return True
            return bool(getattr(config, "citations_enabled", True))

        knowledge_sources.set_agent_citations_lookup(_agent_citations_lookup)

        def _live_knowledge_config():
            """The engine's current config (apply_knowledge_config can replace it), or None."""
            return getattr(getattr(app_state, "knowledge_engine", None), "config", None)

        knowledge_sources.set_agent_citation_check_lookup(
            lambda: getattr(_live_knowledge_config(), "citation_check", "reused")
        )
        knowledge_sources.set_agent_citation_strict_lookup(
            lambda: getattr(_live_knowledge_config(), "citation_strict", False)
        )
        knowledge_sources.set_agent_citation_search_retry_lookup(
            lambda: getattr(_live_knowledge_config(), "citation_search_retry", True)
        )

        # Start background maintenance tasks (cleanup, purge, reconcile)
        app_state.knowledge_engine.start_background_tasks()

        # Generate internal token for MCP subprocess auth (atomic write)
        if not getattr(app_state, "internal_token", None):
            import secrets
            import tempfile

            token = secrets.token_urlsafe(32)
            app_state.internal_token = token
            token_path = Path.cwd() / ".cuga" / ".internal_token"
            token_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=token_path.parent, delete=False, suffix=".tmp"
            ) as tmp:
                tmp.write(token)
                tmp_name = tmp.name
            Path(tmp_name).rename(token_path)
            token_path.chmod(0o600)
            os.environ["CUGA_INTERNAL_TOKEN_FILE"] = str(token_path)
            if not os.environ.get("CUGA_BACKEND_URL"):
                auth = getattr(settings, "auth", None)
                ssl_enabled = bool(
                    os.environ.get("SSL_KEYFILE", "").strip() and os.environ.get("SSL_CERTFILE", "").strip()
                )
                scheme = "https" if ssl_enabled or getattr(auth, "require_https", False) else "http"
                os.environ["CUGA_BACKEND_URL"] = f"{scheme}://localhost:{os.environ.get('PORT', '7860')}"

        logger.info(f"Knowledge engine started at {kb_config.persist_dir}")
        app_state.set_subsystem_status(
            "knowledge",
            "starting",
            "Knowledge engine initialized; warming embeddings",
            {"mcp_transport": kb_config.mcp_transport, "mcp_port": kb_config.mcp_port},
        )

        # Start knowledge MCP server in HTTP mode (background thread)
        if kb_config.mcp_transport == "http" and not getattr(app_state, "_knowledge_mcp_started", False):
            import threading

            def _start_knowledge_mcp():
                try:
                    from cuga.backend.knowledge.mcp_server import run_http

                    run_http(host="127.0.0.1", port=kb_config.mcp_port)
                except Exception as e:
                    logger.error(f"Knowledge MCP HTTP server failed: {e}")

            _mcp_thread = threading.Thread(target=_start_knowledge_mcp, daemon=True, name="knowledge-mcp")
            _mcp_thread.start()
            app_state._knowledge_mcp_started = True
            logger.info(f"Knowledge MCP server starting on http://127.0.0.1:{kb_config.mcp_port}")

        async def _warm():
            await wait_for_saved_knowledge_config(app_state)
            try:
                app_state.set_subsystem_status(
                    "knowledge", "starting", "Loading knowledge embedding + parser models"
                )
                warmup_result = await app_state.knowledge_engine.warmup()
                app_state.set_subsystem_status(
                    "knowledge", "ready", "Knowledge subsystem ready", warmup_result
                )
                logger.info("Knowledge subsystem warmup complete")
            except Exception as e:
                logger.exception("Knowledge subsystem warmup failed: %s", e)
                app_state.set_subsystem_status(
                    "knowledge", "failed", "Knowledge subsystem failed during warmup", {"error": str(e)}
                )

        async def _knowledge_warmup_then_maybe_oobe_pdf():
            await _warm()
            from cuga.backend.server import demo_manage_setup as dms

            await dms.seed_demo_knowledge_oobe_pdf_via_engine_if_needed(app_state)

        app_state.background_tasks.append(asyncio.create_task(_knowledge_warmup_then_maybe_oobe_pdf()))

    # Store the initializer on app_state so manage_routes can call it on-demand
    app_state.initialize_knowledge_engine = initialize_knowledge_engine

    # Load config from settings if available, otherwise use defaults
    try:
        kb_config = KnowledgeConfig.from_settings(settings)
    except Exception:
        kb_config = KnowledgeConfig()

    # Set once the saved knowledge config is applied below; warmup waits for it.
    app_state.knowledge_startup_config_applied = asyncio.Event()

    async def _init_knowledge() -> None:
        await run_knowledge_startup(
            app_state,
            kb_config,
            init_fn=initialize_knowledge_engine,
        )

    await asyncio.gather(_init_policy(), _init_knowledge())

    if os.getenv("CUGA_MANAGER_MODE", "").lower() in ("true", "1", "yes", "on"):
        try:
            from cuga.backend.server.config_store import load_config
            from cuga.backend.server.managed_mcp import get_managed_mcp_path, write_managed_mcp_yaml
            from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage

            config, version = await load_config(None)
            app_state.config_version = version
            app_state.agent_id = "cuga-default"
            tools_list = (config or {}).get("tools") or []
            app_state.tools_include_by_app = {
                t["name"]: t["include"]
                for t in tools_list
                if t.get("name") and isinstance(t.get("include"), list) and len(t["include"]) > 0
            } or None
            app_state.tools_include_version = version or 0
            write_managed_mcp_yaml(config or {}, get_managed_mcp_path())
            raw_policies = (config or {}).get("policies")
            policies_list = (
                raw_policies.get("policies", [])
                if isinstance(raw_policies, dict) and "policies" in raw_policies
                else []
            )
            if policies_list and app_state.policy_system and app_state.policy_system.storage:
                await apply_policies_data_to_storage(
                    app_state.policy_system.storage,
                    policies_list,
                    clear_existing=True,
                    filesystem_sync=app_state.policy_filesystem_sync,
                )
                await app_state.policy_system.initialize()
                logger.info(f"Manager mode: applied {len(policies_list)} policies from config")
            from cuga.backend.tools_env.registry.utils.api_utils import get_registry_base_url

            registry_url = get_registry_base_url()
            async with httpx.AsyncClient() as client:
                r = await client.post(f"{registry_url}/reload", timeout=10.0)
                r.raise_for_status()
            logger.info(
                "Manager mode: config loaded (version=%s), managed MCP written, registry reloaded", version
            )
        except Exception as e:
            logger.warning(f"Manager mode startup: {e}")

    # Deferred imports — kept here intentionally to avoid loading the browser stack
    # and graph modules before lifespan starts.  Moving these to module-top would
    # re-introduce the startup latency that was removed by this optimisation.
    from cuga.backend.activity_tracker.tracker import ActivityTracker
    from cuga.backend.browser_env.browser.extension_env_async import ExtensionEnv
    from cuga.backend.browser_env.browser.gym_obs.http_stream_comm import (
        ChromeExtensionCommunicatorHTTP,
    )
    from cuga.backend.browser_env.browser.gym_env_async import BrowserEnvGymAsync
    from cuga.backend.browser_env.browser.open_ended_async import OpenEndedTaskAsync
    from cuga.backend.cuga_graph.entry_graph import CugaEntryGraph as DynamicAgentGraph
    from cuga.cli import start_extension_browser_if_configured

    app_state.tracker = ActivityTracker()
    if settings.advanced_features.use_extension:
        app_state.env = ExtensionEnv(
            OpenEndedTaskAsync,
            ChromeExtensionCommunicatorHTTP(),
            feedback=[],
            user_data_dir=get_user_data_path(),
            task_kwargs={"start_url": settings.demo_mode.start_url},
        )
        start_extension_browser_if_configured()
    else:
        app_state.env = BrowserEnvGymAsync(
            OpenEndedTaskAsync,
            headless=False,
            resizeable_window=True,
            interface_mode="none" if settings.advanced_features.mode == "api" else "browser_only",
            feedback=[],
            user_data_dir=get_user_data_path(),
            channel="chromium",
            task_kwargs={"start_url": settings.demo_mode.start_url},
            pw_extra_args=[
                *settings.get("PLAYWRIGHT_ARGS", []),
                f"--disable-extensions-except={app_state.EXTENSION_PATH}",
                f"--load-extension={app_state.EXTENSION_PATH}",
            ],
        )
    await asyncio.sleep(3)
    app_state.tracker.start_experiment(task_ids=['demo'], experiment_name='demo', description="")
    # Reset environment (env is shared but state is per-thread via LangGraph)
    await app_state.env.reset()
    langfuse_handler = (
        CallbackHandler()
        if settings.advanced_features.langfuse_tracing and CallbackHandler is not None
        else None
    )
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.combined import CombinedToolProvider
    from cuga.backend.server.config_store import load_config, load_draft

    # Load the latest published config so both agents start with the correct LLM.
    # This ensures that a previously saved provider/model/api_key is applied from
    # the first request rather than always falling back to .env defaults.
    _startup_config, _startup_version = await load_config(None) or (None, None)

    # Code sandbox choice from the Manage UI; independent of agent config versions.
    from cuga.backend.server.manage_routes.sandbox_routes import load_sandbox_settings_into_runtime

    await load_sandbox_settings_into_runtime()
    _startup_llm_cfg = (_startup_config or {}).get("llm") or {}

    # Apply the published config at startup so the runtime override is set
    # immediately (fallback path for call-time resolution).
    if _startup_config:
        try:
            from cuga.backend.server.manage_routes import _apply_published_config

            await _apply_published_config(app_state, _startup_config)
            logger.info(
                "Startup: applied saved LLM config — provider=%s model=%s",
                _startup_llm_cfg.get("provider"),
                _startup_llm_cfg.get("model"),
            )
        except Exception as _cfg_err:
            logger.warning(f"Startup: failed to apply saved config: {_cfg_err}")

        # Apply the published KNOWLEDGE config to the live engine on startup.
        # Without this the engine reads only from settings.toml — any change a
        # user published (provider, model, base_url, layout_engine, ...) would
        # be reset on every restart. This is the import-on-restart path.
        # Secrets are stripped on disk so embedding_api_key is "" here; engine
        # falls back to OPENAI_API_KEY / OPENROUTER_API_KEY env vars at first
        # embed call. If no env-var either, first ingest fails with a clear
        # missing-key error — same as if the user never set a key.
        try:
            _saved_knowledge = (_startup_config or {}).get("knowledge") or {}
            _live_engine = getattr(app_state, "knowledge_engine", None)
            if _saved_knowledge and _live_engine is not None:
                # Strip noise that's not part of the public config shape.
                _saved_kb = {k: v for k, v in _saved_knowledge.items() if not k.startswith("_")}
                if _saved_kb:
                    _result = _live_engine.apply_knowledge_config(_saved_kb)
                    logger.info(
                        "Startup: applied saved knowledge config to engine — "
                        "provider=%s, model=%s, pdf_mode=%s, layout_engine=%s; "
                        "engine reports embedding_changed=%s, dim_changed=%s",
                        _saved_kb.get("embedding_provider", "?"),
                        _saved_kb.get("embedding_model", "?"),
                        _saved_kb.get("docling_pdf_mode", "?"),
                        _saved_kb.get("docling_layout_engine", "?"),
                        _result.get("embedding_changed"),
                        _result.get("dim_changed"),
                    )
        except Exception as _kb_err:
            logger.warning(
                "Startup: failed to apply saved knowledge config (engine will use settings.toml only): %s",
                _kb_err,
            )
    app_state.knowledge_startup_config_applied.set()

    # Initialise knowledge_config_hash on app_state so that resolve_collection()
    # can route to the correct hash-based collection from the first request.
    _startup_knowledge = (_startup_config or {}).get("knowledge") or {}
    _startup_vec_hash = _startup_knowledge.get("_vector_config_hash")
    if not _startup_vec_hash:
        # Compute hash from saved knowledge config, or from the runtime engine config
        # as fallback (e.g. first run / demo where no knowledge config was saved yet).
        try:
            from cuga.backend.knowledge.config import KnowledgeConfig as _KC

            if _startup_knowledge:
                _kc = _KC.coerce_and_validate(_startup_knowledge)
            else:
                # No saved knowledge config — use the runtime engine's config
                _engine = getattr(app_state, "knowledge_engine", None)
                _kc = getattr(_engine, "_config", None)
            if _kc:
                _startup_vec_hash = _kc.vector_config_hash()
        except Exception:
            _startup_vec_hash = None
    app_state.knowledge_config_hash = _startup_vec_hash

    def _get_include_by_app():
        return (
            getattr(app_state, "tools_include_by_app", None),
            getattr(app_state, "tools_include_version", 0),
        )

    tool_provider = CombinedToolProvider(
        get_include_by_app=_get_include_by_app,
        agent_id="cuga-default",
        app_names=agent_registry.configured_tool_apps(_startup_config or {}),
    )
    app_state.agent = await _build_published_default_agent(
        tool_provider=tool_provider,
        startup_config=_startup_config,
        startup_llm_cfg=_startup_llm_cfg,
        startup_version=_startup_version,
        langfuse_handler=langfuse_handler,
    )

    draft_config = await load_draft()
    if draft_config is None:
        draft_config, _ = await load_config(None) or (None, None)
    if draft_config:
        tools_list = (draft_config or {}).get("tools") or []
        draft_app_state.tools_include_by_app = {
            t["name"]: t["include"]
            for t in tools_list
            if t.get("name") and isinstance(t.get("include"), list) and len(t["include"]) > 0
        } or None
        draft_app_state.tools_include_version = 0
    else:
        draft_app_state.tools_include_by_app = getattr(app_state, "tools_include_by_app", None)
        draft_app_state.tools_include_version = getattr(app_state, "tools_include_version", 0)

    # Create versioned agent_id for draft to track configuration changes
    # Using '--' separator for better compatibility (URL-safe, filesystem-safe)
    # Single agent_id "cuga-default" with version "draft" for draft configs
    draft_version = "draft"
    draft_agent_id = f"cuga-default--{draft_version}"

    def _get_draft_include_by_app():
        return (
            getattr(draft_app_state, "tools_include_by_app", None),
            getattr(draft_app_state, "tools_include_version", 0),
        )

    if settings.policy.enabled and app_state.policy_system:
        draft_app_state.policy_system, draft_collection = await _initialize_default_draft_policy_system()
        draft_app_state.policy_filesystem_sync = app_state.policy_filesystem_sync
        logger.info(f"Draft policy system initialized (collection: {draft_collection})")

    draft_tool_provider = CombinedToolProvider(
        get_include_by_app=_get_draft_include_by_app,
        agent_id=draft_agent_id,
        app_names=agent_registry.configured_tool_apps(draft_config or {}),
    )
    draft_policy = getattr(draft_app_state, "policy_system", None) or app_state.policy_system
    from cuga.backend.server.manage_routes import _extract_agent_feature_overrides

    draft_overrides = _extract_agent_feature_overrides(draft_config or {}) if draft_config else {}
    _draft_llm_cfg = (draft_config or {}).get("llm") or {}
    if draft_config:
        try:
            from cuga.backend.server.manage_routes import _apply_published_config

            await _apply_published_config(draft_app_state, draft_config)
        except Exception as _e:
            logger.debug(f"Startup: failed to apply draft LLM config: {_e}")
    draft_app_state.agent = DynamicAgentGraph(
        None,
        langfuse_handler=langfuse_handler,
        policy_system=draft_policy,
        tool_provider=draft_tool_provider,
        enable_todos=draft_overrides.get("enable_todos"),
        reflection_enabled=draft_overrides.get("reflection_enabled"),
        shortlisting_tool_threshold=draft_overrides.get("shortlisting_tool_threshold"),
        cuga_lite_max_steps=draft_overrides.get("cuga_lite_max_steps"),
        enable_filesystem_tools=draft_overrides.get("enable_filesystem_tools"),
        llm_config=_draft_llm_cfg or None,
        special_instructions=agent_registry.agent_special_instructions(draft_config or {}),
        supervisor_id=draft_agent_id,
        **await agent_registry.supervisor_graph_overrides(draft_config or {}, use_draft=True),
    )
    # Draft graphs stay on their own in-memory saver (not the shared one).
    await draft_app_state.agent.build_graph()

    logger.info("Application finished starting up...")
    url = f"http://localhost:{settings.server_ports.demo}/manage/cuga-default"
    if settings.advanced_features.mode == "api" and os.getenv("CUGA_TEST_ENV", "false").lower() not in (
        "true",
        "1",
        "yes",
        "on",
    ):
        try:
            if platform.system() == 'Darwin':  # macOS
                subprocess.run(['open', url], check=False)
            elif platform.system() == 'Windows':  # Windows
                subprocess.run(['cmd', '/c', 'start', '', url], check=False, shell=False)
            else:  # Linux
                subprocess.run(['xdg-open', url], check=False)
        except Exception as e:
            logger.warning(f"Failed to open browser: {e}")

    # NB: the events background loops (Telegram long-poll, Discord Gateway, native scheduler) are
    # NOT launched here any more — they belong to the eventing service's own lifespan
    # (cuga/backend/events/service.py). This server starts no event loops at all.

    # GC ephemeral stream-events rows left by Try-It-Out (X-Disable-History) threads.
    # RESTORED (2026-08-05): a casualty of the event_support merge conflict in this file — upstream
    # main.py has this at the same point in lifespan and the merged file simply lost it. Nothing
    # failed loudly; ephemeral rows just accumulated forever.
    try:
        removed = await get_conversation_db().gc_ephemeral_stream_events()
        if removed:
            logger.info(f"GC removed {removed} ephemeral stream-event row(s)")
    except Exception:
        logger.exception("ephemeral stream-events GC failed (non-fatal)")

    # Embed the tool catalogue for cosine shortlisting. Lazy loading is right for
    # the SDK, but in server mode it would make the first find_tools after boot
    # silently fall back to the LLM. A no-op on the default LLM strategy, and it
    # never blocks startup on failure.
    await warm_shortlister_catalogue()

    from cuga.backend.evolve.deleted_sources import source_deletion_delivery_loop

    from cuga.backend.evolve.integration import EvolveIntegration

    if await EvolveIntegration.is_configured():
        app_state.background_tasks.append(asyncio.create_task(source_deletion_delivery_loop()))

    # Checkpoint retention sweep: prod + durable checkpointer only; 0 days disables it.
    storage_settings = settings.storage
    retention_days = int(getattr(storage_settings, "checkpoint_retention_days", 0) or 0)
    if (
        getattr(storage_settings, "mode", "local") == "prod"
        and getattr(storage_settings, "checkpointer", "memory") == "durable"
        and retention_days > 0
        and app_state.checkpointer_handle is not None
    ):
        from cuga.backend.server.retention import run_retention_loop

        prune_interval_minutes = int(getattr(storage_settings, "checkpoint_prune_interval_minutes", 60) or 60)
        app_state.background_tasks.append(
            asyncio.create_task(
                run_retention_loop(
                    handle=app_state.checkpointer_handle,
                    checkpoint_thread_id_fn=_checkpoint_thread_id,
                    interval_seconds=prune_interval_minutes * 60,
                    retention_days=retention_days,
                )
            )
        )

    yield

    logger.info("Application is shutting down...")

    from cuga.backend.server.run_routes import close_cached_supervisors, close_graph_owners

    try:
        await close_cached_supervisors()
    except Exception:
        logger.exception("close_cached_supervisors failed during shutdown (non-fatal)")
    try:
        await close_graph_owners(
            app_state.agent,
            draft_app_state.agent,
            *app_state.agent_graphs_cache.values(),
        )
    except Exception:
        logger.exception("close_graph_owners failed during shutdown (non-fatal)")
    try:
        from cuga.backend.cuga_graph.entry_graph import close_hosted_environments

        await close_hosted_environments()  # the applications the graphs operate are the process's
    except Exception:
        logger.exception("close_hosted_environments failed during shutdown (non-fatal)")
    app_state.agent_graphs_cache.clear()
    snapshot = getattr(app_state.agent, "_runtime_policy_snapshot", None)
    if snapshot is not None:
        await snapshot.disconnect()

    for task in app_state.background_tasks:
        task.cancel()
    if app_state.background_tasks:
        await asyncio.gather(*app_state.background_tasks, return_exceptions=True)
        app_state.background_tasks.clear()

    # Shutdown knowledge engine
    if hasattr(app_state, "knowledge_engine") and app_state.knowledge_engine:
        try:
            await app_state.knowledge_engine.aclose()
        except Exception as e:
            logger.debug(f"Knowledge engine aclose: {e}")
        app_state.knowledge_engine.shutdown()

    # Close the process-wide relational-store pool. The shutdown refactor
    # earlier in this branch dropped this call, which leaked pgvector /
    # SQLite connections on every restart — Sami C2 review. SQLite would
    # leave WAL/lock residue under tight up/down cycles; pgvector would
    # eventually exhaust the connection pool in test loops. Defensive
    # try/except so a misbehaving store can't block the rest of shutdown.
    try:
        from cuga.backend.storage.facade import get_storage

        await get_storage().close_relational_stores()
        logger.info("Relational stores closed.")
    except Exception as e:
        logger.debug(f"close_relational_stores: {e}")

    # Clean up embedded assets
    if USE_EMBEDDED_ASSETS:
        embedded_assets.cleanup()
        logger.info("Cleaned up embedded assets")


def get_element_names(tool_calls, elements):
    """Extracts element names from tool calls."""
    from cuga.backend.cuga_graph.nodes.cuga_browser.action_agent_event_processor import (
        ActionAgentEventProcessor,
    )

    elements_map = {}
    for tool in tool_calls:
        element_bid = tool.get("args", {}).get("bid", None)
        if element_bid:
            elements_map[element_bid] = ActionAgentEventProcessor.get_element_name(elements, element_bid)
    return elements_map


async def copy_file_async(file_path, new_name):
    """Asynchronously copies a file to a new name in the same directory."""
    try:
        loop = asyncio.get_event_loop()
        if not await loop.run_in_executor(None, os.path.isfile, file_path):
            print(f"Error: File '{file_path}' does not exist.")
            return None
        directory = os.path.dirname(file_path)
        new_file_path = os.path.join(directory, new_name)
        await loop.run_in_executor(None, shutil.copy2, file_path, new_file_path)
        print(f"File successfully copied to '{new_file_path}'")
        return new_file_path
    except Exception as e:
        print(f"Error copying file: {e}")
        return None


async def validate_and_sync_policies(storage, filesystem_sync):
    """
    Validate and sync policies between filesystem and storage on startup.

    Ensures:
    1. Policies in filesystem are in storage
    2. Policies only in storage are saved to filesystem
    3. Policies deleted from filesystem are removed from storage

    Args:
        storage: PolicyStorage instance
        filesystem_sync: PolicyFilesystemSync instance

    Returns:
        Dictionary with sync statistics
    """
    try:
        # Get policy IDs from both sources
        fs_policy_ids = filesystem_sync.get_filesystem_policy_ids()
        storage_policies = await storage.list_policies(enabled_only=False)
        storage_policy_ids = {p.id for p in storage_policies}

        removed_count = 0
        added_to_filesystem_count = 0

        # 1. Remove from storage if deleted from filesystem
        policies_to_remove = storage_policy_ids - fs_policy_ids
        for policy_id in policies_to_remove:
            try:
                await storage.delete_policy(policy_id)
                removed_count += 1
                logger.info(f"🗑️  Removed policy '{policy_id}' from storage (not in filesystem)")
            except Exception as e:
                logger.error(f"Failed to remove policy '{policy_id}': {e}")

        # 2. Save to filesystem if only in storage
        policies_to_save_to_fs = storage_policy_ids - fs_policy_ids
        for policy_id in policies_to_save_to_fs:
            try:
                # Find the policy object
                policy = next((p for p in storage_policies if p.id == policy_id), None)
                if policy:
                    filesystem_sync.save_policy_to_file(policy)
                    added_to_filesystem_count += 1
                    logger.info(f"💾 Saved policy '{policy_id}' to filesystem (was only in storage)")
            except Exception as e:
                logger.error(f"Failed to save policy '{policy_id}' to filesystem: {e}")

        return {
            "removed": removed_count,
            "added_to_filesystem": added_to_filesystem_count,
        }
    except Exception as e:
        logger.error(f"Failed to validate and sync policies: {e}")
        return {"removed": 0, "added_to_filesystem": 0}


async def setup_page_info(state: AgentState, env: ExtensionEnv | BrowserEnvGymAsync):
    """Setup page URL, app name, and description from environment."""
    # Get URL and title
    state.url = env.get_url()
    title = await env.get_title()
    url_app_name = get_app_name_from_url(state.url)
    # Sanitize title
    sanitized_title = re.sub(r'[^\w\s-]', '', title) if title else ""
    sanitized_title = re.sub(r'[-\s]+', '_', sanitized_title).strip('_').lower()
    # Create app name: url + sanitized title
    state.current_app = (
        f"{url_app_name}_{sanitized_title}" if sanitized_title else url_app_name or "unknown_app"
    )
    # Create description
    state.current_app_description = f"web application for '{title}' and url '{url_app_name}'"


async def _save_conversation_and_events_async(
    agent_id: str,
    thread_id: str,
    user_id: str,
    state: AgentState,
    events: List[Dict[str, Any]],
    user_attachments: Optional[List[Dict[str, Any]]] = None,
    events_only: bool = False,
):
    """Save conversation history and stream events asynchronously.

    When *events_only* is True (e.g. X-Disable-History / Try-It-Out mode) only
    stream_events are persisted so that citation-ledger rehydration and reload
    replay still work — the conversation_history table (sidebar) is left untouched.
    """
    try:
        if not events_only:
            await save_conversation_to_db(
                agent_id,
                thread_id,
                state,
                user_id,
                user_attachments=user_attachments,
            )
        if events:
            conversation_db = get_conversation_db()
            await conversation_db.save_stream_events(agent_id, thread_id, user_id, events)
            logger.debug(f"Batch saved {len(events)} stream events for thread {thread_id}")
    except Exception as e:
        logger.error(f"Error in async save: {e}")


def _build_slash_skill_registry():
    if not _skills_effective_enabled():
        return None
    try:
        from cuga.backend.skills import SkillRegistry, discover_skills

        cuga_folder = os.getenv("CUGA_FOLDER", settings.policy.cuga_folder)
        return SkillRegistry(discover_skills(cuga_folder))
    except Exception:
        logger.exception("Failed to discover skills for slash dispatch")
        return None


async def _dispatch_slash_for_stream(query: str, thread_id: Optional[str]):
    """Run ``parse_and_dispatch`` for the streaming HTTP handler.

    Returns ``None`` if anything goes wrong (so the caller falls back to the
    planner) or a :class:`DispatchResult` for the caller to act on.
    """
    try:
        from cuga.backend.slash_commands import (
            build_slash_registry,
            parse_and_dispatch,
        )
    except Exception:
        logger.exception("Failed to import slash_commands package")
        return None

    skill_registry = _build_slash_skill_registry()
    slash_registry = build_slash_registry(skill_registry)

    try:
        return await parse_and_dispatch(
            query,
            slash_registry=slash_registry,
            skill_registry=skill_registry,
            thread_id=thread_id,
        )
    except Exception:
        # Log only the command name (token after leading "/"); arguments may
        # carry secrets and are deliberately omitted.
        command_name = query.split(maxsplit=1)[0] if query.startswith("/") else "<non-slash>"
        logger.exception(f"Slash dispatch failed for command {command_name!r}")
        return None


async def save_conversation_to_db(
    agent_id: str,
    thread_id: str,
    state: AgentState,
    user_id: str = DEFAULT_USER_ID,
    user_attachments: Optional[List[Dict[str, Any]]] = None,
):
    """
    Save conversation history to database.

    Args:
        agent_id: The agent identifier
        thread_id: The thread/conversation identifier
        state: The current agent state containing messages
        user_id: The user identifier (defaults to DEFAULT_USER_ID)
    """
    try:
        from langchain_core.messages import AIMessage, HumanMessage

        if not thread_id or not state:
            return

        conversation_db = get_conversation_db()

        # Get the latest version and increment
        latest_version = await conversation_db.get_latest_version(agent_id, thread_id, user_id)
        new_version = latest_version + 1

        # Debug logging
        logger.info(f"=== SAVE DEBUG === thread_id={thread_id}, version={new_version}")
        logger.info(f"State has chat_messages: {len(state.chat_messages) if state.chat_messages else 0}")
        logger.info(
            f"State has chat_agent_messages: {len(state.chat_agent_messages) if state.chat_agent_messages else 0}"
        )
        logger.info(
            f"State has supervisor_chat_messages: {len(state.supervisor_chat_messages) if state.supervisor_chat_messages else 0}"
        )

        # Convert messages to serializable format
        messages = []

        # Add chat_messages if available
        if state.chat_messages:
            logger.info(f"Processing {len(state.chat_messages)} chat_messages")
            for i, msg in enumerate(state.chat_messages):
                # Determine role based on message type or position (alternating user/assistant)
                if isinstance(msg, HumanMessage):
                    role = "user"
                elif isinstance(msg, AIMessage):
                    role = "assistant"
                else:
                    # For BaseMessage, alternate between user and assistant based on position
                    role = "user" if i % 2 == 0 else "assistant"

                logger.debug(
                    f"Message {i}: type={type(msg).__name__}, role={role}, content={str(msg.content if hasattr(msg, 'content') else msg)[:50]}..."
                )

                messages.append(
                    {
                        "role": role,
                        "content": msg.content if hasattr(msg, 'content') else str(msg),
                        "timestamp": datetime.datetime.utcnow().isoformat(),
                        "metadata": {"type": type(msg).__name__, "message_type": "chat_messages"},
                    }
                )

        # Add chat_agent_messages if available
        if state.chat_agent_messages:
            logger.info(f"Processing {len(state.chat_agent_messages)} chat_agent_messages")
            for msg in state.chat_agent_messages:
                messages.append(
                    {
                        "role": "user"
                        if isinstance(msg, HumanMessage)
                        else "assistant"
                        if isinstance(msg, AIMessage)
                        else "system",
                        "content": msg.content if hasattr(msg, 'content') else str(msg),
                        "timestamp": datetime.datetime.utcnow().isoformat(),
                        "metadata": {"type": type(msg).__name__, "message_type": "chat_agent_messages"},
                    }
                )

        # Add supervisor_chat_messages if available
        if state.supervisor_chat_messages:
            logger.info(f"Processing {len(state.supervisor_chat_messages)} supervisor_chat_messages")
            for msg in state.supervisor_chat_messages:
                messages.append(
                    {
                        "role": "user"
                        if isinstance(msg, HumanMessage)
                        else "assistant"
                        if isinstance(msg, AIMessage)
                        else "system",
                        "content": msg.content if hasattr(msg, 'content') else str(msg),
                        "timestamp": datetime.datetime.utcnow().isoformat(),
                        "metadata": {"type": type(msg).__name__, "message_type": "supervisor_chat_messages"},
                    }
                )

        if user_attachments:
            for message in reversed(messages):
                if message.get("role") == "user":
                    metadata = dict(message.get("metadata") or {})
                    metadata["attachments"] = user_attachments
                    message["metadata"] = metadata
                    break

        # Save to database
        if messages:
            logger.info(f"Total messages to save: {len(messages)}")
            success = await conversation_db.save_conversation(
                agent_id=agent_id,
                thread_id=thread_id,
                version=new_version,
                user_id=user_id,
                messages=messages,
            )
            if success:
                logger.info(
                    f"✓ Saved conversation history: thread_id={thread_id}, version={new_version}, messages={len(messages)}"
                )
            else:
                logger.warning(f"✗ Failed to save conversation history: thread_id={thread_id}")
        else:
            logger.warning(f"No messages to save for thread_id={thread_id}")
    except Exception as e:
        logger.error(f"Error saving conversation to database: {e}")


async def _next_event_or_stop(stream, stop_event):
    """Get next event from stream, or (None, True) if stop_event is set first."""
    if stop_event and stop_event.is_set():
        return None, True
    next_task = asyncio.create_task(stream.__anext__())
    tasks = [next_task]
    if stop_event:
        stop_task = asyncio.create_task(stop_event.wait())
        tasks.append(stop_task)
    else:
        stop_task = None
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for p in pending:
        p.cancel()
        try:
            await p
        except asyncio.CancelledError:
            pass
    if stop_task and stop_task in done and stop_event.is_set():
        return None, True
    try:
        return next_task.result(), False
    except StopAsyncIteration:
        return None, "done"


def apply_request_user_context(state: AgentState, user_id: Optional[str]) -> None:
    """Propagate the authenticated user and service scope onto the graph state.

    Kept as a single helper (not inlined into ``event_stream``) so the
    user-id + service-scope assignment is exercised by ``test_server_user_id_propagation``
    against the real production code path rather than a re-implementation.
    """
    from cuga.config import get_service_instance_id, get_tenant_id

    previous_scope = state.service_scope or {}
    child_ids = previous_scope.get("child_checkpoint_ids") if isinstance(previous_scope, dict) else None
    state.user_id = user_id
    state.service_scope = {"tenant_id": get_tenant_id(), "instance_id": get_service_instance_id()}
    if isinstance(child_ids, list):
        state.service_scope["child_checkpoint_ids"] = child_ids


async def _cancel_pending_interrupt(graph: Any, checkpoint_key: str) -> bool:
    """Cancel a paused turn without touching its history.

    The pending node is recorded as having run, with its ``hitl_action`` cleared so the next turn
    does not re-raise the old approval, and whatever it would have scheduled is then dropped. That
    works for both a static ``interrupt_after`` breakpoint and ``WaitForResponse``'s dynamic
    ``interrupt()``. Resuming instead is not an option: ``WaitForResponse`` would parse a
    cancellation as an ``ActionResponse`` and run the old approved action.

    Returns True when no node is pending afterwards.
    """
    from langgraph.graph import END

    config = {"configurable": {"thread_id": checkpoint_key}}
    try:
        snapshot = await graph.aget_state(config)
        if not snapshot.next:
            return True
        await graph.aupdate_state(config, {"hitl_action": None}, as_node=snapshot.next[0])
        await graph.aupdate_state(config, None, as_node=END)
        return not (await graph.aget_state(config)).next
    except Exception as exc:
        logger.warning("Cancelling the pending interrupt failed: {}", type(exc).__name__)
        return False


@runtime_stream
async def event_stream(
    query: str,
    api_mode=False,
    resume=None,
    thread_id: str = None,
    agent=None,
    disable_history: bool = False,
    user_id: str = DEFAULT_USER_ID,
    user_attachments: Optional[List[Dict[str, Any]]] = None,
    agent_id: Optional[str] = None,
    current_llm: Any = _RUNTIME_LLM_UNSET,
    entry: str = "web",
    issued_thread_id: Optional[str] = None,
    preloaded_snapshot: Any = None,
    claim_owner: bool = True,
    reset_stop_event: bool = True,
    gateway_tokens: Any = None,
    personal_key_owner: Optional[str] = None,
):
    """Handles the main agent event stream. If agent is None, uses app_state.agent (published).

    ``entry`` names the caller (``web``, ``run``, ``a2a``, ``ext``) and keeps each caller's
    checkpoints apart. ``issued_thread_id`` is set when ``/stream`` created the conversation, and is
    sent to the client as the first event. ``preloaded_snapshot`` is the checkpoint ``/stream``
    already read and validated under the lease; the turn runs on it instead of reading again.
    ``claim_owner=False`` checks ownership without recording an owner, for preview and draft chats.
    ``gateway_tokens`` is the signed-in user's MCP gateway token provider for this run's tool calls.
    ``personal_key_owner`` is the signed-in user's personal key owner id (None: no user).
    """
    from cuga.backend.secrets.personal_keys import set_current_owner
    from cuga.backend.server.auth.gateway_tokens import set_provider

    # The signed-in user's MCP gateway tokens for tool calls of this run (task-local).
    set_provider(gateway_tokens)
    # Whose personal keys this run's gateway tool calls use (task-local; works without the IdP cookie).
    set_current_owner(personal_key_owner)
    from cuga.backend.activity_tracker.tracker import ActivityTracker
    from cuga.backend.cuga_graph.state.agent_state import AgentState, default_state
    from cuga.backend.cuga_graph.utils.agent_loop import AgentLoop, AgentLoopAnswer, StreamEvent
    from cuga.backend.cuga_graph.utils.controller import AgentRunner
    from cuga.backend.cuga_graph.nodes.browser.action_agent.tools.tools import format_tools
    from langchain_core.messages import AIMessage
    from cuga.backend.server.config_fingerprint import (
        ConfigDecision,
        classify_config_change,
        compute_published_fingerprint,
        ReferencedConfigUnavailable,
    )

    checkpoint_config_key = "published_config_version"
    fingerprint_key = "config_fingerprint"
    stale_approval_message = (
        "This pending approval belongs to an older agent configuration. Start a new conversation to continue."
    )
    config_changed_message = (
        "The agent configuration changed, so the pending approval was cancelled. Please repeat your request."
    )

    def _notice(name: str, data: str) -> str:
        return StreamEvent(name=name, data=data).format(app_state.output_format, thread_id=thread_id)

    async def _reconcile_config(snapshot: Any, is_resume: bool) -> tuple[Any, List[str], bool]:
        """Apply the config-change decision table to a loaded checkpoint (#774).

        Returns the checkpoint to continue from (re-read after a cancel), the events to send
        before the graph runs, and whether the request ends with those events. The events are
        notices, not conversation content: they never enter the stream-event buffer.
        """
        nonlocal run_agent, runtime_llm
        from cuga.backend.server.runtime_refresh import retain_runtime

        expected_version = getattr(run_agent, "_checkpoint_config_version", None)
        pending = bool(getattr(snapshot, "next", None))
        stored_config = None
        stored_version = None
        stored_fingerprint = None
        if expected_version is not None:
            try:
                from cuga.backend.server.config_store import load_config

                stored_config, stored_version = await load_config(None, runtime_agent_id)
                if stored_config:
                    stored_fingerprint = await compute_published_fingerprint(stored_config)
            except ReferencedConfigUnavailable:
                return (
                    snapshot,
                    [_notice("Error", "Could not verify referenced sub-agent configuration.")],
                    True,
                )
            except Exception as exc:
                logger.warning("Could not verify the published configuration: {}", type(exc).__name__)
                return snapshot, [_notice("Error", "Could not verify the published configuration.")], True
        fingerprint = getattr(run_agent, "_config_fingerprint", None)
        version_moved = stored_version is not None and str(stored_version or 0) != expected_version
        content_moved = (
            stored_fingerprint is not None
            and fingerprint is not None
            and stored_fingerprint.agent_hash != fingerprint.agent_hash
        )
        graph_stale = version_moved or content_moved
        values = getattr(snapshot, "values", None) or {}
        scope = values.get("service_scope")
        scope = scope if isinstance(scope, dict) else {}
        # The fingerprint decides. Only a checkpoint without one falls back to the
        # version, and then to the stored (latest) version, so a no-op republish
        # gives the same decision on every replica.
        current_version = str(stored_version or 0) if stored_version is not None else expected_version
        decision = classify_config_change(scope, stored_fingerprint or fingerprint, pending, current_version)

        notices = []
        if decision is ConfigDecision.CANCEL_PENDING:
            if not await _cancel_pending_interrupt(run_agent.graph, checkpoint_thread_id):
                return snapshot, [_notice("Error", stale_approval_message)], True
            notices.append(_notice("pending_cancelled", json.dumps({"reason": "config_changed"})))
            if is_resume:
                return snapshot, [*notices, _notice("Answer", config_changed_message)], True
        if graph_stale and not stored_config:
            return (
                snapshot,
                [*notices, _notice("Error", "Could not verify the published configuration.")],
                True,
            )

        if graph_stale and stored_config:
            try:
                run_agent = await _refresh_published_graph(runtime_agent_id, stored_config, stored_version)
                retain_runtime(run_agent)
                if runtime_agent_id == app_state.agent_id and agent is None:
                    runtime_llm = getattr(run_agent, "_runtime_llm", app_state.current_llm)
                snapshot = await run_agent.graph.aget_state(
                    {"configurable": {"thread_id": checkpoint_thread_id}}
                )
            except Exception as exc:
                logger.error("Could not rebuild the published graph: {}", type(exc).__name__)
                return snapshot, [*notices, _notice("Error", "Agent configuration unavailable.")], True
        elif decision is ConfigDecision.CANCEL_PENDING:
            snapshot = await run_agent.graph.aget_state({"configurable": {"thread_id": checkpoint_thread_id}})

        fingerprint = getattr(run_agent, "_config_fingerprint", None)
        if decision is ConfigDecision.NOTICE and fingerprint is not None:
            stamped = scope.get(fingerprint_key) or {}
            payload = {
                "previous_agent_hash": str(stamped.get("agent_hash", ""))[:12],
                "current_agent_hash": fingerprint.short_hash(),
            }
            notices.append(_notice("config_changed", json.dumps(payload)))
        return snapshot, notices, False

    memory_turn_id = str(uuid.uuid4()) if not resume else ""
    run_agent = agent if agent is not None else app_state.agent
    from cuga.backend.server.runtime_refresh import retain_runtime

    retain_runtime(run_agent)
    runtime_agent_id = agent_id or app_state.agent_id
    thread_id = _canonical_thread_id(thread_id or str(uuid.uuid4()))
    try:
        await _assert_run_thread_access(thread_id, user_id, runtime_agent_id, create=claim_owner)
    except HTTPException as exc:
        if exc.status_code == 403:
            message = "Access denied to this conversation"
        elif exc.status_code == 503:
            message = "Conversation temporarily unavailable, please retry"
        else:
            message = "Conversation not found"
        yield StreamEvent(name="Error", data=message).format(app_state.output_format, thread_id=thread_id)
        return
    checkpoint_thread_id = _checkpoint_thread_id(thread_id, user_id, runtime_agent_id, entry)
    # WXO renders every event as assistant text; its chunks already carry thread_id (#774).
    if issued_thread_id and app_state.output_format != "wxo":
        yield StreamEvent(name="thread_created", data=issued_thread_id).format(
            app_state.output_format, thread_id=issued_thread_id
        )
    if current_llm is _RUNTIME_LLM_UNSET:
        runtime_llm = (
            app_state.current_llm if agent is None else getattr(draft_app_state, "current_llm", None)
        )
    else:
        runtime_llm = current_llm
    if run_agent is not None and hasattr(run_agent, "_runtime_llm"):
        runtime_llm = run_agent._runtime_llm
    if not run_agent or not run_agent.graph:
        yield StreamEvent(name="Error", data="Agent not available.").format()
        return
    # Create or get cancellation event for this thread
    if thread_id:
        if thread_id not in app_state.stop_events:
            app_state.stop_events[thread_id] = asyncio.Event()
        elif reset_stop_event:
            # Leased streams reset before the poller starts; do not erase its signal here.
            app_state.stop_events[thread_id].clear()

    # Create a local state object - retrieve from LangGraph if resuming or if thread_id exists, otherwise create new
    local_state = None
    config_notices: List[str] = []

    # Create local tracker instance
    local_tracker = ActivityTracker()

    # Local observation and info (not shared globally)
    local_obs = None
    local_info = None

    if not resume:
        # Check if we have existing state for this thread_id (for followup questions)
        if thread_id:
            try:
                snapshot = preloaded_snapshot
                if snapshot is None:
                    snapshot = await run_agent.graph.aget_state(
                        {"configurable": {"thread_id": checkpoint_thread_id}}
                    )
                snapshot, config_notices, finished = await _reconcile_config(snapshot, False)
                if finished:
                    for notice in config_notices:
                        yield notice
                    return
                latest_state_values = snapshot.values
                if latest_state_values:
                    # Load existing state for followup questions
                    local_state = AgentState(**latest_state_values)
                    local_state.thread_id = thread_id
                    local_state.input = query  # Update input for the new query
                    local_tracker.intent = query
                    # Apply sliding window to maintain message history limit
                    local_state.apply_message_sliding_window()
                    logger.info(f"Loaded existing state for thread_id: {thread_id} (followup question)")
                else:
                    # No existing state, create new one
                    local_state = default_state(page=None, observation=None, goal="")
                    local_state.input = query
                    local_state.thread_id = thread_id
                    local_tracker.intent = query
                    logger.info(f"Created new state for thread_id: {thread_id}")
            except Exception as exc:
                logger.warning("Could not load conversation state: {}", type(exc).__name__)
                yield _notice("Error", "Could not read conversation state. Please retry.")
                return
        else:
            # No thread_id, create new state
            local_state = default_state(page=None, observation=None, goal="")
            local_state.input = query
            local_state.thread_id = thread_id
            local_tracker.intent = query
    else:
        # Resume must preserve the saved approval if its state cannot be read.
        if thread_id:
            try:
                snapshot = preloaded_snapshot
                if snapshot is None:
                    snapshot = await run_agent.graph.aget_state(
                        {"configurable": {"thread_id": checkpoint_thread_id}}
                    )
                snapshot, config_notices, finished = await _reconcile_config(snapshot, True)
                if finished:
                    for notice in config_notices:
                        yield notice
                    return
                latest_state_values = snapshot.values
                if latest_state_values:
                    local_state = AgentState(**latest_state_values)
                    local_state.thread_id = thread_id
            except Exception as exc:
                logger.warning("Could not load approval state: {}", type(exc).__name__)
                yield _notice("Error", "Could not read conversation state. Please retry.")
                return

    for notice in config_notices:
        yield notice

    if local_state:
        config_version = getattr(run_agent, "_checkpoint_config_version", None)
        fingerprint = getattr(run_agent, "_config_fingerprint", None)
        if resume:
            memory_turn_id = str((local_state.service_scope or {}).get("memory_turn_id") or "")
        apply_request_user_context(local_state, user_id)
        local_state.service_scope.update({"agent_id": runtime_agent_id, "memory_turn_id": memory_turn_id})
        if not resume and config_version is not None:
            local_state.service_scope[checkpoint_config_key] = config_version
        if not resume and fingerprint is not None:
            local_state.service_scope[fingerprint_key] = fingerprint.to_scope_dict()
        # An explicit single-agent role must override global settings and any
        # supervisor mode retained in an older checkpoint too.
        supervisor_enabled = getattr(run_agent, "supervisor_enabled", None)
        if supervisor_enabled is not None:
            local_state.supervisor_mode = supervisor_enabled
        if os.getenv("CUGA_DEMO_MODE") == "health" and not local_state.pi:
            from cuga.backend.server.demo_manage_setup import HEALTH_USER_CONTEXT

            local_state.pi = HEALTH_USER_CONTEXT

    if not api_mode:
        local_obs, _, _, _, local_info = await app_state.env.step("")
        pu_answer = await app_state.env.pu_processor.transform(
            transformer_params={"filter_visible_only": True}
        )
        local_tracker.collect_image(pu_answer.img)
        if local_state:
            local_state.elements_as_string = pu_answer.string_representation
            local_state.focused_element_bid = pu_answer.focused_element_bid
            local_state.read_page = pu_answer.page_content
            local_state.url = app_state.env.get_url()
            await setup_page_info(local_state, app_state.env)

    local_tracker.task_id = 'demo'

    # Initialize event sequence counter and buffer for stream event tracking.
    event_sequence = 0
    # Buffer collects THIS turn's events only. The DB layer (save_stream_events)
    # appends them to the persisted prior turns and re-sequences, so the row
    # stays cumulative — no per-turn clobber — without seeding the buffer here.
    stream_events_buffer = []

    # Add user message to buffer as first event
    if query and thread_id:
        user_message_event_data = (
            json.dumps({"text": query, "attachments": user_attachments or []}) if user_attachments else query
        )
        stream_events_buffer.append(
            {
                "event_name": "UserMessage",
                "event_data": user_message_event_data,
                "timestamp": datetime.datetime.utcnow().isoformat(),
                "sequence": event_sequence,
            }
        )
        event_sequence += 1

    slash_result = None
    if isinstance(query, str):
        slash_result = await _dispatch_slash_for_stream(query, thread_id)

    if slash_result is not None and slash_result.kind == "skill" and local_state is not None:
        # Soft dispatch: the planner input becomes the translated suggestion
        # ("use the skill named '<name>' to: <args>") and the planner decides
        # to call ``load_skill`` itself. The UserMessage stream event above
        # already carries the original raw utterance, so display/history keep
        # what the user actually typed.
        local_state.input = slash_result.planner_input or query
    elif slash_result is not None and slash_result.kind == "skill" and local_state is None:
        # Silent degradation otherwise: the skill resolved but we have no
        # local state to carry the translated planner input, so the planner
        # sees the raw slash text. Surface so operators can spot it.
        logger.warning("Skill dispatched but local_state is None; skipping planner-input translation")

    langfuse_handler = (
        CallbackHandler()
        if settings.advanced_features.langfuse_tracing and CallbackHandler is not None
        else None
    )

    # Print Langfuse trace ID if tracing is enabled
    if langfuse_handler and settings.advanced_features.langfuse_tracing:
        print(f"Langfuse tracing enabled. Handler created: {langfuse_handler}")
        # The trace ID will be available after the first LLM call
        print("Note: Trace ID will be available after the first LLM operation")

    # Authenticated user for knowledge session ownership. DEFAULT_USER_ID is
    # the placeholder used when auth is disabled, where ownership stays off.
    _knowledge_user_id = user_id if user_id and user_id != DEFAULT_USER_ID else None

    # Build knowledge context for agent prompt injection
    _knowledge_ctx = {}
    if _knowledge_enabled_for_app_state(app_state) and app_state.knowledge_provider and thread_id:
        # Agent-level knowledge
        _agent_id = runtime_agent_id
        _config_ver = str(app_state.config_version or "draft")
        _agent_key = f"{_agent_id}:{_config_ver}"
        _agent_kb = app_state.knowledge_provider.get_agent(_agent_key)
        if _knowledge_scope_enabled_for_app_state(app_state, "agent") and _agent_kb and _agent_kb.filenames:
            _knowledge_ctx["agent_knowledge"] = {
                "filter_id": _agent_kb.filter_id,
                "prefix": _agent_kb.prefix,
                "filenames": _agent_kb.filenames,
            }
        # Session-level knowledge
        _session_kb = app_state.knowledge_provider.get_session(thread_id)
        if (
            _knowledge_scope_enabled_for_app_state(app_state, "session")
            and _session_kb
            and _session_kb.filenames
            # Never list another user's session files in this user's prompt.
            and (not _knowledge_user_id or _session_kb.user_id in ("", _knowledge_user_id))
        ):
            from cuga.backend.knowledge.session_provider import session_prefix as _sess_prefix

            _knowledge_ctx["session_knowledge"] = {
                "filter_id": _session_kb.filter_id,
                "prefix": _sess_prefix(thread_id),
                "filenames": _session_kb.filenames,
            }

    if thread_id:
        await _rehydrate_citation_ledger(
            app_state, thread_id, user_id, is_resume=bool(resume), agent_id=runtime_agent_id
        )

    _upload_ctx = format_upload_context(thread_id) if thread_id else None

    from cuga.backend.storage.checkpoint.children import ChildCheckpointRecorder

    handle = getattr(app_state, "checkpointer_handle", None)
    child_recorder = (
        ChildCheckpointRecorder(handle.saver, checkpoint_thread_id)
        if handle is not None and entry == "web" and claim_owner
        else None
    )
    agent_loop_obj = AgentLoop(
        graph=run_agent.graph,
        langfuse_handler=langfuse_handler,
        thread_id=thread_id,
        checkpoint_thread_id=checkpoint_thread_id,
        tracker=local_tracker,
        policy_system=run_agent.policy_system,
        enable_todos=getattr(run_agent, "enable_todos", None),
        reflection_enabled=getattr(run_agent, "reflection_enabled", None),
        shortlisting_tool_threshold=getattr(run_agent, "shortlisting_tool_threshold", None),
        cuga_lite_max_steps=getattr(run_agent, "cuga_lite_max_steps", None),
        enable_filesystem_tools=getattr(run_agent, "enable_filesystem_tools", None),
        current_llm=runtime_llm,
        knowledge_context=_knowledge_ctx or None,
        agent_id=runtime_agent_id,
        knowledge_user_id=_knowledge_user_id,
        upload_context=_upload_ctx,
        special_instructions=getattr(run_agent, "special_instructions", None),
        child_checkpoint_recorder=child_recorder,
        run_configurable=getattr(run_agent, "run_configurable", None),
    )
    logger.debug(f"Resume: {resume.model_dump_json() if resume else ''}")

    # Use local_state if available, otherwise None (AgentLoop/LangGraph will handle state retrieval)
    agent_stream_gen = agent_loop_obj.run_stream(state=local_state if not resume else None, resume=resume)

    async def _load_state_values() -> dict:
        """Reload this thread's checkpointed state values (async: durable savers reject sync reads)."""
        return (
            await run_agent.graph.aget_state({"configurable": {"thread_id": checkpoint_thread_id}})
        ).values

    # Print initial trace ID status
    if langfuse_handler and settings.advanced_features.langfuse_tracing:
        initial_trace_id = agent_loop_obj.get_langfuse_trace_id()
        if initial_trace_id:
            print(f"Initial Langfuse Trace ID: {initial_trace_id}")
        else:
            print("Langfuse Trace ID will be generated after first LLM call")

    try:
        while True:
            # Check cancellation event (non-blocking)
            if thread_id and thread_id in app_state.stop_events and app_state.stop_events[thread_id].is_set():
                logger.info(f"Agent execution stopped by user for thread_id: {thread_id}")
                yield StreamEvent(name="Stopped", data="Agent execution was stopped by user.").format()
                return

            stop_ev = app_state.stop_events.get(thread_id) if thread_id else None
            while True:
                event, status = await _next_event_or_stop(agent_stream_gen, stop_ev)
                if status is True:
                    logger.info(f"Agent execution stopped by user for thread_id: {thread_id}")
                    yield StreamEvent(name="Stopped", data="Agent execution was stopped by user.").format()
                    return
                if status == "done":
                    return

                if isinstance(event, AgentLoopAnswer):
                    if event.interrupt and not event.has_tools:
                        # Update local state from graph
                        if thread_id:
                            latest_state_values = await _load_state_values()
                            if latest_state_values:
                                local_state = AgentState(**latest_state_values)
                        return
                    if event.end:
                        try:
                            local_tracker.finish_task(
                                intent=local_state.input if local_state else "",
                                site="",
                                task_id="demo",
                                eval="",
                                score=1.0,
                                agent_answer=event.answer,
                                exception=False,
                                num_steps=0,
                                agent_v="",
                            )
                        except Exception as e:
                            logger.warning(f"Failed to finish task in tracker: {e}")
                        logger.debug("!!!!!!!Task is done!!!!!!!")

                        # Get variables metadata from state
                        # We need to get the latest state from the graph to ensure we have the variables
                        variables_metadata = {}
                        active_policies = []
                        if thread_id:
                            latest_state_values = await _load_state_values()

                            if latest_state_values:
                                local_state = AgentState(**latest_state_values)
                                variables_metadata = (
                                    local_state.variables_manager.get_all_variables_metadata()
                                )

                                # Conversation history will be saved at the end with stream events
                                # Extract active policies from cuga_lite_metadata
                                if local_state.cuga_lite_metadata:
                                    metadata = local_state.cuga_lite_metadata
                                    if metadata.get("policy_matched") or metadata.get("policy_blocked"):
                                        policy_data = {
                                            "type": "policy",
                                            "policy_type": metadata.get("policy_type", "unknown"),
                                            "policy_name": metadata.get("policy_name", "Unknown Policy"),
                                            "policy_blocked": metadata.get("policy_blocked", False),
                                            "policy_matched": metadata.get("policy_matched", False),
                                            "content": metadata.get("response_content")
                                            or metadata.get("content")
                                            or metadata.get("approval_message")
                                            or "",
                                            "metadata": {
                                                "policy_blocked": metadata.get("policy_blocked", False),
                                                "policy_id": metadata.get("policy_id"),
                                                "policy_name": metadata.get("policy_name"),
                                                "policy_type": metadata.get("policy_type", "unknown"),
                                                "policy_reasoning": metadata.get("policy_reasoning", ""),
                                                "policy_confidence": metadata.get("policy_confidence"),
                                                "response_content": metadata.get("response_content")
                                                or metadata.get("content")
                                                or metadata.get("approval_message")
                                                or "",
                                            },
                                        }
                                        active_policies.append(policy_data)
                        if settings.advanced_features.wxo_integration:
                            # WXO is raw text — append a plain-text sources footer
                            # (applied once, before final_answer_text is built, so
                            # both the streamed payload and the persisted Answer
                            # event carry it).
                            if event.answer and event.sources:
                                event.answer = f"{event.answer}{_format_sources_footer(event.sources)}"
                            final_answer_text = event.answer
                        elif event.answer:
                            answer_payload = {
                                "data": event.answer,
                                "variables": variables_metadata,
                                "active_policies": active_policies,
                            }
                            if event.sources:
                                answer_payload["sources"] = event.sources
                            if memory_turn_id:
                                answer_payload["memory_turn_id"] = memory_turn_id
                                from cuga.backend.evolve.memory_store import get_turn_memory_usage

                                try:
                                    memory_usage = await get_turn_memory_usage(
                                        turn_id=memory_turn_id,
                                        agent_id=runtime_agent_id,
                                        user_id=user_id,
                                    )
                                    if memory_usage["count"]:
                                        answer_payload["memory_usage"] = memory_usage
                                except Exception as exc:
                                    logger.warning(f"Memory usage disclosure unavailable (non-fatal): {exc}")
                            final_answer_text = json.dumps(answer_payload)
                        else:
                            final_answer_text = "Done."
                        # Preserve WXO's raw response while retaining the turn ID for history enrichment.
                        persisted_answer_text = (
                            json.dumps({"data": final_answer_text, "memory_turn_id": memory_turn_id})
                            if settings.advanced_features.wxo_integration and memory_turn_id
                            else final_answer_text
                        )
                        logger.info("=" * 80)
                        logger.info("FINAL ANSWER")
                        logger.info("=" * 80)
                        logger.info(f"{event.answer if event.answer else 'Done.'}")
                        logger.info("=" * 80)

                        # Add Answer event to buffer
                        if thread_id:
                            stream_events_buffer.append(
                                {
                                    "event_name": "Answer",
                                    "event_data": persisted_answer_text,
                                    "timestamp": datetime.datetime.utcnow().isoformat(),
                                    "sequence": event_sequence,
                                }
                            )
                            event_sequence += 1

                            # Batch save all events and conversation history.
                            # When disable_history is True (Try-It-Out / X-Disable-History)
                            # we still persist stream_events so citation-ledger rehydration
                            # and reload replay work, but we skip conversation_history so
                            # the sidebar is not polluted.
                            if not disable_history:
                                await _save_conversation_and_events_async(
                                    agent_id=runtime_agent_id,
                                    thread_id=thread_id,
                                    user_id=user_id,
                                    state=local_state if local_state else AgentState(),
                                    events=stream_events_buffer.copy(),
                                    user_attachments=user_attachments,
                                )
                            else:
                                try:
                                    await _save_conversation_and_events_async(
                                        agent_id=runtime_agent_id,
                                        thread_id=thread_id,
                                        user_id=user_id,
                                        # state is unused when events_only=True; pass it
                                        # like the normal branch does (AgentState() would
                                        # raise on its required fields anyway).
                                        state=local_state,
                                        events=stream_events_buffer.copy(),
                                        user_attachments=user_attachments,
                                        events_only=True,
                                    )
                                    logger.info(
                                        f"Try-It-Out: saved stream events (no conversation history) "
                                        f"for thread_id: {thread_id}"
                                    )
                                except Exception:
                                    logger.exception(
                                        f"Try-It-Out: ephemeral stream-events save failed (non-fatal) "
                                        f"for thread_id: {thread_id}"
                                    )

                        stream_events_buffer.clear()
                        yield StreamEvent(
                            name="Answer",
                            data=final_answer_text,
                        ).format(app_state.output_format, thread_id=thread_id)

                        if thread_id:
                            latest_state_values = await _load_state_values()
                            if latest_state_values:
                                local_state = AgentState(**latest_state_values)
                        try:
                            # Log file operations disabled for test stability
                            pass
                        except Exception as e:
                            logger.warning(f"Failed to move trace logs: {e}")

                        # Add small delay to ensure data is flushed to client
                        await asyncio.sleep(0.1)
                        logger.info(f"Stream finished for thread_id: {thread_id}")
                        return
                    elif event.has_tools:
                        if thread_id:
                            latest_state_values = await _load_state_values()
                            if latest_state_values:
                                local_state = AgentState(**latest_state_values)

                        if not local_state or not local_state.messages:
                            logger.warning("No state or messages available for tool call")
                            continue

                        msg: AIMessage = local_state.messages[-1]
                        yield StreamEvent(name="tool_call", data=format_tools(msg.tool_calls)).format()

                        feedback = await AgentRunner.process_event_async(
                            local_state.messages[-1].tool_calls,
                            local_state.elements,
                            None if api_mode else app_state.env.page,
                            app_state.env.tool_implementation_provider,
                            session_id="demo",
                            page_data=local_obs,
                            communicator=getattr(app_state.env, "extension_communicator", None),
                        )
                        local_state.feedback += feedback

                        if not api_mode:
                            local_obs, _, _, _, local_info = await app_state.env.step("")
                            pu_answer = await app_state.env.pu_processor.transform(
                                transformer_params={"filter_visible_only": True}
                            )
                            local_tracker.collect_image(pu_answer.img)
                            local_state.elements_as_string = pu_answer.string_representation
                            local_state.focused_element_bid = pu_answer.focused_element_bid
                            local_state.read_page = pu_answer.page_content
                            local_state.url = app_state.env.get_url()

                        if thread_id and local_state:
                            await run_agent.graph.aupdate_state(
                                {"configurable": {"thread_id": checkpoint_thread_id}},
                                local_state.model_dump(),
                            )
                            # Conversation history will be saved at the end with stream events
                        agent_stream_gen = agent_loop_obj.run_stream(state=None)
                        break
                else:
                    logger.debug("Yield {}".format(event))
                    if thread_id:
                        latest_state_values = await _load_state_values()
                        if latest_state_values:
                            local_state = AgentState(**latest_state_values)
                    try:
                        name = StreamEvent.parse(event).name
                    except ValueError as parse_err:
                        # A malformed event block would otherwise crash the
                        # stream mid-flight; log and skip so the rest of the
                        # turn keeps flowing.
                        logger.warning("Skipping malformed stream event: {}", parse_err)
                        continue
                    logger.debug("Yield {}".format(event))
                    if name not in ["ChatAgent"]:
                        # Add stream event to buffer instead of immediate DB write
                        if thread_id:
                            stream_events_buffer.append(
                                {
                                    "event_name": name,
                                    "event_data": event,
                                    "timestamp": datetime.datetime.utcnow().isoformat(),
                                    "sequence": event_sequence,
                                }
                            )
                            event_sequence += 1

                        # WXO mode wraps each event as a Chat Completions
                        # chunk; DEFAULT mode emits the already-formatted SSE
                        # block verbatim to avoid double-wrapping.
                        from cuga.backend.cuga_graph.utils.agent_loop import OutputFormat

                        if app_state.output_format == OutputFormat.WXO:
                            yield StreamEvent(name=name, data=event).format(
                                app_state.output_format, thread_id=thread_id
                            )
                        else:
                            yield event
    except Exception as e:
        logger.exception(e)
        logger.error(traceback.format_exc())
        try:
            local_tracker.finish_task(
                intent=local_state.input if local_state else "",
                site="",
                task_id="demo",
                eval="",
                score=0.0,
                agent_answer="",
                exception=True,
                num_steps=0,
                agent_v="",
            )
        except Exception as tracker_error:
            logger.warning(f"Failed to finish task in tracker on error: {tracker_error}")

        # Not str(e): this event's data is forwarded verbatim to the extension
        # client by the /extension/agent_query handler, so the text of the
        # exception would reach the caller the same way a response body would.
        _ref = log_error_ref(e, context="Agent event stream failed")
        yield StreamEvent(name="Error", data=f"Agent request failed (ref {_ref})").format()
    finally:
        # Approval pauses and disconnected clients can end a request without an
        # Answer. Retain this request's prompt/events for the resumed transcript;
        # only a completed answer creates/updates the recent-chat entry.
        if thread_id and stream_events_buffer:
            await _save_conversation_and_events_async(
                agent_id=runtime_agent_id,
                thread_id=thread_id,
                user_id=user_id,
                state=local_state,
                events=stream_events_buffer.copy(),
                events_only=True,
            )


app = FastAPI(lifespan=lifespan)
app.state.app_state = app_state
app.state.draft_app_state = draft_app_state

# Register knowledge routes at module level (engine initialized in lifespan).
# _get_engine() in routes.py returns 503 if engine isn't initialized yet.
from cuga.backend.knowledge.routes import knowledge_router  # noqa: E402
from cuga.backend.server.memory_routes import router as memory_router  # noqa: E402
from cuga.backend.server.personal_keys_routes import router as personal_keys_router  # noqa: E402

app.include_router(knowledge_router)
app.include_router(memory_router)
app.include_router(personal_keys_router)
_cors_origins = (
    ["https://localhost:7860", "https://localhost:3002"]
    if (getattr(settings, "auth", None) and getattr(settings.auth, "enabled", False))
    else ["*"]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(manage_routes.router)
app.include_router(secrets_routes.router)
app.include_router(agents_routes.router)

# ---- the eventing layer is a SEPARATE SERVICE ----------------------------------------------
# It used to mount onto this app ("combined mode"). That is gone: the eventing layer now runs as
# its own FastAPI service (`python -m cuga.backend.events.service`) and reaches CUGA over HTTP via
# POST /run. This file therefore imports NOTHING from cuga.backend.events — CUGA core carries no
# triggers, no scheduler, no channel loops, and no bot tokens.
#
# What CUGA still owes the eventing service, all defined above:
#   POST /run          run one task, return one JSON answer  (the worker call)
#   GET  /run/agents   what roster this server has loaded    (the events side asks, never guesses)
#   /api/ui/config     carries EVENTS_API_URL so the SPA can find the events service
# and the slash forwarder in /stream, which is pure HTTP — see events_bridge.
#
# events_bridge is the ONE module in core that knows the eventing layer exists, and it only
# knows a URL: it detects `/automate …` and POSTs it. Inert when EVENTS_API_URL is unset.
from cuga.backend.server import events_bridge  # noqa: E402


# ── the Studio's admin proxy ───────────────────────────────────────────────────────────────────
# The eventing service's /api/events/admin/* endpoints now require X-Gateway-Token, because they
# previously trusted a caller-asserted identity — an unauthenticated POST could create an admin.
# A browser cannot hold that token, so CUGA (which does, and which is already the door for
# everything else) forwards on the Studio's behalf.
#
# Gated by require_manage_access — the SAME dependency that protects the Manage UI. That is the
# whole point: an ungated proxy would not fix anything, it would move the open door to another
# port. When auth is disabled the deployment was already open by choice, and this inherits that
# posture rather than inventing its own.
#
# Mounted only when eventing is configured, so vanilla CUGA gains no new surface. A BRIDGE: once
# the events service can verify a CUGA session itself, the browser talks to it directly again.
if events_bridge.events_enabled():

    @app.api_route("/api/events/admin/{path:path}", methods=["GET", "POST"])
    async def events_admin_proxy(
        path: str,
        request: Request,
        current_user: Optional[UserInfo] = Depends(require_manage_access),
    ):
        status, body = await events_bridge.proxy_admin(request, path, current_user)
        return JSONResponse(body, status_code=status)


if getattr(settings, "a2a", None) and getattr(settings.a2a, "enabled", False):
    # The A2A package is only imported when explicitly enabled in settings,
    # so disabled deployments pay no import-time cost for it. All runner
    # wiring lives in cuga.backend.server.a2a.runner — main.py just
    # delegates the mount.
    from cuga.backend.server.a2a.runner import build_a2a_router_for_settings  # noqa: E402

    app.include_router(build_a2a_router_for_settings(settings.a2a, app_state))


@app.get("/health")
async def health():
    return JSONResponse({"status": "ok", "subsystems": app_state.get_subsystem_statuses()})


@app.get("/health/readiness")
async def readiness(subsystem: Optional[str] = Query(None)):
    statuses = app_state.get_subsystem_statuses()

    if subsystem:
        status = app_state.get_subsystem_status(subsystem)
        return JSONResponse(
            {
                "subsystem": subsystem,
                "status": status["state"],
                "ready": status["state"] == "ready",
                "message": status.get("message", ""),
                "details": status.get("details", {}),
                "updated_at": status.get("updated_at"),
            }
        )

    active_states = [info["state"] for info in statuses.values() if info["state"] != "disabled"]
    overall = "ready"
    if any(state == "failed" for state in active_states):
        overall = "degraded"
    elif any(state != "ready" for state in active_states):
        overall = "starting"

    return JSONResponse(
        {
            "status": overall,
            "ready": overall == "ready",
            "subsystems": statuses,
        }
    )


@app.get("/api/auth/config")
async def auth_config():
    from cuga.backend.secrets import personal_keys

    return JSONResponse(
        {
            "enabled": _auth_enabled(),
            "authorization_enabled": _authorization_enabled(),
            "personal_keys_enabled": personal_keys.enabled(),
        }
    )


@app.get("/api/ui/config")
async def ui_config():
    """Return UI configuration flags from settings."""
    from cuga.backend.evolve.integration import EvolveIntegration

    hide_logo = settings.ui.hide_cuga_logo
    brand_name = getattr(settings.ui, "brand_name", "CUGA Agent") or "CUGA Agent"
    # SPLIT TOPOLOGY: this server may serve the UI while the eventing layer runs as its own
    # service. The SPA otherwise assumes one origin for everything, so its Studio calls would land
    # here — where /api/events/* does not exist — and silently fall through to the SPA catch-all.
    # Empty (the default, combined mode) means "same origin", so nothing changes when unset.
    return JSONResponse(
        {
            "hide_cuga_logo": hide_logo,
            "brand_name": brand_name,
            # Behind the master switch too: this is what tells the SPA where to send /api/events/*,
            # so advertising it with eventing off would put the Studio entry back in the header and
            # point it at a service this instance is not part of. Empty is exactly what vanilla CUGA
            # reports, and the UI already treats empty as "events is off".
            "events_api_url": (
                (os.environ.get("EVENTS_API_URL", "") or "").strip().rstrip("/")
                if events_bridge.events_enabled()
                else ""
            ),
            "agent_registry": agent_registry.is_agent_registry_enabled(),
            "evolve_memory_enabled": await EvolveIntegration.is_configured(),
        }
    )


@app.get("/auth/login")
async def auth_login(request: Request):
    if not _auth_enabled():
        return RedirectResponse(url="/", status_code=302)
    from cuga.backend.server.auth.oidc_client import get_oidc_client

    client = get_oidc_client()
    if not client:
        raise HTTPException(status_code=503, detail="OIDC not configured")
    auth_url, state = await client.get_authorization_url()
    response = RedirectResponse(url=auth_url, status_code=302)
    auth = getattr(settings, "auth", None)
    secure = getattr(auth, "require_https", False) if auth else False
    # SameSite=None is required so the browser sends this cookie back on the
    # cross-site POST to /auth/callback after the IdP redirect. Requires Secure=True.
    state_samesite = "none" if secure else "lax"
    response.set_cookie(
        key="cuga_auth_state",
        value=state,
        max_age=600,
        httponly=True,
        samesite=state_samesite,
        secure=secure,
    )
    return response


def _jwt_payload_unverified(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        import jwt as pyjwt

        return pyjwt.decode(token, options={"verify_signature": False})
    except Exception:
        return None


def _payload_has_role_claims(payload: Dict[str, Any]) -> bool:
    from cuga.backend.server.auth.jwt_validator import JWTValidator

    if JWTValidator._extract_roles(payload):
        return True
    role = payload.get("role")
    if isinstance(role, str) and role.strip():
        return True
    if isinstance(role, list) and role:
        return True
    return False


def _session_token_for_auto_role_source(token_response: TokenResponse) -> str:
    id_payload = _jwt_payload_unverified(token_response.id_token)
    acc_payload = _jwt_payload_unverified(token_response.access_token)
    if id_payload and _payload_has_role_claims(id_payload) and token_response.id_token:
        return token_response.id_token
    if acc_payload and _payload_has_role_claims(acc_payload):
        return token_response.access_token
    return token_response.id_token or token_response.access_token


@app.post("/auth/callback")
async def auth_callback(request: Request):
    if not _auth_enabled():
        return RedirectResponse(url="/", status_code=302)
    body = await request.json()
    code = body.get("code") or ""
    state = body.get("state") or ""
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state")
    state_cookie = request.cookies.get("cuga_auth_state")
    if not state_cookie:
        logger.warning("auth_callback: cuga_auth_state cookie is missing (state={})", state[:8])
        raise HTTPException(status_code=400, detail="Invalid state: state cookie missing")
    if state_cookie != state:
        logger.warning(
            "auth_callback: state mismatch — cookie={} request={}",
            state_cookie[:8],
            state[:8],
        )
        raise HTTPException(status_code=400, detail="Invalid state: state mismatch")
    from cuga.backend.server.auth.oidc_client import get_oidc_client

    client = get_oidc_client()
    if not client:
        raise HTTPException(status_code=503, detail="OIDC not configured")
    auth = getattr(settings, "auth", None)
    try:
        token_response, _user_info = await client.exchange_code(code, state)
    except ValueError as e:
        logger.warning("auth_callback: exchange_code failed: {}", e)
        raise HTTPException(status_code=400, detail=str(e))

    role_token_source = (getattr(auth, "role_token_source", "auto") if auth else "auto").lower()
    allowed_role_token_sources = {"auto", "id_token", "access_token", "iam_proxy"}
    if role_token_source not in allowed_role_token_sources:
        raise HTTPException(
            status_code=503,
            detail=("Invalid auth.role_token_source; expected one of auto,id_token,access_token,iam_proxy"),
        )

    if role_token_source == "auto":
        token = _session_token_for_auto_role_source(token_response)
    else:
        token = token_response.id_token or token_response.access_token
    iam_proxy_url = getattr(auth, "iam_proxy_url", "") if auth else ""
    should_use_iam_proxy = role_token_source == "iam_proxy" or (
        role_token_source == "auto" and bool(iam_proxy_url)
    )
    if should_use_iam_proxy:
        from cuga.config import get_service_instance_id

        if not iam_proxy_url:
            raise HTTPException(
                status_code=503,
                detail="DYNACONF_AUTH__IAM_PROXY_URL is required when auth.role_token_source=iam_proxy",
            )
        instance_id = get_service_instance_id()
        if not instance_id:
            raise HTTPException(
                status_code=503,
                detail="DYNACONF_SERVICE__INSTANCE_ID is required for IAM proxy token exchange",
            )
        try:
            token = await client.exchange_service_token(token_response.access_token, instance_id)
        except ValueError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                status_code=502,
                detail=f"IAM proxy token exchange failed: {e.response.status_code} {e.response.reason_phrase}",
            )
        except httpx.RequestError as e:
            raise HTTPException(
                status_code=503,
                detail=str(e) or "IAM proxy token exchange failed (connection error)",
            )
        try:
            from cuga.backend.server.auth.jwt_validator import validate_iam_token

            skip_verify = bool(getattr(auth, "iam_proxy_skip_verify", False)) if auth else False
            ca_bundle = getattr(auth, "iam_proxy_ca_bundle", None) if auth else None
            await validate_iam_token(
                token,
                instance_id,
                skip_verify=skip_verify,
                ca_bundle=ca_bundle or None,
            )
        except ValueError as e:
            logger.warning("auth_callback: IAM token validation failed: {}", e)
            raise HTTPException(status_code=401, detail=f"IAM token validation failed: {e}")
    elif role_token_source == "id_token":
        if not token_response.id_token:
            raise HTTPException(status_code=503, detail="OIDC provider did not return id_token")
        token = token_response.id_token
    elif role_token_source == "access_token":
        if not token_response.access_token:
            raise HTTPException(status_code=503, detail="OIDC provider did not return access_token")
        token = token_response.access_token
    cookie_name = getattr(auth, "session_cookie_name", "cuga_session") if auth else "cuga_session"
    session_max_age = getattr(auth, "session_max_age", 3600) if auth else 3600
    response = JSONResponse({"ok": True, "redirect": "/manage"})
    secure = getattr(auth, "require_https", False) if auth else False
    response.set_cookie(
        key=cookie_name,
        value=token,
        max_age=session_max_age,
        httponly=True,
        samesite="lax",
        secure=secure,
    )
    # Keep the IdP token (encrypted, bound to this session) for MCP gateway tools that run as
    # the signed-in user. Skipped when no encryption key is configured.
    from cuga.backend.server.auth import gateway_tokens

    idp_cookie = gateway_tokens.encode_idp_cookie(token_response.access_token or "", token)
    if idp_cookie:
        response.set_cookie(
            key=gateway_tokens.IDP_COOKIE_NAME,
            value=idp_cookie,
            max_age=session_max_age,
            httponly=True,
            samesite="lax",
            secure=secure,
        )
    state_samesite = "none" if secure else "lax"
    response.delete_cookie("cuga_auth_state", secure=secure, samesite=state_samesite)
    return response


@app.post("/auth/logout")
async def auth_logout():
    from cuga.backend.server.auth.oidc_client import get_oidc_client

    auth = getattr(settings, "auth", None)
    cookie_name = getattr(auth, "session_cookie_name", "cuga_session") if auth else "cuga_session"

    end_session_url: Optional[str] = None
    try:
        client = get_oidc_client()
        if client:
            discovery = await client.get_discovery()
            end_session_url = discovery.get("end_session_endpoint")
    except Exception:
        pass

    response = JSONResponse({"ok": True, "end_session_url": end_session_url})
    response.delete_cookie(
        key=cookie_name,
        path="/",
        httponly=True,
        samesite="lax",
    )
    from cuga.backend.server.auth.gateway_tokens import IDP_COOKIE_NAME

    response.delete_cookie(key=IDP_COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return response


@app.get("/auth/userinfo")
async def auth_userinfo(request: Request):
    from cuga.backend.server.auth.dependencies import get_current_user

    user = await get_current_user(request)
    if _auth_enabled() and user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if user is None:
        return JSONResponse({"sub": DEFAULT_USER_ID, "can_manage": True})
    return JSONResponse(user.model_dump() | {"can_manage": has_manage_access(user)})


if getattr(settings.advanced_features, "use_extension", False):
    print(settings.advanced_features.use_extension)

    def get_communicator():
        from cuga.backend.browser_env.browser.gym_obs.http_stream_comm import (
            ChromeExtensionCommunicatorProtocol,
        )

        comm: ChromeExtensionCommunicatorProtocol | None = getattr(
            app_state.env, "extension_communicator", None
        )
        if not comm:
            raise Exception("Cannot use streaming outside of extension")

        return comm

    @app.get("/extension/command_stream")
    async def extension_command_stream():
        comm = get_communicator()

        async def event_gen():
            while True:
                cmd = await comm.get_next_command()
                yield f"data: {json.dumps(cmd)}\n\n"

        return StreamingResponse(event_gen(), media_type="text/event-stream")

    @app.post("/extension/command_result")
    async def extension_command_result(request: Request):
        comm = get_communicator()
        data = await request.json()
        req_id = data.get("request_id")
        comm.resolve_request(req_id, data)
        return JSONResponse({"status": "ok"})


async def extension_agent_query(
    request: Request, current_user: Optional[UserInfo] = Depends(require_chat_access)
):
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse

    body = await request.json()
    query = body.get("query", "")
    request_id = _canonical_thread_id(body.get("request_id") or str(uuid.uuid4()))
    user_id = _workspace_user_id(current_user)
    if not query:
        return JSONResponse({"type": "agent_error", "message": "Missing query"}, status_code=400)

    try:
        validate_input_length(query)
    except HTTPException as e:
        return JSONResponse({"type": "agent_error", "message": e.detail}, status_code=e.status_code)

    await _assert_thread_access(request_id, user_id, app_state.agent_id)
    from cuga.backend.secrets import personal_keys
    from cuga.backend.server.auth.gateway_tokens import provider_from_request

    # The signed-in user's MCP gateway tokens, as for /stream (None without a session cookie).
    gateway_tokens = provider_from_request(request, current_user)
    personal_key_owner = personal_keys.owner_id(current_user)

    async def event_gen():
        # Initial processing message
        yield (
            json.dumps(
                {
                    "type": "agent_response",
                    "content": f"Processing query: {query}\n\n",
                    "request_id": request_id,
                }
            )
            + "\n"
        )
        try:
            async for chunk in event_stream(
                query,
                api_mode=settings.advanced_features.mode == "api",
                resume=query if isinstance(query, ActionResponse) else None,
                thread_id=request_id,
                entry="ext",
                user_id=user_id,
                gateway_tokens=gateway_tokens,
                personal_key_owner=personal_key_owner,
            ):
                if chunk.strip():
                    # Remove 'data: ' prefix if present
                    if chunk.startswith("data: "):
                        chunk = chunk[6:]
                    try:
                        chunk_data = json.loads(chunk)
                        content = chunk_data.get("data", chunk)
                    except Exception:
                        content = chunk
                    yield (
                        json.dumps({"type": "agent_response", "content": content, "request_id": request_id})
                        + "\n"
                    )
            # Completion message
            yield json.dumps({"type": "agent_complete", "request_id": request_id}) + "\n"
        except Exception as e:
            yield (
                json.dumps(
                    {
                        **safe_error_payload(e, message="Agent request failed"),
                        "type": "agent_error",
                        "request_id": request_id,
                    }
                )
                + "\n"
            )

    return StreamingResponse(event_gen(), media_type="application/jsonlines")


if getattr(settings.advanced_features, "use_extension", False):
    app.add_api_route("/extension/agent_query", extension_agent_query, methods=["POST"])


async def _resolve_stream_agent(
    request: Optional[Request], agent_id: str, use_draft: bool
) -> Optional[DynamicAgentGraph]:
    """Resolve the DynamicAgentGraph to run /stream against for a given X-Agent-ID.

    cuga-default (or no X-Agent-ID header) always resolves to the existing app_state.agent /
    draft_app_state.agent — that single-agent chat path is completely unchanged. Any other
    agent_id gets its own dedicated graph built from that agent's stored config: a supervisor
    subgraph for agent.kind == "supervisor", or a full single-agent graph (own tools/LLM/
    special_instructions) otherwise. Built graphs are cached on app_state.agent_graphs_cache,
    keyed by (agent_id, use_draft); manage_routes invalidates the entry on draft-save/publish.
    """
    draft_state = getattr(request.app.state, "draft_app_state", None) if request is not None else None
    default_graph = (getattr(draft_state, "agent", None) if use_draft else app_state.agent) or app_state.agent

    if not agent_registry.is_agent_registry_enabled() or not agent_id or agent_id == "cuga-default":
        return default_graph

    cache_key = (agent_id, use_draft)
    cached = app_state.agent_graphs_cache.get(cache_key)
    if cached is not None:
        return cached

    locks = getattr(app_state, "agent_graph_build_locks", None)
    if not isinstance(locks, dict):
        locks = {}
        app_state.agent_graph_build_locks = locks
    lock = locks.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        locks[cache_key] = lock

    async with lock:
        cached = app_state.agent_graphs_cache.get(cache_key)
        if cached is not None:
            return cached
        gens = getattr(app_state, "agent_graph_generations", None)
        generation = gens.get(agent_id, 0) if isinstance(gens, dict) else 0
        try:
            from cuga.backend.cuga_graph.graph import DynamicAgentGraph
            from cuga.backend.server.config_store import load_config, load_draft

            if use_draft:
                config = await load_draft(agent_id)
            else:
                config, config_version = await load_config(None, agent_id)

            if not config:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Agent '{agent_id}' has no {'draft' if use_draft else 'published'} configuration"
                    ),
                )

            from cuga.backend.cuga_graph.nodes.cuga_lite.providers.combined import CombinedToolProvider
            from cuga.backend.server.manage_routes import _extract_agent_feature_overrides

            from cuga.backend.cuga_graph.policy.configurable import create_agent_policy_system

            from cuga.backend.server.config_fingerprint import compute_published_fingerprint

            fingerprint = await compute_published_fingerprint(config) if not use_draft else None
            agent_meta = config.get("agent") or {}
            kind = agent_meta.get("kind") or "single"

            # Graph construction is read-only w.r.t. policy storage: do not pass policies_data
            # here, or the config-snapshot would overwrite any newer save from POST /api/config/policies.
            policy_system = await create_agent_policy_system(
                agent_id=agent_id,
                draft=use_draft,
            )

            if kind == "supervisor":
                from cuga.supervisor_utils.supervisor_config import build_agents_from_stored_subagents

                supervisor_cfg = config.get("supervisor") or {}
                agents_dict = await build_agents_from_stored_subagents(
                    supervisor_cfg.get("subAgents") or [],
                    use_draft=use_draft,
                    # Published builds share the lifespan saver so sub-agent state survives
                    # restarts. Draft builds keep their own MemorySaver.
                    checkpointer=app_state.checkpointer if not use_draft else None,
                )

                # Supervisors have no LLM UI section (that panel is hidden for kind=supervisor), so a
                # stored ``llm`` block is only ever the create-agent default (provider=openai, empty
                # model/key) — passing it would override the environment's real model with a broken
                # empty-OpenAI config. Only honor it when it actually names a model; else use env
                # defaults (settings.agent.code.model), same as the global-supervisor path.
                sup_llm = config.get("llm") or {}
                sup_llm_config = (
                    sup_llm if isinstance(sup_llm, dict) and (sup_llm.get("model") or "").strip() else None
                )

                graph = DynamicAgentGraph(
                    None,
                    policy_system=policy_system,
                    tool_provider=CombinedToolProvider(agent_id=agent_id),
                    llm_config=sup_llm_config,
                    special_instructions=agent_registry.agent_special_instructions(config),
                    supervisor_agents=agents_dict,
                    supervisor_enabled=True,
                    supervisor_plan_approval=bool(supervisor_cfg.get("planApproval")),
                    supervisor_id=agent_id,
                )
            else:
                # Single agent with its own tools/LLM/special_instructions — built the same way
                # app_state.agent / draft_app_state.agent are at startup, just parameterized by
                # this agent_id's stored config instead of cuga-default's.
                overrides = _extract_agent_feature_overrides(config)
                tools_list = config.get("tools") or []
                tools_include_by_app = {
                    t["name"]: t["include"]
                    for t in tools_list
                    if t.get("name") and isinstance(t.get("include"), list) and len(t["include"]) > 0
                } or None

                graph = DynamicAgentGraph(
                    None,
                    policy_system=policy_system,
                    tool_provider=CombinedToolProvider(
                        get_include_by_app=lambda: (tools_include_by_app, 0),
                        agent_id=agent_id,
                        app_names=agent_registry.configured_tool_apps(config),
                    ),
                    llm_config=config.get("llm") or None,
                    special_instructions=agent_registry.agent_special_instructions(config),
                    enable_todos=overrides.get("enable_todos"),
                    reflection_enabled=overrides.get("reflection_enabled"),
                    shortlisting_tool_threshold=overrides.get("shortlisting_tool_threshold"),
                    cuga_lite_max_steps=overrides.get("cuga_lite_max_steps"),
                    enable_filesystem_tools=overrides.get("enable_filesystem_tools"),
                    supervisor_enabled=False,
                )

            # Published builds share the lifespan saver; draft builds keep their own MemorySaver.
            if use_draft:
                await graph.build_graph()
            else:
                await graph.build_graph(checkpointer=app_state.checkpointer)
                graph._checkpoint_config_version = str(config_version or 0)
                graph._config_fingerprint = fingerprint
            # Another request may have finished first, or a draft-save/publish may have
            # invalidated this key while we were building. The cache only dedupes builds:
            # published state lives in the shared saver, not in the graph instance, so a
            # rebuild keeps conversations. Never cache a stale build.
            if isinstance(gens, dict) and gens.get(agent_id, 0) != generation:
                return graph
            existing = app_state.agent_graphs_cache.get(cache_key)
            if existing is not None:
                return existing
            app_state.agent_graphs_cache[cache_key] = graph
            return graph
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to build graph for agent_id={agent_id}: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to build graph for agent '{agent_id}'",
            )


@app.post("/stream")
async def stream(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to start the agent stream. Use draft agent when X-Use-Draft is set."""
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse
    from cuga.backend.secrets import personal_keys
    from cuga.backend.server.auth.gateway_tokens import provider_from_request

    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    query = await get_query(request)
    agent_id_header = _runtime_agent_id(request) or "cuga-default"
    use_draft = str(request.headers.get("X-Use-Draft", "") or "").lower() in ("1", "true", "yes", "on")
    disable_history = str(request.headers.get("X-Disable-History", "") or "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    # Draft chats run on the draft graph's own in-memory saver, which a draft save or restart wipes,
    # so they cannot be continued: like the agent-builder preview, they are never listed and keep
    # client-generated thread IDs (#774). X-Disable-History still decides whether history is saved.
    preview = use_draft
    thread_id = (request.headers.get("X-Thread-ID") or "").strip()
    issued_thread_id = None
    # A new web chat gets its conversation record only once the request has passed every check,
    # so a rejected request leaves no orphan owner row (#774).
    issue_new = not thread_id and not preview
    if thread_id:
        thread_id = _canonical_thread_id(thread_id)
    else:
        thread_id = str(uuid.uuid4())
    if not issue_new and not preview:
        # Only server-issued conversations can be continued; anything else is not found (#774).
        await _require_continuable_conversation(thread_id, user_id, agent_id_header)
    # Reject before StreamingResponse sends headers; event_stream also guards
    # other entry points before reading checkpoints, previews or workspace data.
    # Preview and draft chats are never continued, so they record no owner.
    await _assert_run_thread_access(thread_id, user_id, agent_id_header, create=not (preview or issue_new))

    async def issue_conversation() -> None:
        nonlocal issued_thread_id
        if not issue_new:
            return
        try:
            await get_conversation_db().create_conversation(thread_id, user_id, agent_id_header)
        except Exception as exc:
            logger.error(f"Failed to create conversation: {type(exc).__name__}")
            raise HTTPException(status_code=500, detail="Failed to start conversation") from exc
        issued_thread_id = thread_id

    user_attachments = await get_attachment_snapshot(request)

    # User message will be saved as part of the event stream buffer
    # No need to save it separately here to avoid race conditions

    # EDGE DISPATCH — the ONE rule, identical on every surface (web here, channels in /invoke):
    #   an explicit slash verb                 → the eventing SERVICE (arming)
    #   an OPEN arming dialogue on this thread → the eventing SERVICE (it owns yes/edit/cancel)
    #   everything else                        → plain chat, straight through to the agent below.
    #
    # This used to call the concierge in-process. It is now a plain HTTP forward to the eventing
    # service (see events_bridge.forward_slash_to_events), so this file imports nothing from the
    # events package.
    #
    # The NL classifier used to sit here too ("every morning …" was auto-detected as arming). It is
    # gone deliberately: auto-detection mis-fires on ordinary chat, and arming is now an explicit,
    # confirmed act. The cost is that a plain-English standing request runs ONCE as chat; the fix is
    # to type /automate, which is discoverable and never surprises.
    if isinstance(query, str) and events_bridge.forwards_to_events(query, thread_id):
        await issue_conversation()
        _q, _tid, _issued = query, thread_id, issued_thread_id

        async def _arming_stream():
            # StreamEvent is imported INSIDE event_stream, so it is not in this scope —
            # referencing it here used to raise NameError and kill the whole arming reply.
            from cuga.backend.cuga_graph.utils.agent_loop import StreamEvent as _SE

            # A new chat that opens with a slash verb must still learn its ID, or the follow-up
            # "yes" lands on a fresh conversation and the arming dialogue is lost.
            # WXO renders every event as assistant text; its chunks already carry thread_id.
            if _issued and app_state.output_format != "wxo":
                yield _SE(name="thread_created", data=_issued).format(
                    app_state.output_format, thread_id=_issued
                )
            reply = await events_bridge.forward_slash_to_events(_q, _tid, request.headers)
            yield _SE(name="Answer", data=reply).format(app_state.output_format, thread_id=_tid)

        return StreamingResponse(_arming_stream(), media_type="text/event-stream")

    if disable_history:
        logger.info(f"History saving disabled for thread_id: {thread_id}")

    if agent_id_header == "cuga-default":
        run_agent = None
        runtime_llm = app_state.current_llm
        if use_draft:
            draft_state = getattr(request.app.state, "draft_app_state", None)
            if draft_state and getattr(draft_state, "agent", None):
                run_agent = draft_state.agent
                runtime_llm = getattr(draft_state, "current_llm", None)
    else:
        run_agent = await _resolve_stream_agent(request, agent_id_header, use_draft)
        runtime_llm = None
    await issue_conversation()

    def body(preloaded_snapshot: Any = None, *, leased: bool = False):
        return event_stream(
            query if isinstance(query, str) else None,
            api_mode=settings.advanced_features.mode == "api",
            resume=query if isinstance(query, ActionResponse) else None,
            thread_id=thread_id,
            agent=run_agent,
            disable_history=disable_history,
            user_id=user_id,
            user_attachments=user_attachments,
            agent_id=agent_id_header,
            current_llm=runtime_llm,
            gateway_tokens=provider_from_request(request, current_user),
            personal_key_owner=personal_keys.owner_id(current_user),
            issued_thread_id=issued_thread_id,
            preloaded_snapshot=preloaded_snapshot,
            claim_owner=not preview,
            reset_stop_event=not leased,
        )

    graph = getattr(run_agent or app_state.agent, "graph", None)
    if preview or graph is None:  # without a graph, event_stream reports "Agent not available"
        return StreamingResponse(body(), media_type="text/event-stream")

    from cuga.backend.server.thread_lease import ThreadBusy, get_thread_lease
    from cuga.backend.server.turn_prelude import ThreadUnavailable, check_turn_state

    checkpoint_key = _checkpoint_thread_id(thread_id, user_id, agent_id_header)
    lease = get_thread_lease()
    try:
        token = await lease.acquire(checkpoint_key)
    except ThreadBusy:
        return JSONResponse(status_code=409, content={"error": "conflict", "retry_after_ms": 2000})
    try:
        # Re-read under the lease: the conversation may have been deleted while this request waited.
        status = await _require_continuable_conversation(thread_id, user_id, agent_id_header)
        handle = getattr(app_state, "checkpointer_handle", None)
        snapshot = await check_turn_state(graph, checkpoint_key, status, handle.kind if handle else "memory")
    except ThreadUnavailable as exc:
        await lease.release(token)
        return JSONResponse(status_code=409, content={"error": "unavailable", "reason": exc.reason})
    except BaseException:
        await lease.release(token)
        raise
    return _LeasedStreamingResponse(
        _leased_turn(
            body(snapshot, leased=True), lease, token, thread_id, user_id, graph, checkpoint_key, status
        ),
        lease=lease,
        token=token,
        media_type="text/event-stream",
    )


async def _require_continuable_conversation(thread_id: str, user_id: str, agent_id: str) -> str:
    """Return the conversation's status, or 404 unless the caller owns it and it can continue.

    A storage failure is a retryable 503, so the client does not treat the conversation as gone.
    """
    try:
        status = await get_conversation_db().get_thread_status(thread_id, user_id, agent_id)
    except Exception as exc:
        logger.error(f"Conversation lookup failed: {type(exc).__name__}")
        raise _conversation_unavailable() from exc
    if status not in ("new", "active"):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return status


async def _leased_turn(
    body, lease, token, thread_id: str, user_id: str, graph, checkpoint_key: str, status: str
):
    """Stream one turn while holding the conversation's lease; mark a new one active once state exists."""
    import anyio

    from cuga.backend.server.thread_lease import keep_lease

    stop_event = app_state.stop_events.setdefault(thread_id, asyncio.Event())
    stop_event.clear()
    async with keep_lease(lease, token, stop_event=stop_event):
        try:
            async for chunk in body:
                yield chunk
        finally:
            # A disconnect must not leave completed state marked as a new conversation.
            with anyio.CancelScope(shield=True):
                try:
                    snapshot = await graph.aget_state({"configurable": {"thread_id": checkpoint_key}})
                    if snapshot and (snapshot.values or snapshot.next):
                        conversation_db = get_conversation_db()
                        if status == "new":
                            await conversation_db.set_thread_status(
                                thread_id, user_id, "active", only_from="new"
                            )
                        await conversation_db.mark_last_turn_at(thread_id, user_id)
                except Exception as exc:
                    logger.error(f"Could not update conversation after turn: {type(exc).__name__}")


class _LeasedStreamingResponse(StreamingResponse):
    """Releases the lease even if the response is cancelled before the body starts."""

    def __init__(self, content, *, lease, token, **kwargs):
        super().__init__(content, **kwargs)
        self._lease, self._token = lease, token

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.shield(self._lease.release(self._token))


# ── /run, the roster, and the events bridge ───────────────────────────────────────────────────
# All of it lives in cuga.backend.server.run_routes / events_bridge, mounted here the same way A2A
# is (build_a2a_router_for_settings + include_router). Keeping it out of this file is the point:
# /run, /run/agents and the supervisor roster arrived with the event-driven layer and were ~540
# lines of growth in an already 4,300-line module.
#
# CONDITIONAL, like A2A. /run executes an agent and requires a shared secret, so with nothing
# configured every call would 401 — mounting it then serves only to advertise an endpoint nobody
# can use. Vanilla CUGA gets a 404 instead, and gains no new attack surface.
from cuga.backend.server.run_routes import build_run_router, run_api_enabled  # noqa: E402

if run_api_enabled():
    app.include_router(
        build_run_router(
            event_stream=event_stream,
            default_user_id=DEFAULT_USER_ID,
            assert_thread_access=_assert_thread_access,
            runtime_agent_id=lambda: app_state.agent_id,
        )
    )
    logger.info("/run and /run/agents mounted (machine seam)")


@app.post("/stop")
async def stop(request: Request, current_user: Optional[UserInfo] = Depends(require_chat_access)):
    """Endpoint to stop the agent execution for a specific thread."""
    # Get thread_id from header or body
    thread_id = request.headers.get("X-Thread-ID")
    if not thread_id:
        try:
            body = await request.json()
            thread_id = body.get("thread_id")
        except Exception:
            pass

    thread_id = _canonical_thread_id(thread_id)
    owner_agent = await _assert_thread_access(
        thread_id, _workspace_user_id(current_user), _runtime_agent_id(request), create=False
    )
    if owner_agent is None:
        return {"status": "success", "message": f"Stop request received for thread_id: {thread_id}"}
    if thread_id:
        logger.info(f"Received stop request for thread_id: {thread_id}")
        # Create event if it doesn't exist, then set it
        if thread_id not in app_state.stop_events:
            app_state.stop_events[thread_id] = asyncio.Event()
        app_state.stop_events[thread_id].set()
        # The turn may be running on another replica: flag its lease so that replica stops it too.
        try:
            from cuga.backend.server.thread_lease import get_thread_lease

            checkpoint_key = _checkpoint_thread_id(
                thread_id,
                _workspace_user_id(current_user),
                owner_agent or _runtime_agent_id(request) or "cuga-default",
            )
            await get_thread_lease().request_stop(checkpoint_key)
        except Exception as e:
            logger.warning(f"Failed to request cross-replica stop for {thread_id}: {type(e).__name__}")
        try:
            from cuga.backend.agent_spawn import clear_runtime_caches

            clear_runtime_caches(thread_id)
        except Exception as e:
            logger.warning(f"Failed to clear spawn caches on stop for {thread_id}: {e}")
        return {"status": "success", "message": f"Stop request received for thread_id: {thread_id}"}


async def _screens_of(request: Request, thread_id: Optional[str], current_user: Optional[UserInfo]):
    """What hosts the applications the agent operates, and the conversation as its runs carry it. (None,
    None) when this server operates no application, or when the caller may not read the conversation."""
    import sys

    hosting = sys.modules.get("cuga.backend.computer_use.hosting")  # imported once a graph operates one
    tid = _workspace_thread_id(request, thread_id)
    if hosting is None or not tid:
        return None, None
    user_id = _workspace_user_id(current_user)
    owner_agent = await _assert_thread_access(tid, user_id, _runtime_agent_id(request), create=False)
    if owner_agent is None:
        return None, None
    return hosting, _checkpoint_thread_id(
        tid, user_id, owner_agent or _runtime_agent_id(request) or "cuga-default"
    )


@app.get("/api/computer-use/screens")
async def computer_use_screens(
    request: Request,
    thread_id: Optional[str] = None,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """The applications whose screen the agent has open in a conversation, which the chat page may show."""
    hosting, conversation = await _screens_of(request, thread_id, current_user)
    return {"screens": hosting.screens(conversation) if hosting is not None else []}


@app.get("/api/computer-use/screens/{environment}")
async def computer_use_screen(
    request: Request,
    environment: str,
    thread_id: Optional[str] = None,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """An application's screen in a conversation as it changes: JPEG pictures one after another, which an
    img element shows as they come. It ends when the session ends. Watching changes nothing in it."""
    hosting, conversation = await _screens_of(request, thread_id, current_user)
    pictures = hosting.pictures(conversation, environment) if hosting is not None else None
    if pictures is None:
        raise HTTPException(status_code=404, detail="No screen to show")
    return StreamingResponse(
        hosting.stream(pictures), media_type=hosting.STREAM_TYPE, headers={"Cache-Control": "no-store"}
    )


@app.post("/reset")
async def reset_agent_state(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to reset the agent state to default values."""
    logger.info("Received reset request")
    try:
        # Get thread_id from header
        thread_id = request.headers.get("X-Thread-ID")

        # If no thread_id provided in header, check body (optional, but good for flexibility)
        if not thread_id:
            try:
                body = await request.json()
                thread_id = body.get("thread_id")
            except Exception:
                pass

        thread_id = _canonical_thread_id(thread_id)
        owner_agent = await _assert_thread_access(
            thread_id, _workspace_user_id(current_user), _runtime_agent_id(request), create=False
        )
        if owner_agent is None:
            return {"status": "success", "message": "Agent state reset successfully"}
        if thread_id:
            logger.info(f"Resetting state for thread_id: {thread_id}")
            # Clear stop event for this thread
            if thread_id in app_state.stop_events:
                app_state.stop_events[thread_id].clear()
            try:
                from cuga.backend.agent_spawn import clear_runtime_caches

                clear_runtime_caches(thread_id)
            except Exception as e:
                logger.warning(f"Failed to clear spawn caches on reset for {thread_id}: {e}")

            # Drop the in-memory citation source ledger for this thread
            from cuga.backend.knowledge.sources import drop_ledger

            drop_ledger(thread_id)

            # In LangGraph, state is persisted per thread_id. The client should generate a new thread_id
            # for a fresh start. If we need to clear the thread state, we would need to delete it from
            # the checkpointer, but for now we'll just clear the stop flag.
            # The LangGraph state will remain but won't be accessed if client uses a new thread_id.
        # Note: We don't reset the agent graph or environment as they are shared resources.
        # State is managed per-thread via LangGraph's checkpointer.

        # Reset tracker experiment if enabled
        # TODO Remove this once we have a proper way to reset the variables manager
        # var_manger = VariablesManager()
        # var_manger.reset()
        logger.info("Agent state reset successfully")
        return {"status": "success", "message": "Agent state reset successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to reset agent state: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to reset agent state: {str(e)}")


@app.get("/api/conversation-threads")
async def get_conversation_threads(
    agent_id: str = "cuga-default",
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Retrieve all conversation threads for an agent."""
    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    try:
        conversation_db = get_conversation_db()
        threads = await conversation_db.get_all_threads_for_agent(agent_id, user_id)
        return JSONResponse({"threads": threads})
    except Exception as e:
        logger.error(f"Failed to get conversation threads: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get conversation threads: {str(e)}")


@app.get("/api/conversation-messages/{thread_id}")
async def get_conversation_messages(
    thread_id: str,
    agent_id: str = "cuga-default",
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Retrieve all messages for a specific conversation thread."""
    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    try:
        conversation_db = get_conversation_db()
        latest_version = await conversation_db.get_latest_version(agent_id, thread_id, user_id)

        if latest_version == 0:
            return JSONResponse({"messages": []})

        # Get the conversation
        conversation = await conversation_db.get_conversation(agent_id, thread_id, latest_version, user_id)

        if not conversation:
            return JSONResponse({"messages": []})

        # Convert Pydantic models to dictionaries for JSON serialization
        messages_dict = [msg.model_dump() for msg in conversation.messages]
        return JSONResponse({"messages": messages_dict})
    except Exception as e:
        logger.error(f"Failed to get conversation messages: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get conversation messages: {str(e)}")


@app.get("/api/conversation-stream-events/{thread_id}")
async def get_conversation_stream_events(
    thread_id: str,
    agent_id: str = "cuga-default",
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Retrieve all streaming events for a specific conversation thread."""
    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    try:
        conversation_db = get_conversation_db()
        stream_history = await conversation_db.get_stream_events(agent_id, thread_id, user_id)

        if not stream_history:
            return JSONResponse({"events": []})

        # Convert Pydantic models to dictionaries for JSON serialization
        events_dict = [
            event.model_dump() if hasattr(event, 'model_dump') else dict(event)
            for event in stream_history.events
        ]
        from cuga.backend.evolve.saved_memory_tracking import enrich_saved_memories

        try:
            events_dict = await enrich_saved_memories(events_dict, agent_id=agent_id, user_id=user_id)
        except Exception:
            logger.warning("Saved-memory tracking unavailable; returning conversation history")
        return JSONResponse({"events": events_dict})
    except Exception as e:
        logger.error(f"Failed to get conversation stream events: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get conversation stream events: {str(e)}")


@app.get("/api/config/tools")
async def get_tools_config(current_user: Optional[UserInfo] = Depends(require_auth)):
    """Retrieve tools configuration."""
    config_path = os.path.join(
        PACKAGE_ROOT, "backend", "tools_env", "registry", "config", "mcp_servers_crm.yaml"
    )
    try:
        if os.path.exists(config_path):
            loop = asyncio.get_event_loop()

            def _read_file():
                with open(config_path, "r") as f:
                    return yaml.safe_load(f)

            config_data = await loop.run_in_executor(None, _read_file)
            return JSONResponse(config_data)
        else:
            return JSONResponse({"services": [], "mcpServers": {}})
    except Exception as e:
        logger.error(f"Failed to load tools config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load tools config: {str(e)}")


@app.post("/api/config/tools")
async def save_tools_config(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Save tools configuration."""
    config_path = os.path.join(
        PACKAGE_ROOT, "backend", "tools_env", "registry", "config", "mcp_servers_crm.yaml"
    )
    try:
        data = await request.json()
        loop = asyncio.get_event_loop()

        def _write_file():
            with open(config_path, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)

        await loop.run_in_executor(None, _write_file)
        logger.info(f"Tools configuration saved to {config_path}")
        return JSONResponse({"status": "success", "message": "Tools configuration saved successfully"})
    except Exception as e:
        logger.error(f"Failed to save tools config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save tools config: {str(e)}")


@app.get("/api/config/model")
async def get_model_config(current_user: Optional[UserInfo] = Depends(require_auth)):
    """Endpoint to retrieve model configuration."""
    try:
        return JSONResponse({})
    except Exception as e:
        logger.error(f"Failed to load model config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load model config: {str(e)}")


@app.post("/api/config/model")
async def save_model_config(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to save model configuration (note: this updates environment variables for current session only)."""
    try:
        data = await request.json()
        os.environ["MODEL_PROVIDER"] = data.get("provider", "anthropic")
        os.environ["MODEL_NAME"] = data.get("model", "claude-3-5-sonnet-20241022")
        os.environ["MODEL_TEMPERATURE"] = str(data.get("temperature", 0.7))
        os.environ["MODEL_MAX_TOKENS"] = str(data.get("maxTokens", 4096))
        os.environ["MODEL_TOP_P"] = str(data.get("topP", 1.0))
        logger.info("Model configuration updated (session only)")
        return JSONResponse({"status": "success", "message": "Model configuration updated"})
    except Exception as e:
        logger.error(f"Failed to save model config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save model config: {str(e)}")


@app.get("/api/conversations")
async def get_conversations(
    agent_id: str = "cuga-default",
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to retrieve conversation history."""
    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    try:
        conversation_db = get_conversation_db()
        threads = await conversation_db.get_all_threads_for_agent(agent_id, user_id)
        # History without a continuable owner row predates session continuity (#774): read-only.
        statuses = await conversation_db.get_thread_statuses(user_id, agent_id)
        conversations = []
        for t in threads:
            first_msg = t.get("first_message", "")
            # Convert ISO timestamp to epoch ms for frontend
            ts = 0
            try:
                dt = datetime.datetime.fromisoformat(t.get("updated_at", ""))
                if dt.tzinfo is None:  # history rows store naive UTC (utcnow().isoformat())
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                ts = int(dt.timestamp() * 1000)
            except Exception:
                pass
            conversations.append(
                {
                    "id": t.get("thread_id", ""),
                    "title": first_msg if first_msg else "New Chat",
                    "timestamp": ts,
                    "preview": first_msg[:100] if first_msg else "",
                    "status": statuses.get(t.get("thread_id", ""), "legacy"),
                }
            )
        return JSONResponse(conversations)
    except Exception as e:
        logger.error(f"Failed to load conversations: {e}")
        raise HTTPException(status_code=500, detail="Failed to load conversations")


@app.get("/api/conversations/{conversation_id}")
async def validate_conversation(
    conversation_id: str,
    agent_id: str = "cuga-default",
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Validate a restored draft, including an empty conversation with uploads but no history."""
    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    status = await _require_continuable_conversation(conversation_id, user_id, agent_id)
    return JSONResponse({"id": conversation_id, "status": status})


@app.post("/api/conversations")
async def create_conversation(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Create a conversation with a server-issued ID; ``/stream`` continues it by that ID (#774)."""
    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    try:
        data = await request.json()
        agent_id = "cuga-default"
        if agent_registry.is_agent_registry_enabled():
            agent_id = str(data.get("agent_id") or "").strip() or _runtime_agent_id(request) or "cuga-default"
        thread_id = str(uuid.uuid4())
        await get_conversation_db().create_conversation(thread_id, user_id, agent_id)
        logger.info(f"Created conversation: {thread_id}")
        return JSONResponse(
            {
                "id": thread_id,
                "title": data.get("title", "New Conversation"),
                "timestamp": int(datetime.datetime.now().timestamp() * 1000),
                "preview": "",
                "status": "new",
            }
        )
    except Exception as e:
        logger.error(f"Failed to create conversation: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Failed to create conversation")


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(
    request: Request,
    conversation_id: str,
    agent_id: str = "cuga-default",
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Delete a conversation: its checkpoint, session knowledge, uploads and history (#774).

    Runs under the conversation's lease, so no turn can write while it deletes. Every step is
    idempotent: if one fails the response is 500 and the client can retry. The owner row stays,
    marked ``deleted``, so the ID can never be claimed again.
    """
    from cuga.backend.server.thread_lease import ThreadBusy, get_thread_lease, keep_lease

    user_id = current_user.sub if current_user else DEFAULT_USER_ID
    conversation_id = conversation_id.strip()
    conversation_db = get_conversation_db()
    try:
        status = await conversation_db.get_thread_status(conversation_id, user_id, agent_id)
    except Exception as exc:
        logger.error(f"Conversation lookup failed: {type(exc).__name__}")
        raise _conversation_unavailable() from exc

    if status is None:
        # History with no owner row predates thread ownership.
        try:
            latest = await conversation_db.get_latest_version(agent_id, conversation_id, user_id, strict=True)
        except Exception as exc:
            logger.error(f"Conversation lookup failed: {type(exc).__name__}")
            raise _conversation_unavailable() from exc
        if latest <= 0:
            raise HTTPException(status_code=404, detail="Conversation not found")
        try:
            # The caller's history proves ownership: bind it, then clean up like any owned
            # conversation, so the ID and its uploads cannot pass to another user (#774).
            await conversation_db.claim_thread(conversation_id, user_id, agent_id)
        except ThreadOwnershipError:
            # Another user also has history under this ID. Knowledge and uploads are keyed by
            # thread ID alone, so remove only the caller's own rows and retire the ID in the same
            # transaction: no one can then claim it and reach the leftover uploads (#774).
            try:
                await conversation_db.delete_thread_and_retire(agent_id, conversation_id, user_id)
            except Exception as exc:
                logger.error(f"Failed to delete shared conversation: {type(exc).__name__}")
                raise _conversation_unavailable() from exc
            return JSONResponse({"status": "success", "message": "Conversation deleted"})
        except Exception as exc:
            logger.error(f"Conversation claim failed: {type(exc).__name__}")
            raise _conversation_unavailable() from exc
    if status == "deleted":
        raise HTTPException(status_code=404, detail="Conversation not found")

    checkpoint_key = _checkpoint_thread_id(conversation_id, user_id, agent_id)
    lease = get_thread_lease()
    try:
        token = await lease.acquire(checkpoint_key)
    except ThreadBusy:
        return JSONResponse(status_code=409, content={"error": "conflict", "retry_after_ms": 2000})
    try:
        # Keep renewing during cleanup. Delete children before the parent so a failed
        # child delete leaves the parent checkpoint available for a retry.
        lost = asyncio.Event()
        async with keep_lease(lease, token, stop_event=lost):

            def still_held() -> None:
                if lost.is_set():
                    raise _LeaseLost()

            handle = getattr(request.app.state.app_state, "checkpointer_handle", None)
            if handle is not None:
                saver = handle.saver
                still_held()
                await _delete_child_checkpoints(
                    saver=saver,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                )
                for entry in ("web", "run", "a2a", "ext"):
                    still_held()
                    await saver.adelete_thread(
                        _checkpoint_thread_id(conversation_id, user_id, agent_id, entry)
                    )
            still_held()
            await _delete_session_knowledge_for_thread(request.app.state.app_state, conversation_id)
            still_held()
            await delete_thread_uploads(conversation_id)
            still_held()
            await _release_sandbox_thread(conversation_id, agent_id)
            still_held()
            if not await conversation_db.delete_thread(agent_id, conversation_id, user_id):
                raise RuntimeError("history delete failed")
            still_held()
            await conversation_db.set_thread_status(conversation_id, user_id, "deleted")
    except _LeaseLost as e:
        logger.error("Lost the conversation lease during delete; stopped before the next step")
        raise _conversation_unavailable() from e
    except Exception as e:
        logger.error(f"Failed to delete conversation: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Failed to delete conversation") from e
    logger.info(f"Deleted conversation: {conversation_id}")
    return JSONResponse({"status": "success", "message": "Conversation deleted"})


@app.get("/api/config/memory")
async def get_memory_config(current_user: Optional[UserInfo] = Depends(require_auth)):
    """Endpoint to retrieve memory configuration."""
    try:
        return JSONResponse({})
    except Exception as e:
        logger.error(f"Failed to load memory config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load memory config: {str(e)}")


@app.post("/api/config/memory")
async def save_memory_config(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to save memory configuration."""
    try:
        await request.json()
        logger.info("Memory configuration saved")
        return JSONResponse({"status": "success", "message": "Memory configuration saved"})
    except Exception as e:
        logger.error(f"Failed to save memory config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save memory config: {str(e)}")


def _policy_to_frontend_dict(policy_dict: dict) -> dict:
    """Map a Policy.model_dump() to the frontend representation."""
    frontend_policy: dict = {
        "id": policy_dict["id"],
        "name": policy_dict["name"],
        "description": policy_dict["description"],
        "policy_type": policy_dict["type"],
        "enabled": policy_dict.get("enabled", True),
        "triggers": policy_dict.get("triggers", []),
        "priority": policy_dict.get("priority", 50),
    }
    policy_type = policy_dict["type"]
    if policy_type == "intent_guard":
        frontend_policy["intent_examples"] = policy_dict.get("intent_examples", [])
        frontend_policy["response"] = policy_dict.get("response", {})
        frontend_policy["allow_override"] = policy_dict.get("allow_override", False)
    elif policy_type == "playbook":
        frontend_policy["markdown_content"] = policy_dict.get("markdown_content", "")
        frontend_policy["steps"] = policy_dict.get("steps", [])
        frontend_policy["inject_as_system_prompt"] = policy_dict.get("inject_as_system_prompt", True)
    elif policy_type == "tool_guide":
        frontend_policy["target_tools"] = policy_dict.get("target_tools", [])
        frontend_policy["target_apps"] = policy_dict.get("target_apps")
        frontend_policy["guide_content"] = policy_dict.get("guide_content", "")
        raw_guards = policy_dict.get("tool_guards") or {}
        frontend_policy["tool_guards"] = (
            {k: v.model_dump() if hasattr(v, "model_dump") else v for k, v in raw_guards.items()}
            if raw_guards
            else policy_dict.get("tool_guards")
        )
        frontend_policy["prepend"] = policy_dict.get("prepend", False)
        frontend_policy["guards_enabled"] = policy_dict.get("guards_enabled", True)
    elif policy_type == "tool_approval":
        frontend_policy["required_tools"] = policy_dict.get("required_tools", [])
        frontend_policy["required_apps"] = policy_dict.get("required_apps")
        frontend_policy["approval_message"] = policy_dict.get("approval_message")
        frontend_policy["show_code_preview"] = policy_dict.get("show_code_preview", True)
        frontend_policy["auto_approve_after"] = policy_dict.get("auto_approve_after")
    elif policy_type == "output_formatter":
        frontend_policy["format_type"] = policy_dict.get("format_type", "markdown")
        frontend_policy["format_config"] = policy_dict.get("format_config", "")
    return frontend_policy


_TOOL_GUARD_SYNC_ERROR_MESSAGES = {
    "missing_policies_section": "Configuration store is missing policies",
    "policy_not_in_config": "Policy not found in configuration store",
    "stale_config_version": "Configuration was updated concurrently; refresh and retry",
    "no_published_version": "No published configuration version available",
    "unexpected": "Failed to sync policy to configuration store",
}


_TOOL_GUARD_INACTIVE_MESSAGE = (
    "The tool guard is saved but the running agent does not enforce it yet. Publish the agent to apply it."
)


async def _activate_generated_guard(policy_id: str) -> bool:
    """Rebuild the published default runtime so it enforces a newly generated guard.

    The default runtime enforces a private policy snapshot, so a guard written to the
    shared policy store applies only after a replacement. Returns whether the running
    runtime now carries the guard; a failed sync can leave it out of the snapshot.
    """
    if getattr(app_state, "agent", None) is None:
        return False
    try:
        runtime = await _replace_default_runtime(app_state, {}, None, reread=True, force=True)
        snapshot = getattr(runtime, "_runtime_policy_snapshot", None)
        if snapshot is None:
            # No private snapshot: the runtime reads the shared store directly.
            return True
        policy = await snapshot.get_policy(policy_id)
        return bool(policy is not None and getattr(policy, "tool_guards", None))
    except Exception as exc:
        logger.warning(
            "Could not apply the generated tool guard to the running agent: {}", type(exc).__name__
        )
        return False


async def _sync_policy_to_config_store(
    *,
    policy_id: str,
    updated_policy,
    use_draft: bool,
    agent_id: str = "cuga-default",
) -> tuple[bool, str | None]:
    from cuga.backend.server.config_store import (
        load_config,
        load_draft,
        save_draft,
        update_published_config_at_version,
    )

    if use_draft:
        config = await load_draft(agent_id)
        config_version = None
    else:
        config, config_version = await load_config(None, agent_id)

    policies_section = (config or {}).get("policies")
    if not policies_section or "policies" not in policies_section:
        logger.warning("Tool guard sync skipped: config store missing policies section")
        return False, "missing_policies_section"

    policy_list = policies_section["policies"]
    policy_index = next((i for i, p in enumerate(policy_list) if p.get("id") == policy_id), None)
    if policy_index is None:
        logger.warning("Tool guard sync failed: policy %s not found in config store", policy_id)
        return False, "policy_not_in_config"

    policy_list[policy_index] = _policy_to_frontend_dict(updated_policy.model_dump())

    if use_draft:
        await save_draft(config, agent_id)
    elif config_version is not None:
        if not await update_published_config_at_version(config, agent_id, config_version):
            logger.warning(
                "Tool guard sync failed: stale config version %s for policy %s",
                config_version,
                policy_id,
            )
            return False, "stale_config_version"
    else:
        logger.warning("Tool guard sync failed: no published config version for policy %s", policy_id)
        return False, "no_published_version"

    logger.info("Synced updated policy %s to config_store (draft=%s)", policy_id, use_draft)
    return True, None


async def _resolve_policy_agent_id(requested_agent_id: Optional[str]) -> str:
    """Resolve an external policy-route agent ID to a server-owned registry value."""
    if not agent_registry.is_agent_registry_enabled():
        return "cuga-default"
    if not requested_agent_id or requested_agent_id == "cuga-default":
        return "cuga-default"

    from cuga.backend.server.config_store import list_agents_with_configs

    for row in await list_agents_with_configs():
        registered_agent_id = row["agent_id"]
        if registered_agent_id == requested_agent_id:
            return registered_agent_id

    raise HTTPException(status_code=404, detail=f"Agent '{requested_agent_id}' not found")


@app.get("/api/config/policies")
async def get_policies_config(
    request: Request,
    agent_id: Optional[str] = None,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to retrieve policies configuration. Use draft collection when X-Use-Draft header is set."""
    if not settings.policy.enabled:
        return JSONResponse({"enablePolicies": False, "policies": []})

    requested_agent_id = agent_id or request.headers.get("X-Agent-ID")
    resolved_agent_id = await _resolve_policy_agent_id(requested_agent_id)
    use_draft = str(request.headers.get("X-Use-Draft", "") or "").lower() in ("1", "true", "yes", "on")

    try:
        from cuga.backend.cuga_graph.policy.configurable import get_agent_policy_collection_name
        from cuga.backend.cuga_graph.policy.storage import PolicyStorage

        need_disconnect = False
        is_default = not resolved_agent_id or resolved_agent_id == "cuga-default"

        if use_draft and is_default:
            draft_state = getattr(request.app.state, "draft_app_state", None)
            if (
                draft_state
                and getattr(draft_state, "policy_system", None)
                and draft_state.policy_system.storage
            ):
                storage = draft_state.policy_system.storage
                logger.info("Using draft policy storage for GET")
            else:
                need_disconnect = True
                draft_collection = get_agent_policy_collection_name(resolved_agent_id, draft=True)
                storage = PolicyStorage(collection_name=draft_collection)
                await storage.initialize_async()
                logger.info(f"Created draft storage for GET (collection: {draft_collection})")
        elif not use_draft and is_default and app_state.policy_system and app_state.policy_system.storage:
            storage = app_state.policy_system.storage
            logger.info("Using existing policy system storage for GET")
        else:
            need_disconnect = True
            collection_name = get_agent_policy_collection_name(resolved_agent_id, draft=use_draft)
            storage = PolicyStorage(collection_name=collection_name)
            await storage.initialize_async()
            logger.info(f"Created storage instance for GET (collection: {collection_name})")

        # List all policies (this IS async)
        policies_objs = await storage.list_policies(enabled_only=False)

        # Convert Policy objects to frontend format
        policies = [_policy_to_frontend_dict(p.model_dump()) for p in policies_objs]

        if need_disconnect:
            await storage.disconnect()

        logger.info(f"Loaded {len(policies)} policies from storage")
        return JSONResponse({"enablePolicies": settings.policy.enabled, "policies": policies})
    except Exception as e:
        logger.error(f"Failed to load policies config: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return JSONResponse({"enablePolicies": settings.policy.enabled, "policies": []})


@app.post("/api/config/policies")
async def save_policies_config(
    request: Request,
    agent_id: Optional[str] = None,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to save policies configuration. Use draft collection when X-Use-Draft header is set."""
    if not settings.policy.enabled:
        return JSONResponse(
            {"status": "error", "message": "Policy system is disabled in settings"},
            status_code=403,
        )

    requested_agent_id = agent_id or request.headers.get("X-Agent-ID")
    resolved_agent_id = await _resolve_policy_agent_id(requested_agent_id)
    use_draft = str(request.headers.get("X-Use-Draft", "") or "").lower() in ("1", "true", "yes", "on")

    try:
        from cuga.backend.cuga_graph.policy.configurable import get_agent_policy_collection_name
        from cuga.backend.cuga_graph.policy.storage import PolicyStorage
        from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage
        from cuga.backend.storage.embedding import get_embedding_config

        data = await request.json()
        logger.info(
            f"Received policy save request with {len(data.get('policies', []))} policies for {resolved_agent_id}"
        )
        policies = data.get("policies", [])
        is_default = not resolved_agent_id or resolved_agent_id == "cuga-default"

        if use_draft and is_default:
            draft_state = getattr(request.app.state, "draft_app_state", None)
            draft_need_disconnect = False
            if (
                draft_state
                and getattr(draft_state, "policy_system", None)
                and draft_state.policy_system.storage
            ):
                storage = draft_state.policy_system.storage
                logger.info("Saving to draft policy storage")
            else:
                draft_need_disconnect = True
                draft_collection = get_agent_policy_collection_name(resolved_agent_id, draft=True)
                emb_cfg = get_embedding_config()
                storage = PolicyStorage(
                    collection_name=draft_collection,
                    embedding_provider=os.getenv("STORAGE_EMBEDDING_PROVIDER")
                    or os.getenv("POLICY_EMBEDDING_PROVIDER")
                    or emb_cfg["provider"],
                    embedding_model=os.getenv("STORAGE_EMBEDDING_MODEL")
                    or os.getenv("POLICY_EMBEDDING_MODEL")
                    or emb_cfg["model"],
                    embedding_base_url=os.getenv("STORAGE_EMBEDDING_BASE_URL")
                    or os.getenv("POLICY_EMBEDDING_BASE_URL")
                    or emb_cfg["base_url"],
                    embedding_api_key=os.getenv("STORAGE_EMBEDDING_API_KEY")
                    or os.getenv("POLICY_EMBEDDING_API_KEY")
                    or emb_cfg["api_key"],
                )
                await storage.initialize_async()
                logger.info(f"Created draft storage for POST (collection: {draft_collection})")
            await apply_policies_data_to_storage(
                storage,
                policies,
                clear_existing=True,
                filesystem_sync=getattr(draft_state, "policy_filesystem_sync", None) if draft_state else None,
            )
            if draft_need_disconnect:
                await storage.disconnect()
        elif not use_draft and is_default and app_state.policy_system and app_state.policy_system.storage:
            await apply_policies_data_to_storage(
                app_state.policy_system.storage,
                policies,
                clear_existing=True,
                filesystem_sync=app_state.policy_filesystem_sync,
            )
        else:
            collection_name = get_agent_policy_collection_name(resolved_agent_id, draft=use_draft)
            emb_cfg = get_embedding_config()
            storage = PolicyStorage(
                collection_name=collection_name,
                embedding_provider=os.getenv("STORAGE_EMBEDDING_PROVIDER")
                or os.getenv("POLICY_EMBEDDING_PROVIDER")
                or emb_cfg["provider"],
                embedding_model=os.getenv("STORAGE_EMBEDDING_MODEL")
                or os.getenv("POLICY_EMBEDDING_MODEL")
                or emb_cfg["model"],
                embedding_base_url=os.getenv("STORAGE_EMBEDDING_BASE_URL")
                or os.getenv("POLICY_EMBEDDING_BASE_URL")
                or emb_cfg["base_url"],
                embedding_api_key=os.getenv("STORAGE_EMBEDDING_API_KEY")
                or os.getenv("POLICY_EMBEDDING_API_KEY")
                or emb_cfg["api_key"],
            )
            await storage.initialize_async()
            logger.info(
                f"Created storage instance from settings (collection: {collection_name}, "
                f"embedding: {storage.embedding_provider}, dim: {storage.embedding_dim})"
            )
            await apply_policies_data_to_storage(
                storage,
                policies,
                clear_existing=True,
                filesystem_sync=None,
            )
            await storage.disconnect()
            logger.info("Storage disconnected")

        if (
            not use_draft
            and is_default
            and getattr(app_state.agent, "_runtime_policy_snapshot", None) is not None
        ):
            # Direct policy saves must reach future turns too. Persist the changed
            # config so every replica detects it, then install a fresh runtime.
            from copy import deepcopy
            from cuga.backend.server.config_store import (
                load_config,
                save_config,
                update_published_config_at_version,
            )

            config, version = await load_config(None, app_state.agent_id)
            config = config or deepcopy(app_state.agent._runtime_config)
            config["policies"] = data
            if version is None:
                version = await save_config(config, app_state.agent_id)
            elif not await update_published_config_at_version(config, app_state.agent_id, version):
                raise RuntimeError("Published configuration changed during policy save; retry")
            await _replace_default_runtime(app_state, config, version, reread=True)

        logger.info(f"Policies configuration saved: {len(policies)} policies")
        return JSONResponse({"status": "success", "message": f"Saved {len(policies)} policies successfully"})
    except Exception as e:
        return safe_error_response(e, message="Failed to save policies")


@app.post("/api/config/policies/{policy_id}/tool-guards/generate")
async def generate_tool_guard_for_policy(
    policy_id: str,
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Generate and persist ToolGuards for a saved Tool Guide policy."""
    from cuga.backend.cuga_graph.policy.models import ToolGuide

    if not settings.policy.enabled:
        return JSONResponse(
            {"status": "error", "message": "Policy system is disabled in settings"},
            status_code=403,
        )

    use_draft = str(request.headers.get("X-Use-Draft", "") or "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    state = draft_app_state if use_draft else app_state
    policy_system = getattr(state, "policy_system", None)
    runtime_agent = getattr(state, "agent", None)

    if policy_system is None or getattr(policy_system, "storage", None) is None:
        return JSONResponse(
            {"status": "error", "message": "Policy system is not initialized"},
            status_code=503,
        )

    existing_policy = await policy_system.storage.get_policy(policy_id)
    if existing_policy is None:
        return JSONResponse(
            {"status": "error", "message": f"Policy '{policy_id}' was not found"},
            status_code=404,
        )
    if not isinstance(existing_policy, ToolGuide):
        return JSONResponse(
            {"status": "error", "message": f"Policy '{policy_id}' is not a Tool Guide policy"},
            status_code=400,
        )
    if not existing_policy.enabled:
        return JSONResponse(
            {"status": "error", "message": f"Policy '{policy_id}' is disabled"},
            status_code=400,
        )
    target_tools = list(existing_policy.target_tools or [])
    if not target_tools or target_tools == ["*"] or "*" in target_tools:
        return JSONResponse(
            {"status": "error", "message": "Select specific target tools to generate a guard"},
            status_code=400,
        )
    if runtime_agent is None or getattr(runtime_agent, "tool_provider", None) is None:
        return JSONResponse(
            {"status": "error", "message": "Tool provider is not initialized"},
            status_code=503,
        )

    try:
        _model = None
        _llm_config = getattr(runtime_agent, "llm_config", None)
        if _llm_config:
            try:
                from cuga.backend.llm.models import create_llm_from_config

                _model = create_llm_from_config(_llm_config)
            except ValueError:
                logger.warning(
                    "Failed to build model from llm_config for ToolGuard generation; using default"
                )
        generation_agent = build_tool_guard_generation_agent(
            policy_system=policy_system,
            tool_provider=runtime_agent.tool_provider,
            model=_model,
        )
        result = await generate_tool_guards_for_policy(
            policy_system=policy_system,
            policy_id=policy_id,
            generation_agent=generation_agent,
        )

        updated_policy = await policy_system.storage.get_policy(policy_id)
        if updated_policy is not None:
            # Serialize ToolGuard Pydantic objects to plain dicts for JSON response
            result["tool_guards"] = (
                {
                    k: v.model_dump() if hasattr(v, "model_dump") else v
                    for k, v in updated_policy.tool_guards.items()
                }
                if updated_policy.tool_guards
                else {}
            )

        agent_id = "cuga-default"  # TODO: get from request if multi-agent support needed
        try:
            if updated_policy is None:
                result["config_synced"] = False
                result["sync_error"] = _TOOL_GUARD_SYNC_ERROR_MESSAGES["unexpected"]
            else:
                config_synced, sync_error_code = await _sync_policy_to_config_store(
                    policy_id=policy_id,
                    updated_policy=updated_policy,
                    use_draft=use_draft,
                    agent_id=agent_id,
                )
                result["config_synced"] = config_synced
                if sync_error_code:
                    result["sync_error"] = _TOOL_GUARD_SYNC_ERROR_MESSAGES.get(
                        sync_error_code,
                        _TOOL_GUARD_SYNC_ERROR_MESSAGES["unexpected"],
                    )
        except Exception as sync_exc:
            logger.warning("Failed to sync policy to config_store: %s", sync_exc)
            result["config_synced"] = False
            result["sync_error"] = _TOOL_GUARD_SYNC_ERROR_MESSAGES["unexpected"]

        if not use_draft and updated_policy is not None:
            result["guard_active"] = await _activate_generated_guard(policy_id)
            if not result["guard_active"]:
                result["guard_warning"] = _TOOL_GUARD_INACTIVE_MESSAGE

        return JSONResponse(result, status_code=200)
    except ValueError as exc:
        # The handlers just below already reply with fixed text. The details of
        # what failed validation go to the log, under the reference code that is
        # returned to the caller.
        ref = log_error_ref(exc, context="Tool guard generation rejected the policy")
        return JSONResponse(
            {
                "status": "error",
                "message": "Invalid policy for tool guard generation",
                "ref": ref,
            },
            status_code=400,
        )
    except LookupError:
        return JSONResponse({"status": "error", "message": "Policy not found"}, status_code=404)
    except TypeError:
        return JSONResponse(
            {"status": "error", "message": "Invalid policy type for tool guard generation"}, status_code=400
        )
    except Exception:
        logger.exception("Failed to generate ToolGuard for policy %s", policy_id)
        return JSONResponse({"status": "error", "message": "Internal server error"}, status_code=500)


# Runtime tools injected by Cuga Lite — split by gate so each group only
# appears when its own flag is actually enabled.
# download_file/upload_file are intentionally NOT listed (host↔sandbox plumbing).
_CUGA_LITE_SHELL_TOOLS: tuple[tuple[str, str], ...] = (
    ("run_command", "Run a shell command in the Cuga Lite workspace."),
)
_CUGA_LITE_FILESYSTEM_TOOLS: tuple[tuple[str, str], ...] = (
    ("read_file", "Read a text file from the workspace."),
    ("write_file", "Write a file in the workspace."),
    ("edit_file", "Apply exact-text edits to a workspace file."),
    ("list_files", "List files/directories in the workspace."),
    ("make_directory", "Create a directory in the workspace."),
    ("move_file", "Move or rename a workspace file/directory."),
    ("search_files", "Recursively search the workspace by glob pattern."),
    ("get_file_info", "Get metadata for a workspace file/directory."),
)


async def _runtime_tools_flags(agent_id: Optional[str], use_draft: bool) -> tuple[bool, bool]:
    """Return (shell_enabled, filesystem_enabled) from agent config or settings fallback."""
    from cuga.backend.server.config_store import _parse_agent_id, load_config, load_draft
    from cuga.backend.tools_env.registry.utils.api_utils import get_agent_id

    base = _parse_agent_id(agent_id or get_agent_id() or "cuga-default")
    try:
        if use_draft:
            cfg = await load_draft(base)
        else:
            cfg, _ = await load_config(None, base)
        if cfg:
            adv = cfg.get("advanced_features")
            if isinstance(adv, dict):
                return bool(adv.get("enable_shell_tool")), bool(adv.get("enable_filesystem_tools"))
    except Exception as e:
        logger.debug("tools/list: could not read manage config for runtime tools: {}", e)
    adv_settings = settings.advanced_features
    return (
        bool(getattr(adv_settings, "enable_shell_tool", False)),
        bool(getattr(adv_settings, "enable_filesystem_tools", False)),
    )


@app.get("/api/tools/list")
async def get_tools_list(
    request: Request,
    agent_id: Optional[str] = None,
    draft: Optional[str] = None,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to retrieve detailed list of all available tools.

    Args:
        agent_id: Optional agent ID to filter tools by agent
        draft: Optional draft mode parameter (can also use X-Use-Draft header)
    """
    try:
        # Check for draft mode from query parameter or header
        from cuga.backend.tools_env.registry.utils.api_utils import get_agent_id, get_apps, get_apis
        from cuga.backend.server.config_store import load_config, load_draft

        use_draft = False
        if draft is not None:
            use_draft = str(draft).lower() in ("1", "true", "yes", "on")
        else:
            use_draft = str(request.headers.get("X-Use-Draft", "") or "").lower() in (
                "1",
                "true",
                "yes",
                "on",
            )

        # When draft mode, use draft agent_id so registry returns draft config's tools
        effective_agent_id = agent_id
        if use_draft:
            from cuga.backend.server.config_store import _parse_agent_id

            base = _parse_agent_id(agent_id or get_agent_id() or "cuga-default")
            effective_agent_id = f"{base}--draft"

        base_agent_id = agent_id or get_agent_id() or "cuga-default"
        tool_config = await load_draft(base_agent_id) if use_draft else None
        if tool_config is None:
            tool_config, _ = await load_config(None, base_agent_id)
        allowed_apps = agent_registry.configured_tool_apps(tool_config or {})
        if ((tool_config or {}).get("agent") or {}).get("kind") == "supervisor":
            return JSONResponse({"tools": [], "apps": []})
        includes = {
            tool["name"]: tool["include"]
            for tool in (tool_config or {}).get("tools") or []
            if tool.get("name") and tool.get("include")
        }
        apps = await get_apps(agent_id=effective_agent_id)
        if allowed_apps is not None:
            apps = [app for app in apps if app.name in allowed_apps]
        tools_list = []
        apps_list = []

        for app in apps:
            try:
                apis = await get_apis(app.name, agent_id=effective_agent_id)
                if app.name in includes:
                    apis = {
                        name: definition
                        for name, definition in apis.items()
                        if name in includes[app.name] or definition.get("operation_id") in includes[app.name]
                    }
                app_type = getattr(app, "type", "api").upper()

                # Add app to apps list
                apps_list.append({"name": app.name, "type": app_type, "tool_count": len(apis)})

                # Add each tool with its app information (id = operation_id for OpenAPI, tool name for MCP)
                for tool_name, tool_def in apis.items():
                    tools_list.append(
                        {
                            "name": tool_name,
                            "id": tool_def.get("operation_id", tool_name),
                            "app": app.name,
                            "app_type": app_type,
                            "description": tool_def.get("description", ""),
                        }
                    )
            except Exception as e:
                logger.warning(f"Failed to get tools for app {app.name}: {e}")
                apps_list.append(
                    {"name": app.name, "type": getattr(app, "type", "api").upper(), "tool_count": 0}
                )

        shell_on, fs_on = await _runtime_tools_flags(agent_id, use_draft)
        existing_names = {t["name"] for t in tools_list}
        if shell_on:
            added = 0
            for tool_name, descr in _CUGA_LITE_SHELL_TOOLS:
                if tool_name not in existing_names:
                    tools_list.append(
                        {
                            "name": tool_name,
                            "id": tool_name,
                            "app": "cuga_lite_shell",
                            "app_type": "CUGA_LITE",
                            "description": descr,
                        }
                    )
                    existing_names.add(tool_name)
                    added += 1
            if added:
                apps_list.append({"name": "cuga_lite_shell", "type": "CUGA_LITE", "tool_count": added})
        if fs_on:
            added = 0
            for tool_name, descr in _CUGA_LITE_FILESYSTEM_TOOLS:
                if tool_name not in existing_names:
                    tools_list.append(
                        {
                            "name": tool_name,
                            "id": tool_name,
                            "app": "filesystem",
                            "app_type": "CUGA_LITE",
                            "description": descr,
                        }
                    )
                    existing_names.add(tool_name)
                    added += 1
            if added:
                apps_list.append({"name": "filesystem", "type": "CUGA_LITE", "tool_count": added})

        logger.info(
            f"Retrieved {len(tools_list)} tools from {len(apps_list)} apps (agent_id={agent_id}, draft={use_draft})"
        )
        return JSONResponse({"tools": tools_list, "apps": apps_list})
    except Exception as e:
        logger.error(f"Failed to get tools list: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get tools list: {str(e)}")


@app.get("/api/tools/status")
async def get_tools_status(current_user: Optional[UserInfo] = Depends(require_chat_access)):
    """Endpoint to retrieve tools connection status."""
    try:
        from cuga.backend.tools_env.registry.utils.api_utils import get_apps, get_apis

        # Get available apps and their tools
        apps = await get_apps()
        tools = []
        internal_tools_count = {}

        for app in apps:
            try:
                apis = await get_apis(app.name)
                tool_count = len(apis)

                # Create tool entry for each app
                tools.append(
                    {
                        "name": app.name,
                        "status": "connected" if tool_count > 0 else "disconnected",
                        "type": getattr(app, "type", "api").upper(),
                    }
                )

                internal_tools_count[app.name] = tool_count
            except Exception as e:
                logger.warning(f"Failed to get tools for app {app.name}: {e}")
                tools.append(
                    {
                        "name": app.name,
                        "status": "error",
                        "type": getattr(app, "type", "api").upper(),
                    }
                )
                internal_tools_count[app.name] = 0

        return JSONResponse({"tools": tools, "internalToolsCount": internal_tools_count})
    except Exception as e:
        logger.error(f"Failed to get tools status: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get tools status: {str(e)}")


@app.post("/api/config/mode")
async def save_mode_config(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Legacy endpoint retained for API compatibility. Mode switching is no longer supported."""
    try:
        data = await request.json()
        mode = data.get("mode", "balanced")
        logger.info(f"Mode change request received but disabled: {mode}")
        return JSONResponse(
            {
                "status": "success",
                "mode": mode,
                "message": "Reasoning mode switching was removed with the entry graph refactor.",
            }
        )
    except Exception as e:
        logger.error(f"Failed to save mode: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save mode: {str(e)}")


@app.get("/api/agent/state")
async def get_agent_state(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to retrieve agent state for a specific thread."""
    try:
        thread_id = request.headers.get("X-Thread-ID")
        if not thread_id:
            thread_id = request.query_params.get("thread_id")

        if not thread_id:
            raise HTTPException(
                status_code=400,
                detail="thread_id is required (provide via X-Thread-ID header or thread_id query parameter)",
            )

        user_id = _workspace_user_id(current_user)
        thread_id = _canonical_thread_id(thread_id)
        agent_id = await _assert_thread_access(thread_id, user_id, _runtime_agent_id(request), create=False)
        agent_id = agent_id or "cuga-default"
        use_draft = str(request.headers.get("X-Use-Draft", "") or "").lower() in ("1", "true", "yes", "on")
        run_agent = app_state.agent
        if agent_id != "cuga-default" or use_draft:
            resolved = await _resolve_stream_agent(request, agent_id, use_draft)
            run_agent = resolved or run_agent
        if not run_agent or not run_agent.graph:
            raise HTTPException(status_code=503, detail="Agent graph not initialized")

        try:
            state_snapshot = await run_agent.graph.aget_state(
                {"configurable": {"thread_id": _checkpoint_thread_id(thread_id, user_id, agent_id)}}
            )

            if not state_snapshot or not state_snapshot.values:
                return JSONResponse(
                    {
                        "thread_id": thread_id,
                        "state": None,
                        "variables": {},
                        "variables_count": 0,
                        "chat_messages_count": 0,
                        "message": "No state found for this thread_id",
                    }
                )

            from cuga.backend.cuga_graph.state.agent_state import AgentState

            local_state = AgentState(**state_snapshot.values)
            variables_metadata = local_state.variables_manager.get_all_variables_metadata(
                include_value=False, include_value_preview=True
            )

            return JSONResponse(
                {
                    "thread_id": thread_id,
                    "state": {
                        "input": local_state.input,
                        "url": local_state.url,
                        "current_app": local_state.current_app,
                        "messages_count": len(local_state.messages) if local_state.messages else 0,
                        "chat_messages_count": len(local_state.chat_messages)
                        if local_state.chat_messages
                        else 0,
                    },
                    "variables": variables_metadata,
                    "variables_count": len(variables_metadata),
                }
            )
        except Exception as e:
            logger.error(f"Failed to retrieve state for thread_id {thread_id}: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to retrieve state: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get agent state: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get agent state: {str(e)}")


@app.get("/api/config/subagents")
async def get_subagents_config(current_user: Optional[UserInfo] = Depends(require_auth)):
    """Endpoint to retrieve sub-agents configuration."""
    try:
        from cuga.config import settings
        import os

        # Check if supervisor is enabled
        supervisor_enabled = getattr(settings.supervisor, 'enabled', False)

        if not supervisor_enabled:
            return JSONResponse(
                {
                    "mode": "single",
                    "subAgents": [],
                    "supervisorStrategy": "adaptive",
                    "availableTools": [],
                }
            )

        # Load supervisor config if available
        supervisor_config_path = getattr(settings.supervisor, 'config_path', '')

        if not supervisor_config_path:
            return JSONResponse(
                {
                    "mode": "supervisor",
                    "subAgents": [],
                    "supervisorStrategy": "adaptive",
                    "availableTools": [],
                }
            )

        # Load YAML config
        config_path = os.path.join(os.getcwd(), supervisor_config_path)
        if not os.path.isabs(supervisor_config_path):
            config_path = os.path.join(os.getcwd(), supervisor_config_path)

        if not os.path.exists(config_path):
            logger.warning(f"Supervisor config file not found: {config_path}")
            return JSONResponse(
                {
                    "mode": "supervisor",
                    "subAgents": [],
                    "supervisorStrategy": "adaptive",
                    "availableTools": [],
                }
            )

        # Parse YAML to extract agent info
        import yaml

        with open(config_path, 'r') as f:
            config = yaml.safe_load(f)

        # Build sub-agents list for UI
        sub_agents = []
        for idx, agent_config in enumerate(config.get('agents', [])):
            agent_name = agent_config.get('name', f'agent_{idx}')
            agent_type = agent_config.get('type', 'internal')
            description = agent_config.get('description', '')
            special_instructions = agent_config.get('special_instructions', '')

            # Get apps
            apps = agent_config.get('apps', [])
            assigned_apps = []
            for app in apps:
                app_name = app if isinstance(app, str) else app.get('name', '')
                if app_name:
                    assigned_apps.append(
                        {
                            'appName': app_name,
                            'tools': [],  # Tools will be loaded dynamically by frontend
                        }
                    )

            # Get MCP servers
            mcp_servers = agent_config.get('mcp_servers', [])

            # Determine source type
            source_config = {"type": "direct"}

            if agent_config.get('a2a_protocol', {}).get('enabled'):
                source_config = {
                    "type": "a2a",
                    "url": agent_config.get('a2a_protocol', {}).get('url', ''),
                    "name": agent_name,
                }
            elif mcp_servers:
                # Use first MCP server for source config
                mcp_server = mcp_servers[0] if isinstance(mcp_servers, list) else mcp_servers
                source_config = {
                    "type": "mcp",
                    "url": mcp_server.get('url', '') if isinstance(mcp_server, dict) else '',
                    "streamType": "sse",  # Default to SSE for MCP
                }

            sub_agents.append(
                {
                    "id": agent_name,
                    "name": agent_name,
                    "role": agent_type.capitalize(),
                    "description": description or special_instructions,
                    "enabled": True,
                    "capabilities": [],
                    "tools": [],
                    "assignedApps": assigned_apps,
                    "policies": [],
                    "source": source_config,
                }
            )

        return JSONResponse(
            {
                "mode": "supervisor" if supervisor_enabled else "single",
                "subAgents": sub_agents,
                "supervisorStrategy": "adaptive",  # We removed strategy config, so default to adaptive
                "availableTools": [],
            }
        )

    except Exception as e:
        logger.error(f"Failed to load sub-agents config: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to load sub-agents config: {str(e)}")


@app.get("/api/apps")
async def get_apps_endpoint(current_user: Optional[UserInfo] = Depends(require_auth)):
    """Endpoint to retrieve available apps."""
    try:
        from cuga.backend.tools_env.registry.utils.api_utils import get_apps

        apps = await get_apps()
        apps_data = [
            {
                "name": app.name,
                "description": app.description or "",
                "url": app.url or "",
                "type": getattr(app, "type", "api"),
            }
            for app in apps
        ]
        return JSONResponse({"apps": apps_data})
    except Exception as e:
        logger.error(f"Failed to load apps: {e}")
        return JSONResponse({"apps": []})


@app.get("/api/apps/{app_name}/tools")
async def get_app_tools(
    app_name: str,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to retrieve tools for a specific app."""
    try:
        from cuga.backend.tools_env.registry.utils.api_utils import get_apis

        apis = await get_apis(app_name)
        tools_data = [
            {
                "name": tool_name,
                "description": tool_def.get("description", ""),
            }
            for tool_name, tool_def in apis.items()
        ]
        return JSONResponse({"tools": tools_data})
    except Exception as e:
        logger.error(f"Failed to load tools for app {app_name}: {e}")
        return JSONResponse({"tools": []})


@app.post("/api/config/subagents")
async def save_subagents_config(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to save sub-agents configuration."""
    try:
        await request.json()
        logger.info("Sub-agents configuration saved")
        return JSONResponse({"status": "success", "message": "Sub-agents configuration saved"})
    except Exception as e:
        logger.error(f"Failed to save sub-agents config: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save sub-agents config: {str(e)}")


@app.post("/api/config/agent-mode")
async def save_agent_mode_config(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """Endpoint to save agent mode (supervisor/single)."""
    try:
        data = await request.json()
        mode = data.get("mode", "supervisor")
        logger.info(f"Agent mode changed to: {mode}")
        return JSONResponse({"status": "success", "mode": mode})
    except Exception as e:
        logger.error(f"Failed to save agent mode: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save agent mode: {str(e)}")


@app.get("/api/agent/context")
async def get_agent_context(current_user: Optional[UserInfo] = Depends(require_auth)):
    """Return current agent id, config version, and UI flags for manage/chat."""
    return JSONResponse(
        {
            "agent_id": getattr(app_state, "agent_id", "cuga-default"),
            "config_version": getattr(app_state, "config_version", None),
            "skills_enabled": _skills_effective_enabled(),
            "workspace_filesystem_root": (
                NATIVE_WORKSPACE_ROOT
                if workspace_tree_is_native_backed()
                else SANDBOX_WORKSPACE_ROOT
                if workspace_tree_is_sandbox_backed()
                else "cuga_workspace"
            ),
            "knowledge_enabled": _knowledge_enabled_for_app_state(app_state),
            "agent_level_knowledge_enabled": _knowledge_scope_enabled_for_app_state(app_state, "agent"),
            "session_level_knowledge_enabled": _knowledge_scope_enabled_for_app_state(app_state, "session"),
            "citations_enabled": _knowledge_citations_enabled_for_app_state(app_state),
        }
    )


@app.get("/api/commands")
async def get_commands(current_user: Optional[UserInfo] = Depends(require_chat_access)):
    """Return the registry of slash commands (skills only); rebuilt per request so new SKILL.md files appear without restart."""
    try:
        from cuga.backend.slash_commands import build_slash_registry

        skill_registry = _build_slash_skill_registry()
        slash_registry = build_slash_registry(skill_registry)
        return {
            "commands": [
                {
                    "name": c.name,
                    "kind": c.kind,
                    "description": c.description,
                    "argument_hint": c.argument_hint,
                }
                for c in slash_registry.list_commands()
            ]
        }
    except Exception:
        logger.exception("Failed to build slash command registry")
        raise HTTPException(status_code=500, detail="Failed to build slash command registry")


@app.get("/api/skills")
async def get_skills(current_user: Optional[UserInfo] = Depends(require_chat_access)):
    """Return discovered agent skills with metadata from their SKILL.md frontmatter."""

    def _public_skill_source(source: str) -> str:
        p = Path(source)
        if p.name.lower() == "skill.md":
            return p.parent.name
        return p.name

    if not _skills_effective_enabled():
        return {"skills": []}
    try:
        from cuga.backend.skills import discover_skills

        cuga_folder = os.getenv("CUGA_FOLDER", settings.policy.cuga_folder)
        entries = discover_skills(cuga_folder)
        return {
            "skills": [
                {
                    "name": e.name,
                    "description": e.description,
                    "requirements": list(e.requirements),
                    "source": _public_skill_source(e.source),
                }
                for e in entries
            ]
        }
    except Exception:
        logger.exception("Failed to load skills")
        raise HTTPException(status_code=500, detail="Failed to load skills")


@app.get("/api/workspace/tree")
async def get_workspace_tree(
    request: Request,
    thread_id: Optional[str] = Query(None),
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to retrieve the workspace folder tree."""
    try:
        try:
            tid = await _require_workspace_thread_access(request, thread_id, current_user)
        except HTTPException as exc:
            if exc.status_code == 404:
                return JSONResponse({"tree": []})
            raise
        if workspace_tree_is_native_backed():
            tree = fetch_native_workspace_tree(tid)
            return JSONResponse({"tree": tree})
        if workspace_tree_is_sandbox_backed():
            if not tid:
                return JSONResponse({"tree": []})
            try:
                tree = await fetch_sandbox_workspace_tree(tid)
            except Exception as e:
                logger.warning(f"Sandbox workspace tree failed: {e}")
                tree = fetch_host_workspace_tree(tid)
                if not tree:
                    raise HTTPException(status_code=503, detail="Sandbox workspace unavailable") from e
            return JSONResponse({"tree": tree})

        tree = fetch_host_workspace_tree(tid)
        return JSONResponse({"tree": tree})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to load workspace tree: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load workspace tree: {str(e)}")


@app.get("/api/workspace/file")
async def get_workspace_file(
    request: Request,
    path: str,
    thread_id: Optional[str] = Query(None),
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Endpoint to retrieve a file's content from the workspace."""
    try:
        tid = await _require_workspace_thread_access(request, thread_id, current_user)
        if workspace_tree_is_native_backed():
            try:
                loop = asyncio.get_event_loop()
                content = await loop.run_in_executor(None, lambda: native_workspace_text_preview(tid, path))
            except ValueError:
                raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="File not found")
            except IsADirectoryError:
                raise HTTPException(status_code=400, detail="Path is not a file")
            except OSError as e:
                if "too large" in str(e).lower():
                    raise HTTPException(status_code=413, detail="File too large to preview (max 10MB)") from e
                raise HTTPException(status_code=500, detail="Failed to load file") from e
            except UnicodeDecodeError:
                raise HTTPException(status_code=415, detail="File is not a text file")
            return JSONResponse({"content": content, "path": str(path)})
        if workspace_tree_is_sandbox_backed():
            if not tid:
                raise HTTPException(status_code=400, detail="thread_id required for sandbox workspace")
            try:
                content = await sandbox_text_preview(tid, path)
            except ValueError:
                raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="File not found")
            except IsADirectoryError:
                raise HTTPException(status_code=400, detail="Path is not a file")
            except OSError as e:
                if "too large" in str(e).lower():
                    raise HTTPException(status_code=413, detail="File too large to preview (max 10MB)") from e
                raise HTTPException(status_code=500, detail="Failed to load file") from e
            except UnicodeDecodeError:
                raise HTTPException(status_code=415, detail="File is not a text file")
            return JSONResponse({"content": content, "path": str(path)})

        try:
            file_path = resolve_host_workspace_path(path, tid)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")

        if not file_path.exists():
            raise HTTPException(status_code=404, detail="File not found")

        if not file_path.is_file():
            raise HTTPException(status_code=400, detail="Path is not a file")

        # Check file size (limit to 10MB for preview)
        if file_path.stat().st_size > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File too large to preview (max 10MB)")

        # Read file content
        try:
            loop = asyncio.get_event_loop()

            def _read_file():
                with open(file_path, 'r', encoding='utf-8') as f:
                    return f.read()

            content = await loop.run_in_executor(None, _read_file)
        except UnicodeDecodeError:
            raise HTTPException(status_code=415, detail="File is not a text file")

        return JSONResponse({"content": content, "path": str(path)})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to load file: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load file: {str(e)}")


@app.post("/api/workspace/upload")
async def upload_workspace_file(
    request: Request,
    file: UploadFile = File(...),
    thread_id: Optional[str] = Query(None),
    agent_id: str = Query("cuga-default"),
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Upload a file into the thread workspace under ``/workspace/uploads/``."""
    try:
        tid = _workspace_thread_id(request, thread_id)
        if workspace_tree_is_sandbox_backed() and not tid:
            raise HTTPException(status_code=400, detail="thread_id required for sandbox workspace")
        if not tid:
            raise HTTPException(status_code=400, detail="thread_id required for workspace upload")

        user_id = _workspace_user_id(current_user)
        # Conversations are created by POST /api/conversations; an upload never reserves an ID.
        if await _assert_thread_access(tid, user_id, create=False) is None:
            raise HTTPException(status_code=404, detail="Conversation not found")

        try:
            sanitize_upload_filename(file.filename or "upload.json")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large (max {MAX_UPLOAD_BYTES} bytes)",
                    )
            except ValueError:
                pass

        total = 0
        with tempfile.NamedTemporaryFile() as tmp:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large (max {MAX_UPLOAD_BYTES} bytes)",
                    )
                tmp.write(chunk)
            tmp.flush()
            tmp.seek(0)
            content = tmp.read()

        try:
            validate_upload_content(content, file.filename or "upload.json")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        try:
            result = await upload_workspace_bytes(tid, file.filename or "upload.json", content)
        except ValueError as e:
            msg = str(e)
            if "too large" in msg.lower():
                raise HTTPException(status_code=413, detail=msg) from e
            raise HTTPException(status_code=400, detail=msg) from e

        logger.info(f"Workspace upload: {result['path']} ({result['size_bytes']} bytes) thread={tid}")
        return JSONResponse({"status": "success", **result})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to upload workspace file: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to upload file: {str(e)}")


@app.get("/api/workspace/download")
async def download_workspace_file(
    request: Request,
    path: str,
    thread_id: Optional[str] = Query(None),
    current_user: Optional[UserInfo] = Depends(require_chat_access),
):
    """Download a file from the workspace."""
    try:
        tid = await _require_workspace_thread_access(request, thread_id, current_user)
        if workspace_tree_is_native_backed():
            try:
                loop = asyncio.get_event_loop()

                def _read_native():
                    return read_native_workspace_bytes(tid, path)

                data, dl_name = await loop.run_in_executor(None, _read_native)
            except ValueError:
                raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")
            except IsADirectoryError:
                raise HTTPException(status_code=400, detail="Path is not a file")
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail="File not found") from None
            except Exception as e:
                logger.debug(f"Native workspace download failed: {e}")
                raise HTTPException(status_code=500, detail="Failed to download file") from e
            return Response(
                content=data,
                media_type="application/octet-stream",
                headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
            )
        if workspace_tree_is_sandbox_backed():
            if not tid:
                raise HTTPException(status_code=400, detail="thread_id required for sandbox workspace")
            try:
                data, dl_name = await read_sandbox_workspace_bytes(tid, path)
            except ValueError:
                raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")
            except IsADirectoryError:
                raise HTTPException(status_code=400, detail="Path is not a file")
            except Exception as e:
                if "not found" in str(e).lower() or "no such file" in str(e).lower():
                    raise HTTPException(status_code=404, detail="File not found") from e
                logger.debug(f"Sandbox workspace download failed: {e}")
                raise HTTPException(status_code=500, detail="Failed to download file") from e
            return Response(
                content=data,
                media_type="application/octet-stream",
                headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
            )

        try:
            file_path = resolve_host_workspace_path(path, tid)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")

        if not file_path.exists():
            raise HTTPException(status_code=404, detail="File not found")

        if not file_path.is_file():
            raise HTTPException(status_code=400, detail="Path is not a file")

        return FileResponse(
            path=str(file_path), filename=file_path.name, media_type='application/octet-stream'
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to download file: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to download file: {str(e)}")


# DISABLED: Delete endpoint commented out for security
# @app.delete("/api/workspace/file")
# async def delete_workspace_file(path: str):
#     """Endpoint to delete a file from the workspace."""
#     try:
#         file_path = Path(path)
#
#         # Security check: ensure the path is within cuga_workspace
#         try:
#             file_path = file_path.resolve()
#             workspace_path = (Path(os.getcwd()) / "cuga_workspace").resolve()
#             file_path.relative_to(workspace_path)
#         except (ValueError, RuntimeError):
#             raise HTTPException(status_code=403, detail="Access denied: Path outside workspace")
#
#         if not file_path.exists():
#             raise HTTPException(status_code=404, detail="File not found")
#
#         if not file_path.is_file():
#             raise HTTPException(status_code=400, detail="Path is not a file")
#
#         # Delete the file
#         file_path.unlink()
#
#         logger.info(f"File deleted successfully: {path}")
#         return JSONResponse({"status": "success", "message": "File deleted successfully"})
#     except HTTPException:
#         raise
#     except Exception as e:
#         logger.error(f"Failed to delete file: {e}")
#         raise HTTPException(status_code=500, detail=f"Failed to delete file: {str(e)}")


# DISABLED: Upload endpoint commented out for security
# @app.post("/api/workspace/upload")
# async def upload_workspace_file(file: UploadFile = File(...)):
#     """Endpoint to upload a file to the workspace."""
#     try:
#         # Create workspace directory if it doesn't exist
#         workspace_path = Path(os.getcwd()) / "cuga_workspace"
#         workspace_path.mkdir(exist_ok=True)
#
#         # Sanitize filename and prevent directory traversal
#         safe_filename = Path(file.filename).name
#         if not safe_filename:
#             raise HTTPException(status_code=400, detail="Invalid filename")
#
#         # Prevent overwriting critical files
#         if safe_filename.startswith('.'):
#             raise HTTPException(status_code=400, detail="Hidden files not allowed")
#
#         file_path = workspace_path / safe_filename
#
#         # Check file size (limit to 50MB)
#         file_size = 0
#         content = await file.read()
#         file_size = len(content)
#
#         if file_size > 50 * 1024 * 1024:  # 50MB limit
#             raise HTTPException(status_code=413, detail="File too large (max 50MB)")
#
#         # Write file
#         with open(file_path, 'wb') as f:
#             f.write(content)
#
#         logger.info(f"File uploaded successfully: {safe_filename} ({file_size} bytes)")
#         return JSONResponse(
#             {
#                 "status": "success",
#                 "message": "File uploaded successfully",
#                 "filename": safe_filename,
#                 "path": str(file_path.relative_to(Path("."))),
#                 "size": file_size,
#             }
#         )
#     except HTTPException:
#         raise
#     except Exception as e:
#         logger.error(f"Failed to upload file: {e}")
#         raise HTTPException(status_code=500, detail=f"Failed to upload file: {str(e)}")


@app.post("/sandbox/tools/call", tags=["Sandbox"])
async def sandbox_tool_call(request: Request):
    """Run a tool on behalf of code executing in the execd sandbox.

    No user auth: the caller is the sandbox, which holds no user credentials.
    The request carries the HMAC token of the code block it belongs to, and is
    answered only while that block runs, only with the callables of that block.
    With no block running (the sandbox off, or nothing in flight) the route does
    not exist, so a server without the sandbox exposes nothing here.
    """
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import tool_callback

    if not tool_callback.has_blocks():
        raise HTTPException(status_code=404, detail="Not Found")
    # Arguments are bounded like results, plus room for the envelope. Counted while
    # reading: Content-Length is the caller's word, and chunked bodies have none.
    limit = tool_callback.MAX_RESULT_BYTES + 64 * 1024
    too_large = JSONResponse(
        status_code=413,
        content={"ok": False, "error": {"type": "ValueError", "message": f"request over {limit} bytes"}},
    )
    try:
        if int(request.headers.get("content-length") or 0) > limit:
            return too_large
    except ValueError:
        pass
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            return too_large
    try:
        body = json.loads(raw)
    except Exception:
        return JSONResponse(
            status_code=400, content={"ok": False, "error": {"type": "ValueError", "message": "invalid JSON"}}
        )
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": {"type": "ValueError", "message": "expected an object"}},
        )
    status, payload = await tool_callback.handle_call(body)
    return JSONResponse(status_code=status, content=payload)


@app.post("/functions/call", tags=["Registry Proxy"])
async def proxy_function_call(
    request: Request,
    current_user: Optional[UserInfo] = Depends(require_auth),
):
    """
    Proxy endpoint that forwards function call requests to the registry server.
    Exposes the registry's /functions/call endpoint through the main HuggingFace Space URL.
    """
    try:
        from cuga.backend.tools_env.registry.utils.api_utils import get_registry_base_url

        registry_url = f"{get_registry_base_url()}/functions/call"

        body = await request.body()
        headers = dict(request.headers)

        host = headers.get('host')

        headers.pop('host', None)
        logger.info(f"Function call request host: {host}")

        # A client must not choose the personal key that goes to an upstream server.
        from cuga.backend.secrets import personal_keys

        headers, body = personal_keys.strip_client_personal_key(headers, body)

        trajectory_path = request.query_params.get('trajectory_path')
        params = {}
        if trajectory_path:
            params['trajectory_path'] = trajectory_path

        async with httpx.AsyncClient(timeout=600.0) as client:
            response = await client.post(registry_url, content=body, headers=headers, params=params)

            response_headers = dict(response.headers)
            response_headers.pop('content-length', None)
            response_headers.pop('transfer-encoding', None)

            return JSONResponse(
                content=response.json()
                if response.headers.get('content-type', '').startswith('application/json')
                else response.text,
                status_code=response.status_code,
                headers=response_headers,
            )
    except httpx.RequestError as e:
        logger.error(f"Error connecting to registry server: {e}")
        raise HTTPException(status_code=503, detail=f"Registry service unavailable: {str(e)}")
    except Exception as e:
        logger.error(f"Error proxying function call: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to proxy function call: {str(e)}")


def validate_input_length(text: str) -> None:
    """Validate that input text doesn't exceed the maximum allowed length.

    Args:
        text: The input text to validate

    Raises:
        HTTPException: If text exceeds max_input_length
    """
    max_length = settings.advanced_features.max_input_length
    if len(text) > max_length:
        raise HTTPException(
            status_code=413,
            detail=f"Input text is too long. Maximum allowed length is {max_length} characters, "
            f"but received {len(text)} characters. Please reduce the input size.",
        )


async def get_query(request: Request) -> Union[str, ActionResponse]:
    """Parses the incoming request to extract the user query or action."""
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse

    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Request body was not valid JSON.")

    if (
        isinstance(data, dict)
        and "query" in data
        and isinstance(data["query"], str)
        and "messages" not in data
    ):
        query_text = data["query"]
        if not query_text.strip():
            raise HTTPException(status_code=422, detail="`query` may not be empty.")
        validate_input_length(query_text)
        return query_text
    elif isinstance(data, dict) and "action_id" in data:
        try:
            return ActionResponse(**data)
        except ValidationError as e:
            raise HTTPException(status_code=422, detail=f"Invalid ActionResponse JSON: {e.errors()}")
    else:
        try:
            chat_obj = ChatRequest.model_validate(data)
            query_text = ""
            for mes in reversed(chat_obj.messages):
                if mes['role'] == 'user':
                    query_text = mes['content']
                    break
            if not query_text.strip():
                raise HTTPException(status_code=422, detail="No user message found or content is empty.")
            validate_input_length(query_text)
            return query_text
        except ValidationError as e:
            raise HTTPException(status_code=422, detail=f"Invalid ChatRequest JSON: {e.errors()}")


async def get_attachment_snapshot(request: Request) -> Optional[List[Dict[str, Any]]]:
    """Extract optional per-message attachment metadata from the request body."""
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Request body was not valid JSON.")

    if not isinstance(data, dict):
        return None

    raw_attachments = data.get("attachments")
    if raw_attachments is None:
        return None
    if not isinstance(raw_attachments, list):
        raise HTTPException(status_code=422, detail="`attachments` must be an array when provided.")

    try:
        return [AttachmentSnapshotItem.model_validate(item).model_dump() for item in raw_attachments]
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=f"Invalid attachment metadata: {e.errors()}")


@app.get("/flows/{full_path:path}")
async def serve_flows(full_path: str, request: Request):
    """Serves files from the flows directory."""
    static_root = Path(app_state.STATIC_DIR_FLOWS)
    try:
        file_path = assert_resolved_path_under(Path(os.path.join(static_root, full_path)), static_root)
    except ValueError:
        raise HTTPException(status_code=404, detail="Flow file not found.")
    if file_path.is_file():
        return FileResponse(str(file_path))
    raise HTTPException(status_code=404, detail="Flow file not found.")


@app.get("/{full_path:path}")
async def serve_react(full_path: str, request: Request):
    """Serves the main React application and its static files."""
    if not app_state.STATIC_DIR_HTML:
        raise HTTPException(status_code=500, detail="Frontend build directory not found.")

    static_root = Path(app_state.STATIC_DIR_HTML)
    lookup_path = full_path[7:] if full_path.startswith("manage/") else full_path
    try:
        file_path = assert_resolved_path_under(Path(os.path.join(static_root, lookup_path)), static_root)
    except ValueError:
        # Resolved outside the static directory: refuse rather than falling through to
        # the index.html SPA route, so the request gets one unambiguous answer.
        raise HTTPException(status_code=404, detail="Frontend files not found.")
    # The page itself is asked for again every time: a browser keeps a page that says nothing about it for a
    # while of its own reckoning, and would go on running the build before the last. Its scripts are named
    # by their content, so a new build has new names and they may be kept.
    fresh = {"Cache-Control": "no-cache"}
    if file_path.is_file():
        return FileResponse(str(file_path), headers=fresh if file_path.name == "index.html" else None)

    index_path = os.path.join(app_state.STATIC_DIR_HTML, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path, headers=fresh)

    raise HTTPException(status_code=404, detail="Frontend files not found. Did you run the build process?")

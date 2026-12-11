"""``POST /run`` and ``GET /run/agents`` — CUGA's machine seam, plus the supervisor roster.

Extracted from ``server/main.py`` rather than grown inside it, following the same shape as
``a2a.runner.build_a2a_router_for_settings``: this module owns the routes and their state, and
``main.py`` keeps one ``include_router`` call.

``/run`` is the non-streaming form of ``/stream``: one request, one JSON answer.

**Without a roster** it drives the SAME ``event_stream`` generator in-process, so knowledge,
history, citations, policies and HITL behave identically — only the output adapter differs.

**With a roster loaded it is NOT the same graph**, and the difference is worth stating plainly
rather than discovering:

  * it calls ``supervisor.invoke``, which does not take attachments, a resume payload, or HITL —
    those are silently absent, not deferred;
  * ``?agent=`` is ADVISORY. There is no public API on ``CugaSupervisor`` to invoke a named
    sub-agent, so the name is expressed as an instruction in the prompt and the model is free to
    ignore it. A webhook pinned to a specialist may be answered by a different one.

Routing to a named sub-agent properly needs a real API on the supervisor; until that exists, do not
read ``?agent=`` as a guarantee.

``event_stream`` and the default user id are INJECTED by :func:`build_run_router` rather than
imported from ``main``, which would be a cycle (``main`` imports this module to mount it).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger

from cuga.config import settings
from cuga.backend.server import events_bridge

router = APIRouter()

# Filled in by build_run_router(). Module-level rather than closed over so the handlers below stay
# readable at the top level instead of nested inside a 400-line factory.
_EVENT_STREAM = None
_DEFAULT_USER_ID = "default_user"
_ASSERT_THREAD_ACCESS = None


def _default_runtime_agent_id():
    return "cuga-default"


_RUNTIME_AGENT_ID = _default_runtime_agent_id


def run_api_enabled() -> bool:
    """Should ``/run`` and ``/run/agents`` be mounted at all?

    Mirrors A2A's ``if settings.a2a.enabled``. These routes execute an agent and require a shared
    secret, so with nothing configured every call 401s — mounting them then only advertises an
    endpoint nobody can use. Vanilla CUGA therefore gets a 404 and no extra surface.

    Requires ``CUGA_EVENTS_ENABLED`` — the master switch — AND one of:
      * ``CUGA_RUN_TOKEN`` / ``GATEWAY_TOKEN`` — a deployment that means to use the machine seam
      * ``CUGA_SUPERVISOR_ROSTER``            — this server is a preloaded supervisor
      * ``CUGA_RUN_ALLOW_UNAUTHENTICATED``    — the explicit development opt-out

    The switch is checked FIRST and on purpose. These used to be sufficient on their own, so a
    GATEWAY_TOKEN set for any other reason silently mounted an endpoint that executes an agent.
    Opting into eventing is now a decision someone made, not a side effect.
    """
    if not events_bridge.events_enabled():
        return False
    return bool(_run_token() or _supervisor_roster_path() or _run_dev_unauthenticated())


def build_run_router(
    *, event_stream, default_user_id: str, assert_thread_access=None, runtime_agent_id=None
) -> APIRouter:
    """Wire the dependencies and hand back the router for ``app.include_router``."""
    global _EVENT_STREAM, _DEFAULT_USER_ID, _ASSERT_THREAD_ACCESS, _RUNTIME_AGENT_ID
    _EVENT_STREAM = event_stream
    _DEFAULT_USER_ID = default_user_id
    _ASSERT_THREAD_ACCESS = assert_thread_access
    _RUNTIME_AGENT_ID = runtime_agent_id or _default_runtime_agent_id
    warn_if_run_is_unauthenticated()
    return router


# ── /run — the non-streaming form of /stream ───────────────────────────────────────────────────
# WHY: /stream is built for the web UI — it holds a connection open and emits every intermediate
# step as SSE. A service-to-service caller (the eventing layer, when it runs out-of-process) wants
# the opposite: one request, one JSON answer.
#
# NO ROSTER: it drives the SAME ``event_stream`` generator /stream does — an in-process call, NOT an
# HTTP call to /stream — so knowledge/attachments, conversation history, citations, policies and
# HITL all behave identically by construction. Only the OUTPUT adapter differs: intermediate frames
# are dropped, the terminal Answer is returned as the response body.
#
# WITH A ROSTER it is a DIFFERENT path: supervisor.invoke, which takes no attachments, no resume and
# no HITL, and where ?agent= is advisory (see the note in run_sync). Same endpoint, different
# guarantees — worth knowing before treating the two as interchangeable.
_RUN_ANSWER_NAMES = {"Answer", "final_answer"}
_RUN_ERROR_NAMES = {"Error", "error", "Stopped"}


# ── CUGA preloaded as a supervisor ─────────────────────────────────────────────────────────────
# CUGA_SUPERVISOR_ROSTER=<path to supervisor_agents.yaml> starts this server AS the supervisor:
# /run builds a CugaSupervisor from the roster once and every call routes through it, so the
# sub-agents are a CUGA-side concern — which is where they belong.
#
# WHY: the roster used to be loaded only by the events layer's SupervisorRuntime. That is fine when
# events and CUGA share a process, but once the worker moves across an HTTP hop the executing side
# is vanilla CUGA — no events layer, no runtime, no roster — so every call ran as CUGA's lone
# default agent. Callers do not (and should not) pass an agent: they address the supervisor, and it
# routes internally. One agent in the file or twenty-seven, the caller is unchanged.
_supervisor_cache: Dict[str, Any] = {}
_supervisor_cache_lock = asyncio.Lock()
_supervisor_build_lock = asyncio.Lock()
_supervisor_active_users: Dict[int, int] = {}
_supervisor_retired: Dict[int, Any] = {}
_supervisor_close_tasks: set[asyncio.Task[None]] = set()
_supervisor_shutting_down = False
_supervisor_cache_generation = 0
_STALE_SUPERVISOR_BUILD = object()
_supervisor_drained = asyncio.Event()
_supervisor_drained.set()
# name → description for the loaded roster, kept beside the supervisor so /run/agents can answer
# "what is loaded here?" without reaching into CugaSupervisor's privates.
_supervisor_roster: Dict[str, List[Dict[str, str]]] = {}


async def close_graph_owners(*owners: Any) -> None:
    """Attempt every distinct lifecycle-owner close, then propagate the first failure."""
    unique_owners = list({id(owner): owner for owner in owners if owner is not None}.values())
    results = await asyncio.gather(
        *(owner.aclose() for owner in unique_owners if getattr(owner, "aclose", None) is not None),
        return_exceptions=True,
    )
    failure = next((result for result in results if isinstance(result, BaseException)), None)
    if failure is not None:
        raise failure


def _schedule_supervisor_close(*owners: Any) -> asyncio.Task[None] | None:
    """Detach external closure from cache-state commits while retaining shutdown ownership."""
    unique = list({id(owner): owner for owner in owners if owner is not None}.values())
    if not unique:
        return None

    async def _close_and_log() -> None:
        try:
            await close_graph_owners(*unique)
        except Exception:
            logger.exception("supervisor close failed (non-fatal)")

    task = asyncio.create_task(_close_and_log())
    _supervisor_close_tasks.add(task)
    task.add_done_callback(_supervisor_close_tasks.discard)
    return task


async def _close_cancellation_safe(*owners: Any) -> None:
    """Finish closing unpublished resources even when their constructing caller is cancelled."""
    task = _schedule_supervisor_close(*owners)
    if task is None:
        return
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise


async def close_cached_supervisors() -> None:
    """Stop new leases, then close owners only after every active request releases."""
    global _supervisor_shutting_down
    async with _supervisor_cache_lock:
        _supervisor_shutting_down = True
        immediate = []
        for supervisor in {id(owner): owner for owner in _supervisor_cache.values()}.values():
            owner_id = id(supervisor)
            if _supervisor_active_users.get(owner_id, 0):
                _supervisor_retired[owner_id] = supervisor
            else:
                immediate.append(supervisor)
        _supervisor_cache.clear()
        _supervisor_roster.clear()
        if _supervisor_active_users:
            _supervisor_drained.clear()
        else:
            _supervisor_drained.set()
        close_tasks = list(_supervisor_close_tasks)
    close_task = _schedule_supervisor_close(*immediate)
    if close_task is not None:
        close_tasks.append(close_task)
    try:
        await asyncio.shield(_supervisor_drained.wait())
    except asyncio.CancelledError:
        await asyncio.shield(_supervisor_drained.wait())
        raise
    close_tasks.extend(_supervisor_close_tasks)
    if close_tasks:
        waiter = asyncio.gather(*set(close_tasks), return_exceptions=True)
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            await asyncio.shield(waiter)
            raise


def _supervisor_roster_path() -> str:
    return (os.environ.get("CUGA_SUPERVISOR_ROSTER", "") or "").split(" #", 1)[0].strip()


async def _roster_details(sub_refs: List[str]) -> Dict[str, Dict[str, Any]]:
    """name → {description, mcp_servers}, read from each sub-agent's STORED config.

    build_agents_from_stored_subagents builds CugaAgent instances and does NOT carry the
    descriptive fields onto them, so the objects can't be asked. Those fields matter: they are how
    the events layer's concierge decides which specialist a message belongs to, and a blank one
    makes a sub-agent effectively unroutable.

    Reading the store rather than the roster YAML is what lets a sub-agent added through the
    Manage UI appear here alongside the seeded ones — /run/agents describes what is actually
    loaded, not what some file said at build time.
    """
    from cuga.backend.server.config_store import load_config

    out: Dict[str, Dict[str, Any]] = {}
    for ref in sub_refs:
        try:
            cfg, _ = await load_config(None, ref)
        except Exception as e:  # noqa: BLE001 — a nicety; never fail the load for it
            logger.warning(f"could not read stored config for sub-agent {ref!r}: {e}")
            continue
        if not cfg:
            continue
        meta = cfg.get("agent") or {}
        out[ref] = {
            "description": str(cfg.get("special_instructions") or meta.get("description") or "").strip(),
            "mcp_servers": [
                t["name"] for t in (cfg.get("tools") or []) if isinstance(t, dict) and t.get("name")
            ],
        }
    return out


def _cache_version(cache_key: str) -> int:
    try:
        return int(cache_key.rsplit("@", 1)[1])
    except (IndexError, ValueError):
        return -1


async def invalidate_cached_supervisor() -> None:
    """Retire a changed roster while preserving owners leased by active runs."""
    global _supervisor_cache_generation
    immediate = []
    async with _supervisor_cache_lock:
        _supervisor_cache_generation += 1
        for owner in {id(owner): owner for owner in _supervisor_cache.values()}.values():
            if _supervisor_active_users.get(id(owner), 0):
                _supervisor_retired[id(owner)] = owner
            else:
                immediate.append(owner)
        _supervisor_cache.clear()
        _supervisor_roster.clear()
        task = _schedule_supervisor_close(*immediate)
    if task is not None:
        await asyncio.shield(task)


async def _get_supervisor(*, retain: bool = False):
    while True:
        result = await _get_supervisor_once(retain=retain)
        if result is not _STALE_SUPERVISOR_BUILD:
            return result


async def _get_supervisor_once(*, retain: bool = False):
    """Return the latest stored supervisor with monotonic, cancellation-safe publication."""
    from cuga.backend.server.config_store import load_config
    from cuga.supervisor_utils.roster_seed import SUPERVISOR_AGENT_ID

    async with _supervisor_cache_lock:
        generation = _supervisor_cache_generation
    sup_cfg, version = await load_config(None, SUPERVISOR_AGENT_ID)
    if not sup_cfg or (sup_cfg.get("agent") or {}).get("kind") != "supervisor":
        return None
    cache_key = f"{SUPERVISOR_AGENT_ID}@{version}"
    requested_version = _cache_version(cache_key)

    async with _supervisor_cache_lock:
        if _supervisor_shutting_down:
            return None
        if generation != _supervisor_cache_generation:
            return _STALE_SUPERVISOR_BUILD
        current_key = next(iter(_supervisor_cache), None)
        if current_key == cache_key or (
            current_key is not None and _cache_version(current_key) > requested_version
        ):
            supervisor = _supervisor_cache[current_key]
            if retain:
                owner_id = id(supervisor)
                _supervisor_active_users[owner_id] = _supervisor_active_users.get(owner_id, 0) + 1
            return supervisor

    async with _supervisor_build_lock:
        async with _supervisor_cache_lock:
            if _supervisor_shutting_down:
                return None
            if generation != _supervisor_cache_generation:
                return _STALE_SUPERVISOR_BUILD
            current_key = next(iter(_supervisor_cache), None)
            if current_key == cache_key or (
                current_key is not None and _cache_version(current_key) > requested_version
            ):
                published = _supervisor_cache[current_key]
                if retain:
                    owner_id = id(published)
                    _supervisor_active_users[owner_id] = _supervisor_active_users.get(owner_id, 0) + 1
                return published

        from cuga.sdk import CugaSupervisor
        from cuga.supervisor_utils.supervisor_config import build_agents_from_stored_subagents

        sub_specs = (sup_cfg.get("supervisor") or {}).get("subAgents") or []
        supervisor = None
        try:
            agents = await build_agents_from_stored_subagents(sub_specs, auto_load_policies=False)
            from cuga.backend.server.agent_registry import agent_special_instructions
            from cuga.backend.llm.models import create_llm_from_config

            llm_config = sup_cfg.get("llm") or {}
            model = create_llm_from_config(llm_config) if llm_config.get("model") else None
            supervisor = CugaSupervisor(
                agents=agents,
                special_instructions=agent_special_instructions(sup_cfg),
                model=model,
                name=SUPERVISOR_AGENT_ID,
                interactive=False,
            )
            details = await _roster_details([s.get("ref") for s in sub_specs if s.get("ref")])
        except BaseException:
            if supervisor is not None:
                await _close_cancellation_safe(supervisor)
            raise

        roster = [
            {"name": name, **details.get(name, {"description": "", "mcp_servers": []})}
            for name in (agents or {})
        ]
        supervisor._cuga_roster = roster
        unpublished = None
        immediately_close = []
        leased = False
        async with _supervisor_cache_lock:
            current_key = next(iter(_supervisor_cache), None)
            if generation != _supervisor_cache_generation:
                published = _STALE_SUPERVISOR_BUILD
                unpublished = supervisor
            elif _supervisor_shutting_down:
                published = None
                unpublished = supervisor
            elif current_key == cache_key or (
                current_key is not None and _cache_version(current_key) >= requested_version
            ):
                published = _supervisor_cache[current_key]
                unpublished = supervisor
            else:
                stale_supervisors = list({id(owner): owner for owner in _supervisor_cache.values()}.values())
                _supervisor_cache.clear()
                _supervisor_cache[cache_key] = supervisor
                _supervisor_roster.clear()
                _supervisor_roster[cache_key] = roster
                _supervisor_roster["__current__"] = roster
                published = supervisor
                for stale_supervisor in stale_supervisors:
                    owner_id = id(stale_supervisor)
                    if _supervisor_active_users.get(owner_id, 0):
                        _supervisor_retired[owner_id] = stale_supervisor
                    else:
                        immediately_close.append(stale_supervisor)
            if retain and published is not None and published is not _STALE_SUPERVISOR_BUILD:
                owner_id = id(published)
                _supervisor_active_users[owner_id] = _supervisor_active_users.get(owner_id, 0) + 1
                leased = True

        try:
            retirement_task = _schedule_supervisor_close(*immediately_close)
            if retirement_task is not None:
                await asyncio.shield(retirement_task)
            if unpublished is not None:
                await _close_cancellation_safe(unpublished)
        except BaseException:
            if leased:
                release_task = asyncio.create_task(_release_supervisor(published))
                try:
                    await asyncio.shield(release_task)
                except asyncio.CancelledError:
                    await asyncio.shield(release_task)
            raise
        if published is supervisor:
            logger.info(
                f"CUGA is running AS a supervisor: {len(agents)} sub-agent(s) from the config store (v{version})"
            )
        return published


async def _release_supervisor(supervisor: Any) -> None:
    """Release one lease and register retired closure before signalling shutdown drain."""
    close_task = None
    async with _supervisor_cache_lock:
        owner_id = id(supervisor)
        users = _supervisor_active_users.get(owner_id, 0)
        if users <= 1:
            _supervisor_active_users.pop(owner_id, None)
            close_owner = _supervisor_retired.pop(owner_id, None)
            close_task = _schedule_supervisor_close(close_owner)
        else:
            _supervisor_active_users[owner_id] = users - 1
        if not _supervisor_active_users:
            _supervisor_drained.set()
    if close_task is not None:
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            await asyncio.shield(close_task)
            raise


def _run_token() -> str:
    """Shared secret for the machine seam. CUGA_RUN_TOKEN wins; GATEWAY_TOKEN is the events
    layer's own token, reused so a split deployment configures ONE secret."""
    return (os.environ.get("CUGA_RUN_TOKEN") or os.environ.get("GATEWAY_TOKEN") or "").strip()


RUN_DEV_UNAUTH_ENV = "CUGA_RUN_ALLOW_UNAUTHENTICATED"


def _run_dev_unauthenticated() -> bool:
    """Is the explicit development opt-out set? Read live so a test can toggle it."""
    return (os.environ.get(RUN_DEV_UNAUTH_ENV, "") or "").split(" #", 1)[0].strip().lower() in (
        "1",
        "true",
        "yes",
    )


def warn_if_run_is_unauthenticated() -> None:
    """Say it out loud at boot. An unauthenticated exec endpoint should never be a quiet default."""
    if not _run_token() and _run_dev_unauthenticated():
        logger.warning(
            "{}=1 — POST /run and /run/agents are UNAUTHENTICATED. Anyone who can reach this port "
            "can execute the agent. Development only; set CUGA_RUN_TOKEN before exposing this server.",
            RUN_DEV_UNAUTH_ENV,
        )


async def _jwt_denial(request: Request) -> Optional[JSONResponse]:
    """``None`` when the caller is an authenticated user allowed to chat; a response otherwise.

    Calls the SAME dependency ``/stream`` uses and nothing else, so the two cannot drift: whether
    authentication is on, which roles count, and the wording of the 403 all stay in one place. The
    knowledge layer resolves identity the same way (``knowledge/auth.py``) — check, call, and treat
    both an exception and a ``None`` user as a denial.

    A ``None`` user is the case worth stating. ``require_chat_access`` returns it when
    authentication is DISABLED, meaning "nobody is logged in and that is fine here" — which is not
    permission to execute an agent. Reading it as success would restore the exact hole this gate was
    written to close, so it is a denial and the caller falls back to the shared secret. That also
    makes a separate ``_auth_enabled()`` probe unnecessary: the dependency already answers it, so
    this reaches for no private helper.
    """
    from cuga.backend.server.auth.dependencies import require_chat_access

    try:
        user = await require_chat_access(request)
    except HTTPException as e:
        # FIXED TEXT, not `e.detail` (#681): the detail is composed upstream and can carry
        # configuration — the role names a deployment expects, for instance — which is not something
        # to hand an unauthenticated caller. The status code is what the caller needs to act on: 403
        # means "you are known but not permitted", so do not go looking for a token. The specifics
        # go to the log.
        logger.info("/run: authentication rejected the caller ({}): {}", e.status_code, e.detail)
        message = "not authorised to run agents" if e.status_code == 403 else "authentication required"
        return JSONResponse({"ok": False, "status": "error", "error": message}, e.status_code)
    except Exception:  # noqa: BLE001 — a broken auth backend must not read as "authorised"
        logger.exception("/run: the authentication check failed")
        return JSONResponse({"ok": False, "status": "error", "error": "authentication failed"}, 401)
    if user is None:
        return JSONResponse({"ok": False, "status": "error", "error": "authentication required"}, 401)
    return None


async def _run_auth_failure(request: Request) -> Optional[JSONResponse]:
    """Guard the machine seam. Returns the 401 to send, or None to proceed.

    ``/run`` and ``/run/agents`` EXECUTE an agent. The gate used to read
    ``if token and request.headers.get(...) != token`` — so with no token configured, which is
    vanilla CUGA (neither ``CUGA_RUN_TOKEN`` nor ``GATEWAY_TOKEN`` is set by default), the condition
    was false and the check evaporated entirely. Anyone who could reach the port could run the
    agent, including while CUGA authentication was enabled and ``/stream`` was login-gated behind
    ``require_chat_access``. An always-mounted endpoint must not be the one unlocked door.

    So it FAILS CLOSED: a caller must present ONE of two credentials, and the single way out is an
    explicit development flag, deliberately verbose and logged at startup.

    TWO CREDENTIALS, because this endpoint has two kinds of caller:

      * a SERVICE — the eventing layer, a scheduled tick, a webhook. It holds a shared secret, not
        a login session, so it sends ``X-Gateway-Token``.
      * a PERSON or the UI — a browser session that already carries a JWT. Requiring the shared
        secret from them would mean handing a machine credential to every user; requiring a JWT
        from the events service would mean it needs a login it cannot have.

    So a valid JWT is accepted on exactly the terms ``/stream`` accepts it — ``require_chat_access``,
    the same dependency, so the same roles and the same 403 — and a valid token is accepted for the
    machines. This ADDS a path; it does not weaken the token requirement. With authentication off,
    ``require_chat_access`` cannot vouch for anyone, so the token remains the only way in.
    """
    token = _run_token()
    supplied = request.headers.get("X-Gateway-Token") or ""
    if token and supplied:
        # compare_digest on `str` raises TypeError for non-ASCII, and this header is attacker
        # supplied — compare bytes so a hostile header is a 401, not a 500.
        if hmac.compare_digest(supplied.encode("utf-8", "replace"), token.encode("utf-8", "replace")):
            return None
        return JSONResponse({"ok": False, "status": "error", "error": "bad or missing X-Gateway-Token"}, 401)

    # No token presented. A logged-in caller is still legitimate — this is the path that makes /run
    # consistent with every other endpoint instead of a parallel auth scheme.
    denied = await _jwt_denial(request)
    if denied is None:
        return None
    if denied is not None and denied.status_code == 403:
        return denied  # authenticated but lacking the chat role — say so rather than "missing token"

    if token:
        return JSONResponse({"ok": False, "status": "error", "error": "bad or missing X-Gateway-Token"}, 401)
    if _run_dev_unauthenticated():
        return None
    return JSONResponse(
        {
            "ok": False,
            "status": "error",
            "error": (
                "/run requires a shared secret. Generate one with "
                "`python -c \"import secrets; print(secrets.token_urlsafe(32))\"` and set it as "
                "CUGA_RUN_TOKEN (or GATEWAY_TOKEN, which the eventing service already uses) on both "
                f"processes. For local development only, set {RUN_DEV_UNAUTH_ENV}=1."
            ),
        },
        401,
    )


async def _authenticated_user_id(request: Request) -> Optional[str]:
    """The signed-in caller's id, or ``None`` when the caller authenticated as a MACHINE.

    ``/run`` takes two kinds of caller and they need opposite treatment:

      * a HUMAN with a session/JWT — the identity is the token's. A signed-in user putting a
        different ``user_id`` in the body was acting as somebody else, which is what this closes.
      * the EVENTING SERVICE with the shared secret — there is no session, and ``user_id`` in the
        body is the ONLY way a channel's user reaches CUGA. It stays authoritative there, or every
        Slack/Telegram message would collapse to the default user.

    So: token identity wins when there is one, body identity only when there is not. Returns None
    on any failure — the caller already passed ``_run_auth_failure``, so this is about WHO, not
    WHETHER, and a broken lookup must fall back to the existing behaviour rather than 500.
    """
    try:
        from cuga.backend.server.auth.dependencies import require_chat_access

        user = await require_chat_access(request)
    except Exception:  # noqa: BLE001 — auth already succeeded; this only resolves the name
        return None
    sub = getattr(user, "sub", None) if user is not None else None
    return str(sub) if sub else None


def _run_unpack_answer(payload: Any) -> Dict[str, Any]:
    """The DEFAULT-mode Answer payload is a JSON string carrying the answer plus its sidecars
    (see the Answer emission in event_stream); WXO mode sends bare text. Accept both."""
    if isinstance(payload, dict):
        obj = payload
    else:
        text = payload if isinstance(payload, str) else str(payload or "")
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"answer": text, "sources": [], "variables": {}}
        if not isinstance(obj, dict):
            return {"answer": text, "sources": [], "variables": {}}
    return {
        "answer": obj.get("data") if isinstance(obj.get("data"), str) else (obj.get("answer") or ""),
        "sources": obj.get("sources") or [],
        "variables": obj.get("variables") or {},
        "active_policies": obj.get("active_policies") or [],
    }


@router.post("/run")
async def run_sync(request: Request):
    """Run one task to completion and return the final answer as a single JSON body.

    Body: ``{query, thread_id?, agent?, user_id?, disable_history?, attachments?, action_response?,
    record_tool_calls?}``
    Reply: ``{ok, status, answer, thread_id, sources, variables, error}`` where ``status`` is
    ``ok`` | ``error`` | ``interrupt`` (the graph paused for human input). With
    ``record_tool_calls: true`` the reply also has ``tool_calls``: ``[{app, tool, args, ok}]`` for
    every tool the run called in process (no results). The eventing service uses it to turn a
    poll's first agent run into a code check.

    Knowledge bases are NOT passed here — they attach out-of-band to the ``thread_id`` (session
    scope) or to the agent, exactly as for /stream, and are picked up by identity at run time.
    """
    # AUTHENTICATE FIRST — before the imports below, not after. Those pull in cuga.config, whose
    # load_dotenv(override=False) refills any variable that is currently ABSENT, so a lazy import
    # could put GATEWAY_TOKEN back mid-request and change the answer the gate gives. An auth check
    # that depends on import side effects is not a check.
    denied = await _run_auth_failure(request)
    if denied is not None:
        return denied

    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse
    from cuga.backend.cuga_graph.utils.agent_loop import StreamEvent

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "status": "error", "error": "body must be JSON"}, 400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "status": "error", "error": "body must be a JSON object"}, 400)

    query = body.get("query")
    resume_raw = body.get("action_response")
    if not isinstance(query, str) or not query.strip():
        if not resume_raw:
            return JSONResponse(
                {"ok": False, "status": "error", "error": "query is required (or action_response to resume)"},
                422,
            )
        query = None
    resume = None
    if resume_raw:
        try:
            resume = ActionResponse(**resume_raw)
        except Exception:  # noqa: BLE001
            # The LOG keeps the detail; the RESPONSE must not. str(e) on a validation failure
            # carries model internals (and, on any other exception, a stack trace) out to whoever
            # called the endpoint — CodeQL py/stack-trace-exposure.
            logger.exception("/run rejected a malformed action_response")
            return JSONResponse(
                {"ok": False, "status": "error", "error": "action_response is malformed"}, 422
            )

    thread_id = str(body.get("thread_id") or "").strip() or str(uuid.uuid4())
    # A SIGNED-IN CALLER IS WHO THE TOKEN SAYS. This read body["user_id"] unconditionally, so a
    # logged-in user could act as anyone by naming them — their runs, their history, their scope.
    # The token wins when there is one; the body still decides for the machine caller (the eventing
    # service has no session, and this is how a channel's user reaches CUGA at all).
    _auth_uid = await _authenticated_user_id(request)
    user_id = _auth_uid or str(body.get("user_id") or "") or _DEFAULT_USER_ID
    if _auth_uid and str(body.get("user_id") or "") not in ("", _auth_uid):
        logger.warning(
            "/run: ignoring body user_id={} — the authenticated caller is {}",
            body.get("user_id"),
            _auth_uid,
        )
    from cuga.backend.server.thread_scope import checkpoint_thread_id

    runtime_agent_id = _RUNTIME_AGENT_ID()
    if _ASSERT_THREAD_ACCESS is not None:
        await _ASSERT_THREAD_ACCESS(thread_id, user_id, runtime_agent_id)
    else:
        # Standalone router users retain ownership enforcement without importing main.
        from cuga.backend.server.conversation_history import get_conversation_db, ThreadOwnershipError

        try:
            await get_conversation_db().claim_thread(thread_id, user_id, runtime_agent_id)
        except ThreadOwnershipError as exc:
            raise HTTPException(403, "Access denied: thread belongs to another user or agent") from exc
        except Exception as exc:
            raise HTTPException(503, "Thread ownership unavailable") from exc
    checkpoint_id = checkpoint_thread_id(thread_id, user_id, runtime_agent_id, entry="run")
    disable_history = bool(body.get("disable_history", False))
    attachments = body.get("attachments") or None
    record_calls = body.get("record_tool_calls") is True
    if record_calls:
        from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import RunCallLog

        RunCallLog.start()  # request-scoped: the context dies with this request

    def _calls(reply: Dict[str, Any]) -> Dict[str, Any]:
        if record_calls:
            reply["tool_calls"] = RunCallLog.calls()
        return reply

    # ── CUGA IS THE DOOR ────────────────────────────────────────────────────────────────────────
    # Every channel utterance (Slack/Telegram/Discord/web) arrives HERE, not at the eventing layer.
    # The adapters are pure transport; the decision is CUGA's, and it is the same one rule /stream
    # applies: an explicit slash verb, or a thread with an arming dialogue already open, goes to the
    # eventing service. Everything else is ordinary chat and never touches it.
    #
    # The arming conversation is multi-turn ("which repo?", "yes", "change the prompt to …"), so the
    # open-dialogue check is what keeps the follow-ups routed — a bare "yes" means nothing on its own.
    channel = body.get("channel") if isinstance(body.get("channel"), dict) else None
    if isinstance(query, str) and events_bridge.forwards_to_events(query, thread_id):
        reply = await events_bridge.forward_slash_to_events(
            query, thread_id, request.headers, channel=channel
        )
        return {
            "ok": bool(reply),
            "status": "ok" if reply else "error",
            "answer": reply,
            "thread_id": thread_id,
            "sources": [],
            "variables": {},
            "routed_to": "events",
            "error": None if reply else "eventing layer returned nothing",
        }

    run_agent = None
    if str(body.get("use_draft", "")).lower() in ("1", "true", "yes", "on"):
        draft_state = getattr(request.app.state, "draft_app_state", None)
        if draft_state and getattr(draft_state, "agent", None):
            run_agent = draft_state.agent

    out: Dict[str, Any] = {"answer": "", "sources": [], "variables": {}}
    status, err = "", ""

    # Preloaded-supervisor mode: this server IS the supervisor, so the run goes through it and the
    # sub-agent routing happens inside. Only /run takes this path — /stream and the UI keep their
    # existing agent, so turning the roster on cannot disturb the interactive surface.
    supervisor = None
    try:
        supervisor = await _get_supervisor(retain=bool(query or resume))
    except Exception:  # noqa: BLE001 — a bad roster must not take the endpoint down
        # The roster PATH and the exception text are both server-side detail: the path exposes the
        # deployment's filesystem layout and str(e) can carry a stack trace. Log both, return
        # neither (CodeQL py/stack-trace-exposure).
        logger.exception("supervisor roster %r failed to load", _supervisor_roster_path())
        return JSONResponse(
            {
                "ok": False,
                "status": "error",
                "answer": "",
                "thread_id": thread_id,
                "error": "the supervisor roster failed to load — see the server log",
            },
            500,
        )
    if supervisor is not None and (query or resume):
        # PINNED sub-agent — ADVISORY, not a guarantee. A caller naming a real sub-agent (a webhook
        # with ?agent=incident_triage, a subscription armed against a specialist) gets that name
        # expressed as an INSTRUCTION IN THE PROMPT, because CugaSupervisor exposes no API to invoke
        # a named sub-agent. The model can ignore it, so a run pinned to a specialist may be answered
        # by a different one. Doing this properly needs a routing API on the supervisor; until then
        # do not treat ?agent= as routing. An absent name must fail rather than
        # silently running a different specialist.
        pinned = str(body.get("agent") or "").split("::")[-1].strip()
        roster_names = {a["name"] for a in getattr(supervisor, "_cuga_roster", [])}
        if pinned and pinned != "cuga" and pinned in roster_names:
            query = (
                f"Delegate this to the `{pinned}` agent — it is the right specialist. "
                f"Return its answer.\n\n{query}"
            )
        try:
            if str(body.get("use_draft", "")).lower() in ("1", "true", "yes", "on"):
                return JSONResponse(
                    {"ok": False, "status": "error", "error": "Draft supervisor runs require /stream"}, 422
                )
            if attachments or resume:
                return JSONResponse(
                    {
                        "ok": False,
                        "status": "error",
                        "error": "Supervisor attachments and approval resumes require /stream",
                    },
                    422,
                )
            if pinned and pinned != "cuga" and pinned not in roster_names:
                return JSONResponse(
                    {
                        "ok": False,
                        "status": "error",
                        "error": "Requested agent is not in the supervisor roster",
                    },
                    404,
                )
            try:
                res = await supervisor.invoke(
                    query, thread_id=thread_id, checkpoint_thread_id=checkpoint_id, user_id=user_id
                )
                answer = (getattr(res, "answer", None) or getattr(res, "result", None) or "") if res else ""
                return _calls(
                    {
                        "ok": bool(answer),
                        "status": "ok" if answer else "error",
                        "answer": answer,
                        "thread_id": thread_id,
                        "sources": list(getattr(res, "sources", None) or []),
                        "variables": dict(getattr(res, "variables", None) or {}),
                        "error": None if answer else "supervisor returned an empty answer",
                    }
                )
            except Exception:  # noqa: BLE001
                logger.exception("/run supervisor invoke failed")  # detail stays here, not in the reply
                return JSONResponse(
                    {
                        "ok": False,
                        "status": "error",
                        "answer": "",
                        "thread_id": thread_id,
                        "error": "the run failed — see the server log",
                    },
                    500,
                )
        finally:
            await _release_supervisor(supervisor)
    try:
        async for frame in _EVENT_STREAM(
            query,
            api_mode=settings.advanced_features.mode == "api",
            resume=resume,
            thread_id=thread_id,
            entry="run",
            agent=run_agent,
            disable_history=disable_history,
            user_id=user_id,
            user_attachments=attachments,
        ):
            try:
                ev = StreamEvent.parse(
                    frame.decode("utf-8") if isinstance(frame, (bytes, bytearray)) else str(frame)
                )
            except Exception:  # noqa: BLE001 — a malformed/foreign frame must not sink the run
                continue
            if ev is None or not ev.name:
                continue
            if ev.name in _RUN_ANSWER_NAMES:
                out = _run_unpack_answer(ev.data)
                status = "ok"
                break
            if ev.name in _RUN_ERROR_NAMES:
                unpacked = _run_unpack_answer(ev.data)
                err = unpacked.get("answer") or f"agent {ev.name}"
                status = "error"
                break
            # every other frame is in-flight progress — the whole point of /run is to drop it
    except Exception:  # noqa: BLE001
        logger.exception("/run failed")  # detail stays here, not in the reply
        return JSONResponse(
            {
                "ok": False,
                "status": "error",
                "answer": "",
                "thread_id": thread_id,
                "error": "the run failed — see the server log",
            },
            500,
        )

    if not status:
        # The stream ended with no terminal frame. That is the HITL shape: the graph paused
        # awaiting an ActionResponse. Report it honestly rather than as a silent empty answer.
        status, err = "interrupt", "agent paused awaiting human input"
    return _calls(
        {
            "ok": status == "ok",
            "status": status,
            "answer": out.get("answer") or "",
            "thread_id": thread_id,
            "sources": out.get("sources") or [],
            "variables": out.get("variables") or {},
            "error": err or None,
        }
    )


@router.post("/run/tool")
async def run_tool(request: Request):
    """Call ONE registered tool directly — no agent, no LLM — and return its result.

    Body: ``{app, tool, args?}`` where ``tool`` is the registered function name (``<app>_<name>``).
    Reply: ``{ok, result}`` or ``{ok: false, error}``.

    This is the machine seam for the events layer's POLL pre-check (events/poll_precheck.py): a
    poll asks "did anything change?" every few minutes, and that question has a deterministic answer
    from a tool. Routing it through an agent cost one LLM run per tick and let the model decide the
    value that gates delivery — which it sometimes invented. The tools live here (the registry and
    its MCP servers run in this process's deployment), so the events service calls them through
    this route. Guarded by the same shared secret as /run.
    """
    denied = await _run_auth_failure(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "body must be JSON"}, 400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body must be a JSON object"}, 400)
    app_name = str(body.get("app") or "").strip()
    tool = str(body.get("tool") or "").strip()
    args = body.get("args") or {}
    if not app_name or not tool or not isinstance(args, dict):
        return JSONResponse({"ok": False, "error": "app and tool are required; args must be an object"}, 400)

    import aiohttp

    from cuga.backend.tools_env.registry.utils.api_utils import get_registry_base_url

    timeout = float(body.get("timeout") or 60)
    payload = {"function_name": tool, "app_name": app_name, "args": args}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{get_registry_base_url()}/functions/call",
                json=payload,
                headers={"accept": "application/json", "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=min(max(timeout, 1.0), 300.0)),
            ) as resp:
                text = await resp.text()
                if resp.status != 200:
                    logger.warning(f"run/tool {app_name}.{tool} → registry HTTP {resp.status}: {text[:300]}")
                    return JSONResponse(
                        {"ok": False, "error": f"tool call failed (registry HTTP {resp.status})"}, 502
                    )
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "error": f"tool {tool} timed out after {timeout:g}s"}, 504)
    except Exception:  # noqa: BLE001 — detail goes to the log, not the response
        logger.exception(f"run/tool {app_name}.{tool} failed")
        return JSONResponse({"ok": False, "error": "tool call failed — see the server log"}, 502)
    try:
        result = json.loads(text)
    except ValueError:
        result = text
    return {"ok": True, "result": result}


@router.get("/run/agents")
async def run_agents(request: Request):
    """What this server has loaded — the machine-readable sibling of /run.

    A split deployment puts the eventing layer in its own process, so it has no roster of its own:
    the roster belongs to whoever executes, which is this server. Without this endpoint the events
    side had to guess, and it guessed "one agent" — so a webhook pinned to a real sub-agent
    (``?agent=incident_triage``) was rejected as unknown before it ever reached the supervisor.

    Deliberately NOT /api/agents: that one is the dashboard's, sits behind the manage-access cookie,
    and returns UI card data for the configured agent. This is the machine seam, guarded by the same
    shared secret as /run.
    """
    denied = await _run_auth_failure(request)
    if denied is not None:
        return denied
    # "Is this a supervisor?" is answered by the STORE, not by the env var: a roster composed in the
    # Manage UI is just as real as a seeded one, and asking the file first would report `supervisor:
    # false` for it. The YAML path is still reported below, because a deployment wants to know which
    # file seeded this.
    try:
        sup = await _get_supervisor()
    except Exception:  # noqa: BLE001
        # Same rule as /run: the roster path is the deployment's filesystem layout and str(e) can
        # carry a stack trace. Both belong in the log, neither in the response (CodeQL
        # py/stack-trace-exposure).
        logger.exception("roster %r failed to load", _supervisor_roster_path())
        return JSONResponse({"ok": False, "error": "the roster failed to load — see the server log"}, 500)

    if sup is None:
        # Not running as a supervisor: one plain agent, still addressable as "cuga".
        return {
            "ok": True,
            "supervisor": False,
            "roster": "",
            "agents": [{"name": "cuga", "description": "the CUGA agent", "mcp_servers": []}],
        }
    path = _supervisor_roster_path()
    subs = list(getattr(sup, "_cuga_roster", []))
    # "cuga" is the supervisor itself and is always addressable — callers that know nothing about
    # the roster target it and let it route.
    agents = [{"name": "cuga", "description": "the CUGA supervisor", "mcp_servers": []}] + [
        s for s in subs if s.get("name") != "cuga"
    ]
    return {"ok": True, "supervisor": True, "roster": path, "agents": agents}

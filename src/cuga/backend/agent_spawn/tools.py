"""StructuredTool definitions for spawn_agent and get_agent_result."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Literal, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, create_model

from cuga.backend.agent_spawn.options import SpawnAgentOptions, resolve_spawn_agent_options
from cuga.backend.cuga_graph.utils.thread_ids import logical_thread_id
from cuga.backend.agent_spawn.runtime import (
    DEFAULT_COLLECT_BLOCK_TIMEOUT,
    SpawnAgentRuntime,
    bound_subagent_wait_timeout,
    cancel_spawn_future,
    collect_block_timeout_seconds,
    pop_spawn_future,
)


def _format_timeout_label(seconds: float) -> str:
    return f"{int(seconds)}s" if float(seconds).is_integer() else f"{seconds:g}s"


_TASK_FIELD_DESCRIPTION = (
    "Full task description for the subagent. Include all context it needs — "
    "the subagent has no memory of the current conversation."
)
_MODE_FIELD_DESCRIPTION = "'sync' waits for result; 'async' returns a future_id"


def _share_workspace_field_description(default_share_workspace: bool) -> str:
    default_note = (
        "Default True = shared workspace with parent session."
        if default_share_workspace
        else "Default False = isolated empty workspace (safer for parallel async spawns)."
    )
    return (
        "If True, parent and child share one workspace both ways: the child can read "
        "existing session uploads/files, and files it creates (e.g. .md reports) appear "
        f"in the parent session workspace. {default_note}"
    )


def _timeout_field_description(default_timeout: float) -> str:
    return (
        "Seconds to wait for sync-mode completion "
        f"(default {_format_timeout_label(default_timeout)}; ignored for async)"
    )


def _build_spawn_agent_input_schema(
    max_task_chars: int,
    default_mode: Literal["sync", "async"],
    default_share_workspace: bool,
    default_timeout: float = DEFAULT_COLLECT_BLOCK_TIMEOUT,
) -> type[BaseModel]:
    task_field = (
        Field(..., description=_TASK_FIELD_DESCRIPTION, max_length=max_task_chars)
        if max_task_chars > 0
        else Field(..., description=_TASK_FIELD_DESCRIPTION)
    )
    return create_model(
        "SpawnAgentInput",
        task=(str, task_field),
        mode=(Literal["sync", "async"], Field(default=default_mode, description=_MODE_FIELD_DESCRIPTION)),
        timeout=(
            float,
            Field(default=default_timeout, description=_timeout_field_description(default_timeout), gt=0),
        ),
        share_workspace=(
            bool,
            Field(
                default=default_share_workspace,
                description=_share_workspace_field_description(default_share_workspace),
            ),
        ),
    )


class SpawnAgentInput(BaseModel):
    task: str = Field(..., description=_TASK_FIELD_DESCRIPTION)
    mode: Literal["sync", "async"] = Field(default="sync", description=_MODE_FIELD_DESCRIPTION)
    timeout: float = Field(
        default=DEFAULT_COLLECT_BLOCK_TIMEOUT,
        description=_timeout_field_description(DEFAULT_COLLECT_BLOCK_TIMEOUT),
        gt=0,
    )
    share_workspace: bool = Field(
        default=False,
        description=_share_workspace_field_description(False),
    )


class GetAgentResultInput(BaseModel):
    future_id: str = Field(..., description="future_id from a previous async spawn_agent call")
    timeout: float = Field(default=60.0, description="Seconds to wait for result")


def create_spawn_tools(
    spawn_futures: Dict[str, Any],
    parent_config: Optional[Dict[str, Any]] = None,
    parent_structured_tools: Optional[List[StructuredTool]] = None,
    *,
    options: SpawnAgentOptions | None = None,
) -> list[StructuredTool]:
    """Factory: returns [spawn_agent_tool, get_agent_result_tool]."""

    cfg = (parent_config or {}).get("configurable", {})
    parent_thread_id = logical_thread_id(cfg, "")
    options = options if options is not None else resolve_spawn_agent_options()
    max_task_chars = options.max_task_chars
    default_mode = options.mode
    default_share_workspace = options.share_workspace
    default_sync_timeout = collect_block_timeout_seconds()
    spawn_input_schema = _build_spawn_agent_input_schema(
        max_task_chars=max_task_chars,
        default_mode=default_mode,
        default_share_workspace=default_share_workspace,
        default_timeout=default_sync_timeout,
    )

    async def spawn_agent(
        task: str = "",
        mode: Literal["sync", "async"] = default_mode,
        share_workspace: bool = default_share_workspace,
        timeout: Optional[float] = None,
    ) -> str:
        if max_task_chars > 0 and len(task) > max_task_chars:
            return (
                f"[SpawnError] task length ({len(task)} chars) exceeds "
                f"agent_spawn.max_task_chars ({max_task_chars})"
            )
        requested_timeout = default_sync_timeout if timeout is None else timeout
        rt = SpawnAgentRuntime.from_parent(
            parent_config,
            spawn_futures_ref=spawn_futures,
            parent_structured_tools=parent_structured_tools,
        )

        if mode == "async":
            return await rt.execute_async(task, share_workspace=share_workspace)
        effective_timeout = bound_subagent_wait_timeout(requested_timeout)
        try:
            return await asyncio.wait_for(
                rt.execute(task, share_workspace=share_workspace),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            if effective_timeout < requested_timeout:
                return "[SpawnTimeout] sync spawn_agent exceeded the remaining sandbox block time"
            return f"[SpawnTimeout] sync spawn_agent did not complete within {effective_timeout}s"

    async def get_agent_result(future_id: str, timeout: float = 60.0) -> str:
        if future_id not in spawn_futures:
            return f"Unknown future_id: {future_id!r}"
        loop = asyncio.get_running_loop()
        effective_timeout = bound_subagent_wait_timeout(timeout)
        deadline = loop.time() + effective_timeout
        while True:
            # Check before waiting: with no block time left, a finished result is still returned.
            remaining = deadline - loop.time()
            entry = spawn_futures[future_id]
            if entry["status"] == "done":
                result = entry.get("result") or ""
                pop_spawn_future(parent_thread_id, future_id)
                spawn_futures.pop(future_id, None)
                return result
            if entry["status"] == "error":
                err = f"[SpawnError] {entry.get('error', 'unknown error')}"
                pop_spawn_future(parent_thread_id, future_id)
                spawn_futures.pop(future_id, None)
                return err
            if entry["status"] in ("timeout", "cancelled"):
                err = f"[SpawnError] {entry.get('error', entry['status'])}"
                pop_spawn_future(parent_thread_id, future_id)
                spawn_futures.pop(future_id, None)
                return err
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.5, remaining))
        cancel_spawn_future(parent_thread_id, future_id)
        pop_spawn_future(parent_thread_id, future_id)
        spawn_futures.pop(future_id, None)
        if effective_timeout < timeout:
            return f"[SpawnTimeout] Agent {future_id!r} exceeded the remaining sandbox block time"
        return f"[SpawnTimeout] Agent {future_id!r} did not complete within {timeout}s"

    sync_label = "mode='sync' (default)" if default_mode == "sync" else "mode='sync'"
    async_label = "mode='async' (default)" if default_mode == "async" else "mode='async'"
    ws_false_label = (
        "share_workspace=False (default)" if not default_share_workspace else "share_workspace=False"
    )
    ws_true_label = "share_workspace=True (default)" if default_share_workspace else "share_workspace=True"

    spawn_tool = StructuredTool.from_function(
        coroutine=spawn_agent,
        name="spawn_agent",
        description=(
            "Spawn a SubCuga subagent with fresh context to handle a task independently. "
            "The subagent inherits all your tools and runs without any prior conversation history. "
            "Pass the complete task description — everything the subagent needs to succeed. "
            "When including prior results in task, build it with string concat + json.dumps "
            "(never nested f-strings/triple quotes around those values). "
            f"{sync_label}: blocks until the subagent finishes — use only for a single sequential subtask. "
            f"{async_label}: returns a future_id immediately so you can spawn multiple subagents in parallel before "
            "collecting results with get_agent_result. Use mode='async' whenever you have two or more independent "
            "subtasks that could run simultaneously. "
            f"{ws_false_label}: isolated empty workspace. "
            f"{ws_true_label}: same workspace both ways — child reads parent uploads/files and "
            "anything the child writes (reports, .md, outputs) is visible in the parent session "
            "(avoid for parallel async writers on the same files)."
        ),
        args_schema=spawn_input_schema,
    )
    result_tool = StructuredTool.from_function(
        coroutine=get_agent_result,
        name="get_agent_result",
        description="Wait for and retrieve the result of an async spawn_agent call.",
        args_schema=GetAgentResultInput,
    )
    return [spawn_tool, result_tool]

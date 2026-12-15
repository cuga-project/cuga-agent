"""Sandbox execute node for the CugaLite agent graph."""

from __future__ import annotations

import ast
import asyncio
import json
from typing import Any, Callable, Optional

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from loguru import logger

from cuga.backend.cuga_graph.utils.thread_ids import logical_thread_id
from cuga.backend.activity_tracker.tracker import Step
from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.todos import extract_task_todos_from_new_vars
from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
    append_chat_messages_with_step_limit as core_append_with_step_limit,
    create_error_command as core_create_error_command,
    REFLECTION_SUMMARY_SEPARATOR,
    execution_output_text,
)
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import ExecutionRouter
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.tool_approval_handler import ToolApprovalHandler
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.fc_actions import (
    NOT_EXECUTED_REPLY,
    fc_context_overlay,
    fc_pending_plan,
    metadata_without_plan,
    replies_from_execution,
    replies_without_execution,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.response_utils import reflection_current_task
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.code_executor import (
    CodeExecutor,
    is_find_tools_listing_markdown,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.model_runtime_profile import (
    STEP_DISCIPLINE_ONE_TOOL_PER_STEP,
    resolve_step_discipline,
    resolved_runtime_model_name,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.pre_execute import (
    decide_pre_execute_verify,
    log_pre_execute_verify,
    ordered_variables_summary,
    verify_blocked_message,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.reflection import reflection_prompt, reflection_task
from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.verify_result import VerifyDecision
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.pagination_audit import (
    audit_pagination,
    render_pagination_notes,
)
from cuga.backend.cuga_graph.utils.context_management_utils import (
    context_fraction_setting,
    model_input_budget_chars,
    prepare_reflection_context,
    rendered_prompt_chars,
)
from cuga.backend.cuga_graph.utils.token_counter import clamp_watsonx_completion_for_messages
from cuga.backend.agent_spawn.runtime import SUBAGENT_RESULT_GRACE_SECONDS, collect_block_timeout_seconds
from cuga.backend.llm.models import LLMManager
from cuga.config import settings

_llm_manager = LLMManager()

SUBAGENT_TOOL_NAMES = frozenset({"spawn_agent", "get_agent_result"})
_SUBAGENT_BLOCK_ALLOWED_BUILTINS = frozenset(
    {
        "print",
        "len",
        "str",
        "repr",
        "dict",
        "list",
        "tuple",
        "set",
        "int",
        "float",
        "bool",
        "enumerate",
        "zip",
        "range",
        "sorted",
        "min",
        "max",
        "sum",
        "any",
        "all",
    }
)
_SUBAGENT_BLOCK_ALLOWED_ATTR_CALLS = frozenset(
    {
        ("asyncio", "gather"),
        ("json", "dumps"),
        ("json", "loads"),
    }
)


def is_subagent_only_block(fc_plan: Optional[list], code: Optional[str]) -> bool:
    """Return ``True`` when the block invokes only sub-agent tools (``spawn_agent`` / ``get_agent_result``).

    - Function-calling blocks: every executable entry in *fc_plan* targets a sub-agent tool.
    - CodeAct blocks: AST contains at least one call to a sub-agent tool and every other
      call is a pure formatting/collection helper (e.g. ``asyncio.gather``, ``json.dumps``,
      ``print``). Mixed blocks calling any other tool return ``False``.
    """
    if fc_plan:
        executable_targets = [e.get("target") for e in fc_plan if e.get("var")]
        return bool(executable_targets) and all(t in SUBAGENT_TOOL_NAMES for t in executable_targets)

    if not code or not code.strip():
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False

    found_subagent_call = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            if func.id in SUBAGENT_TOOL_NAMES:
                found_subagent_call = True
                continue
            if func.id in _SUBAGENT_BLOCK_ALLOWED_BUILTINS:
                continue
            return False
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if (func.value.id, func.attr) in _SUBAGENT_BLOCK_ALLOWED_ATTR_CALLS:
                continue
        return False

    return found_subagent_call


def resolve_sandbox_block_timeout(
    fc_plan: Optional[list], code: Optional[str], *, use_execd: bool = False
) -> tuple[float, bool]:
    """Return ``(timeout_seconds, is_subagent_only)`` for a sandbox block."""
    advanced = settings.advanced_features
    sandbox_timeout = float(advanced.sandbox_execution_timeout)
    if use_execd:
        sandbox_timeout = int(getattr(advanced, "execd_execution_timeout", 0) or sandbox_timeout)
    if is_subagent_only_block(fc_plan, code):
        # The block starts before the child deadline. Allow cancellation and
        # the [SpawnTimeout] string to propagate back through the tool wrapper.
        return max(sandbox_timeout, collect_block_timeout_seconds() + SUBAGENT_RESULT_GRACE_SECONDS), True
    return sandbox_timeout, False


def _describe_observed_shape(result: Any) -> str:
    """Render a short, human-readable description of an observed tool result."""
    if isinstance(result, dict):
        keys = list(result.keys())[:8]
        suffix = ", ..." if len(result) > len(keys) else ""
        return f"dict with keys [{', '.join(repr(k) for k in keys)}{suffix}]"
    if isinstance(result, (list, tuple)):
        kind = type(result).__name__
        if result:
            return (
                f"{kind} of {len(result)} items, e.g. first item: "
                f"{type(result[0]).__name__} {str(result[0])[:120]!r}"
            )
        return f"empty {kind}"
    if isinstance(result, str):
        return f"str of {len(result)} chars, e.g. {result[:120]!r}"
    return type(result).__name__


def _record_weak_schema_shapes(adapter: Any, tool_calls: list) -> None:
    """Stash the first observed output shape for any weak-schema tool this session."""
    weak_schema_tool_names = getattr(adapter, "_weak_schema_tool_names", frozenset())
    if not weak_schema_tool_names:
        return
    observed = getattr(adapter, "_observed_tool_shapes", {})
    for call in tool_calls:
        name = call.get("name")
        if name not in weak_schema_tool_names or name in observed or call.get("error"):
            continue
        observed[name] = _describe_observed_shape(call.get("result"))


def _pagination_audit_enabled() -> bool:
    """advanced_features.pagination_audit_enabled (default on), read per block."""
    return bool(getattr(settings.advanced_features, "pagination_audit_enabled", True))


def _needs_shape_tracking(adapter: Any) -> bool:
    """True when at least one weak-schema tool's shape hasn't been observed yet this session."""
    weak_schema_tool_names = getattr(adapter, "_weak_schema_tool_names", frozenset())
    observed = getattr(adapter, "_observed_tool_shapes", {})
    return bool(weak_schema_tool_names - observed.keys())


def _budget_updates() -> dict:
    """The tool-call budget fields every exit from the sandbox must carry.

    Every path out of the node runs *after* the code block, so every one of them
    can be leaving spent budget behind — including the error and step-limit
    paths. A path that omits these leaves the keys absent from the state update,
    and LangGraph then keeps the checkpoint's pre-block values, silently
    under-counting the conversation ceiling.
    """
    from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import ToolCallTracker

    return {
        "tool_calls_used_run": ToolCallTracker.get_run_budget_used(),
        "tool_calls_used_thread": ToolCallTracker.get_thread_budget_used(),
        "tool_budget_exhausted": ToolCallTracker.budget_exhausted(),
    }


def create_sandbox_node(adapter: Any, base_thread_id: Any, base_apps_list: Any) -> Callable:
    async def sandbox(state: Any, config: Optional[RunnableConfig] = None):
        """Execute code in sandbox and return results."""
        from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import ToolCallTracker

        # Check if user denied approval (only if policies are enabled)
        if settings.policy.enabled:
            denial_command = ToolApprovalHandler.handle_denial(adapter, state)
            if denial_command:
                return denial_command

        configurable = config.get("configurable", {}) if config else {}
        from cuga.backend.cuga_graph.utils.langfuse_tracing import sync_langfuse_callbacks_from_config

        sync_langfuse_callbacks_from_config(config)
        max_steps = configurable.get("cuga_lite_max_steps") if "cuga_lite_max_steps" in configurable else None
        if "thread_id" in configurable:
            current_thread_id = logical_thread_id(configurable)
        else:
            current_thread_id = state.thread_id or base_thread_id
        current_apps_list = configurable.get("apps_list", base_apps_list)
        track_tool_calls = configurable.get("track_tool_calls", False)
        reflection_enabled = (
            configurable.get("reflection_enabled")
            if "reflection_enabled" in configurable
            else settings.advanced_features.reflection_enabled
        )
        verify_enabled = (
            configurable.get("pre_execute_verify_enabled")
            if "pre_execute_verify_enabled" in configurable
            else settings.advanced_features.pre_execute_verify_enabled
        )

        # Get existing variables using CugaLiteState's own variables_manager
        existing_vars = {}
        for var_name in list(state.variables_manager.get_variable_names()):
            var_value = state.variables_manager.get_variable(var_name)
            if is_find_tools_listing_markdown(var_value):
                state.variables_manager.remove_variable(var_name)
                continue
            existing_vars[var_name] = var_value

        # Add tools to context
        context = {**existing_vars, **adapter._tools_context}

        # A function-calling turn left its call plan: the block is the translated
        # native calls, and every exit below answers each id with a ToolMessage
        # instead of an "Execution output:" message (see fc_actions). Empty for a
        # CodeAct block, where nothing below changes.
        fc_plan = fc_pending_plan(adapter, state)
        fc_outcomes: dict = {}
        if fc_plan:
            fc_overlay, fc_outcomes = fc_context_overlay(adapter._tools_context, fc_plan)
            context.update(fc_overlay)
        fc_meta = {adapter.metadata_key: metadata_without_plan(adapter, state)} if fc_plan else {}

        # Start tool call tracking (enabled via invoke parameter, or internally
        # whenever a weak-schema tool's output shape hasn't been observed yet).
        # "timings_only" (set when tracking is forced for the run receipt) records
        # tool name/duration but never arguments/results/errors — but shape
        # tracking reads the result payload, so it takes precedence and forces
        # full recording when a weak-schema shape still needs to be observed.
        # The pagination audit (#750) reads only the per-record pagination facts,
        # which the tracker keeps in timings-only mode, so when nothing else asked
        # for tracking it is forced on in that mode: no payload capture, and the
        # records never reach state (they are only kept when track_tool_calls).
        needs_shape = _needs_shape_tracking(adapter)
        pagination_audit_on = _pagination_audit_enabled()
        ToolCallTracker.start_tracking(
            enabled=bool(track_tool_calls) or needs_shape or pagination_audit_on,
            timings_only=(track_tool_calls == "timings_only" or not track_tool_calls) and not needs_shape,
        )
        # Tool-call budgets: carry the turn count from earlier steps and the
        # conversation count from earlier turns, so max_tool_calls_per_run caps the run
        # and max_tool_calls_per_thread caps the thread. The per-block budget is
        # opened by the executor, once per code block.
        ToolCallTracker.seed_call_budget(
            getattr(state, "tool_calls_used_run", 0),
            getattr(state, "tool_calls_used_thread", 0),
        )

        try:
            # Lifecycle hooks (after_plan): hooks attached to the run see the whole code block before
            # it runs and may block it; the block is then not executed and the hook's message goes
            # back to the model. No-op when the run has no hooks.
            hooks = configurable.get("cuga_hooks")
            gate_message = hooks.after_plan(state.script) if hooks and state.script else None
            if gate_message:
                ToolCallTracker.stop_tracking()
                new_messages = (
                    replies_without_execution(fc_plan, gate_message)
                    if fc_plan
                    else [HumanMessage(content=gate_message)]
                )
                updated_messages, error_message = core_append_with_step_limit(
                    adapter, state, new_messages, max_steps
                )
                skip_updates = {
                    **fc_meta,
                    "variables_storage": state.variables_storage,
                    "variable_counter_state": state.variable_counter_state,
                    "variable_creation_order": state.variable_creation_order,
                    "tool_calls": state.tool_calls or [],
                    **_budget_updates(),
                }
                if error_message:
                    return core_create_error_command(
                        adapter,
                        updated_messages,
                        error_message,
                        state.step_count,
                        additional_updates=skip_updates,
                    )
                return {"chat_messages": updated_messages, "step_count": state.step_count + 1, **skip_updates}

            if verify_enabled and state.script:
                try:
                    configured_model = configurable.get("llm") or None
                    try:
                        var_snapshot = ordered_variables_summary(state.variables_manager, state.script)
                    except Exception:
                        var_snapshot = ""
                    decision = await decide_pre_execute_verify(
                        enabled=True,
                        streak=int(getattr(state, "verify_revise_streak", 0) or 0),
                        total_revises=int(getattr(state, "verify_revise_total", 0) or 0),
                        script=state.script,
                        chat_messages=list(state.chat_messages or []),
                        variables_snapshot=var_snapshot,
                        current_task=reflection_current_task(state) or "(no task text)",
                        model=configured_model,
                        model_factory=(
                            None
                            if configured_model is not None
                            else lambda: _llm_manager.get_model(settings.agent.planner.model)
                        ),
                        config=config or {},
                    )
                except Exception as e:
                    logger.warning("Pre-execute VERIFY setup failed: {}", e)
                    decision = VerifyDecision(gate="unknown", alert=str(e))
                if not log_pre_execute_verify(adapter._tracker, decision):
                    decision = VerifyDecision(
                        gate="unknown",
                        alert="Pre-execute VERIFY telemetry failed",
                    )
                if decision.gate == "revise":
                    ToolCallTracker.stop_tracking()
                    msg = verify_blocked_message(decision.alert)
                    new_messages = (
                        replies_without_execution(fc_plan, msg) if fc_plan else [HumanMessage(content=msg)]
                    )
                    updated_messages, error_message = core_append_with_step_limit(
                        adapter, state, new_messages, max_steps
                    )
                    skip_updates = {
                        **fc_meta,
                        "variables_storage": state.variables_storage,
                        "variable_counter_state": state.variable_counter_state,
                        "variable_creation_order": state.variable_creation_order,
                        "verify_revise_streak": int(getattr(state, "verify_revise_streak", 0) or 0) + 1,
                        "verify_revise_total": int(getattr(state, "verify_revise_total", 0) or 0) + 1,
                        "tool_calls": state.tool_calls or [],
                        **_budget_updates(),
                    }
                    if error_message:
                        return core_create_error_command(
                            adapter,
                            updated_messages,
                            error_message,
                            state.step_count,
                            additional_updates=skip_updates,
                        )
                    return {
                        "chat_messages": updated_messages,
                        "step_count": state.step_count + 1,
                        **skip_updates,
                    }

            # Execute the script - pass the CugaLiteState itself since it has variables_manager
            _exec_plan = ExecutionRouter.resolve(settings)
            if _exec_plan.split_execution_active:
                logger.info(
                    "Split execution: python=%s shell=%s fs=%s",
                    _exec_plan.python_backend,
                    _exec_plan.shell_backend,
                    _exec_plan.filesystem_backend,
                )
            logger.debug(f"\n\n------\n\n📝 Generated code:\n\n{state.script}\n\n------\n\n")
            # Step discipline: cap this block at one tool call. The cap rides the
            # existing per-block budget, so the second call is refused by
            # enforce_call_budget with the one-tool message and the executor
            # keeps the block's variables (see LocalExecutor).
            one_tool_per_step = (
                resolve_step_discipline(
                    configurable,
                    resolved_runtime_model_name(
                        configurable_llm=configurable.get("llm"),
                        graph_default_model=getattr(adapter, "_model", None),
                    ),
                )
                == STEP_DISCIPLINE_ONE_TOOL_PER_STEP
            )
            cap_token = ToolCallTracker.set_block_cap_override(1) if one_tool_per_step else None
            block_timeout, subagent_only_block = resolve_sandbox_block_timeout(
                fc_plan, state.script, use_execd=not fc_plan and _exec_plan.python_backend == "execd"
            )
            try:
                output, new_vars = await CodeExecutor.eval_with_tools_async(
                    code=state.script,
                    _locals=context,
                    state=state,  # Pass CugaLiteState - it has variables_manager property
                    thread_id=current_thread_id,
                    apps_list=current_apps_list,
                    plan=_exec_plan,
                    # A function-calling block calls in-process callables, so it runs on
                    # the local executor whatever the Python backend; a find_tools result
                    # must stay among its variables to be read back as the reply.
                    mode="local" if fc_plan else None,
                    keep_listing_vars=bool(fc_plan),
                    execution_timeout=block_timeout if subagent_only_block else None,
                    raise_on_timeout=False if subagent_only_block else None,
                    subagent_only=subagent_only_block,
                )
            finally:
                if cap_token is not None:
                    ToolCallTracker.reset_block_cap_override(cap_token)

            adapter._tracker.collect_step(step=Step(name="User_output", data=output))
            adapter._tracker.collect_step(
                step=Step(
                    name="User_output_variables",
                    data=json.dumps(
                        new_vars,
                        default=lambda o: o.model_dump() if hasattr(o, "model_dump") else str(o),
                    ),
                )
            )

            # Output is already formatted and trimmed by code_executor
            logger.debug(f"\n\n------\n\n📝 Execution output:\n\n{output}\n\n------\n\n")

            fc_replies: list = []
            if fc_plan:
                fc_replies, new_vars, dropped = replies_from_execution(
                    fc_plan,
                    new_vars,
                    fc_outcomes,
                    output,
                    output_limit=settings.advanced_features.execution_output_max_length,
                    timeout=block_timeout,
                )
                # A find_tools listing: the reply carries it, the variables do not.
                for name in dropped:
                    if name in state.variables_manager.get_variable_names():
                        state.variables_manager.remove_variable(name)

            # Pagination audit (#750): a list call that returned exactly page_limit
            # items with no next page requested is flagged in the observation the
            # model reads next — before reflection, so the summary can echo it.
            # Under one-tool-per-step the next page is by design in the next
            # block, so the full-page rule would fire on every correct walk;
            # only an abandoned explicit "more pages" signal is worth a note there.
            if pagination_audit_on:
                pagination_notes = audit_pagination(
                    ToolCallTracker.get_current_calls(), length_rule=not one_tool_per_step
                )
                if pagination_notes:
                    output = f"{output}\n\n{render_pagination_notes(pagination_notes)}"
                    adapter._tracker.collect_step(
                        step=Step(name="PaginationAudit", data=json.dumps(pagination_notes))
                    )

            # Update variables using CugaLiteState's variables_manager
            # This automatically updates state.variables_storage
            for name, value in new_vars.items():
                if is_find_tools_listing_markdown(value):
                    continue
                state.variables_manager.add_variable(
                    value, name=name, description="Created during code execution"
                )

            reflection_output = ""
            if reflection_enabled and not fc_plan:
                try:
                    active_model = configurable.get("llm") or _llm_manager.get_model(
                        settings.agent.planner.model
                    )
                    reflection_agent = reflection_task(llm=active_model)
                    current_task = reflection_current_task(state) or "(no task text)"
                    reflection_inputs = {
                        "instructions": "",
                        "current_task": current_task,
                        "apps": state.reflection_apps or [],
                        "enable_find_tools": state.reflection_enable_find_tools,
                        "skills_enabled": state.reflection_skills_enabled,
                        "force_autonomous_mode": settings.advanced_features.force_autonomous_mode,
                    }
                    fixed_prompt_chars = rendered_prompt_chars(
                        reflection_prompt(),
                        {
                            **reflection_inputs,
                            "agent_history": "",
                            "coder_agent_output": "",
                            "skills_prompt_section": "",
                        },
                    )
                    reflection_budget = await asyncio.to_thread(
                        model_input_budget_chars,
                        active_model,
                        fixed_prompt_chars,
                        context_fraction=context_fraction_setting("reflection_context_fraction"),
                    )
                    agent_history, coder_output, skills_prompt_section = await prepare_reflection_context(
                        list(state.chat_messages),
                        output,
                        active_model,
                        budget_chars=reflection_budget,
                        skills_prompt_section=state.reflection_skills_prompt_section or "",
                        tracker=adapter._tracker,
                    )
                    clamp_watsonx_completion_for_messages(
                        active_model,
                        [
                            {
                                "role": "user",
                                "content": "\n".join(
                                    [current_task, agent_history, coder_output, skills_prompt_section]
                                ),
                            }
                        ],
                    )
                    reflection_result = await reflection_agent.ainvoke(
                        {
                            **reflection_inputs,
                            "agent_history": agent_history,
                            "coder_agent_output": coder_output,
                            "skills_prompt_section": skills_prompt_section,
                        },
                        config=config or {},
                    )
                    reflection_output = reflection_result.content
                    logger.debug(f"Reflection output:\n{reflection_output}")
                except Exception as e:
                    logger.warning(f"Reflection failed: {e}")
                    reflection_output = ""

            # Output is already formatted by code_executor
            execution_message_content = execution_output_text(output)
            if reflection_output:
                execution_message_content = (
                    f"{execution_message_content}{REFLECTION_SUMMARY_SEPARATOR}{reflection_output}"
                )

            if fc_plan:
                adapter._tracker.collect_step(
                    step=Step(
                        name="Tool_results",
                        data=json.dumps(
                            [
                                {
                                    "tool_call_id": m.tool_call_id,
                                    "name": m.name,
                                    "status": m.status,
                                    "content": m.content,
                                }
                                for m in fc_replies
                            ],
                            ensure_ascii=False,
                            default=str,
                        ),
                    )
                )
                new_messages = fc_replies
            else:
                adapter._tracker.collect_step(
                    step=Step(
                        name="User_return",
                        data=execution_message_content,
                    )
                )
                new_messages = [HumanMessage(content=execution_message_content)]
            updated_messages, error_message = core_append_with_step_limit(
                adapter, state, new_messages, max_steps
            )

            # Collect tool calls from this execution
            execution_tool_calls = ToolCallTracker.stop_tracking()
            _record_weak_schema_shapes(adapter, execution_tool_calls)
            accumulated_tool_calls = (state.tool_calls or []) + (
                execution_tool_calls if track_tool_calls else []
            )

            if error_message:
                return core_create_error_command(
                    adapter,
                    updated_messages,
                    error_message,
                    state.step_count,
                    additional_updates={
                        **fc_meta,
                        "variables_storage": state.variables_storage,
                        "variable_counter_state": state.variable_counter_state,
                        "variable_creation_order": state.variable_creation_order,
                        "verify_revise_streak": 0,
                        "tool_calls": accumulated_tool_calls,
                        # The block already ran and may have spent budget. Omitting
                        # these leaves the key absent from the update, so the
                        # checkpoint keeps its pre-block value and those calls
                        # vanish from the thread ceiling — keep_highest cannot
                        # rescue a value that was never written.
                        **_budget_updates(),
                    },
                )

            todo_state_update = extract_task_todos_from_new_vars(new_vars)
            base_update = {
                **fc_meta,
                "chat_messages": updated_messages,
                "variables_storage": state.variables_storage,
                "variable_counter_state": state.variable_counter_state,
                "variable_creation_order": state.variable_creation_order,
                "step_count": state.step_count + 1,
                "verify_revise_streak": 0,
                "tool_calls": accumulated_tool_calls,
                "tool_calls_used_run": ToolCallTracker.get_run_budget_used(),
                "tool_calls_used_thread": ToolCallTracker.get_thread_budget_used(),
                "tool_budget_exhausted": ToolCallTracker.budget_exhausted(),
            }
            if todo_state_update is not None:
                base_update["task_todos"] = todo_state_update
            return base_update
        except Exception as e:
            # Collect tool calls even on error
            execution_tool_calls = ToolCallTracker.stop_tracking()
            _record_weak_schema_shapes(adapter, execution_tool_calls)
            accumulated_tool_calls = (state.tool_calls or []) + (
                execution_tool_calls if track_tool_calls else []
            )

            error_msg = f"Error during execution: {str(e)}"
            logger.error(error_msg)
            new_messages = (
                replies_without_execution(fc_plan, NOT_EXECUTED_REPLY.format(reason=e), fc_outcomes)
                if fc_plan
                else [HumanMessage(content=error_msg)]
            )
            updated_messages, limit_error_message = core_append_with_step_limit(
                adapter, state, new_messages, max_steps
            )

            if limit_error_message:
                return core_create_error_command(
                    adapter,
                    updated_messages,
                    limit_error_message,
                    state.step_count,
                    additional_updates={**fc_meta, **_budget_updates()},
                )

            return {
                **fc_meta,
                "chat_messages": updated_messages,
                "error": error_msg,
                "final_answer": error_msg,
                "execution_complete": True,
                "step_count": state.step_count + 1,
                "verify_revise_streak": 0,
                "tool_calls": accumulated_tool_calls,
                "tool_calls_used_run": ToolCallTracker.get_run_budget_used(),
                "tool_calls_used_thread": ToolCallTracker.get_thread_budget_used(),
                "tool_budget_exhausted": ToolCallTracker.budget_exhausted(),
            }

    return sandbox

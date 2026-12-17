import inspect
from typing import Any, Dict, List, Literal, Optional

from cuga.backend.activity_tracker.tracker import ActivityTracker
from cuga.backend.agent_spawn.runtime import subagent_wait_deadline, use_subagent_wait_deadline
from cuga.backend.cuga_graph.state.agent_state import AgentState
from cuga.config import settings
from loguru import logger

from .common import CodeSyntaxError, SecurityValidator, CodeWrapper, VariableUtils, CallApiHelper
from .common.benchmark_mode import is_benchmark_mode
from .local import LocalExecutor, LocalSandboxExecutor
from .e2b import E2BExecutor
from .docker import DockerExecutor
from .opensandbox import OpenSandboxExecutor
from .execd import connection as execd_connection
from .native import NativeSandboxExecutor
from .base_executor import BaseExecutor, CodeExecutionTimeout, RemoteExecutor
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import ExecutionPlan
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import ToolCallTracker, counted_tool_call


def _skills_enabled_for_run(state: AgentState | None) -> bool:
    if state is None:
        return False
    return bool(getattr(state, "reflection_skills_enabled", False))


def is_find_tools_listing_markdown(value: Any) -> bool:
    """True if value is the markdown string produced for find_tools / matching-tool listings."""
    if not isinstance(value, str):
        return False
    return "# Found" in value and "Matching Tool(s)" in value and "**Query:**" in value


def _omit_find_tools_listing_vars(new_vars: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in new_vars.items() if not is_find_tools_listing_markdown(v)}


def format_execution_output(output: str, max_length: Optional[int] = None) -> str:
    """
    Format and trim execution output to prevent token overflow.

    Args:
        output: Raw execution output
        max_length: Maximum length for output (uses settings if None)

    Returns:
        Formatted execution output string
    """
    if max_length is None:
        max_length = settings.advanced_features.execution_output_max_length

    output_trimmed = output.strip()

    if len(output_trimmed) > max_length:
        return f"{output_trimmed[:max_length]}...\n\n[Output trimmed to {max_length} chars]"
    else:
        return output_trimmed


class CodeExecutor:
    """Unified interface for executing Python code with tools in different modes."""

    _local_executor: BaseExecutor = None
    _local_sandbox_executor: LocalSandboxExecutor = None
    _e2b_executor: RemoteExecutor = None
    _docker_executor: RemoteExecutor = None
    _opensandbox_executor: RemoteExecutor = None
    _execd_executor: RemoteExecutor = None
    _native_executor: NativeSandboxExecutor = None

    @classmethod
    def _get_local_executor(cls) -> BaseExecutor:
        if cls._local_executor is None:
            cls._local_executor = LocalExecutor()
        return cls._local_executor

    @classmethod
    def _get_local_sandbox_executor(cls) -> LocalSandboxExecutor:
        if cls._local_sandbox_executor is None:
            cls._local_sandbox_executor = LocalSandboxExecutor()
        return cls._local_sandbox_executor

    @classmethod
    def _get_e2b_executor(cls) -> RemoteExecutor:
        if cls._e2b_executor is None:
            cls._e2b_executor = E2BExecutor()
        return cls._e2b_executor

    @classmethod
    def _get_docker_executor(cls) -> RemoteExecutor:
        if cls._docker_executor is None:
            cls._docker_executor = DockerExecutor()
        return cls._docker_executor

    @classmethod
    def _get_opensandbox_executor(cls) -> RemoteExecutor:
        if cls._opensandbox_executor is None:
            cls._opensandbox_executor = OpenSandboxExecutor()
        return cls._opensandbox_executor

    @classmethod
    def _get_execd_executor(cls) -> RemoteExecutor:
        if cls._execd_executor is None:
            from .execd.execd_executor import ExecdExecutor

            cls._execd_executor = ExecdExecutor()
        return cls._execd_executor

    @classmethod
    def _get_native_executor(cls) -> NativeSandboxExecutor:
        if cls._native_executor is None:
            cls._native_executor = NativeSandboxExecutor()
        return cls._native_executor

    @classmethod
    async def eval_with_tools_async(
        cls,
        code: str,
        _locals: dict[str, Any],
        state: AgentState,
        thread_id: Optional[str] = None,
        apps_list: Optional[List[str]] = None,
        mode: Optional[Literal['local', 'e2b', 'opensandbox', 'execd']] = None,
        plan: Optional[ExecutionPlan] = None,
        variable_manager: Optional[Any] = None,
        keep_listing_vars: bool = False,
        execution_timeout: Optional[float] = None,
        raise_on_timeout: Optional[bool] = None,
        *,
        calls_subagent: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Execute code with async tools available in the local namespace.

        Args:
            code: Python code to execute
            _locals: Local variables/context for execution
            state: AgentState instance with variables_manager
            thread_id: Thread ID for sandbox caching (optional)
            apps_list: List of app names for parsing tool names correctly (optional)
            mode: Execution mode ('local', 'e2b', or 'opensandbox'). If None, uses
                ``plan.python_backend`` when a plan is given, else settings.
            plan: Resolved ExecutionPlan; its ``python_backend`` selects the
                Python execution path unless ``mode`` is given explicitly.
            variable_manager: Variable manager to record new variables into.
                Defaults to ``state.variables_manager`` (preserves prior behavior).
            keep_listing_vars: Keep find_tools listing markdown among the block's
                variables (function-calling reads the reply from there). Default
                strips it, as before.
            execution_timeout: Optional local or execd block deadline, independent
                of the child agent's Python block deadline.
            calls_subagent: Reserve time within the block for sub-agent timeout replies.

        Returns:
            Tuple of (execution result, new variables dictionary)
        """
        original_keys = set(_locals.keys())

        # Single enforcement point for advanced_features.max_tool_calls_per_run.
        # Every tool the agent can call — registry, MCP/SDK providers, plain
        # python tools, skills, runtime filesystem/shell, find_tools, todos,
        # agent delegation — reaches generated code through this namespace, on
        # both the CugaLite and supervisor graphs. Charging here rather than at
        # each registration site means a newly added tool cannot silently escape
        # the budget.
        #
        # Only coroutine functions are charged: every real tool is async by this
        # point (make_tool_awaitable), while plain callables carried in _locals
        # are variables from earlier blocks and must not be counted or made
        # awaitable. Names starting with '_' are internal injections.
        _locals = {
            key: counted_tool_call(value)
            if inspect.iscoroutinefunction(value) and not key.startswith('_')
            else value
            for key, value in _locals.items()
        }

        # Open a fresh per-block budget. This runs once per executed code block
        # on every path, so max_tool_calls_per_block breaks a tight loop early
        # and hands control back while the run budget is still spendable.
        ToolCallTracker.seed_block_budget()

        skills_on = _skills_enabled_for_run(state)
        return await cls._eval_with_tools_async_impl(
            code,
            _locals,
            state,
            original_keys,
            thread_id=thread_id,
            apps_list=apps_list,
            mode=mode,
            plan=plan,
            variable_manager=variable_manager,
            skills_on=skills_on,
            keep_listing_vars=keep_listing_vars,
            execution_timeout=execution_timeout,
            raise_on_timeout=raise_on_timeout,
            calls_subagent=calls_subagent,
        )

    @classmethod
    async def _eval_with_tools_async_impl(
        cls,
        code: str,
        _locals: dict[str, Any],
        state: AgentState,
        original_keys: set[str],
        *,
        thread_id: Optional[str] = None,
        apps_list: Optional[List[str]] = None,
        mode: Optional[Literal['local', 'e2b', 'opensandbox', 'execd']] = None,
        plan: Optional[ExecutionPlan] = None,
        variable_manager: Optional[Any] = None,
        skills_on: bool,
        keep_listing_vars: bool = False,
        execution_timeout: Optional[float] = None,
        raise_on_timeout: Optional[bool] = None,
        calls_subagent: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        result = ""

        if mode is None:
            if plan is not None:
                # The plan already folds in execution.python_backend, sandbox_mode and
                # the Manage UI toggle, with an explicit python_backend winning — so it
                # alone decides, and "local" here stays local even with execd on.
                mode = plan.python_backend if plan.python_backend in ('e2b', 'execd') else 'local'
            elif execd_connection.execd_active():
                mode = 'execd'
            else:
                mode = 'e2b' if settings.advanced_features.e2b_sandbox else 'local'

        # Force local execution for short find_tools or load_skill calls — E2B
        # cannot reach these tools from its sandbox. execd can: every callable is
        # answered by CUGA over the tool callback, so the whole block stays in the
        # sandbox, including any agent code around the call.
        code_lines = [line.strip() for line in code.split('\n') if line.strip()]
        forced_local = False
        if mode != 'execd':
            if len(code_lines) <= 3 and 'await find_tools' in code:
                mode = 'local'
                forced_local = True
            if skills_on and 'load_skill' in code:
                mode = 'local'
                forced_local = True

        # INFO only under execd, where the route is worth seeing; every local block would flood the log.
        logger.log(
            "INFO" if mode == 'execd' else "DEBUG",
            f"[execd:route] eval_with_tools_async mode={mode} thread={thread_id} "
            f"code_lines={len(code_lines)}"
            + (" (forced local: find_tools/load_skill)" if forced_local else ""),
        )
        should_raise_on_timeout = (
            (execution_timeout is not None) if raise_on_timeout is None else raise_on_timeout
        )
        if execution_timeout is not None and mode != 'local' and should_raise_on_timeout:
            raise ValueError("Delegation execution_timeout requires mode='local'")

        # opensandbox: Python runs locally with run_command in context (forwarded to sandbox)
        # Security checks must run for every execution mode, including E2B turns.
        try:
            SecurityValidator.validate_imports(code)
        except CodeSyntaxError as e:
            executor = cls._get_local_executor()
            return executor.format_error(e), {}

        tracker = ActivityTracker()
        fake_datetime = tracker.current_date if tracker.current_date and is_benchmark_mode() else None

        wrapped_code = CodeWrapper.wrap_code(code, fake_datetime=fake_datetime)

        # Skill flows often parse responses with regex helpers, so when skills
        # are enabled we expose `re` via `_internal_re`. We deliberately do
        # NOT inject it otherwise — it would push `context_locals` past the
        # `if not context_locals: return` short-circuit in
        # `SecurityValidator.validate_context_usage` and break plain unit
        # tests whose code has no other tool to reference. `os`/`sys`/
        # `subprocess` stay out of the namespace entirely (blocked by
        # `DANGEROUS_MODULE_NAMES`); `re` is not on that list and is in the
        # agent's allowed-imports prompt allowlist anyway.
        if skills_on:
            import re

            _locals['_internal_re'] = re

        SecurityValidator.validate_wrapped_code(wrapped_code)

        # Each block's namespace is rebuilt from the variables manager, so a
        # variable this block reassigns must be written back like a new one;
        # otherwise the next block sees its old value.
        prior_values = VariableUtils.snapshot_values(_locals, original_keys, code=code)

        try:
            if mode in ('e2b', 'execd'):
                executor = cls._get_e2b_executor() if mode == 'e2b' else cls._get_execd_executor()
                # Only execd accepts a per-block deadline. e2b always applies
                # advanced_features.sandbox_execution_timeout, also to sub-agent blocks.
                timeout_override = (
                    {"execution_timeout": execution_timeout}
                    if mode == 'execd' and execution_timeout is not None
                    else {}
                )
                if mode == 'execd' and calls_subagent:
                    timeout_override["calls_subagent"] = True
                result, parsed_locals = await executor.execute_for_cuga_lite(
                    wrapped_code=wrapped_code,
                    context_locals=_locals,
                    state=state,
                    thread_id=thread_id,
                    apps_list=apps_list,
                    **timeout_override,
                )
                _locals.update(parsed_locals)
            else:
                executor = cls._get_local_executor()
                block_timeout = (
                    execution_timeout
                    if execution_timeout is not None
                    else settings.advanced_features.sandbox_execution_timeout
                )
                with use_subagent_wait_deadline(
                    subagent_wait_deadline(block_timeout) if calls_subagent else None
                ):
                    result = await executor.execute(
                        wrapped_code=wrapped_code,
                        context_locals=_locals,
                        timeout=block_timeout,
                        **({"raise_on_timeout": True} if should_raise_on_timeout else {}),
                    )

        except Exception as e:
            if isinstance(e, CodeExecutionTimeout):
                raise
            executor = cls._get_local_executor()
            available_tools = [
                name for name, value in _locals.items() if callable(value) and not name.startswith('_')
            ]
            result = executor.format_error(e, available_tools=available_tools, code=code)

        # Variables that should always be included even if they existed before.
        # Task todos are not stored here — they are shown in the todos system prompt section.
        # find_tools `tools_output` is stripped below — discovery text is not kept as a variable.
        changed_keys = VariableUtils.changed_keys(_locals, prior_values)
        always_include_keys = {'result', 'results', 'output', 'outputs'} | changed_keys

        new_vars = VariableUtils.filter_new_variables(
            _locals, original_keys, always_include_keys=always_include_keys
        )

        # Strip the skills-only injection so it never surfaces in the agent's
        # variables summary (skill flows reference it but it isn't user data).
        new_vars.pop('_internal_re', None)

        if skills_on:
            new_vars = VariableUtils.strip_todo_confirmation_only_vars(new_vars)

        new_vars = VariableUtils.strip_tools_output_var(new_vars, code)

        new_vars = VariableUtils.reorder_variables_by_print(new_vars, code)

        # TODO: Uncomment this when we have a way to handle single-letter variable names inside loops etc.
        # new_vars = VariableUtils.filter_single_letter_variables(new_vars)

        # Limit variables to keep based on configuration
        keep_last_n = settings.advanced_features.code_executor_keep_last_n
        # The limit applies only to the block's new variables: a reassigned one
        # must always be written back, or the next block sees its old value.
        changed_vars = {k: v for k, v in new_vars.items() if k in changed_keys}
        new_vars = VariableUtils.limit_variables_to_keep(
            {k: v for k, v in new_vars.items() if k not in changed_keys}, keep_last_n
        )
        new_vars.update(changed_vars)
        if not keep_listing_vars:
            new_vars = _omit_find_tools_listing_vars(new_vars)

        # Format/trim the output before adding variables
        result = format_execution_output(result)

        # Add variables summary to the formatted output
        result = VariableUtils.add_variables_to_manager(
            new_vars,
            variable_manager if variable_manager is not None else state.variables_manager,
            result,
            skip_summary_keys={'todos'},
        )

        return result, new_vars

    @classmethod
    def _wrap_code_for_code_agent(cls, code: str, fake_datetime: Optional[str] = None) -> str:
        """Wrap code for CodeAgent execution."""
        SecurityValidator.validate_syntax(code)
        wrapped_code = CodeWrapper.wrap_code_for_code_agent(code, fake_datetime=fake_datetime)
        SecurityValidator.validate_dangerous_modules(wrapped_code)
        # Route the CodeAgent path through the strict validator too (GHSA-w5rx / C-2).
        # validate_dangerous_modules alone permits dunder traversal — e.g.
        # json.dumps.__globals__['__builtins__']['__import__']('os') — which reads
        # os.environ with no obfuscation. The strict pass rejects dunder attributes.
        SecurityValidator.validate_wrapped_code(wrapped_code)
        return wrapped_code

    @classmethod
    def _prepare_locals_for_code_agent(cls, state: AgentState) -> dict[str, Any]:
        """Prepare local variables for CodeAgent execution."""
        # Build call_api function internally
        call_api_function = CallApiHelper.create_local_call_api_function()
        _locals = {'call_api': call_api_function}

        if state.variables_manager:
            for var_name in state.variables_manager.get_variable_names():
                var_value = state.variables_manager.get_variable(var_name)
                if var_value is not None:
                    _locals[var_name] = var_value

        return _locals

    @classmethod
    async def _execute_remotely_for_code_agent(
        cls, wrapped_code: str, state: AgentState, mode: Literal['e2b', 'docker', 'opensandbox']
    ) -> tuple[str, dict[str, Any]]:
        """Execute wrapped code in remote executor for CodeAgent."""
        try:
            if mode == 'e2b':
                executor = cls._get_e2b_executor()
            elif mode == 'opensandbox':
                executor = cls._get_opensandbox_executor()
            else:  # docker
                executor = cls._get_docker_executor()

            result = await executor.execute_for_code_agent(
                wrapped_code=wrapped_code,
                state=state,
                thread_id=state.thread_id if hasattr(state, 'thread_id') else None,
            )
            return result, {}
        except Exception as e:
            logger.error(f"Error executing code in {mode}: {e}")
            return f"Error during execution: {repr(e)}", {}

    @classmethod
    async def _execute_locally_for_code_agent(
        cls, wrapped_code: str, context_locals: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Execute wrapped code locally for CodeAgent."""
        try:
            executor = cls._get_local_executor()
            result = await executor.execute(
                wrapped_code=wrapped_code,
                context_locals=context_locals,
                timeout=settings.advanced_features.sandbox_execution_timeout,
            )
            return result, {}
        except Exception as e:
            logger.error(f"Error executing code: {e}")
            executor = cls._get_local_executor()
            available_tools = [
                name for name, value in context_locals.items() if callable(value) and not name.startswith('_')
            ]
            return executor.format_error(e, available_tools=available_tools, code=wrapped_code), {}

    @classmethod
    async def eval_for_code_agent(
        cls,
        code: str,
        state: AgentState,
        mode: Optional[Literal['local', 'e2b', 'docker', 'opensandbox']] = None,
    ) -> tuple[str, dict[str, Any]]:
        """Execute code for CodeAgent - expects JSON output on last line only.

        This is different from eval_with_tools_async in that:
        1. Does NOT automatically capture all new variables
        2. Expects code to print JSON on last line: {"variable_name": "...", "description": "...", "value": ...}
        3. Progress prints are preserved in output
        4. Runs the same strict security validation as the interactive path
           (dunder traversal and the forbidden calls/attrs are rejected here too)

        Args:
            code: Python code to execute
            state: AgentState instance with variables_manager
            mode: Execution mode ('local', 'e2b', 'docker', or 'opensandbox'). If None, uses settings.
            'opensandbox' is remapped to 'local' here because OpenSandboxExecutor.execute_for_code_agent is not implemented.

        Returns:
            Tuple of (execution result string, empty dict)
        """
        skills_on = _skills_enabled_for_run(state)
        if mode is None:
            if skills_on:
                if settings.advanced_features.e2b_sandbox:
                    mode = 'e2b'
                elif getattr(settings.advanced_features, 'opensandbox_sandbox', False):
                    mode = 'opensandbox'
                else:
                    mode = 'local'
            else:
                mode = 'e2b' if settings.advanced_features.e2b_sandbox else 'local'
        # When skills + opensandbox_sandbox we temporarily select opensandbox above; CodeAgent still
        # must not use OpenSandboxExecutor.execute_for_code_agent (it is not implemented — raises).
        # OpenSandbox remains for shell tools in CugaLite; CodeAgent Python runs locally like eval_with_tools_async.
        if mode == 'opensandbox':
            mode = 'local'

        tracker = ActivityTracker()
        fake_datetime = tracker.current_date if tracker.current_date and is_benchmark_mode() else None
        try:
            wrapped_code = cls._wrap_code_for_code_agent(code, fake_datetime=fake_datetime)
        except CodeSyntaxError as e:
            executor = cls._get_local_executor()
            return executor.format_error(e), {}

        if skills_on:
            if mode in ('e2b', 'docker'):
                return await cls._execute_remotely_for_code_agent(wrapped_code, state, mode)
        else:
            if mode in ('e2b', 'docker'):
                return await cls._execute_remotely_for_code_agent(wrapped_code, state, mode)
        context_locals = cls._prepare_locals_for_code_agent(state)
        return await cls._execute_locally_for_code_agent(wrapped_code, context_locals)

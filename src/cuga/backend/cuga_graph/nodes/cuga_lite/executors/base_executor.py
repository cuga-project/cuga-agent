from abc import ABC, abstractmethod
from typing import Any, Optional
from cuga.backend.cuga_graph.state.agent_state import AgentState


class CodeExecutionTimeout(TimeoutError):
    """The executor's deadline expired, rather than a tool's own timeout."""


class BlockPause(BaseException):
    """A tool ended the code block so that the run can pause (for example, for a user interaction).

    A ``BaseException`` on purpose: the generated code's ``except Exception`` cannot catch it, so the
    statements after the call do not run. The local executor keeps the variables that the block computed
    before the call and re-raises the pause. ``CodeExecutor`` then sets ``output`` (what the block printed,
    with the variables summary) and ``new_vars``, and re-raises it to the sandbox node.
    """

    output: str = ""
    new_vars: Optional[dict] = None


class BaseExecutor(ABC):
    """Base interface for code executors."""

    @abstractmethod
    async def execute(
        self,
        wrapped_code: str,
        context_locals: dict[str, Any],
        timeout: int = 30,
    ) -> str:
        """Execute wrapped code and return stdout result.

        Args:
            wrapped_code: Wrapped Python code to execute
            context_locals: Dictionary of variables and tools
            timeout: Execution timeout in seconds

        Returns:
            Execution result string (stdout)

        Raises:
            Exception: For any execution errors
        """
        pass

    @abstractmethod
    def format_error(
        self,
        error: Exception,
        available_tools: Optional[list[str]] = None,
        code: Optional[str] = None,
    ) -> str:
        """Format an error for display.

        Args:
            error: The exception to format
            available_tools: Names of tools/functions present in the execution
                namespace, used to correct fabricated tool-name NameErrors.
            code: The code that raised the error; used to distinguish
                fabricated tool usage (calls and assignment-RHS aliases) from
                undefined-variable references.

        Returns:
            Formatted error string
        """
        pass


class RemoteExecutor(ABC):
    """Base interface for remote code executors (E2B, Docker, etc)."""

    @abstractmethod
    async def execute_for_cuga_lite(
        self,
        wrapped_code: str,
        context_locals: dict[str, Any],
        state: AgentState,
        thread_id: Optional[str] = None,
        apps_list: Optional[list[str]] = None,
    ) -> tuple[str, dict[str, Any]]:
        """Execute code for cuga_lite mode (captures all variables).

        Args:
            wrapped_code: Wrapped Python code to execute
            context_locals: Dictionary of variables and tools
            state: AgentState instance
            thread_id: Thread ID for sandbox caching
            apps_list: List of app names for parsing tool names

        Returns:
            Tuple of (execution result, new variables dictionary)
        """
        pass

    @abstractmethod
    async def execute_for_code_agent(
        self,
        wrapped_code: str,
        state: AgentState,
        thread_id: Optional[str] = None,
    ) -> str:
        """Execute code for CodeAgent mode (expects JSON on last line).

        Args:
            wrapped_code: Wrapped Python code to execute
            state: AgentState instance
            thread_id: Thread ID for sandbox caching

        Returns:
            Execution result string (stdout)
        """
        pass

"""
CUGA SDK - Simple interface for using CugaAgent

This module provides a clean, minimal API for using CUGA's agent capabilities.
The agent is built on LangGraph and can be used as a compiled graph or invoked directly.

Basic Example:
    ```python
    from cuga.sdk import CugaAgent
    from langchain_core.tools import tool

    # Define your tools
    @tool
    def search_database(query: str) -> str:
        '''Search the database for information'''
        return "Database results for: " + query

    # Create and run the agent
    agent = CugaAgent(tools=[search_database])
    result = await agent.invoke("Find all users in the database")
    print(result)
    ```

Tool Approval Example (with HITL):
    ```python
    from cuga.sdk import CugaAgent
    from langchain_core.tools import tool
    from datetime import datetime
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import (
        ActionResponse, ActionType
    )

    @tool
    def delete_database(table: str) -> str:
        '''Delete a database table'''
        return f"Deleted table: {table}"

    # Create agent
    agent = CugaAgent(tools=[delete_database])

    # Add tool approval policy
    await agent.policies.add_tool_approval(
        name="Approve Deletions",
        required_tools=["delete_database"],
        approval_message="This will delete data. Please confirm."
    )

    # Invoke - will interrupt if approval needed
    thread_id = "user-123"
    result = await agent.invoke("Delete the users table", thread_id=thread_id)

    # Check if interrupted for approval
    if "Execution paused for approval" in result:
        # Create approval response
        approval = ActionResponse(
            action_id="tool_approval",
            response_type=ActionType.CONFIRMATION,
            confirmed=True,  # or False to deny
            timestamp=datetime.now().isoformat(),
            user_id=thread_id,
            session_id=thread_id
        )

        # Resume execution with approval (use None as message to resume)
        result = await agent.invoke(None, thread_id=thread_id, action_response=approval)

    print(result)
    ```
"""

from typing import Callable, Iterator, List, Optional, Dict, Any, Union, TYPE_CHECKING, Tuple
import asyncio
import json
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from loguru import logger
from pydantic import BaseModel, Field, field_validator
from langchain_core.tools import BaseTool
from langchain_core.language_models import BaseChatModel
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import RunnableConfig
from cuga.backend.observability.openlit_init import init_openlit, set_session_attribute
from cuga.backend.observability.otel.bootstrap import init_otel
from cuga.config import settings

if TYPE_CHECKING:
    from langgraph.checkpoint.base import BaseCheckpointSaver

    from cuga.backend.cuga_graph.nodes.answer.answer_function import FinalAnswerConfig
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.base import ToolProviderInterface
    from cuga.backend.cuga_graph.nodes.cuga_lite.shortlister import Shortlister
    from cuga.backend.cuga_graph.policy.configurable import PolicyConfigurable
    from cuga.backend.cuga_graph.policy.models import PolicyDecision

from langchain_core.messages import BaseMessage

# Eager by necessity, unlike the lazy imports elsewhere in this module: pydantic
# resolves ``InvokeResult.receipt``'s annotation when the model class is built,
# and this module has no postponed annotations. Importing the module for
# ``RunReceipt`` also brings its siblings, so deferring those would buy nothing.
# Its own deps (langchain_core, pydantic, loguru) are already imported above.
from cuga.backend.cuga_graph.utils.run_receipt import (
    RunMetricsCollector,
    RunReceipt,
    build_run_receipt,
)

# Eager for the same reason (``InvokeResult.pending_interaction``). The module holds only the
# public user-interaction models (pydantic) and imports nothing from CugaLite.
from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import (
    InteractionPendingError,
    InteractionResume,
    InteractionResumeError,
    PendingInteraction,
)

_llm_manager_instance = None

# Stream driver tasks whose cleanup outlived the grace period. The event loop holds only weak
# references to tasks, so this set keeps each one alive until it finishes (see CugaAgent.stream).
_DETACHED_STREAM_DRIVERS: set = set()

# Guards each agent's ``_interaction_resume_claims`` (thread id -> task). Never held across an await.
_RESUME_CLAIMS_LOCK = threading.Lock()


@contextmanager
def _interaction_resume_claim(
    agent: Any, thread_id: Optional[str], action_response: Optional[Any], resume: Optional[InteractionResume]
) -> Iterator[None]:
    """Let one resume of a thread's user interaction run at a time, from its check to the end of its run.

    The single-use check reads the checkpoint, and the run consumes the interaction later. Two resumes of the
    same interaction that start together would both pass the check, and the tool calls after the interaction
    would run twice. While one resume of a thread runs, another resume of that thread is refused with
    ``InteractionResumeError`` before it reads or changes anything. The claim holds within this process: one
    process must serve the resumes of a thread. ``invoke()`` called again inside the hooks run of the same
    resume (the same asyncio task) already holds the claim. Other messages and responses are not affected.
    """
    from cuga.backend.cuga_graph.utils.nodes_names import ActionIds

    resumes = resume is not None or getattr(action_response, "action_id", None) == ActionIds.USER_INTERACTION
    if not thread_id or not resumes:
        yield
        return
    owner = asyncio.current_task() or object()
    with _RESUME_CLAIMS_LOCK:
        claims = agent.__dict__.setdefault("_interaction_resume_claims", {})
        if thread_id in claims and claims[thread_id] is not owner:
            raise InteractionResumeError(
                f"Another resume of the user interaction on thread {thread_id} is running. "
                "An interaction can be resumed once; this resume changed nothing."
            )
        claimed = thread_id not in claims
        claims[thread_id] = owner
    try:
        yield
    finally:
        if claimed:
            with _RESUME_CLAIMS_LOCK:
                claims.pop(thread_id, None)


async def _holding_resume_claim(
    agent: Any,
    thread_id: Optional[str],
    action_response: Optional[Any],
    resume: Optional[InteractionResume],
    updates: Any,
):
    """``updates`` of one ``stream()``, read while the stream holds the thread's resume claim (see above)."""
    from contextlib import aclosing

    with _interaction_resume_claim(agent, thread_id, action_response, resume):
        async with aclosing(updates) as inner:
            async for update in inner:
                yield update


def _get_llm_manager():
    global _llm_manager_instance
    if _llm_manager_instance is None:
        from cuga.backend.llm.models import LLMManager

        _llm_manager_instance = LLMManager()
    return _llm_manager_instance


def __getattr__(name: str):
    if name == "llm_manager":
        return _get_llm_manager()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class InvokeResult(BaseModel):
    """Result from CugaAgent.invoke() containing answer and metadata."""

    answer: str = Field(default="", description="The agent's final answer")
    tool_calls: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="List of tool calls made during execution (when track_tool_calls is enabled)",
    )
    sources: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Citation sources for the answer: [{n, cite_id, filename, page, "
        "section_path, scope, snippet, score, query, support}] — populated when knowledge "
        "citations are enabled and the answer cites retrieved chunks. "
        "section_path and score are optional (omitted when absent); support "
        "(supported | contradicted | not_stated) is present when the citation check judged the "
        "source: every cited source with knowledge.citation_check 'llm', and citations reused "
        "from an earlier turn with 'reused' (the default); support_quote holds the passage the verdict rests on. Stream "
        "consumers: the FinalAnswerAgent node update carries both final_answer "
        "and sources.",
    )
    thread_id: Optional[str] = Field(default=None, description="Thread ID used for this invocation")
    error: Optional[str] = Field(default=None, description="Error message if execution failed")
    variables: Dict[str, Any] = Field(
        default_factory=dict,
        description="Variables computed by the sub-agent, bridged to the Supervisor's namespace",
    )
    if TYPE_CHECKING:
        policy_decisions: List[PolicyDecision]
    else:
        policy_decisions: List[Any] = Field(
            default_factory=list,
            description="Ordered policy decisions made during this invocation",
        )

    @field_validator("policy_decisions", mode="before")
    @classmethod
    def _parse_policy_decisions(cls, value):
        """Keep SDK imports lazy while returning typed public decisions."""
        if not value:
            return []

        from cuga.backend.cuga_graph.policy.models import PolicyDecision

        return [PolicyDecision.model_validate(item) for item in value]

    receipt: Optional[RunReceipt] = Field(
        default=None,
        description="Per-run token/cost/timing receipt (populated when advanced_features.run_receipt is enabled)",
    )
    hook_events: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Lifecycle hook events of this invocation (hook, summary, outcome, message, details), "
        "when CugaAgent(hooks=...) is set",
    )
    pending_interaction: Optional[PendingInteraction] = Field(
        default=None,
        description="Set when a tool paused the run for a user interaction (it returned UserInteraction; "
        "only tools marked with metadata={'user_interaction': True} can). "
        "Resume with invoke(None, thread_id=..., resume=InteractionResume(id=..., status=..., result=...)).",
    )

    def __str__(self) -> str:
        """Return the answer when converting to string for backward compatibility."""
        return self.answer


def _policy_decisions_from_result(result: Any, metadata_key: str) -> list[dict[str, Any]]:
    """Read the public decision trail from an invocation's existing metadata."""
    from cuga.backend.cuga_graph.policy.observability import serialize_policy_decisions

    metadata = result.get(metadata_key, {}) if isinstance(result, dict) else getattr(result, metadata_key, {})
    return serialize_policy_decisions(metadata)


def _record_denied_policy_decision(metadata: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Record an SDK-wrapper denial using the same stored approval metadata."""
    from cuga.backend.cuga_graph.policy.models import PolicyDecisionOutcome
    from cuga.backend.cuga_graph.policy.observability import (
        append_policy_decisions,
        decision_from_metadata,
    )

    updated = dict(metadata or {})
    append_policy_decisions(
        updated,
        [decision_from_metadata(updated, outcome=PolicyDecisionOutcome.DENIED)],
    )
    return updated


def _begin_citation_turn(thread_id: str) -> None:
    """Start a citation turn for a new user message, in invoke() and stream() alike: an id from
    an earlier turn then counts as reused (checked, kept only when supported), and the
    search-before-citing retry may fire once in this turn. Never raises."""
    try:
        from cuga.backend.knowledge.sources import begin_ledger_turn

        begin_ledger_turn(thread_id)
    except Exception:
        pass


def _reset_policy_decisions(metadata: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Start a new SDK turn without carrying the previous turn's decision trail."""
    updated = dict(metadata or {})
    updated["policy_decisions"] = []
    return updated


class PoliciesManager:
    """
    Manager for policy operations on a CugaAgent instance.

    Provides a clean API for adding, removing, and managing policies.

    Example:
        ```python
        agent = CugaAgent(tools=[my_tool])

        # Add an intent blocker
        agent.policies.add_intent_guard(
            name="Block Delete Operations",
            keywords=["delete", "remove"],
            response="Deletion operations are not allowed."
        )

        # Add a playbook
        agent.policies.add_playbook(
            name="Customer Onboarding",
            keywords=["onboard", "signup"],
            content="# Customer Onboarding Guide\n\n..."
        )

        # Delete a policy
        agent.policies.delete("policy_id_123")
        ```
    """

    def __init__(self, agent: Union["CugaAgent", "CugaSupervisor"]):
        """Initialize policies manager with reference to agent or supervisor."""
        self._agent = agent
        self._fs_sync = None
        self._auto_load_done = False
        self._auto_load_files_done = False
        self._auto_load_retry_files = None
        self._ensure_lock = asyncio.Lock()

    def _agent_tool_provider(self) -> "Optional[ToolProviderInterface]":
        """Return tool_provider when the host exposes one (CugaAgent, optional CugaSupervisor)."""
        return getattr(self._agent, "tool_provider", None)

    def _invalidate_toolguard_runtime(self) -> None:
        """Invalidate ToolGuard runtime/cache if the agent provider supports it."""
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import invalidate_toolguard_provider

        provider = self._agent_tool_provider()
        if provider is not None:
            invalidate_toolguard_provider(provider)

    def _attach_policy_storage_to_toolguard(self) -> None:
        """Attach current policy storage to the ToolGuard provider wrapper if available."""
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import configure_toolguard_provider

        provider = self._agent_tool_provider()
        if provider is None:
            return
        if (
            hasattr(self._agent, "_policy_system")
            and self._agent._policy_system is not None
            and hasattr(self._agent._policy_system, "storage")
        ):
            configure_toolguard_provider(
                provider,
                policy_storage=self._agent._policy_system.storage,
            )

    async def _ensure_policy_system(self) -> "Optional[PolicyConfigurable]":
        """Ensure policy system is initialized if enabled.

        The implicit folder auto-load (triggered when *auto_load_policies* is True)
        scans the folder once per policy-system instance. Retryable file/storage
        failures retry only failed files; reconciliation failures retry reconciliation
        without reloading successful policies. After success, later calls skip both.
        Use :meth:`load_from_folder` or :meth:`sync_from_filesystem` to force a
        full reload at any time.

        Returns:
            PolicyConfigurable if enabled, None if disabled via settings.policy.enabled
        """
        from cuga.config import settings
        from cuga.backend.cuga_graph.policy.configurable import PolicyConfigurable

        if not settings.policy.enabled:
            return None

        # Not re-entrant: code called from here must not call _ensure_policy_system()
        # unconditionally (clear() / load_from_folder() only do so when _policy_system is None).
        async with self._ensure_lock:
            if not hasattr(self._agent, '_policy_system') or self._agent._policy_system is None:
                self._agent._policy_system = PolicyConfigurable()
                await self._agent._policy_system.initialize()
                self._auto_load_done = False
                self._auto_load_files_done = False
                self._auto_load_retry_files = None

                # Initialize filesystem sync if enabled and .cuga folder is configured
                # Initialize filesystem sync if enabled
                import os

                if self._agent._filesystem_sync and self._agent.cuga_folder:
                    from cuga.backend.cuga_graph.policy.filesystem_sync import PolicyFilesystemSync

                    self._fs_sync = PolicyFilesystemSync(cuga_folder=self._agent.cuga_folder)
                    logger.debug(f"Initialized filesystem sync for {self._agent.cuga_folder}")

            # Reset/clear all existing policies if requested (must be outside the init block)
            # This ensures reset works even when policy system is already initialized
            # Only reset ONCE during initialization, then clear the flag
            if self._agent._reset_policy_storage:
                try:
                    logger.info("Resetting policy storage - clearing all existing policies")
                    await self.clear()
                    logger.info("✅ Policy storage reset complete")
                    # Clear the flag so we don't reset again on subsequent calls
                    self._agent._reset_policy_storage = False
                except Exception as e:
                    logger.error(f"Failed to reset policy storage: {e}")
                    raise e

            # Auto-load policies from .cuga folder if enabled
            # BUT skip auto-load if we just reset the storage (to keep it clean)
            if self._agent._auto_load_policies and not self._agent._reset_policy_storage:
                if not self._auto_load_done:
                    try:
                        # Resolve to absolute path for clarity in logs
                        import os

                        folder_path = os.path.abspath(self._agent.cuga_folder)
                        cwd = os.getcwd()

                        logger.debug(f"Checking for policy folder: {self._agent.cuga_folder}")
                        logger.debug(f"  Current working directory: {cwd}")
                        logger.debug(f"  Resolved absolute path: {folder_path}")

                        if os.path.exists(folder_path):
                            load_result = {"errors": [], "storage_errors": [], "io_errors": []}
                            if not self._auto_load_files_done:
                                load_result = await self.load_from_folder(
                                    self._agent.cuga_folder,
                                    _retry_files=self._auto_load_retry_files,
                                )
                                self._auto_load_retry_files = load_result.get("retry_files")
                                self._auto_load_files_done = not (
                                    load_result.get("storage_errors") or load_result.get("io_errors")
                                )
                            logger.info(
                                f"Auto-loaded policies from {self._agent.cuga_folder} (resolved: {folder_path})"
                            )

                            # Validate and sync: ensure filesystem and storage are in sync
                            sync_errors = []
                            if self._fs_sync:
                                sync_result = await self._validate_and_sync(
                                    self._agent._policy_system.storage, folder_path
                                )
                                sync_errors = sync_result.get("errors", [])
                                if (
                                    sync_result['removed']
                                    or sync_result['added_to_storage']
                                    or sync_result['added_to_filesystem']
                                ):
                                    logger.info(
                                        f"Sync validation complete: "
                                        f"removed={sync_result['removed']}, "
                                        f"added_to_storage={sync_result['added_to_storage']}, "
                                        f"added_to_filesystem={sync_result['added_to_filesystem']}"
                                    )

                            # Permanent parse errors (bad frontmatter, unknown type) do not
                            # block the latch — retrying them recreates #804. File-access,
                            # storage or sync errors leave it unset so the next call retries.
                            retry_errors = [
                                *load_result.get("storage_errors", []),
                                *load_result.get("io_errors", []),
                                *sync_errors,
                            ]
                            if retry_errors:
                                logger.warning(
                                    f"Policy auto-load encountered {len(retry_errors)} retryable error(s); "
                                    "will retry on next call"
                                )
                            else:
                                self._auto_load_done = True
                                if load_result.get("errors"):
                                    logger.warning(
                                        f"Policy auto-load skipped "
                                        f"{len(load_result['errors'])} invalid file(s); "
                                        "fix them and call load_from_folder() to reload"
                                    )
                        else:
                            logger.warning(
                                f"Policy folder not found: {self._agent.cuga_folder} (resolved: {folder_path})"
                            )
                            logger.warning(f"  Current directory: {cwd}")
                            logger.warning("  Skipping auto-load")
                    except Exception as e:
                        logger.error(f"Failed to auto-load policies from {self._agent.cuga_folder}: {e}")
                        raise e
                else:
                    logger.debug("Policy folder auto-load already completed for this agent; skipping")

            self._attach_policy_storage_to_toolguard()
            return self._agent._policy_system

    async def add_intent_guard(
        self,
        name: str,
        description: str = "",
        keywords: Optional[List[str]] = None,
        intent_examples: Optional[List[str]] = None,
        response: str = "This action is not allowed.",
        response_type: str = "natural_language",
        priority: int = 50,
        enabled: bool = True,
        allow_override: bool = False,
        policy_id: Optional[str] = None,
    ) -> str:
        """
        Add an Intent Guard policy (blocker).

        Args:
            name: Policy name
            description: Policy description
            keywords: List of keywords to trigger on (uses OR operator by default)
            intent_examples: List of example intents for semantic matching
            response: Response message when guard triggers
            response_type: Response type ("natural_language", "json", or "template")
            priority: Priority (higher = checked first)
            enabled: Whether policy is enabled
            allow_override: Whether user can override this guard
            policy_id: Optional custom ID (auto-generated if not provided)

        Returns:
            Policy ID

        Example:
            ```python
            policy_id = await agent.policies.add_intent_guard(
                name="Block Delete",
                keywords=["delete", "remove", "erase"],
                response="Deletion operations are not permitted."
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import (
            IntentGuard,
            IntentGuardResponse,
            KeywordTrigger,
            NaturalLanguageTrigger,
        )

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping add_intent_guard")
            return None

        triggers = []
        if keywords:
            triggers.append(
                KeywordTrigger(
                    value=keywords,
                    target="intent",
                    case_sensitive=False,
                    operator="or",
                )
            )

        if intent_examples:
            triggers.append(
                NaturalLanguageTrigger(
                    value=intent_examples,
                    target="intent",
                    threshold=0.7,
                )
            )

        policy = IntentGuard(
            id=policy_id or f"intent_guard_{uuid.uuid4().hex[:8]}",
            name=name,
            description=description or f"Intent guard: {name}",
            triggers=triggers,
            response=IntentGuardResponse(
                # Map old response types to new ones if necessary, but "natural_language" is supported
                response_type=response_type
                if response_type in ["natural_language", "json", "template"]
                else "natural_language",
                content=response,
            ),
            allow_override=allow_override,
            priority=priority,
            enabled=enabled,
        )

        await policy_system.storage.add_policy(policy)
        await policy_system.initialize()  # Reload policies

        # Save to filesystem if sync is enabled
        if self._fs_sync:
            try:
                self._fs_sync.save_policy_to_file(policy)
                logger.debug(f"Saved policy '{policy.id}' to filesystem")
            except Exception as e:
                logger.warning(f"Failed to save policy to filesystem: {e}")

        logger.info(f"Added Intent Guard policy: {policy.id}")
        return policy.id

    async def add_playbook(
        self,
        name: str,
        content: str,
        description: str = "",
        keywords: Optional[List[str]] = None,
        natural_language_trigger: Optional[List[str]] = None,
        threshold: float = 0.7,
        priority: int = 50,
        enabled: bool = True,
        policy_id: Optional[str] = None,
    ) -> str:
        """
        Add a Playbook policy (guidance).

        Args:
            name: Policy name
            content: Markdown content of the playbook
            description: Policy description
            keywords: List of keywords to trigger on (uses OR operator by default)
            natural_language_trigger: Natural language description for semantic matching
            threshold: Similarity threshold for NL matching (0.0-1.0)
            priority: Priority (higher = checked first)
            enabled: Whether policy is enabled
            policy_id: Optional custom ID (auto-generated if not provided)

        Returns:
            Policy ID

        Example:
            ```python
            policy_id = await agent.policies.add_playbook(
                name="Customer Onboarding",
                keywords=["onboard", "signup", "register"],
                content="# Customer Onboarding\n\n1. Verify email\n2. Create account..."
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import (
            Playbook,
            KeywordTrigger,
            NaturalLanguageTrigger,
        )

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping add_playbook")
            return None

        triggers = []
        if keywords:
            triggers.append(
                KeywordTrigger(
                    value=keywords,
                    target="intent",
                    case_sensitive=False,
                    operator="or",
                )
            )
        if natural_language_trigger:
            triggers.append(
                NaturalLanguageTrigger(
                    value=natural_language_trigger,
                    target="intent",
                    threshold=threshold,
                )
            )

        if not triggers:
            raise ValueError("Must provide either keywords or natural_language_trigger")

        policy = Playbook(
            id=policy_id or f"playbook_{uuid.uuid4().hex[:8]}",
            name=name,
            description=description or f"Playbook: {name}",
            triggers=triggers,
            markdown_content=content,
            steps=None,
            priority=priority,
            enabled=enabled,
        )
        try:
            await policy_system.storage.add_policy(policy)
            logger.info(f"✅ Added Playbook policy to storage: {policy.id}")

            # Reinitialize to ensure policy is loaded in memory
            await policy_system.initialize()
            logger.debug(f"Reinitialized policy system after adding {policy.id}")

            # Save to filesystem if sync is enabled
            if self._fs_sync:
                try:
                    self._fs_sync.save_policy_to_file(policy)
                    logger.debug(f"Saved policy '{policy.id}' to filesystem")
                except Exception as e:
                    logger.warning(f"Failed to save policy to filesystem: {e}")

            return policy.id
        except Exception as e:
            logger.error(f"Failed to add Playbook policy {policy.id}: {e}")
            raise

    async def add_tool_guide(
        self,
        name: str,
        content: str,
        target_tools: List[str],
        description: str = "",
        keywords: Optional[List[str]] = None,
        target_apps: Optional[List[str]] = None,
        prepend: bool = False,
        priority: int = 50,
        enabled: bool = True,
        policy_id: Optional[str] = None,
    ) -> str:
        """
        Add a Tool Guide policy.

        Args:
            name: Policy name
            content: Markdown content to add to tool descriptions
            target_tools: List of tool names to enrich (use ["*"] for all tools)
            description: Policy description
            keywords: List of keywords to trigger on (uses OR operator by default)
            target_apps: Optional list of app names to filter by
            prepend: Whether to prepend content (False = append)
            priority: Priority (higher = applied first)
            enabled: Whether policy is enabled
            policy_id: Optional custom ID (auto-generated if not provided)

        Returns:
            Policy ID

        Example:
            ```python
            policy_id = await agent.policies.add_tool_guide(
                name="Security Guidelines",
                content="## Security Notes\n\nAlways verify permissions...",
                target_tools=["*"],
                keywords=["sensitive", "secure"]
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import (
            ToolGuide,
            KeywordTrigger,
            AlwaysTrigger,
        )

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping add_tool_guide")
            return None

        triggers = []
        if keywords:
            triggers.append(
                KeywordTrigger(
                    value=keywords,
                    target="intent",
                    case_sensitive=False,
                    operator="or",
                )
            )
        else:
            # Default to always trigger if no keywords
            triggers.append(AlwaysTrigger())

        policy = ToolGuide(
            id=policy_id or f"tool_guide_{uuid.uuid4().hex[:8]}",
            name=name,
            description=description or f"Tool guide: {name}",
            triggers=triggers,
            target_tools=target_tools,
            target_apps=target_apps,
            guide_content=content,
            prepend=prepend,
            priority=priority,
            enabled=enabled,
        )
        await policy_system.storage.add_policy(policy)
        await policy_system.initialize()  # Reload policies

        # Save to filesystem if sync is enabled
        if self._fs_sync:
            try:
                self._fs_sync.save_policy_to_file(policy)
                logger.debug(f"Saved policy '{policy.id}' to filesystem")
            except Exception as e:
                logger.warning(f"Failed to save policy to filesystem: {e}")

        self._invalidate_toolguard_runtime()
        logger.info(f"Added Tool Guide policy: {policy.id}")
        return policy.id

    async def update_tool_guide(
        self,
        policy_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        guide_content: Optional[str] = None,
    ) -> str:
        """
        Update an existing Tool Guide policy's name, description, and/or guide content.

        Args:
            policy_id: ID of the existing Tool Guide policy to update
            name: New policy name (optional)
            description: New policy description (optional)
            guide_content: New guide content (optional)

        Returns:
            Policy ID

        Raises:
            ValueError: If policy not found or not a ToolGuide type

        Example:
            ```python
            await agent.policies.update_tool_guide(
                policy_id="tool_guide_abc123",
                name="Updated Policy Name",
                description="Updated description",
                guide_content="## Updated guide content"
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import ToolGuide

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping update_tool_guide")
            return None

        # Retrieve the existing policy
        existing_policy = await policy_system.storage.get_policy(policy_id)
        if existing_policy is None:
            raise ValueError(f"Policy with ID '{policy_id}' not found")

        # Verify it's a ToolGuide policy
        if not isinstance(existing_policy, ToolGuide):
            raise ValueError(
                f"Policy '{policy_id}' is not a ToolGuide policy (type: {type(existing_policy).__name__})"
            )

        # Create updated policy with new values (or keep existing if not provided)
        updated_policy = ToolGuide(
            id=existing_policy.id,
            name=name if name is not None else existing_policy.name,
            description=description if description is not None else existing_policy.description,
            guide_content=guide_content if guide_content is not None else existing_policy.guide_content,
            target_tools=existing_policy.target_tools,
            target_apps=existing_policy.target_apps,
            triggers=existing_policy.triggers,
            tool_guards=existing_policy.tool_guards,
            prepend=existing_policy.prepend,
            priority=existing_policy.priority,
            enabled=existing_policy.enabled,
            metadata=existing_policy.metadata,
        )

        # Update in storage
        await policy_system.storage.update_policy(updated_policy)
        await policy_system.initialize()  # Reload policies

        # Save to filesystem if sync is enabled
        if self._fs_sync:
            try:
                self._fs_sync.save_policy_to_file(updated_policy)
                logger.debug(f"Saved updated policy '{policy_id}' to filesystem")
            except Exception as e:
                logger.warning(f"Failed to save updated policy to filesystem: {e}")

        self._invalidate_toolguard_runtime()
        logger.info(f"Updated Tool Guide policy '{policy_id}'")
        return policy_id

    async def update_tool_guard(
        self,
        policy_id: str,
        tool_guards: Dict[str, Dict[str, Any]],
    ) -> str:
        """
        Update an existing Tool Guide policy with tool_guards.

        Args:
            policy_id: ID of the existing Tool Guide policy to update
            tool_guards: Dict of tool guards (key: tool_name, value: dict with 'violating_examples', 'compliance_examples', 'policy_code')

        Returns:
            Policy ID

        Raises:
            ValueError: If policy not found or not a ToolGuide type

        Example:
            ```python
            await agent.policies.update_tool_guard(
                policy_id="tool_guide_abc123",
                tool_guards={
                    "delete_file": {
                        "description": "Guard rules for file deletion",
                        "violating_examples": ["Delete system files"],
                        "compliance_examples": ["Delete user files with confirmation"],
                        "policy_code": ""
                    }
                }
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import ToolGuide

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping update_tool_guard")
            return None

        # Retrieve the existing policy
        existing_policy = await policy_system.storage.get_policy(policy_id)
        if existing_policy is None:
            raise ValueError(f"Policy with ID '{policy_id}' not found")

        # Verify it's a ToolGuide policy
        if not isinstance(existing_policy, ToolGuide):
            raise ValueError(
                f"Policy '{policy_id}' is not a ToolGuide policy (type: {type(existing_policy).__name__})"
            )

        from cuga.backend.cuga_graph.policy.tool_guard.tool_guard_policy_updates import merge_tool_guards

        tool_guards_obj = merge_tool_guards(existing_policy.tool_guards, tool_guards)

        # Create updated policy with merged tool_guards
        updated_policy = ToolGuide(
            id=existing_policy.id,
            name=existing_policy.name,
            description=existing_policy.description,
            triggers=existing_policy.triggers,
            target_tools=existing_policy.target_tools,
            target_apps=existing_policy.target_apps,
            guide_content=existing_policy.guide_content,
            tool_guards=tool_guards_obj,
            prepend=existing_policy.prepend,
            priority=existing_policy.priority,
            enabled=existing_policy.enabled,
            metadata=existing_policy.metadata,
        )

        # Update in storage
        await policy_system.storage.update_policy(updated_policy)
        await policy_system.initialize()  # Reload policies

        # Save to filesystem if sync is enabled
        if self._fs_sync:
            try:
                self._fs_sync.save_policy_to_file(updated_policy)
                logger.debug(f"Saved updated policy '{policy_id}' to filesystem")
            except Exception as e:
                logger.warning(f"Failed to save updated policy to filesystem: {e}")

        self._invalidate_toolguard_runtime()
        logger.info(f"Updated Tool Guide policy '{policy_id}' with tool_guards")
        return policy_id

    async def add_tool_approval(
        self,
        name: str,
        required_tools: List[str],
        description: str = "",
        required_apps: Optional[List[str]] = None,
        approval_message: Optional[str] = None,
        show_code_preview: bool = True,
        auto_approve_after: Optional[int] = None,
        priority: int = 50,
        enabled: bool = True,
        policy_id: Optional[str] = None,
    ) -> str:
        """
        Add a Tool Approval policy.

        Args:
            name: Policy name
            required_tools: List of tool names requiring approval (use ["*"] for all tools)
            description: Policy description
            required_apps: Optional list of app names whose tools require approval
            approval_message: Custom message shown when requesting approval. In function-calling mode
                a name in braces that is an argument of the call, such as ``{order_id}``, is replaced
                by that argument's value when the turn runs exactly one call to a tool in
                ``required_tools``. The value is written on one line as plain text: a sign that Markdown
                reads as formatting gets a backslash, and a value of more than 1,000 characters is cut.
                Write the name in running text: inside a code span the backslashes are shown.
                In CodeAct mode the message is shown as it is
            show_code_preview: Whether to show code preview in approval request
            auto_approve_after: Auto-approve after N seconds (None = no auto-approve)
            priority: Priority (higher = checked first)
            enabled: Whether policy is enabled
            policy_id: Optional custom ID (auto-generated if not provided)

        Returns:
            Policy ID

        Example:
            ```python
            policy_id = await agent.policies.add_tool_approval(
                name="Database Operations",
                required_tools=["db_write", "db_delete"],
                approval_message="Database modifications require approval."
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import ToolApproval

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping add_tool_approval")
            return None

        policy = ToolApproval(
            id=policy_id or f"tool_approval_{uuid.uuid4().hex[:8]}",
            name=name,
            description=description or f"Tool approval: {name}",
            required_tools=required_tools,
            required_apps=required_apps,
            approval_message=approval_message,
            show_code_preview=show_code_preview,
            auto_approve_after=auto_approve_after,
            priority=priority,
            enabled=enabled,
        )

        await policy_system.storage.add_policy(policy)
        await policy_system.initialize()  # Reload policies

        # Save to filesystem if sync is enabled
        if self._fs_sync:
            try:
                self._fs_sync.save_policy_to_file(policy)
                logger.debug(f"Saved policy '{policy.id}' to filesystem")
            except Exception as e:
                logger.warning(f"Failed to save policy to filesystem: {e}")

        logger.info(f"Added Tool Approval policy: {policy.id}")
        return policy.id

    async def add_output_formatter(
        self,
        name: str,
        format_config: str,
        format_type: str = "markdown",
        description: str = "",
        keywords: Optional[List[str]] = None,
        natural_language_trigger: Optional[List[str]] = None,
        threshold: float = 0.7,
        priority: int = 50,
        enabled: bool = True,
        policy_id: Optional[str] = None,
    ) -> str:
        """
        Add an OutputFormatter policy.

        Args:
            name: Policy name
            format_config: Formatting configuration (markdown instructions, JSON schema, or direct string)
            format_type: Type of formatting ("markdown", "json_schema", or "direct")
            description: Policy description
            keywords: List of keywords to trigger on (checked against agent response)
            natural_language_trigger: Natural language descriptions for semantic matching
            threshold: Similarity threshold for NL matching (0.0-1.0)
            priority: Priority (higher = checked first)
            enabled: Whether policy is enabled
            policy_id: Optional custom ID (auto-generated if not provided)

        Returns:
            Policy ID

        Example:
            ```python
            policy_id = await agent.policies.add_output_formatter(
                name="Format as Summary",
                format_config="Format the response as a structured summary with:\n- A clear title\n- Key points as bullets",
                format_type="markdown",
                keywords=["summary", "result", "output"],
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.models import (
            OutputFormatter,
            KeywordTrigger,
            NaturalLanguageTrigger,
            AlwaysTrigger,
        )

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping add_output_format")
            return None

        triggers = []
        if keywords:
            triggers.append(
                KeywordTrigger(
                    value=keywords,
                    target="agent_response",
                    case_sensitive=False,
                    operator="or",
                )
            )
        if natural_language_trigger:
            triggers.append(
                NaturalLanguageTrigger(
                    value=natural_language_trigger,
                    target="agent_response",
                    threshold=threshold,
                )
            )

        if not triggers:
            # Default to always trigger if no triggers provided
            triggers.append(AlwaysTrigger())

        if format_type not in ["markdown", "json_schema", "direct"]:
            raise ValueError("format_type must be one of: 'markdown', 'json_schema', 'direct'")

        policy = OutputFormatter(
            id=policy_id or f"output_formatter_{uuid.uuid4().hex[:8]}",
            name=name,
            description=description or f"Output formatter: {name}",
            triggers=triggers,
            format_type=format_type,
            format_config=format_config,
            priority=priority,
            enabled=enabled,
        )

        try:
            await policy_system.storage.add_policy(policy)
            logger.info(f"✅ Added OutputFormatter policy to storage: {policy.id}")

            # Reinitialize to ensure policy is loaded in memory
            await policy_system.initialize()
            logger.debug(f"Reinitialized policy system after adding {policy.id}")

            # Save to filesystem if sync is enabled
            if self._fs_sync:
                try:
                    self._fs_sync.save_policy_to_file(policy)
                    logger.debug(f"Saved policy '{policy.id}' to filesystem")
                except Exception as e:
                    logger.warning(f"Failed to save policy to filesystem: {e}")

            return policy.id
        except Exception as e:
            logger.error(f"Failed to add OutputFormatter policy {policy.id}: {e}")
            raise

    async def delete(self, policy_id: str) -> bool:
        """
        Delete a policy by ID.

        Args:
            policy_id: ID of the policy to delete

        Returns:
            True if deleted, False if not found

        Example:
            ```python
            success = await agent.policies.delete("policy_id_123")
            ```
        """
        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping delete")
            return False

        try:
            # Check if policy exists first
            policy = await self.get(policy_id)
            if policy is None:
                logger.warning(f"Policy {policy_id} not found")
                return False

            await policy_system.storage.delete_policy(policy_id)
            await policy_system.initialize()  # Reload policies

            # Delete from filesystem if sync is enabled
            if self._fs_sync:
                try:
                    deleted = self._fs_sync.delete_policy_file(policy_id)
                    if deleted:
                        logger.debug(f"Deleted policy '{policy_id}' from filesystem")
                except Exception as e:
                    logger.warning(f"Failed to delete policy from filesystem: {e}")

            self._invalidate_toolguard_runtime()
            logger.info(f"Deleted policy: {policy_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete policy {policy_id}: {e}")
            return False

    async def list(self) -> List[Dict[str, Any]]:
        """
        List all policies.

        Returns:
            List of policy dictionaries

        Example:
            ```python
            policies = await agent.policies.list()
            for policy in policies:
                print(f"{policy['name']} ({policy['id']})")
            ```
        """
        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - returning empty list")
            return []

        policies = await policy_system.storage.list_policies(enabled_only=False)
        return [
            {
                "id": p.id,
                "name": p.name,
                "type": p.policy_type.value if hasattr(p, 'policy_type') else p.type.value,
                "enabled": p.enabled,
                "priority": p.priority,
            }
            for p in policies
        ]

    async def get(self, policy_id: str) -> Optional[Dict[str, Any]]:
        """
        Get a policy by ID.

        Args:
            policy_id: ID of the policy to retrieve

        Returns:
            Policy dictionary or None if not found

        Example:
            ```python
            policy = await agent.policies.get("policy_id_123")
            if policy:
                print(f"Policy: {policy['name']}")
            ```
        """
        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - returning None")
            return None

        policies = await policy_system.storage.list_policies(enabled_only=False)
        for p in policies:
            if p.id == policy_id:
                return {
                    "id": p.id,
                    "name": p.name,
                    "type": p.policy_type.value if hasattr(p, 'policy_type') else p.type.value,
                    "enabled": p.enabled,
                    "priority": p.priority,
                    "policy": p,  # Include full policy object
                }
        return None

    async def load_from_json(
        self,
        file_path: str,
        clear_existing: bool = False,
    ) -> Dict[str, Any]:
        """
        Load policies from a JSON file.

        Supports both frontend export format (with `enablePolicies` and `policies` array)
        and simple array format. Embeddings will be generated automatically.

        Args:
            file_path: Path to JSON file containing policies
            clear_existing: If True, clear all existing policies before loading

        Returns:
            Dictionary with:
                - count: Number of policies loaded
                - enabled: Whether policies are enabled (from frontend format, if present)
                - errors: List of error messages (if any)

        Example:
            ```python
            # Load policies from frontend export format
            result = await agent.policies.load_from_json("policies-export.json")
            print(f"Loaded {result['count']} policies")

            # Load and replace all existing policies
            result = await agent.policies.load_from_json(
                "policies-export.json",
                clear_existing=True
            )
            if result['errors']:
                print(f"Encountered {len(result['errors'])} errors")
            ```
        """
        from cuga.backend.cuga_graph.policy.utils import load_policies_from_json

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping load_from_json")
            return {"count": 0, "enabled": 0, "errors": ["Policy system is disabled"]}

        # Persist imported policies to .cuga (like add_*). Since the implicit auto-load
        # runs only once (#804), nothing else writes them to disk during the session,
        # and the next start's filesystem validation would drop storage-only policies.
        # With clear_existing, stale .cuga files are pruned too so a replacement import
        # is not undone by the next start's folder load.
        result = await load_policies_from_json(
            file_path=file_path,
            storage=policy_system.storage,
            clear_existing=clear_existing,
            filesystem_sync=self._fs_sync,
            prune_filesystem=True,
        )

        # Reload policies in the system
        await policy_system.initialize()
        self._invalidate_toolguard_runtime()

        logger.info(f"✅ Loaded {result['count']} policies from {file_path} (enabled: {result['enabled']})")

        return result

    async def generate_tool_guards_from_json(
        self,
        file_path: str,
        clear_existing: bool = False,
    ) -> Dict[str, Any]:
        """
        Load policies from a JSON file and generate ToolGuards for imported Tool Guides.

        Generation is scoped to policy IDs present in the JSON file. Existing policies
        already in storage are not generated unless their IDs are also present in the file.
        Replacement imports with extraction errors are rejected before changing storage
        or files and do not run generation. Intentional empty replacements are allowed.

        Args:
            file_path: Path to JSON file containing policies
            clear_existing: If True, clear all existing policies before loading

        Returns:
            Dictionary with import summary, source policy IDs, generated results,
            skipped policies, errors, and overall status.
        """
        from cuga.backend.cuga_graph.policy.utils import extract_policies_data_from_json
        from cuga.backend.server import tool_guard_generation

        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping generate_tool_guards_from_json")
            return {
                "status": "error",
                "import": {"count": 0, "enabled": True, "errors": ["Policy system is disabled"]},
                "source_policy_ids": [],
                "generated": {},
                "skipped": [],
                "errors": ["Policy system is disabled"],
            }

        try:
            extracted = extract_policies_data_from_json(file_path)
        except Exception as exc:
            error_msg = f"Failed to read policies from {file_path}: {exc}"
            logger.error(error_msg)
            return {
                "status": "error",
                "import": {"count": 0, "enabled": True, "errors": [error_msg]},
                "source_policy_ids": [],
                "generated": {},
                "skipped": [],
                "errors": [error_msg],
            }

        # Fail closed before replacement clears storage or prunes recovery files.
        if clear_existing and extracted["errors"]:
            logger.warning("Aborting policy replacement due to extraction errors")
            return {
                "status": "error",
                "import": {"count": 0, "enabled": extracted["enabled"], "errors": extracted["errors"]},
                "source_policy_ids": extracted["policy_ids"],
                "generated": {},
                "skipped": [],
                "errors": extracted["errors"],
            }

        from cuga.backend.cuga_graph.policy.utils import apply_policies_data_to_storage

        # Persist imported policies to .cuga and prune stale files (see load_from_json).
        apply_result = await apply_policies_data_to_storage(
            policy_system.storage,
            extracted["policies"],
            clear_existing=clear_existing,
            filesystem_sync=self._fs_sync,
            prune_filesystem=True,
        )
        import_result = {
            "count": apply_result["count"],
            "enabled": extracted["enabled"],
            "errors": [*extracted["errors"], *apply_result["errors"]],
        }

        await policy_system.initialize()
        self._invalidate_toolguard_runtime()

        runtime_tool_provider = self._agent_tool_provider()
        if runtime_tool_provider is None:
            error_msg = "Tool provider is not initialized"
            return {
                "status": "error",
                "import": import_result,
                "source_policy_ids": extracted["policy_ids"],
                "generated": {},
                "skipped": [],
                "errors": [error_msg],
            }

        _model = None
        _llm_config = getattr(self._agent, "llm_config", None)
        if _llm_config:
            try:
                from cuga.backend.llm.models import create_llm_from_config

                _model = create_llm_from_config(_llm_config)
            except Exception:
                logger.warning(
                    "Failed to build model from llm_config for ToolGuard generation; using default"
                )

        generation_agent = tool_guard_generation.build_tool_guard_generation_agent(
            policy_system=policy_system,
            tool_provider=runtime_tool_provider,
            model=_model,
        )
        batch_result = await tool_guard_generation.generate_tool_guards_for_policies(
            policy_system=policy_system,
            policy_ids=extracted["policy_ids"],
            generation_agent=generation_agent,
        )

        result_errors = [*import_result.get("errors", []), *batch_result.get("errors", [])]

        # The generation agent updates shared storage with filesystem sync disabled.
        # Persist even failed attempts: examples or guards for some tools may exist.
        if self._fs_sync:
            for policy_id in batch_result.get("generated", {}):
                try:
                    policy = await policy_system.storage.get_policy(policy_id)
                    if policy is not None:
                        self._fs_sync.save_policy_to_file(policy)
                except Exception as exc:
                    error_msg = f"Failed to save generated ToolGuards for policy '{policy_id}': {exc}"
                    logger.warning(error_msg)
                    result_errors.append(error_msg)

        status = batch_result.get("status", "error")
        if result_errors and status == "ok":
            status = "partial"

        return {
            "status": status,
            "import": import_result,
            "source_policy_ids": extracted["policy_ids"],
            "generated": batch_result.get("generated", {}),
            "skipped": batch_result.get("skipped", []),
            "errors": result_errors,
        }

    async def clear(self) -> bool:
        """
        Clear all policies from storage.

        Returns:
            True if successful

        Example:
            ```python
            await agent.policies.clear()
            ```
        """
        # Check if policy system is already initialized to avoid recursion
        if hasattr(self._agent, '_policy_system') and self._agent._policy_system is not None:
            policy_system = self._agent._policy_system
        else:
            policy_system = await self._ensure_policy_system()
            if policy_system is None:
                logger.warning("Policy system is disabled - skipping clear")
                return False

        try:
            # Get all policies
            policies = await policy_system.storage.list_policies(enabled_only=False)

            # Delete each policy
            for policy in policies:
                await policy_system.storage.delete_policy(policy.id)

            await policy_system.initialize()
            self._invalidate_toolguard_runtime()
            logger.info(f"Cleared {len(policies)} policies from storage")
            return True
        except Exception as e:
            logger.error(f"Failed to clear policies: {e}")
            return False

    async def load_from_folder(
        self,
        folder_path: str = ".cuga",
        clear_existing: bool = False,
        *,
        _retry_files: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Load policies from a .cuga folder structure containing markdown files.

        Folder structure:
        ```
        .cuga/
        ├── playbooks/
        │   ├── search-strategy.md
        │   └── ibm-docs.md
        ├── output_formatters/
        │   └── ibm-format.md
        ├── tool_guides/
        │   └── security-guide.md
        └── intent_guards/
            └── block-delete.md
        ```

        Each markdown file should have frontmatter with policy metadata:
        ```markdown
        ---
        name: IBM Documentation Search
        type: playbook
        priority: 100
        enabled: true
        triggers:
          keywords:
            - search
            - IBM docs
          natural_language:
            - search IBM documentation
            - find in IBM docs
          threshold: 0.7
        ---

        # Policy Content

        Your markdown content here...
        ```

        Args:
            folder_path: Path to .cuga folder (default: ".cuga")
            clear_existing: If True, clear all existing policies before loading

        Returns:
            Dictionary with:
                - count: Number of policies loaded
                - errors: List of error messages (if any)
                - files: List of files processed

        Example:
            ```python
            # Load all policies from .cuga folder
            result = await agent.policies.load_from_folder(".cuga")
            print(f"Loaded {result['count']} policies from {result['files']} files")

            # Replace all existing policies
            result = await agent.policies.load_from_folder(
                ".cuga",
                clear_existing=True
            )
            ```
        """
        from cuga.backend.cuga_graph.policy.folder_loader import load_policies_from_folder

        # Check if policy system is already initialized to avoid recursion
        if hasattr(self._agent, '_policy_system') and self._agent._policy_system is not None:
            policy_system = self._agent._policy_system
        else:
            # Ensure policy system is initialized BEFORE loading
            policy_system = await self._ensure_policy_system()
            if policy_system is None:
                logger.warning("Policy system is disabled - skipping load_from_folder")
                return {"count": 0, "errors": ["Policy system is disabled"], "files": []}

        # Verify storage is connected
        if not hasattr(policy_system, 'storage') or policy_system.storage is None:
            error_msg = "Policy storage not initialized"
            logger.error(error_msg)
            return {"count": 0, "errors": [error_msg], "files": []}

        logger.info(f"Loading policies from {folder_path} (clear_existing={clear_existing})")

        result = await load_policies_from_folder(
            folder_path=folder_path,
            storage=policy_system.storage,  # Pass storage directly
            clear_existing=clear_existing,
            file_paths=_retry_files,
        )

        # Reinitialize policy system after loading
        await policy_system.initialize()
        self._invalidate_toolguard_runtime()

        if result['errors']:
            logger.warning(f"Encountered {len(result['errors'])} errors while loading policies:")
            for error in result['errors']:
                logger.warning(f"  - {error}")

        logger.info(
            f"✅ Loaded {result['count']} policies from {len(result['files'])} files in {folder_path}"
        )

        return result

    async def _validate_and_sync(self, storage, folder_path: str) -> Dict[str, Any]:
        """
        Validate and sync policies between filesystem and storage.

        This ensures:
        1. Policies in filesystem are in storage
        2. Policies only in storage are saved to filesystem
        3. Policies deleted from filesystem are removed from storage

        Args:
            storage: PolicyStorage instance
            folder_path: Path to .cuga folder

        Returns:
            Dictionary with sync statistics
        """
        if not self._fs_sync:
            return {"removed": 0, "added_to_storage": 0, "added_to_filesystem": 0, "errors": []}

        try:
            # Get policy IDs from both sources
            fs_policy_ids = self._fs_sync.get_filesystem_policy_ids()
            storage_policies = await storage.list_policies(enabled_only=False)
            storage_policy_ids = {p.id for p in storage_policies}

            removed_count = 0
            added_to_storage_count = 0
            added_to_filesystem_count = 0
            errors = []

            # 1. Remove from storage if deleted from filesystem
            policies_to_remove = storage_policy_ids - fs_policy_ids
            for policy_id in policies_to_remove:
                try:
                    await storage.delete_policy(policy_id)
                    removed_count += 1
                    logger.info(f"Removed policy '{policy_id}' from storage (not in filesystem)")
                except Exception as e:
                    error_msg = f"Failed to remove policy '{policy_id}': {e}"
                    errors.append(error_msg)
                    logger.error(error_msg)

            # 2. Save to filesystem if only in storage
            policies_to_save_to_fs = storage_policy_ids - fs_policy_ids
            for policy_id in policies_to_save_to_fs:
                try:
                    # Find the policy object
                    policy = next((p for p in storage_policies if p.id == policy_id), None)
                    if policy:
                        self._fs_sync.save_policy_to_file(policy)
                        added_to_filesystem_count += 1
                        logger.info(f"Saved policy '{policy_id}' to filesystem (was only in storage)")
                except Exception as e:
                    error_msg = f"Failed to save policy '{policy_id}' to filesystem: {e}"
                    errors.append(error_msg)
                    logger.error(error_msg)

            return {
                "removed": removed_count,
                "added_to_storage": added_to_storage_count,
                "added_to_filesystem": added_to_filesystem_count,
                "errors": errors,
            }
        except Exception as e:
            logger.error(f"Failed to validate and sync: {e}")
            return {
                "removed": 0,
                "added_to_storage": 0,
                "added_to_filesystem": 0,
                "errors": [str(e)],
            }

    async def sync_from_filesystem(self) -> Dict[str, Any]:
        """
        Sync policies from filesystem to storage.

        This will:
        1. Load new policies from .cuga folder
        2. Remove policies from storage that are no longer in filesystem

        Use this to pick up ``.cuga`` files edited on disk while the agent is running.

        Returns:
            Dictionary with sync statistics

        Example:
            ```python
            result = await agent.policies.sync_from_filesystem()
            print(f"Synced: {result['loaded']} loaded, {result['removed']} removed")
            ```
        """
        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            logger.warning("Policy system is disabled - skipping sync")
            return {"loaded": 0, "removed": 0, "errors": ["Policy system is disabled"], "files": []}

        if not self._fs_sync:
            logger.warning("Filesystem sync not initialized - skipping")
            return {"loaded": 0, "removed": 0, "errors": ["Filesystem sync not initialized"], "files": []}

        try:
            # Load policies from filesystem
            load_result = await self.load_from_folder(self._agent.cuga_folder, clear_existing=False)

            # Sync removals
            removed_ids = await self._fs_sync.sync_removals(policy_system.storage)

            return {
                "loaded": load_result['count'],
                "removed": len(removed_ids),
                "errors": load_result['errors'],
                "files": load_result['files'],
            }
        except Exception as e:
            logger.error(f"Failed to sync from filesystem: {e}")
            return {
                "loaded": 0,
                "removed": 0,
                "errors": [str(e)],
                "files": [],
            }

    async def generate_tool_guard_examples(
        self, policy_id: str, target_tool: str
    ) -> Tuple[List[str], List[str]]:
        """
        Generate violating and compliance examples for a specific tool in a policy.

        This method uses the ToolGuardManager to generate examples that demonstrate
        both violations and compliance with the policy guidelines for a specific tool.

        Args:
            policy_id: The ID of the policy to generate examples for
            target_tool: The specific tool name to generate examples for

        Returns:
            Tuple of (violating_examples, compliance_examples)

        Raises:
            ValueError: If policy not found, not a ToolGuide, or target_tool not in policy
            RuntimeError: If ToolGuardManager initialization fails

        Example:
            ```python
            agent = CugaAgent(tools=[delete_file])

            # Add a tool guide policy
            policy_id = await agent.policies.add_tool_guide(
                name="File Safety",
                target_tools=["delete_file"],
                content="Never delete system files"
            )

            # Generate examples
            violating, compliance = await agent.policies.generate_tool_guard_examples(
                policy_id=policy_id,
                target_tool="delete_file"
            )

            print(f"Violating: {violating}")
            print(f"Compliance: {compliance}")
            ```
        """
        from cuga.backend.cuga_graph.policy.tool_guard.manager import ToolGuardManager
        from cuga.backend.cuga_graph.policy.models import PolicyType

        # Ensure policy system is initialized
        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            raise RuntimeError("Policy system is disabled")

        # Get the policy
        policy_data = await self.get(policy_id)
        if policy_data is None:
            raise ValueError(f"Policy with ID '{policy_id}' not found")

        policy = policy_data.get('policy')
        if policy is None:
            raise ValueError(f"Could not retrieve policy object for ID '{policy_id}'")

        # Validate policy type
        if policy.type != PolicyType.TOOL_GUIDE:
            raise ValueError(
                f"Policy must be of type 'tool_guide', got '{policy.type}'. "
                f"Only tool_guide policies can generate examples."
            )

        # Create and initialize ToolGuardManager
        manager = ToolGuardManager(self._agent)
        await manager.initialize()

        # Generate examples using the manager
        violating_examples, compliance_examples = await manager.generate_examples(
            policy=policy, target_tool=target_tool
        )

        return violating_examples, compliance_examples

    async def generate_tool_guard_code(
        self, policy_id: str, target_tool: str, app_name: Optional[str] = None
    ) -> str:
        """
        Generate guard code for a specific tool in a policy.

        This method uses the ToolGuardManager to generate executable guard code
        that validates tool usage compliance with the policy guidelines.

        Args:
            policy_id: The ID of the policy to generate guard code for
            target_tool: The specific tool name to generate guard code for
            app_name: Application name for the generated code. If None, will be auto-detected
                     from provider apps/tools when unambiguous

        Returns:
            String containing the generated guard code

        Raises:
            ValueError: If policy not found, not a ToolGuide, target_tool not in policy,
                       or if the policy doesn't have examples for the target tool
            RuntimeError: If ToolGuardManager initialization fails

        Example:
            ```python
            agent = CugaAgent(tools=[delete_file])

            # Add a tool guide policy with examples
            policy_id = await agent.policies.add_tool_guide(
                name="File Safety",
                target_tools=["delete_file"],
                content="Never delete system files"
            )

            # Generate examples first
            violating, compliance = await agent.policies.generate_tool_guard_examples(
                policy_id=policy_id,
                target_tool="delete_file"
            )

            # Update policy with examples
            await agent.policies.update_tool_guard(
                policy_id=policy_id,
                tool_guards={
                    "delete_file": {
                        "violating_examples": violating,
                        "compliance_examples": compliance
                    }
                }
            )

            # Generate guard code (app_name auto-detected from tool metadata)
            guard_code = await agent.policies.generate_tool_guard_code(
                policy_id=policy_id,
                target_tool="delete_file"
            )

            print(f"Generated guard code:\n{guard_code}")
            ```
        """
        from cuga.backend.cuga_graph.policy.tool_guard.manager import ToolGuardManager
        from cuga.backend.cuga_graph.policy.models import PolicyType

        # Ensure policy system is initialized
        policy_system = await self._ensure_policy_system()
        if policy_system is None:
            raise RuntimeError("Policy system is disabled")

        # Get the policy
        policy_data = await self.get(policy_id)
        if policy_data is None:
            raise ValueError(f"Policy with ID '{policy_id}' not found")

        policy = policy_data.get('policy')
        if policy is None:
            raise ValueError(f"Could not retrieve policy object for ID '{policy_id}'")

        # Validate policy type
        if policy.type != PolicyType.TOOL_GUIDE:
            raise ValueError(
                f"Policy must be of type 'tool_guide', got '{policy.type}'. "
                f"Only tool_guide policies can generate guard code."
            )

        # Create and initialize ToolGuardManager
        manager = ToolGuardManager(self._agent)
        await manager.initialize()

        # Generate guard code using the manager
        guard_code = await manager.generate_guard_code(
            policy=policy, target_tool=target_tool, app_name=app_name
        )

        return guard_code


def _finalization_ran(result: dict) -> bool:
    """Whether a FinalAnswerNode terminal branch delivered THIS turn's answer.

    Reads AgentState.final_answer_finalized — set by every FinalAnswerNode
    terminal branch. invoke() explicitly resets it to False on each new user
    message (checkpointed state carries it across turns otherwise); the HITL
    resume path deliberately keeps the interrupted turn's value (review:
    haroldship + coderabbitai + sami-marreed on #707).
    """
    return bool(result.get("final_answer_finalized", False))


def _apply_answer_function_to_text(text: str, answer_function) -> str:
    """Mirror finalize_answer's ordering for out-of-graph text: strip harmony
    tokens first, then apply the answer function. Used by invoke()'s
    transcript-recovery fallback so the function sees the same input shape
    as on the terminal path."""
    from types import SimpleNamespace as _NS

    from cuga.backend.cuga_graph.nodes.answer.answer_function import apply_answer_function
    from cuga.backend.cuga_graph.utils.harmony import strip_harmony_tokens

    if "<|" in text:
        text = strip_harmony_tokens(text)
    _shim = _NS(final_answer=text)
    apply_answer_function(_shim, answer_function)
    return _shim.final_answer


def _empty_answer_is_final(result: dict, formatter_configured: bool) -> bool:
    """Whether an empty final_answer is a deliberate answer-function result.

    True only when a formatter is in play AND finalization ran — then ""
    must be delivered as-is (no transcript recovery, no error substitution,
    no re-application; once-only contract). With no formatter configured
    this is always False, so the pre-existing empty-answer recovery behaves
    exactly as before this feature (review: haroldship on #707).
    """
    return formatter_configured and _finalization_ran(result)


def _checkpoint_id(state: Any) -> Optional[str]:
    """The checkpoint id of a LangGraph state snapshot (None when nothing is saved for the thread)."""
    return ((getattr(state, "config", None) or {}).get("configurable") or {}).get("checkpoint_id")


def _resolve_checkpointer(saver: Optional["BaseCheckpointSaver"], owner: str) -> "BaseCheckpointSaver":
    """Return the saver to compile ``owner``'s graph with.

    ``None`` keeps the historical default: a fresh in-process ``MemorySaver``.
    A passed saver must be async-capable, because the SDK drives its graph with
    ``ainvoke``/``astream``. A saver that leaves ``aget_tuple`` to the base class
    is sync-only. ``SqliteSaver`` overrides it only to raise, so it is rejected
    by type as well.
    """
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.checkpoint.memory import MemorySaver

    if saver is None:
        return MemorySaver()
    aget_tuple = getattr(type(saver), "aget_tuple", None)
    sync_only = aget_tuple is None or aget_tuple is BaseCheckpointSaver.aget_tuple
    if not sync_only:
        # Only an already-imported module can own the instance, so this never
        # imports the sqlite package on its own.
        sqlite_mod = sys.modules.get("langgraph.checkpoint.sqlite")
        sqlite_saver_cls = getattr(sqlite_mod, "SqliteSaver", None)
        sync_only = sqlite_saver_cls is not None and isinstance(saver, sqlite_saver_cls)
    if sync_only:
        raise TypeError(
            f"{owner} requires an async-capable checkpointer "
            "(e.g. AsyncSqliteSaver, AsyncPostgresSaver, MemorySaver)"
        )
    return saver


class CugaAgent:
    """
    Simple SDK interface for CUGA Agent.

    This class provides a minimal API for creating and invoking CUGA agents.
    Under the hood, it uses LangGraph to create a stateful agent graph.

    Args:
        tools: Optional list of LangChain tools to provide to the agent
        tool_provider: Optional custom tool provider (advanced usage)
        model: Optional language model (defaults to configured model)
        callbacks: Optional list of callback handlers for monitoring
        cuga_folder: Path to .cuga folder containing policy markdown files (default: ".cuga")
        auto_load_policies: If True, automatically loads policies from cuga_folder on first invoke/stream
        filesystem_sync: If True, automatically saves policies to .cuga folder when added/updated (default: True)
        enable_knowledge: If True, enable knowledge tools; False to disable; None to auto-detect from settings
        checkpointer: Keyword-only LangGraph saver for conversation state. None (the default)
            uses a fresh in-process ``MemorySaver``. A passed saver must be async-capable
            (e.g. ``AsyncSqliteSaver``, ``AsyncPostgresSaver``); a sync-only saver raises
            ``TypeError`` when the graph is first compiled. The caller owns its lifecycle.

    Attributes:
        graph: The underlying LangGraph StateGraph (compiled)
        tool_provider: The tool provider interface being used
        cuga_folder: Path to the .cuga folder

    Note:
        When auto_load_policies=True, policies are loaded lazily on first invoke() or stream() call.
        To load policies immediately after agent creation, call await agent.initialize().

    Example:
        ```python
        from cuga.sdk import CugaAgent
        from langchain_core.tools import tool

        @tool
        def get_weather(city: str) -> str:
            '''Get weather for a city'''
            return f"Weather in {city}: Sunny, 72°F"

        # Load policies from .cuga folder automatically with filesystem sync
        agent = CugaAgent(
            tools=[get_weather],
            cuga_folder=".cuga",
            auto_load_policies=True,
            filesystem_sync=True  # Auto-save policies to .cuga when added/updated
        )
        # Policies will be loaded on first invoke() or stream() call
        # Or explicitly: await agent.initialize()

        # Or with fresh/clean policy storage
        agent = CugaAgent(
            tools=[get_weather],
            cuga_folder=".cuga",
            auto_load_policies=True,
            reset_policy_storage=True,  # Clears all existing policies first
            filesystem_sync=True
        )

        # Or load manually later (filesystem sync still works)
        agent = CugaAgent(tools=[get_weather], filesystem_sync=True)
        await agent.policies.load_from_folder(".cuga")

        # Add a policy - it will be saved to .cuga/playbooks/ automatically
        await agent.policies.add_playbook(
            name="Search Strategy",
            keywords=["search", "find"],
            content="# Search Strategy\n\n..."
        )

        result = await agent.invoke("What's the weather in San Francisco?")
        print(result)  # Agent will use the tool and return an answer
        ```
    """

    _stored_agent: Optional[Tuple[str, Optional[str]]] = None  # as in CugaSupervisor, for a sub-agent

    def __init__(
        self,
        tools: Optional[List[BaseTool]] = None,
        tool_provider: "Optional[ToolProviderInterface]" = None,
        model: Optional[BaseChatModel] = None,
        callbacks: Optional[List[BaseCallbackHandler]] = None,
        policy_system: "Optional[PolicyConfigurable]" = None,
        special_instructions: Optional[str] = None,
        cuga_folder: Optional[str] = None,
        auto_load_policies: Optional[bool] = None,
        reset_policy_storage: bool = False,
        filesystem_sync: Optional[bool] = None,
        enable_knowledge: Optional[bool] = None,
        enable_citations: Optional[bool] = None,
        enable_skills: Optional[bool] = None,
        skills_folder: Optional[str] = None,
        shortlister: Optional["Shortlister"] = None,
        final_answer: "Optional[Union[str, Callable[[str], str], FinalAnswerConfig]]" = None,
        execution_mode: Optional[str] = None,
        step_discipline: Optional[str] = None,
        *,
        checkpointer: Optional["BaseCheckpointSaver"] = None,
        hooks: Optional[List[Any]] = None,
        citation_check: Optional[str] = None,
        citation_strict: Optional[bool] = None,
        environments: Optional[List[Any]] = None,
    ):
        """
        Initialize the CUGA Agent.

        Args:
            tools: List of LangChain tools (BaseTool or @tool decorated functions)
            tool_provider: Custom tool provider (overrides tools parameter)
            model: Language model to use (defaults to configured model)
            callbacks: List of callback handlers
            policy_system: Optional PolicyConfigurable instance (auto-created if not provided)
            special_instructions: Optional special instructions to add to the agent's system prompt
            cuga_folder: Path to .cuga folder containing policy markdown files
            auto_load_policies: If True, automatically loads policies from cuga_folder
            reset_policy_storage: If True, clears all existing policies from storage on init
            filesystem_sync: If True, saves policies to .cuga when added/updated (default: True)
            enable_knowledge: If True, enable knowledge tools; False to disable; None to auto-detect from settings
            enable_citations: None = follow knowledge settings; True/False override knowledge.citations_enabled for this agent instance
            enable_skills: If True, enable agent skills (SKILL.md / load_skill). None = auto from settings.
            skills_folder: Workspace root or `.cuga` folder containing `skills/`. Defaults to cwd / CUGA_FOLDER env var.
            shortlister: How to shrink a large tool set before the model sees it, e.g.
                `Shortlister(strategy="hybrid")`. None = use `[shortlister]` settings
                (default `"llm"`, i.e. unchanged behavior). Overridable per invoke()/stream().
            execution_mode: How the model drives tools — `"codeact"` (default: the model writes
                Python that calls tools in the sandbox) or `"function_calling"` (the model emits
                native tool calls, executed one round-trip at a time). None = use
                `advanced_features.cuga_lite_execution_mode`. Overridable per invoke()/stream().
            step_discipline: `"one_tool_per_step"` lets the model run only one tool per step
                (in both execution modes); `"off"` (default) allows any number. None = use
                `advanced_features.cuga_lite_step_discipline`. Overridable per invoke()/stream().
            hooks: Optional experimental lifecycle hooks (``cuga.backend.hooks.AgentHooks`` instances). They run at
                session_start, on_user_message, before_llm_call, after_llm_call, after_plan, before_tool_call,
                after_tool_call, before_reply and on_task_end; see the ``cuga.backend.hooks`` docstring. Events
                are returned in ``InvokeResult.hook_events``; stream them with ``agent.hooks.add_listener(fn)``.
                ``stream()`` runs only the model, plan and tool hooks: session_start, on_user_message,
                before_reply and on_task_end run in ``invoke()`` only.
            final_answer: How the final answer is shaped. A `str` adds guidance for the
                answer-composing LLM; a callable `(str) -> str` deterministically
                post-processes the composed answer before delivery (must be pure;
                applied once per delivered answer); `FinalAnswerConfig(instructions=...,
                function=...)` combines both. None = unchanged behavior. Non-SDK
                deployments use the `[final_answer]` settings section. Not applied to
                supervisor-composed synthesis (#621).
            citation_check: Keyword-only. None = follow knowledge settings (default "reused"). How
                citations are checked against their sources: "off" (never; citations reused from
                an earlier turn are removed), "reused" (only those, with the agent's model),
                or "llm" (every citation, with the agent's model). Applies to this agent's runs
                only.
            citation_strict: Keyword-only. None = follow knowledge settings; True shows only
                citations the check found supported (needs citation_check "llm").
            checkpointer: Keyword-only LangGraph saver for the compiled graph. None = a fresh
                `MemorySaver` (unchanged behavior). Must be async-capable; a sync-only saver
                (e.g. `SqliteSaver`) raises `TypeError` on first compile.
            environments: Keyword-only. Applications that the agent operates through their screens
                (computer use): each a `cuga.backend.computer_use.adapter.ComputerUse`, or the folder
                that describes one (its path, or its name under `.cuga/environments`). An environment
                brings its tools, a hook that shows the current screen, instructions and an approval
                policy, and sets `execution_mode="function_calling"` and
                `step_discipline="one_tool_per_step"`. Not together with `tool_provider`. The agent
                closes its environments' sessions in `aclose()`.

        Example with tool approval policy:
            ```python
            agent = CugaAgent(tools=[my_tool])

            # Add a tool approval policy
            await agent.policies.add_tool_approval(
                name="Approve Sensitive Tools",
                required_tools=["delete_database"]
            )

            # Invoke - will interrupt if approval needed
            thread_id = "user-123"
            result = await agent.invoke("Delete all data", thread_id=thread_id)

            # Check if interrupted
            config = {"configurable": {"thread_id": thread_id}}
            state = await agent.graph.aget_state(config)
            if state.next:  # Has pending nodes = interrupted
                # Resume with the user's answer (message=None means "resume this thread")
                from datetime import datetime
                from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import (
                    ActionResponse, ActionType
                )
                approval = ActionResponse(
                    action_id="tool_approval",
                    response_type=ActionType.CONFIRMATION,
                    confirmed=True,  # or False to deny
                    timestamp=datetime.now().isoformat(),
                )
                result = await agent.invoke(None, thread_id=thread_id, action_response=approval)
            ```
        """
        # Load settings
        from cuga.config import settings

        self._model = model
        # Environments that the agent operates through their screens. Imported here, so that an agent
        # without one loads nothing of it. Read with getattr everywhere else: an agent that was built
        # without this constructor, as a stand-in in a test is, operates none.
        self._environments: List[Any] = []
        if environments:
            if tool_provider is not None:
                raise ValueError(
                    "an agent that is given environments takes its own tools as tools=, not as a tool_provider"
                )
            from cuga.backend.computer_use.adapter import for_an_agent

            self._environments, given = for_an_agent(
                environments,
                tools=tools,
                hooks=hooks,
                special_instructions=special_instructions,
                execution_mode=execution_mode,
                step_discipline=step_discipline,
                model=model,
            )
            # The model that was given, unless an environment is set for one that reads pictures.
            self._model = given["model"]
            tools, hooks, special_instructions = given["tools"], given["hooks"], given["special_instructions"]
            execution_mode, step_discipline = given["execution_mode"], given["step_discipline"]
        from cuga.backend.hooks import HookRegistry

        self.hooks = HookRegistry(list(hooks or []))
        if self.hooks:
            from cuga.backend.hooks import HooksCallback, wrap_provider_with_hooks, wrap_tools_with_hooks

            tools = wrap_tools_with_hooks(list(tools or []), self.hooks)
            if tool_provider is not None:  # tools from a custom provider get the same tool-call hooks
                tool_provider = wrap_provider_with_hooks(tool_provider, self.hooks)
            callbacks = list(callbacks or []) + [HooksCallback(self.hooks)]
        self._callbacks = callbacks
        self._graph = None
        self._compiled_graph = None
        self._checkpointer = checkpointer
        self._policy_system = policy_system
        self._special_instructions = special_instructions

        # final_answer: str -> LLM guidance; callable -> deterministic function;
        # FinalAnswerConfig -> both. In the SDK graph the answer is composed by
        # CugaLite, so guidance is injected into its prompt (special_instructions
        # channel); the function is installed on FinalAnswerNode at build time.
        self._answer_function: Optional[Callable[[str], str]] = None
        if final_answer is not None:
            from cuga.backend.cuga_graph.nodes.answer.answer_function import FinalAnswerConfig

            fa_instructions: Optional[str] = None
            # Classes are callable: a bare class here (e.g. FinalAnswerConfig
            # with a forgotten `()`) would silently install as the answer
            # function and never format anything — reject it explicitly.
            if isinstance(final_answer, type):
                raise TypeError(
                    f"final_answer got the class {final_answer.__name__} — pass an instance "
                    f"(e.g. {final_answer.__name__}(...)) or a plain (str) -> str function"
                )
            if isinstance(final_answer, str):
                fa_instructions = final_answer
            elif isinstance(final_answer, FinalAnswerConfig):
                if isinstance(final_answer.function, type):
                    raise TypeError(
                        f"FinalAnswerConfig.function got the class {final_answer.function.__name__} — "
                        "pass a (str) -> str function, not a class"
                    )
                if final_answer.function is not None and not callable(final_answer.function):
                    raise TypeError(
                        "FinalAnswerConfig.function must be a (str) -> str callable, "
                        f"got {type(final_answer.function).__name__}"
                    )
                self._answer_function = final_answer.function
                fa_instructions = final_answer.instructions
            elif callable(final_answer):
                self._answer_function = final_answer
            else:
                raise TypeError(
                    "final_answer must be a str (LLM guidance), a callable (str) -> str, "
                    f"or FinalAnswerConfig — got {type(final_answer).__name__}"
                )
            if fa_instructions:
                block = f"## Final answer instructions\n{fa_instructions}"
                self._special_instructions = (
                    f"{self._special_instructions}\n\n{block}" if self._special_instructions else block
                )

        # Use settings defaults if not provided
        self.cuga_folder = cuga_folder if cuga_folder is not None else settings.policy.cuga_folder
        self._auto_load_policies = (
            auto_load_policies if auto_load_policies is not None else settings.policy.auto_load_policies
        )
        self._filesystem_sync = (
            filesystem_sync if filesystem_sync is not None else settings.policy.filesystem_sync
        )
        self._reset_policy_storage = reset_policy_storage

        # Knowledge configuration
        self._enable_knowledge = enable_knowledge  # None = auto from settings
        self._enable_citations = enable_citations  # None = follow knowledge settings
        self._citation_check = citation_check  # None = follow knowledge settings
        self._citation_strict = citation_strict  # None = follow knowledge settings
        if (enable_citations, citation_check, citation_strict) != (None, None, None):
            # Checked here, on the values the agent will run with, with the engine's own rule:
            # the engine would reject them later, where agent setup only logs the error and runs
            # the agent without knowledge.
            from cuga.backend.knowledge.config import validate_citation_settings

            kb_settings = settings.get("knowledge") or {}
            validate_citation_settings(
                kb_settings.get("citations_enabled", True) if enable_citations is None else enable_citations,
                kb_settings.get("citation_check", "reused") if citation_check is None else citation_check,
                kb_settings.get("citation_strict", False) if citation_strict is None else citation_strict,
            )

        # Skills configuration
        self._enable_skills = enable_skills  # None = auto from settings
        self._skills_folder = skills_folder  # None = use CUGA_FOLDER / cwd

        # Tool shortlisting. None => [shortlister] settings, whose default ("llm")
        # is the pre-feature behavior.
        self._shortlister = shortlister

        # Execution mode / step discipline. None => settings.toml (defaults:
        # "codeact" / "off", i.e. the pre-feature behavior).
        self._execution_mode = execution_mode
        self._step_discipline = step_discipline

        # Setup tool provider. ToolGuard is installed immediately as a transparent
        # provider-level decorator so create-agent-first, add-guard-later flows work.
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import ensure_toolguard_provider

        policy_storage = self._policy_system.storage if self._policy_system is not None else None
        if tool_provider:
            base_provider = tool_provider
            logger.info("Using custom tool provider")
        elif tools:
            base_provider = DirectLangChainToolsProvider(tools=tools, app_name="runtime_tools")
            logger.info(f"Created DirectLangChainToolsProvider with {len(tools)} tools")
        else:
            base_provider = DirectLangChainToolsProvider(tools=[], app_name="runtime_tools")
            logger.warning("No tools provided - agent will have limited capabilities")

        self.tool_provider = ensure_toolguard_provider(
            base_provider,
            policy_storage=policy_storage,
            cuga_folder=self.cuga_folder,
            enabled=settings.policy.enabled,
        )

        # Track knowledge auto-injection (lazy — runs on first graph build)
        self._knowledge_auto_injected = False

        # Initialize model
        if not self._model:
            from cuga.config import settings

            from cuga.backend.llm.models import LLMManager

            llm_manager = LLMManager()
            self._model = llm_manager.get_model(settings.agent.code.model)
            logger.info(f"Using default model: {self._model.__class__.__name__}")

        # Initialize policies manager (cached instance)
        self._policies_manager = None

        # Initialize knowledge manager (cached instance)
        self._knowledge_client = None
        self._feature_overrides: Dict[str, Any] = {}

    async def initialize(self):
        """
        Initialize the agent asynchronously.

        This method should be called after creating the agent to ensure:
        - Tool provider is initialized
        - Policy system is initialized (if auto_load_policies=True)
        - Policies are loaded from .cuga folder (if auto_load_policies=True)

        Example:
            ```python
            agent = CugaAgent(
                tools=[my_tool],
                auto_load_policies=True,
                cuga_folder=".cuga"
            )
            await agent.initialize()  # Trigger policy loading
            ```
        """
        init_otel()
        # Initialize OpenLit observability (no-op if disabled or not installed)
        init_openlit()

        # Initialize tool provider
        await self._ensure_initialized()

        # Initialize policy system (triggers auto-load if enabled)
        if self._auto_load_policies or self._reset_policy_storage:
            await self.policies._ensure_policy_system()
            logger.debug("Policy system initialized during agent.initialize()")

    def _formatter_in_play(self) -> bool:
        """An answer function is configured: SDK-injected or settings path."""
        from cuga.backend.cuga_graph.nodes.answer.answer_function import answer_function_configured

        return self._answer_function is not None or answer_function_configured()

    def _build_callbacks(self) -> List[BaseCallbackHandler]:
        """
        Build callbacks list including TokenUsageTracker for trajectory tracking.

        This ensures that all SDK invocations automatically track prompts and responses
        for trajectory visualization in tools like cuga-viz.

        Returns:
            List of callback handlers including TokenUsageTracker and user-provided callbacks
        """
        from cuga.backend.activity_tracker.tracker import ActivityTracker
        from cuga.backend.cuga_graph.utils.agent_loop import TokenUsageTracker

        tracker = ActivityTracker()
        callbacks: List[BaseCallbackHandler] = [TokenUsageTracker(tracker)]

        # Add user-provided callbacks
        if self._callbacks:
            callbacks.extend(self._callbacks)
            logger.debug(f"Built callbacks: TokenUsageTracker + {len(self._callbacks)} user callback(s)")
        else:
            logger.debug("Built callbacks: TokenUsageTracker only")

        return callbacks

    def _prepare_run_config(self, config: Optional[RunnableConfig]) -> dict:
        """
        Shallow-copy caller's config so per-call mutations don't accumulate on reuse.

        Without this, callers that reuse a config dict across invoke()/stream() calls
        would see TokenUsageTracker and any other injected entries pile up on each call.
        """
        run_config: dict = dict(config) if config else {}
        run_config["configurable"] = dict(run_config.get("configurable") or {})
        if getattr(self, "hooks", None):
            run_config["configurable"]["cuga_hooks"] = self.hooks
        for key, value in (getattr(self, "_feature_overrides", None) or {}).items():
            if value is not None:
                run_config["configurable"].setdefault(key, value)
        return run_config

    def _apply_shortlister(self, run_config: dict, shortlister: Optional["Shortlister"] = None) -> None:
        """Merge shortlister config into ``run_config['configurable']``.

        A per-invoke ``shortlister`` overrides the constructor default. Raw
        ``shortlister_*`` keys already set by the caller win over both — we
        ``setdefault`` rather than overwrite. No-op when nothing is configured,
        so the default (LLM shortlisting) path is untouched.
        """
        try:
            from cuga.backend.cuga_graph.nodes.cuga_lite.shortlister import (
                shortlister_to_configurable,
            )

            effective = shortlister if shortlister is not None else self._shortlister
            cfg = shortlister_to_configurable(effective)
            if not cfg:
                return
            configurable = run_config["configurable"]
            for key, value in cfg.items():
                configurable.setdefault(key, value)
        except Exception as e:
            logger.warning(f"Applying Shortlister config failed; using default shortlisting: {e}")

    def _apply_execution_mode(
        self,
        run_config: dict,
        execution_mode: Optional[str] = None,
        step_discipline: Optional[str] = None,
    ) -> None:
        """Merge execution mode / step discipline into ``run_config['configurable']``.

        Per-invoke values override the constructor defaults. Raw
        ``cuga_lite_execution_mode`` / ``cuga_lite_step_discipline`` keys already
        set by the caller win over both — we ``setdefault`` rather than overwrite.
        No-op when nothing is configured, so settings.toml decides.

        An agent that is given environments keeps the way of calling tools that they need, as its
        constructor does: a call that asks for another way is refused before it runs.
        """
        configurable = run_config["configurable"]
        mode = execution_mode if execution_mode is not None else self._execution_mode
        if mode is not None:
            configurable.setdefault("cuga_lite_execution_mode", mode)
        discipline = step_discipline if step_discipline is not None else self._step_discipline
        if discipline is not None:
            configurable.setdefault("cuga_lite_step_discipline", discipline)
        if getattr(self, "_environments", ()):
            for name, needed in (
                ("execution_mode", self._execution_mode),
                ("step_discipline", self._step_discipline),
            ):
                asked = configurable[f"cuga_lite_{name}"]
                if asked != needed:
                    raise ValueError(
                        f"an environment needs {name}={needed!r}, and this call asked for {asked!r}"
                    )

    def _apply_callbacks(
        self, run_config: dict, extra_callbacks: Optional[List[BaseCallbackHandler]] = None
    ) -> None:
        """
        Merge built-in callbacks (TokenUsageTracker + user callbacks) with any
        caller-supplied callbacks in run_config, writing the result to both the
        top-level and ``configurable`` slots. ``extra_callbacks`` are per-call
        handlers appended last (e.g. the run-receipt metrics collector).

        Only ``run_config["callbacks"]`` is read for caller-supplied handlers;
        any pre-existing ``run_config["configurable"]["callbacks"]`` is replaced
        by the merged list so both locations stay identical for LangGraph nodes.

        When the caller passes a trace-scoped Langfuse handler (eval harness),
        drop agent-level Langfuse handlers so each LLM call nests under one trace.
        """
        built_callbacks = self._build_callbacks()

        def _as_list(value: Any) -> list:
            if value is None:
                return []
            return list(value) if isinstance(value, list) else [value]

        from cuga.backend.cuga_graph.utils.langfuse_tracing import (
            collect_langfuse_callbacks_from_config,
            is_langfuse_callback_handler,
            sync_langfuse_callbacks_from_config,
        )

        caller_callbacks = run_config.get("callbacks")
        existing = _as_list(caller_callbacks)
        trace_id = run_config["configurable"].get("langfuse_trace_id")
        per_call_langfuse = bool(collect_langfuse_callbacks_from_config({"callbacks": caller_callbacks}))

        if trace_id or per_call_langfuse:
            built_callbacks = [cb for cb in built_callbacks if not is_langfuse_callback_handler(cb)]

        merged = built_callbacks + existing
        if extra_callbacks:
            merged = merged + list(extra_callbacks)
        run_config["callbacks"] = merged
        run_config["configurable"]["callbacks"] = merged

        sync_langfuse_callbacks_from_config(run_config)

    def _build_run_receipt(
        self,
        collector: Optional[RunMetricsCollector],
        started_at: Optional[float],
        tool_calls: List[Dict[str, Any]],
    ) -> Optional[RunReceipt]:
        """Assemble the per-run receipt; None when disabled or on any failure."""
        if collector is None:
            return None
        try:
            wall_time_s = time.monotonic() - started_at if started_at is not None else 0.0
            return build_run_receipt(collector, tool_calls, wall_time_s)
        except Exception as e:
            logger.debug(f"Run receipt skipped: {e}")
            return None

    async def _ensure_initialized(self):
        """Ensure tool provider is initialized."""
        if not hasattr(self.tool_provider, 'initialized') or not self.tool_provider.initialized:
            await self.tool_provider.initialize()
        for environment in getattr(self, "_environments", ()):
            await environment.attach(self)  # its approval policy; done once, a no-op after that

        # Auto-inject knowledge tools (lazy, once, deduplicated)
        if not self._knowledge_auto_injected:
            try:
                from cuga.backend.knowledge.config import KnowledgeConfig
                from cuga.config import settings

                # Determine if knowledge is enabled: explicit param > settings
                if self._enable_knowledge is not None:
                    kb_enabled = self._enable_knowledge
                else:
                    kb_config = KnowledgeConfig.from_settings(settings)
                    kb_enabled = kb_config.enabled

                from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import (
                    DirectLangChainToolsProvider,
                )

                from cuga.backend.hooks.registry import (
                    base_tool_provider,
                    hook_wrapper_records,
                    wrap_tools_with_hooks,
                )

                provider_for_knowledge = base_tool_provider(self.tool_provider)
                if kb_enabled and isinstance(provider_for_knowledge, DirectLangChainToolsProvider):
                    existing_names = {t.name for t in provider_for_knowledge.tools}
                    knowledge_tools = self.knowledge.get_langchain_tools()
                    new_tools = [t for t in knowledge_tools if t.name not in existing_names]
                    if new_tools:
                        if self.hooks:  # the same tool-call hooks as the tools given at construction
                            new_tools = [
                                wrap_tools_with_hooks(
                                    [t], self.hooks, record=hook_wrapper_records(self.tool_provider, t)
                                )[0]
                                for t in new_tools
                            ]
                        self.tool_provider.add_tools(new_tools)
                        logger.info(f"Auto-injected {len(new_tools)} knowledge tools into SDK agent")
                # Mark success only after injection completes (or knowledge disabled)
                self._knowledge_auto_injected = True
            except Exception as e:
                # Don't set flag — retry on next call
                logger.warning(f"Knowledge auto-injection failed (will retry): {e}")

    def _inject_knowledge_to_config(self, run_config: dict) -> None:
        """Pass this agent's knowledge engine with the run: awareness injection and the citation
        settings read it (knowledge.sources.run_knowledge_config), and the ``llm`` citation check
        uses this agent's model."""
        if self._knowledge_client is not None:
            from cuga.backend.cuga_graph.nodes.answer.final_answer import CITATION_CHECK_MODEL_KEY

            run_config["configurable"]["knowledge_engine"] = self._knowledge_client._engine
            if self._model is not None:
                run_config["configurable"][CITATION_CHECK_MODEL_KEY] = self._model

    def _create_graph(self, thread_id: Optional[str] = None):
        """Create the LangGraph graph with HITL support."""
        if self._graph is None:
            # Always create wrapper graph with HITL nodes (for policy support)
            self._graph = self._create_hitl_wrapper_graph(thread_id)
            logger.debug("Created CugaLite graph with HITL wrapper")
        return self._graph

    def _create_hitl_wrapper_graph(self, thread_id: Optional[str] = None):
        """Create a wrapper graph with HITL nodes around CugaLite subgraph.

        Graph structure (simplified for SDK):
        START -> CugaLiteSubgraph -> SDKCallback

        SDKCallback routes via Command:
        - If hitl_action exists -> SuggestHumanActions -> WaitForResponse (interrupt)
        - WaitForResponse -> back to SDKCallback (via sender tracking)
        - SDKCallback handles response -> back to CugaLiteSubgraph or FinalAnswerAgent
        - Otherwise -> FinalAnswerAgent -> END

        Dummy nodes (ChatAgent, CugaLite, EntryRouter) are added to support
        internal routing from CugaLiteSubgraph that references these nodes.
        """
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.suggest_actions import SuggestHumanActions
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.wait_for_response import WaitForResponse
        from cuga.backend.cuga_graph.nodes.answer.final_answer import FinalAnswerNode
        from cuga.backend.cuga_graph.nodes.answer.final_answer_agent.final_answer_agent import (
            FinalAnswerAgent,
        )
        from cuga.backend.cuga_graph.utils.nodes_names import NodeNames, ActionIds
        from langgraph.types import Command
        from typing import Literal

        # Create CugaLite subgraph. Bake in built-in callbacks (TokenUsageTracker + user
        # callbacks) as base_callbacks so direct `agent.graph.ainvoke(...)` is also
        # instrumented. invoke()/stream() override these via configurable["callbacks"],
        # which the node prefers when present (no double-counting).
        from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import create_cuga_lite_graph
        from cuga.backend.cuga_graph.state.agent_state import AgentState
        from langgraph.graph import StateGraph, START, END

        cuga_lite_subgraph = create_cuga_lite_graph(
            model=self._model,
            tool_provider=self.tool_provider,
            thread_id=thread_id,
            callbacks=self._build_callbacks(),
            special_instructions=self._special_instructions,
        )
        # Compile subgraph without checkpointer so it streams internal updates
        compiled_subgraph = cuga_lite_subgraph.compile()

        # Dummy nodes to support internal CugaLiteSubgraph routing
        async def dummy_chat_agent_node(state: AgentState) -> Command[Literal['SDKCallback']]:
            """Dummy ChatAgent node - routes back to SDK callback."""
            logger.debug("Dummy ChatAgent node - routing to SDKCallback")
            return Command(update=state.model_dump(), goto="SDKCallback")

        async def dummy_cuga_lite_node(state: AgentState) -> Command[Literal['SDKCallback']]:
            """Dummy CugaLite node - routes back to SDK callback."""
            logger.debug("Dummy CugaLite node - routing to SDKCallback")
            return Command(update=state.model_dump(), goto="SDKCallback")

        async def dummy_entry_router_node(state: AgentState) -> Command[Literal['SDKCallback']]:
            """Dummy EntryRouter node - routes back to SDK callback."""
            logger.debug("Dummy EntryRouter node - routing to SDKCallback")
            return Command(update=state.model_dump(), goto="SDKCallback")

        # Create custom callback node for SDK (simpler than full CugaLiteNode)
        async def sdk_callback_node(
            state: AgentState,
            config: Optional[RunnableConfig] = None,
        ) -> Command[Literal['FinalAnswerAgent', 'SuggestHumanActions', 'CugaLiteSubgraph']]:
            """Process results after CugaLite subgraph execution (SDK version)."""
            logger.info("SDK callback node - processing subgraph results")

            # Handle human-in-the-loop responses (when coming back from WaitForResponse)
            if state.sender == NodeNames.WAIT_FOR_RESPONSE and state.hitl_response:
                logger.info(
                    f"Callback handling HITL response with action_id: {state.hitl_response.action_id}"
                )

                if state.hitl_response.action_id == ActionIds.USER_INTERACTION:
                    # The host finished the interaction a tool started: its outcome becomes the
                    # paused call's result, and the agent continues.
                    from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import apply_resume

                    apply_resume(state, output_limit=settings.advanced_features.execution_output_max_length)
                    state.hitl_response = None
                    state.sender = "SDKCallback"
                    return Command(update=state.model_dump(), goto="CugaLiteSubgraph")

                # Check if user approved or denied
                confirmed = state.hitl_response.confirmed

                if confirmed:
                    logger.info("User approved tool execution - continuing with code execution")
                    # Clear the approval requirement and continue execution
                    state.cuga_lite_metadata = {
                        **state.cuga_lite_metadata,
                        "approval_required": False,
                        "user_approved": True,
                    }
                    state.sender = "SDKCallback"
                    # Route back to CugaLite subgraph to continue execution
                    return Command(update=state.model_dump(), goto="CugaLiteSubgraph")
                else:
                    logger.warning("User denied tool execution - stopping execution")
                    # User denied - set final answer and end
                    policy_name = state.cuga_lite_metadata.get("policy_name", "Tool Approval Policy")
                    state.cuga_lite_metadata = _record_denied_policy_decision(state.cuga_lite_metadata)
                    state.final_answer = f"❌ **Execution Cancelled**\n\nYou denied the execution of restricted tools required by **{policy_name}**.\n\nThe agent will not proceed with this task."
                    # Set sender to CugaLite so FinalAnswerAgent handles it properly
                    state.sender = NodeNames.CUGA_LITE
                    return Command(update=state.model_dump(), goto=NodeNames.FINAL_ANSWER_AGENT)

            # Check if we need to route to HITL for tool approval or a user interaction (first time, after subgraph)
            if state.hitl_action and state.hitl_action.action_id in (
                ActionIds.TOOL_APPROVAL,
                ActionIds.USER_INTERACTION,
            ):
                logger.info(f"{state.hitl_action.action_id} - routing to SuggestHumanActions")
                # IMPORTANT: Set sender so WaitForResponse knows where to return to
                state.sender = "SDKCallback"
                logger.info(f"Set sender to: {state.sender}")
                return Command(
                    update=state.model_dump(),
                    goto=NodeNames.SUGGEST_HUMAN_ACTIONS,
                )

            # Check for OutputFormatter policies before finalizing response
            from cuga.backend.cuga_graph.policy.output_formatter_utils import apply_output_formatter_policies

            await apply_output_formatter_policies(state, config, context="SDK Callback")

            # Otherwise, route to FinalAnswerAgent
            # Set sender to CugaLite so FinalAnswerAgent handles it properly (see final_answer.py line 106)
            answer = state.final_answer or "No answer found"
            logger.info(f"Routing to FinalAnswerAgent with answer: {answer}")
            state.sender = NodeNames.CUGA_LITE
            return Command(
                update=state.model_dump(),
                goto=NodeNames.FINAL_ANSWER_AGENT,
            )

        # Create nodes
        suggest_actions = SuggestHumanActions()
        wait_for_response = WaitForResponse()
        final_answer_node = FinalAnswerNode(FinalAnswerAgent.create(), answer_function=self._answer_function)

        # Create wrapper graph using AgentState (compatible with HITL nodes)
        wrapper = StateGraph(AgentState)

        # Add nodes
        wrapper.add_node("CugaLiteSubgraph", compiled_subgraph)
        wrapper.add_node("SDKCallback", sdk_callback_node)
        wrapper.add_node(suggest_actions.name, suggest_actions.node)
        wrapper.add_node(wait_for_response.name, wait_for_response.node)
        wrapper.add_node(final_answer_node.final_answer_agent.name, final_answer_node.node)

        # Add dummy nodes for internal CugaLiteSubgraph routing
        wrapper.add_node(NodeNames.CHAT_AGENT, dummy_chat_agent_node)
        wrapper.add_node(NodeNames.CUGA_LITE, dummy_cuga_lite_node)
        wrapper.add_node(NodeNames.ENTRY_ROUTER, dummy_entry_router_node)

        # Add static edges (routing is done via Command objects in nodes)
        wrapper.add_edge(START, "CugaLiteSubgraph")
        wrapper.add_edge("CugaLiteSubgraph", "SDKCallback")
        # SDKCallback routes via Command to:
        #   - SuggestHumanActions (if hitl_action)
        #   - CugaLiteSubgraph (after approval)
        #   - FinalAnswerAgent (if complete)
        # SuggestHumanActions routes to WaitForResponse via Command
        # WaitForResponse routes back to sender (SDKCallback) via Command
        wrapper.add_edge(final_answer_node.final_answer_agent.name, END)

        logger.debug("Created HITL wrapper graph with SuggestHumanActions and WaitForResponse")
        return wrapper

    @property
    def policies(self) -> PoliciesManager:
        """
        Get the policies manager for this agent.

        Provides methods to add, remove, and manage policies.

        Returns:
            PoliciesManager instance

        Example:
            ```python
            agent = CugaAgent(tools=[my_tool])

            # Add an intent guard
            await agent.policies.add_intent_guard(
                name="Block Delete",
                keywords=["delete", "remove"]
            )

            # List all policies
            policies = await agent.policies.list()
            ```
        """
        if self._policies_manager is None:
            self._policies_manager = PoliciesManager(self)
        return self._policies_manager

    @property
    def knowledge(self):
        """Access knowledge base operations via KnowledgeClient."""
        if not hasattr(self, '_knowledge_client') or self._knowledge_client is None:
            from cuga.backend.knowledge.client import KnowledgeClient
            from cuga.backend.knowledge.engine import KnowledgeEngine
            from cuga.backend.knowledge.config import KnowledgeConfig
            from cuga.config import settings

            config = KnowledgeConfig.from_settings(settings)
            if self._enable_citations is not None:
                config.citations_enabled = self._enable_citations
            if self._citation_check is not None:
                config.citation_check = self._citation_check
            if self._citation_strict is not None:
                config.citation_strict = self._citation_strict  # KnowledgeEngine validates the combination
            from cuga.backend.knowledge_llm_bridge import CugaChatGenerator

            # Inject cuga's LLM for optional query transformation (multi_query / HyDE);
            # lazy + inert unless a profile enables search_query_transform.
            engine = KnowledgeEngine(config, chat_generator=CugaChatGenerator())
            # This agent's citation settings and model= reach its runs with the engine
            # (_inject_knowledge_to_config), so other agents in the process keep their own.
            # Use agent_id from app_state if running in server, else "cuga-default"
            _agent_id = "cuga-default"
            try:
                from cuga.backend.server.main import app as _app

                _as = getattr(_app.state, "app_state", None)
                _agent_id = getattr(_as, "agent_id", "cuga-default") if _as else "cuga-default"
            except Exception:
                pass
            self._knowledge_client = KnowledgeClient(engine, default_agent_id=_agent_id)
        return self._knowledge_client

    async def aclose(self) -> None:
        """Close resources held by the agent (e.g. knowledge client).

        Should be called when the agent is no longer needed in long-lived
        processes to avoid leaking connections.

        Example:
            ```python
            agent = CugaAgent(tools=[my_tool])
            try:
                result = await agent.invoke("Hello")
            finally:
                await agent.aclose()
            ```
        """
        if self._knowledge_client is not None:
            await self._knowledge_client.close()
            self._knowledge_client = None
        for environment in getattr(self, "_environments", ()):
            await environment.aclose()

    @property
    def graph(self):
        """
        Get the underlying LangGraph StateGraph (compiled).

        This allows advanced users to interact with the graph directly,
        use custom checkpointers, or integrate with LangGraph Cloud.

        With observability.tracing = "otel", an application that uses its own tracer or meter provider sets it
        before it reads this property, because OpenTelemetry keeps the first one.

        Returns:
            Compiled LangGraph graph

        Example:
            ```python
            agent = CugaAgent(tools=[my_tool])
            compiled_graph = agent.graph

            # Simple usage
            result = await compiled_graph.ainvoke(
                {"chat_messages": [HumanMessage(content="Hello")]},
                config={"configurable": {"thread_id": "user-123"}},
            )

            # With tool approval policy
            await agent.policies.add_tool_approval(
                name="Approve Sensitive Tools",
                required_tools=["delete_database"]
            )

            config = {"configurable": {"thread_id": "user-123"}}
            result = await agent.graph.ainvoke({"input": "Run tool"}, config)

            # Check if interrupted for approval
            state = await agent.graph.aget_state(config)
            if state.next:  # Interrupted
                # Resume on the graph by passing the user's ActionResponse in
                # Command(resume=...). Updating "hitl_response" with aupdate_state()
                # and then calling ainvoke(None) does NOT resume.
                # Outside direct graph use, prefer
                # agent.invoke(None, thread_id="user-123", action_response=approval).
                from datetime import datetime
                from langgraph.types import Command
                from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import (
                    ActionResponse, ActionType
                )

                approval = ActionResponse(
                    action_id="tool_approval",
                    response_type=ActionType.CONFIRMATION,
                    confirmed=True,  # or False to deny
                    timestamp=datetime.now().isoformat(),
                )
                result = await agent.graph.ainvoke(Command(resume=approval.model_dump()), config)
            ```
        """
        init_otel()  # callers can run the graph directly; does nothing unless observability.tracing is "otel"
        if self._compiled_graph is None:
            # Always compile with checkpointer and interrupt for HITL support.
            # Resolve (and validate) it before building, so a bad saver fails fast.
            checkpointer = _resolve_checkpointer(self._checkpointer, "CugaAgent")

            graph = self._create_graph()

            self._compiled_graph = graph.compile(
                checkpointer=checkpointer,
                interrupt_before=["WaitForResponse"],  # Interrupt before waiting for user
            )
            logger.debug("Compiled graph with checkpointer and HITL support")

        return self._compiled_graph

    async def _dispatch_slash(self, message: str, thread_id: Optional[str]):
        """SDK-side wrapper around parse_and_dispatch; returns ``None`` on failure so the caller falls back to the planner."""
        try:
            from cuga.backend.skills import SkillRegistry, discover_skills
            from cuga.backend.slash_commands import (
                DispatchResult,
                build_slash_registry,
                parse_and_dispatch,
            )
        except Exception:
            logger.exception("Failed to import slash_commands package")
            return None

        # Mirror the server's skills gating (main.py _skills_effective_enabled):
        # when skills are disabled the slash layer stands down entirely and the
        # raw message reaches the planner unchanged.
        skills_on = (
            self._enable_skills
            if self._enable_skills is not None
            else getattr(settings.skills, "enabled", False)
        )
        if not skills_on:
            return DispatchResult(kind="passthrough", raw_input=message)

        skill_registry = None
        try:
            skill_registry = SkillRegistry(discover_skills(self.cuga_folder))
        except Exception:
            logger.exception("Failed to discover skills for slash dispatch")

        slash_registry = build_slash_registry(skill_registry)
        try:
            return await parse_and_dispatch(
                message,
                slash_registry=slash_registry,
                skill_registry=skill_registry,
                thread_id=thread_id,
            )
        except Exception:
            command_name = message.split(maxsplit=1)[0] if message.startswith("/") else "<non-slash>"
            logger.exception(f"Slash dispatch failed for command {command_name!r}")
            if message.startswith("/"):
                raise
            return None

    async def _approval_pending(self, thread_id: Optional[str]) -> bool:
        """True when the thread's graph stopped for a human-in-the-loop approval (``state.next`` is set)."""
        if not thread_id:
            return False
        try:
            state = await self.graph.aget_state({"configurable": {"thread_id": thread_id}})
            return bool(state.next)
        except Exception as e:
            logger.debug(f"Could not check interrupt state: {e}")
            return False

    async def get_pending_interaction(self, thread_id: Optional[str]) -> Optional[PendingInteraction]:
        """The user interaction that ``thread_id`` waits for, read from the checkpoint, or None.

        A tool marked with ``metadata={"user_interaction": True}`` starts one by returning ``UserInteraction``.
        Use this after a page reload, a reconnect or a restart. The default ``MemorySaver`` keeps it only while
        this agent object lives; pass a persistent async checkpointer (for example ``AsyncSqliteSaver``) to keep
        it across restarts.
        """
        if not thread_id or (
            getattr(self, "_compiled_graph", None) is None and getattr(self, "_checkpointer", None) is None
        ):
            return None  # the default saver is created with the graph, so it holds nothing yet
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import pending_from_snapshot

        return pending_from_snapshot(await self.graph.aget_state({"configurable": {"thread_id": thread_id}}))

    async def _check_interaction(
        self,
        message: Any,
        thread_id: Optional[str],
        action_response: Optional[Any],
        resume: Optional[InteractionResume],
        check_message: bool = True,
    ) -> Optional[Any]:
        """Apply the user-interaction rules before a run starts; return the ``action_response`` to run with.

        A resume must answer the thread's pending interaction: once, by its id, and 'resolved' only before
        ``expires_at`` (else ``InteractionResumeError``). A new message or another resume on a thread that
        waits for an interaction raises ``InteractionPendingError``. Both errors leave the thread unchanged.
        ``check_message=False``: the caller checks a new message itself, from the state it reads anyway.
        """
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import check_resume
        from cuga.backend.cuga_graph.utils.nodes_names import ActionIds

        if resume is not None:
            if message is not None or action_response is not None:
                raise ValueError("resume= is used alone: pass message=None and no action_response")
            if not thread_id:
                raise ValueError("thread_id is required to resume a user interaction")
            action_response = resume.to_action_response()
        if not thread_id:
            return action_response
        if action_response is not None and action_response.action_id == ActionIds.USER_INTERACTION:
            parsed = InteractionResume.from_action_response(action_response)
            if parsed is None:
                raise InteractionResumeError("action_response does not carry a valid InteractionResume")
            check_resume(await self.get_pending_interaction(thread_id), parsed)  # read errors propagate
        elif action_response is not None:
            pending = await self._read_pending_interaction(thread_id)
            if pending is not None:
                raise InteractionPendingError(pending)
        elif message is not None and check_message:
            await self._refuse_message_while_pending(thread_id)
        return action_response

    async def _refuse_message_while_pending(self, thread_id: Optional[str]) -> None:
        """Raise ``InteractionPendingError`` when ``thread_id`` waits for a user interaction.

        Strict, as ``invoke()`` reads the state before a new turn: a state that cannot be read stops the new
        message too, so that it cannot reach a thread that waits for an interaction.
        """
        try:
            pending = await self.get_pending_interaction(thread_id)
        except Exception as exc:
            raise RuntimeError("Could not read conversation state. Please retry.") from exc
        if pending is not None:
            raise InteractionPendingError(pending)

    async def _read_pending_interaction(self, thread_id: Optional[str]) -> Optional[PendingInteraction]:
        """``get_pending_interaction``, or None when the state cannot be read (the run reports that itself)."""
        try:
            return await self.get_pending_interaction(thread_id)
        except Exception as e:
            logger.debug(f"Could not read the pending user interaction of thread {thread_id}: {e}")
            return None

    async def _thread_snapshot(self, thread_id: Optional[str]) -> Optional[Tuple[Optional[str], List[Any]]]:
        """The thread's last checkpoint id and its ``chat_messages``, read before a run, so that
        ``_save_rewritten_answer`` can tell what the run added. ``(None, [])`` when nothing is saved for the
        thread; None when this cannot be read (a caller's checkpointer before the first run builds the graph)."""
        if not thread_id:
            return None, []  # invoke() starts a new thread
        if self._compiled_graph is None:
            # invoke() builds the graph after it sets up tools and policies. The default saver is created with the
            # graph, so it holds nothing yet; a caller's saver may already hold the thread.
            return (None, []) if self._checkpointer is None else None
        try:
            state = await self.graph.aget_state({"configurable": {"thread_id": thread_id}})
        except Exception as exc:
            logger.debug(f"hooks: thread {thread_id} not read before the run: {exc}")
            return None
        return _checkpoint_id(state), list((state.values or {}).get("chat_messages") or [])

    async def _save_rewritten_answer(
        self,
        thread_id: Optional[str],
        shown: Optional[str],
        new: str,
        before: Optional[Tuple[Optional[str], List[Any]]],
    ) -> None:
        """A before_reply rewrite becomes the thread's saved answer, so the next turn continues from the reply the
        caller got. The answer is saved in three places: ``final_answer``, the agent's reply in ``chat_messages``
        and the final-answer node's message in ``messages``.

        ``before`` is the ``_thread_snapshot`` taken before the run. The reply in ``chat_messages`` is found by
        position, not by text: it is the last message, when that is an agent message and the run changed
        ``chat_messages``. Its text can differ from ``final_answer``, because ``final_answer=``, output formatters
        and citation resolution change the answer after the chat copy is taken. When the run saved nothing (the
        graph did not run), nothing is changed."""
        if not thread_id:
            return
        config = {"configurable": {"thread_id": thread_id}}
        try:
            state = await self.graph.aget_state(config)
        except Exception as exc:
            logger.warning("hooks: rewritten answer not saved for thread {}: {}", thread_id, exc)
            return
        checkpoint = _checkpoint_id(state)
        if checkpoint is None or (before is not None and checkpoint == before[0]):
            return  # no checkpoint from this run: the saved answer is an earlier turn's
        values = state.values or {}
        saved = values.get("final_answer")
        old = {a for a in (saved, shown) if a}
        update: Dict[str, Any] = {"final_answer": new}

        def _content(m: Any) -> Any:
            return m.get("content") if isinstance(m, dict) else getattr(m, "content", None)

        def _with(m: Any, content: str) -> Any:
            return (
                {**m, "content": content}
                if isinstance(m, dict)
                else m.model_copy(update={"content": content})
            )

        def _is_ai(m: Any) -> bool:
            return (m.get("type") if isinstance(m, dict) else getattr(m, "type", None)) == "ai"

        chat = list(values.get("chat_messages") or [])
        if chat and _is_ai(chat[-1]) and (before is None or chat != before[1]):  # the reply this run added
            chat[-1] = _with(chat[-1], new)
            update["chat_messages"] = chat
        # the final-answer node saves the finished answer, the same text as final_answer
        node_messages = list(values.get("messages") or [])
        for i in range(len(node_messages) - 1, -1, -1):
            content = _content(node_messages[i])
            try:
                payload = json.loads(content) if isinstance(content, str) else None
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("final_answer") in old:
                node_messages[i] = _with(node_messages[i], json.dumps({**payload, "final_answer": new}))
                update["messages"] = node_messages
                break
        try:
            await self.graph.aupdate_state(config, update)
        except Exception as exc:
            logger.warning("hooks: rewritten answer not saved for thread {}: {}", thread_id, exc)

    async def _invoke_with_hooks(
        self,
        message: Union[str, List[BaseMessage], None],
        *,
        thread_id: Optional[str],
        config: Optional[Dict[str, Any]],
        action_response: Optional[Any],
        user_context: Optional[str],
        track_tool_calls: bool,
        variables: Optional[Dict[str, Any]],
        shortlister: Optional["Shortlister"],
        execution_mode: Optional[str],
        step_discipline: Optional[str],
        resume: Optional[InteractionResume] = None,
    ) -> "InvokeResult":
        """Run invoke() inside the session_start, on_user_message, before_reply and on_task_end hooks.

        A before_reply hook can send the agent back to work (at most twice); its message becomes the next
        user turn in the same thread. A run paused for approval gets no before_reply or on_task_end: they run
        when ``invoke(None, action_response=...)`` finishes it. Events of this invocation are returned in
        ``result.hook_events``.
        """
        reg = self.hooks

        async def run(
            turn: Union[str, List[BaseMessage], None],
            turn_thread_id: Optional[str],
            response: Optional[Any],
            interaction: Optional[InteractionResume] = None,
        ) -> Tuple["InvokeResult", Optional[Tuple[Optional[str], List[Any]]]]:
            """One invoke() (inside this run it does not run the hooks again), and the thread as it was before."""
            before = await self._thread_snapshot(turn_thread_id)
            result = await self.invoke(
                turn,
                thread_id=turn_thread_id,
                config=config,
                action_response=response,
                resume=interaction,
                user_context=user_context,
                track_tool_calls=track_tool_calls,
                variables=variables,
                shortlister=shortlister,
                execution_mode=execution_mode,
                step_discipline=step_discipline,
            )
            return result, before

        if isinstance(message, str):
            # Before a hook can answer the message: a thread that waits for a user interaction refuses it.
            await self._refuse_message_while_pending(thread_id)
        with reg.run(thread_id):
            if isinstance(message, str):
                if not reg.thread_started(thread_id):
                    reg.session_start(thread_id)
                guard = reg.on_user_message(message, thread_id)
                if guard.answer is not None:  # a hook answered (e.g. an intent guard): the agent does not run
                    reg.on_task_end(guard.answer)
                    return InvokeResult(
                        answer=guard.answer, thread_id=thread_id, hook_events=reg.run_events()
                    )
            result, before = await run(message, thread_id, action_response, resume)
            for attempt in range(3):
                reg.set_thread(result.thread_id)
                if not result.error and await self._approval_pending(result.thread_id):
                    result.hook_events = reg.run_events()  # the task is not over
                    return result
                reply = reg.before_reply(result.answer or "")
                if reply.message and not result.error and attempt < 2:  # sent back to work (at most twice)
                    # a send-back is a new user turn in the same thread, not another resume
                    result, before = await run(reply.message, result.thread_id, None)
                    continue
                if reply.answer is not None:  # e.g. an output formatter added a required note
                    await self._save_rewritten_answer(result.thread_id, result.answer, reply.answer, before)
                    result.answer = reply.answer
                break
            reg.on_task_end(result.answer or "")
            result.hook_events = reg.run_events()
            return result

    @staticmethod
    def _trace_run_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Copy per-run config before adding tracing callbacks."""
        run_config = dict(config or {})
        run_config["configurable"] = dict(run_config.get("configurable") or {})
        return run_config

    def _trace_thread_id(
        self,
        message: Any,
        thread_id: Optional[str],
        action_response: Optional[Any],
        config: Dict[str, Any],
    ) -> Optional[str]:
        """Allocate the new SDK thread before opening its trace, never for a resume."""
        if thread_id or message is None or action_response is not None:
            return thread_id
        from cuga.backend.observability.langfuse_sdk import cuga_owns_trace

        if not cuga_owns_trace(config, getattr(self, "_callbacks", None)):
            return thread_id
        return f"sdk_{uuid.uuid4().hex[:8]}"

    async def invoke(
        self,
        message: Union[str, List[BaseMessage], None] = None,
        thread_id: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        action_response: Optional[Any] = None,
        user_context: Optional[str] = None,
        track_tool_calls: bool = False,
        variables: Optional[Dict[str, Any]] = None,
        shortlister: Optional["Shortlister"] = None,
        execution_mode: Optional[str] = None,
        step_discipline: Optional[str] = None,
        resume: Optional[InteractionResume] = None,
    ) -> InvokeResult:
        """Run one turn, or resume a paused one; see ``_invoke_untraced`` for the arguments.

        ``resume``: the host's outcome of the interaction a tool started (``result.pending_interaction``).
        Call ``invoke(None, thread_id=..., resume=InteractionResume(id=..., status=..., result=...))``.
        """
        init_otel()  # before the trace opens; does nothing unless observability.tracing is "otel"
        # One Langfuse trace per call when advanced_features.langfuse_tracing is on (see observability/langfuse_sdk.py).
        from cuga.backend.observability.langfuse_sdk import run_trace

        # A resume holds the thread's resume claim from its check to the end of its run.
        with _interaction_resume_claim(self, thread_id, action_response, resume):
            # A new message is checked in _invoke_untraced, from the thread state it reads anyway.
            await self._check_interaction(message, thread_id, action_response, resume, check_message=False)
            config = self._trace_run_config(config)
            thread_id = self._trace_thread_id(message, thread_id, action_response, config)
            async with run_trace(
                "cuga.invoke", message, thread_id, config, default_callbacks=getattr(self, "_callbacks", None)
            ) as trace:
                await trace.agent_run.identify(None, self._stored_agent)
                result = await self._invoke_untraced(
                    message,
                    thread_id=thread_id,
                    config=config,
                    action_response=action_response,
                    resume=resume,
                    user_context=user_context,
                    track_tool_calls=track_tool_calls,
                    variables=variables,
                    shortlister=shortlister,
                    execution_mode=execution_mode,
                    step_discipline=step_discipline,
                )
                result.pending_interaction = await self._read_pending_interaction(result.thread_id)
                trace.end(
                    result.answer,
                    error=result.error,
                    metadata={"thread_id": result.thread_id, "tool_calls": len(result.tool_calls or [])},
                )
                return result

    async def _invoke_untraced(
        self,
        message: Union[str, List[BaseMessage], None] = None,
        thread_id: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        action_response: Optional[Any] = None,
        user_context: Optional[str] = None,
        track_tool_calls: bool = False,
        variables: Optional[Dict[str, Any]] = None,
        shortlister: Optional["Shortlister"] = None,
        execution_mode: Optional[str] = None,
        step_discipline: Optional[str] = None,
        resume: Optional[InteractionResume] = None,
    ) -> InvokeResult:
        """
        Invoke the agent with a message and get the response.

        This method handles message formatting, graph execution, and response extraction.
        Can also resume execution after a human-in-the-loop interaction.

        Args:
            message: User message (string), list of messages, or None to resume execution
            thread_id: Thread ID (required for resume, auto-generated for new conversations)
            config: Optional LangGraph config (for advanced usage)
            action_response: Optional ActionResponse for resuming after approval/interruption
            track_tool_calls: If True, tracks all tool calls with metadata (name, arguments,
                result, operation_id, duration_ms, etc.) and returns them in result.tool_calls
            variables: Optional dict of variables to make available in the agent's context.
                Used when delegating from a supervisor to pass context to sub-agents.
            shortlister: Overrides the agent's shortlister for this call only, e.g.
                `Shortlister(strategy="hybrid")`. None = use the agent default.
            execution_mode: `"codeact"` or `"function_calling"` for this call only.
                None = use the agent default.
            step_discipline: `"off"` or `"one_tool_per_step"` for this call only.
                None = use the agent default.

        Returns:
            InvokeResult containing:
            - answer: The agent's final answer
            - tool_calls: List of tool calls made (when track_tool_calls=True)
            - thread_id: Thread ID used for this invocation
            - error: Error message if execution failed
            - policy_decisions: Ordered policy outcomes for this invocation

        Example:
            ```python
            # Simple single-turn with tool call tracking
            result = await agent.invoke("What's 2+2?", track_tool_calls=True)
            print(result.answer)  # Access the answer
            print(result.tool_calls)  # Access tool calls

            # Inspect policies that affected this invocation
            for decision in result.policy_decisions:
                print(decision.policy_id, decision.stage, decision.outcome)

            # The result also converts to string for backward compatibility
            print(result)  # Prints the answer

            # Access tool calls with operation_id (original OpenAPI operationId)
            for call in result.tool_calls:
                print(f"Tool: {call['name']}, Operation ID: {call.get('operation_id')}")

            # Multi-turn conversation
            messages = [
                HumanMessage(content="My name is Alice"),
                AIMessage(content="Nice to meet you, Alice!"),
                HumanMessage(content="What's my name?"),
            ]
            result = await agent.invoke(messages)

            # Resume after approval
            from datetime import datetime
            from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import (
                ActionResponse, ActionType
            )
            approval = ActionResponse(
                action_id="tool_approval",
                response_type=ActionType.CONFIRMATION,
                confirmed=True,
                timestamp=datetime.now().isoformat(),
            )
            result = await agent.invoke(None, thread_id="user-123", action_response=approval)
            ```
        """
        if self.hooks and not self.hooks.in_run():
            return await self._invoke_with_hooks(
                message,
                thread_id=thread_id,
                config=config,
                action_response=action_response,
                user_context=user_context,
                track_tool_calls=track_tool_calls,
                variables=variables,
                shortlister=shortlister,
                execution_mode=execution_mode,
                step_discipline=step_discipline,
                resume=resume,
            )
        if resume is not None:  # checked by invoke(); resumes the graph like any HITL response
            action_response = resume.to_action_response()
        # Initialize OpenLit observability (idempotent, no-op if disabled or not installed)
        init_openlit()

        slash_result = None
        if isinstance(message, str):
            try:
                slash_result = await self._dispatch_slash(message, thread_id)
            except Exception as e:
                return InvokeResult(
                    answer="",
                    tool_calls=[],
                    thread_id=thread_id,
                    error=f"Slash dispatch failed: {e}",
                )

        await self._ensure_initialized()

        # Initialize policy system if auto_load_policies is enabled and not yet initialized
        # This ensures policies are loaded before first invocation
        if self._auto_load_policies and (not hasattr(self, '_policy_system') or self._policy_system is None):
            await self.policies._ensure_policy_system()
            logger.debug("Policy system auto-initialized during first invoke()")

        # Setup config (shallow-copied so we don't mutate the caller's dict)
        run_config = self._prepare_run_config(config)
        self._apply_shortlister(run_config, shortlister)
        self._apply_execution_mode(run_config, execution_mode, step_discipline)

        # Pass track_tool_calls flag via configurable
        run_config["configurable"]["track_tool_calls"] = track_tool_calls

        # Run receipt (advanced_features.run_receipt, default off): per-run
        # token/cost/timing metrics, collected fail-safe so a receipt problem
        # can never affect the run itself.
        receipt_collector: Optional[RunMetricsCollector] = None
        receipt_started_at: Optional[float] = None
        try:
            if settings.advanced_features.run_receipt:
                receipt_collector = RunMetricsCollector()
                receipt_started_at = time.monotonic()
                if not track_tool_calls:
                    # Tool durations for the receipt require tracking, but the
                    # caller did not opt into payload capture: timings-only mode
                    # records tool name/duration, never arguments/results/errors.
                    run_config["configurable"]["track_tool_calls"] = "timings_only"
        except Exception as e:
            logger.debug(f"Run receipt disabled: {e}")

        # Pass skills configuration via configurable (overrides settings when set)
        if self._enable_skills is not None:
            run_config["configurable"]["skills_enabled"] = self._enable_skills
        if self._skills_folder is not None:
            run_config["configurable"]["skills_folder"] = str(self._skills_folder)

        # Ensure graph is created (needed for state retrieval)
        _ = self.graph

        # Handle resume case (message is None or action_response is provided)
        if message is None or action_response is not None:
            if not thread_id:
                raise ValueError(
                    "thread_id is required when resuming execution (message=None or action_response provided)"
                )

            run_config["configurable"]["thread_id"] = thread_id

            # Set session.id for OpenLit observability (if enabled)
            set_session_attribute(thread_id)

            # Add policy system to config if available
            if self._policy_system:
                run_config["configurable"]["policy_system"] = self._policy_system

            # Add knowledge engine for awareness injection
            self._inject_knowledge_to_config(run_config)

            # Add callbacks (TokenUsageTracker + user callbacks merged with per-call callbacks)
            self._apply_callbacks(
                run_config, extra_callbacks=[receipt_collector] if receipt_collector else None
            )

            from langgraph.types import Command

            # tool_calls accumulate on the thread state across turns; snapshot
            # the prior count so the receipt covers only this resume segment
            # (matching the token/time scope of the fresh collector).
            resume_prior_tool_calls = 0
            if receipt_collector is not None:
                try:
                    prior_state = await self.graph.aget_state(run_config)
                    if prior_state and prior_state.values:
                        resume_prior_tool_calls = len(prior_state.values.get("tool_calls") or [])
                except Exception as e:
                    logger.debug(f"Run receipt: could not snapshot prior tool_calls: {e}")

            if action_response:
                logger.info(
                    f"Resuming execution after HITL response (action_id: {action_response.action_id})"
                )
                result = await self.graph.ainvoke(
                    Command(resume=action_response.model_dump()),
                    config=run_config,
                )
            else:
                result = await self.graph.ainvoke(None, config=run_config)

            # Extract final answer. A "" from a completed finalize with a
            # formatter configured is a deliberate result — skip the empty-
            # answer substitutions below (same gate as the fresh-turn path).
            final_answer = result.get("final_answer", "")
            empty_is_final = not final_answer and _empty_answer_is_final(result, self._formatter_in_play())

            error_msg = None
            if not final_answer and not empty_is_final and result.get("error"):
                error_msg = result['error']
                final_answer = f"Error: {error_msg}"

            # Check if graph interrupted again
            if not final_answer and not empty_is_final:
                try:
                    state = await self.graph.aget_state(run_config)
                    if state.next:  # Has pending nodes = interrupted again
                        logger.info("Graph interrupted again for human-in-the-loop interaction")
                        final_answer = (
                            "⏸️ Execution paused for approval. "
                            "Use agent.invoke(None, thread_id=..., action_response=...) to resume."
                        )
                except Exception as e:
                    logger.debug(f"Could not check interrupt state: {e}")

            # Get tool calls from result (only if tracking was enabled)
            tool_calls = result.get("tool_calls", []) if track_tool_calls else []
            sources = result.get("sources", []) or []

            from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.variable_bridge import VariableBridge

            _hitl_variables = VariableBridge.extract_values(result.get("variables_storage", {}) or {})

            return InvokeResult(
                answer=final_answer,
                tool_calls=tool_calls,
                sources=sources,
                thread_id=thread_id,
                error=error_msg,
                variables=_hitl_variables,
                policy_decisions=_policy_decisions_from_result(result, "cuga_lite_metadata"),
                receipt=self._build_run_receipt(
                    receipt_collector,
                    receipt_started_at,
                    (result.get("tool_calls") or [])[resume_prior_tool_calls:],
                ),
            )

        # Normal invocation case
        # Convert message to list of BaseMessage
        if isinstance(message, str):
            from langchain_core.messages import HumanMessage

            # If dispatch resolved a skill, soft-dispatch: the planner input
            # becomes the translated suggestion ("use the skill named '<name>'
            # to: <args>") and the planner decides to call ``load_skill``
            # itself. No messages are injected.
            if slash_result is not None and slash_result.kind == "skill" and slash_result.planner_input:
                new_messages = [HumanMessage(content=slash_result.planner_input)]
            else:
                new_messages = [HumanMessage(content=message)]
        else:
            new_messages = message

        # Auto-generate thread_id if not provided (required for checkpointer)
        if not thread_id:
            thread_id = f"sdk_{uuid.uuid4().hex[:8]}"
            logger.debug(f"Auto-generated thread_id: {thread_id}")

        # Setup config early to check for existing state
        run_config["configurable"]["thread_id"] = thread_id

        # New user turn (not a HITL resume — that path returns above): scope
        # citations to this turn's retrieval so an id from an earlier turn resolves
        # in this answer only if the citation check verifies it. Mirrors the
        # server's event_stream hook.
        _begin_citation_turn(thread_id)
        # A session that the loop opens is there when the model is asked.
        for environment in getattr(self, "_environments", ()):
            await environment.ready(thread_id)

        from cuga.backend.cuga_graph.state.agent_state import AgentState

        # Try to get existing state for this thread_id
        existing_state = None
        try:
            state_snapshot = await self.graph.aget_state(run_config)
        except Exception as exc:
            raise RuntimeError("Could not read conversation state. Please retry.") from exc
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import pending_from_snapshot

        pending = pending_from_snapshot(state_snapshot)
        if pending is not None:  # resume it first; the thread stays unchanged
            raise InteractionPendingError(pending)
        try:
            if state_snapshot and state_snapshot.values:
                existing_state = AgentState(**state_snapshot.values)
                logger.debug(f"Found existing state for thread_id: {thread_id}")
        except Exception as exc:
            raise RuntimeError("Could not read conversation state. Please retry.") from exc

        # Build state: use existing state if available, otherwise create new
        if existing_state:
            # Append new messages to existing chat history
            existing_chat_messages = existing_state.chat_messages or []
            updated_chat_messages = existing_chat_messages + new_messages

            # Update existing state with new messages
            initial_state_dict = existing_state.model_dump()
            initial_state_dict["chat_messages"] = updated_chat_messages
            initial_state_dict["input"] = new_messages[-1].content if new_messages else ""
            # InvokeResult reports decisions for this request, not the entire
            # checkpointed conversation. HITL resume bypasses this branch and
            # therefore preserves the interrupted request's decision lifecycle.
            initial_state_dict["cuga_lite_metadata"] = _reset_policy_decisions(
                initial_state_dict.get("cuga_lite_metadata")
            )
            # Per-turn, not thread-scoped: a checkpointed True from turn N must
            # not mark turn N+1 as finalized (it would skip pause/error/
            # transcript recovery when a formatter is configured). HITL resume
            # bypasses this branch, deliberately keeping the interrupted
            # turn's flag (review: sami-marreed on #707).
            initial_state_dict["final_answer_finalized"] = False

            # Update user_context (pi) if provided
            if user_context:
                initial_state_dict["pi"] = user_context

            # Inject variables if provided (from supervisor delegation)
            if variables:
                from cuga.backend.cuga_graph.state.agent_state import StateVariablesManager

                var_manager = StateVariablesManager(existing_state)
                for var_name, var_value in variables.items():
                    var_manager.add_variable(
                        var_value, name=var_name, description=f"Passed from supervisor: {var_name}"
                    )
                initial_state_dict["variables_storage"] = existing_state.variables_storage

            initial_state_pydantic = AgentState(**initial_state_dict)
            logger.debug(
                f"Appended {len(new_messages)} new message(s) to existing conversation "
                f"({len(existing_chat_messages)} existing messages)"
            )
        else:
            # Create new state for HITL wrapper graph (uses AgentState format)
            # The wrapper will pass this to CugaLiteSubgraph which expects CugaLiteState format
            initial_state = {
                "chat_messages": new_messages,
                "thread_id": thread_id,
                "pi": user_context,
                "input": new_messages[-1].content if new_messages else "",
                "url": "",  # Required by AgentState (used for web navigation, empty for SDK)
                "cuga_lite_metadata": _reset_policy_decisions(None),
            }
            initial_state_pydantic = AgentState(**initial_state)

            # Inject variables if provided (from supervisor delegation)
            if variables:
                from cuga.backend.cuga_graph.state.agent_state import StateVariablesManager

                var_manager = StateVariablesManager(initial_state_pydantic)
                for var_name, var_value in variables.items():
                    var_manager.add_variable(
                        var_value, name=var_name, description=f"Passed from supervisor: {var_name}"
                    )
                logger.debug(f"Injected {len(variables)} variables into new state: {list(variables.keys())}")

            logger.debug(f"Created new state for thread_id: {thread_id}")

        # Set session.id for OpenLit observability (if enabled)
        set_session_attribute(thread_id)

        # Add policy system to config if available
        if self._policy_system:
            run_config["configurable"]["policy_system"] = self._policy_system

        # Add callbacks (TokenUsageTracker + user callbacks merged with per-call callbacks)
        self._apply_callbacks(run_config, extra_callbacks=[receipt_collector] if receipt_collector else None)

        # Add knowledge engine for awareness injection
        self._inject_knowledge_to_config(run_config)

        # tool_calls accumulate on the thread state across turns; snapshot the
        # prior count so the receipt only covers this invocation.
        prior_tool_calls_count = len(initial_state_pydantic.tool_calls or [])

        # Invoke the graph
        total_messages = len(initial_state_pydantic.chat_messages or [])
        logger.debug(f"Invoking agent with {total_messages} total message(s) in conversation")
        result = await self.graph.ainvoke(initial_state_pydantic, config=run_config)

        # Extract final answer and error
        final_answer = result.get("final_answer", "")
        error_msg = None

        if not final_answer and result.get("error"):
            error_msg = result['error']
            final_answer = f"Error: {error_msg}"

        # Fallback: if final_answer is still empty, look at the last non-empty AI message.
        # Reasoning models sometimes return content='' with the answer only in
        # additional_kwargs['reasoning_content'], so check both fields.
        # Gated on finalization NOT having run (every FinalAnswerNode terminal
        # branch appends an AIMessage named FinalAnswerAgent): an empty string
        # from a completed finalize is a valid answer-function result, and the
        # fallback re-applying the function would break the once-only contract.
        fallback_sources = None
        if not final_answer and not _empty_answer_is_final(result, self._formatter_in_play()):
            for msg in reversed(result.get("chat_messages", [])):
                if getattr(msg, "type", None) != "ai":
                    continue
                text = getattr(msg, "content", "") or (
                    getattr(msg, "additional_kwargs", {}).get("reasoning_content", "")
                )
                if text:
                    final_answer = text
                    logger.debug("final_answer extracted from last AI chat message (fallback)")
                    break

            # Chat transcript keeps raw [sN] markers by design; the
            # fallback text bypassed FinalAnswerNode entirely, so mirror
            # finalize_answer here: answer function first, then citation
            # resolution, before returning it to the caller.
            if final_answer:
                final_answer = _apply_answer_function_to_text(final_answer, self._answer_function)

            from cuga.backend.knowledge.sources import has_citation_markers

            if final_answer and has_citation_markers(final_answer):
                from types import SimpleNamespace

                from cuga.backend.cuga_graph.nodes.answer.final_answer import FinalAnswerNode

                # The same steps as FinalAnswerNode: the citation check, then resolution (strip
                # mode when citations are off for this thread). The graph run is over, so the
                # run's config is no longer current. Set it again: this agent's citation settings
                # and its model come from it (run_knowledge_config, _citation_check_llm).
                from langchain_core.runnables.config import var_child_runnable_config

                fallback = SimpleNamespace(final_answer=final_answer, thread_id=thread_id, sources=[])
                config_token = var_child_runnable_config.set(run_config)
                try:
                    verdicts = await FinalAnswerNode.check_citation_support(fallback)
                    FinalAnswerNode.apply_citation_resolution(fallback, verdicts)
                finally:
                    var_child_runnable_config.reset(config_token)
                final_answer, fallback_sources = fallback.final_answer, fallback.sources
            else:
                fallback_sources = []

        # Check if graph interrupted for approval
        if not final_answer:
            try:
                state = await self.graph.aget_state(run_config)
                if state.next:  # Has pending nodes = interrupted
                    logger.info("Graph interrupted for human-in-the-loop interaction")
                    final_answer = (
                        "⏸️ Execution paused for approval. "
                        "Use agent.invoke(None, thread_id=..., action_response=...) to resume."
                    )
            except Exception as e:
                logger.debug(f"Could not check interrupt state: {e}")

        # Get tool calls from result (only if tracking was enabled)
        tool_calls = result.get("tool_calls", []) if track_tool_calls else []

        # Citation sources: normal path reads the graph state; if the empty-answer
        # fallback fired, its locally-resolved sources supersede the state copy.
        sources = result.get("sources", []) or []
        if fallback_sources is not None:
            sources = fallback_sources

        # Extract sub-agent variables for VariableBridge (Phase 8).
        from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.variable_bridge import VariableBridge

        _result_variables = VariableBridge.extract_values(result.get("variables_storage", {}) or {})

        if settings.advanced_features.benchmark == "appworld":
            from cuga.backend.cuga_graph.nodes.answer.final_answer_agent.prompts.load_prompt import (
                FinalAnswerAppworldOutput,
                appworld_plain_post_llm_runnable,
                is_appworld_action_label,
                load_appworld_final_answer_prompt,
                load_appworld_plain_final_answer_prompt,
                load_appworld_task_classifier_prompt,
                parse_appworld_plain_completion,
            )
            from cuga.backend.llm.errors import ainvoke_with_retry_on_tool_choice_none
            from cuga.backend.cuga_graph.nodes.shared.base_agent import BaseAgent
            from langchain_core.messages import AIMessage

            llm_model = _get_llm_manager().get_model(settings.agent.final_answer.model)
            appworld_plain = getattr(settings.advanced_features, "appworld_final_answer_plain", False)
            invoke_payload = {
                "input": message if isinstance(message, str) else message[-1].content,
                "last_planner_answer": final_answer,
            }
            # Same ACTION/QUERY gate as FinalAnswerAgent (plain mode): action tasks → N/A.
            # Gate extraction on this decision, not on `final_answer == "N/A"` — a planner
            # that legitimately answers the string "N/A" on a QUERY task must still be
            # extracted, as it was before the classifier existed.
            is_action = False
            if appworld_plain and getattr(settings.advanced_features, "appworld_classify_action_tasks", True):
                try:
                    classifier = BaseAgent.get_chain(
                        load_appworld_task_classifier_prompt(model_config=settings.agent.final_answer.model),
                        llm_model,
                        wx_json_mode="no_format",
                    )
                    clf_msg = await classifier.ainvoke(invoke_payload)
                    clf_raw = (clf_msg.content if hasattr(clf_msg, "content") else str(clf_msg)) or ""
                    if is_appworld_action_label(clf_raw):
                        logger.info("SDK AppWorld classifier -> ACTION (answer=N/A)")
                        is_action = True
                        final_answer = "N/A"
                    else:
                        logger.info("SDK AppWorld classifier -> QUERY")
                except Exception as e:
                    logger.warning(f"SDK AppWorld action/query classifier failed, defaulting to QUERY: {e}")
            if not is_action:
                if appworld_plain:
                    pmt = load_appworld_plain_final_answer_prompt(
                        model_config=settings.agent.final_answer.model
                    )
                    chain = (
                        BaseAgent.get_chain(pmt, llm_model, wx_json_mode="no_format")
                        | appworld_plain_post_llm_runnable()
                    )
                else:
                    pmt = load_appworld_final_answer_prompt(model_config=settings.agent.final_answer.model)
                    chain = BaseAgent.get_chain(pmt, llm_model, FinalAnswerAppworldOutput)
                if appworld_plain:
                    final_answer_res = await ainvoke_with_retry_on_tool_choice_none(chain, invoke_payload)
                else:
                    final_answer_res = await chain.ainvoke(invoke_payload)
                if appworld_plain:
                    if isinstance(final_answer_res, FinalAnswerAppworldOutput):
                        final_answer = final_answer_res.final_answer
                    elif isinstance(final_answer_res, AIMessage):
                        raw = final_answer_res.content
                        if isinstance(raw, list):
                            raw = "".join((b.get("text", "") if isinstance(b, dict) else str(b)) for b in raw)
                        final_answer = parse_appworld_plain_completion(str(raw))
                    else:
                        final_answer = str(final_answer_res)
                else:
                    final_answer = final_answer_res.final_answer
        return InvokeResult(
            answer=final_answer,
            tool_calls=tool_calls,
            sources=sources,
            thread_id=thread_id,
            error=error_msg,
            variables=_result_variables,
            policy_decisions=_policy_decisions_from_result(result, "cuga_lite_metadata"),
            receipt=self._build_run_receipt(
                receipt_collector,
                receipt_started_at,
                (result.get("tool_calls") or [])[prior_tool_calls_count:],
            ),
        )

    async def stream(
        self,
        message: Union[str, List[BaseMessage], None] = None,
        thread_id: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        action_response: Optional[Any] = None,  # ActionResponse for resuming after HITL
        shortlister: Optional["Shortlister"] = None,
        execution_mode: Optional[str] = None,
        step_discipline: Optional[str] = None,
        resume: Optional[InteractionResume] = None,
    ):
        """Stream graph updates. Close the iterator explicitly when stopping early.

        For deterministic cleanup after ``break`` (especially if keeping the iterator), use
        ``async with contextlib.aclosing(agent.stream(...)) as updates:`` around the loop,
        or call ``await updates.aclose()``. Breaking an ``async for`` alone does not close it.

        When a tool paused the run for a user interaction, the last update is
        ``((), {"pending_interaction": PendingInteraction})``. ``resume`` works as in ``invoke()``.
        """
        init_otel()  # before the trace opens; does nothing unless observability.tracing is "otel"
        # A dedicated pull task owns the trace context for the whole stream. It advances only on
        # demand: neither tracing nor graph ContextVars leak into the consumer between updates.
        # One task also keeps ContextVar tokens valid on Python 3.10 (which has no Task(context=)).
        from contextlib import aclosing

        from cuga.backend.observability.langfuse_sdk import (
            check_tool_ownership,
            cuga_owns_trace,
            final_answer,
            run_trace,
        )
        from cuga.backend.observability.otel.hooks import Cancelled

        config = self._trace_run_config(config)
        thread_id = self._trace_thread_id(message, thread_id, action_response, config)

        def source():
            # A resume holds the thread's resume claim from its check to the end of the stream.
            return _holding_resume_claim(
                self,
                thread_id,
                action_response,
                resume,
                self._stream_untraced(
                    message,
                    thread_id=thread_id,
                    config=config,
                    action_response=action_response,
                    shortlister=shortlister,
                    execution_mode=execution_mode,
                    step_discipline=step_discipline,
                    resume=resume,
                ),
            )

        if not cuga_owns_trace(config, getattr(self, "_callbacks", None)):
            # Without an SDK span, preserve caller-task execution and ContextVar changes.
            check_tool_ownership(config, getattr(self, "_callbacks", None))
            async with aclosing(source()) as updates:
                async for state in updates:
                    yield state
            return

        requests = asyncio.Queue()
        traces = []  # the driver's RunTrace, so cleanup that outlives the grace period can end it

        async def drive():
            response = None
            try:
                response = await requests.get()
                async with run_trace(
                    "cuga.stream",
                    message,
                    thread_id,
                    config,
                    default_callbacks=getattr(self, "_callbacks", None),
                ) as trace:
                    traces.append(trace)
                    last = None
                    try:
                        async with aclosing(source()) as updates:
                            while True:
                                if response is None:  # normal early close, not a failed agent run
                                    trace.agent_run.left()
                                    return
                                try:
                                    state = await updates.__anext__()
                                except StopAsyncIteration:
                                    if not response.done():
                                        response.set_result((False, None))
                                    response = None
                                    return
                                last = state
                                if not response.done():
                                    response.set_result((True, state))
                                response = None
                                response = await requests.get()
                    finally:
                        # Includes early close and errors; close the graph/hook generators first.
                        trace.end(final_answer(last))
            except BaseException as exc:
                if response is not None and not response.done():
                    response.set_exception(exc)
                raise

        driver = asyncio.create_task(drive())
        advancing = False
        try:
            while True:
                response = asyncio.get_running_loop().create_future()
                requests.put_nowait(response)
                advancing = True
                try:
                    await asyncio.wait((response, driver), return_when=asyncio.FIRST_COMPLETED)
                    if not response.done():
                        # Cancellation/failure between pulls may leave no response producer.
                        driver.result()
                        raise RuntimeError("stream driver exited without a response")
                    available, state = response.result()
                finally:
                    if not response.done():
                        response.cancel()
                    elif not response.cancelled():
                        response.exception()  # Retrieve a racing driver failure on caller cancellation.
                advancing = False
                if not available:
                    return
                yield state
        finally:
            if not driver.done():
                if advancing:
                    driver.cancel()
                else:
                    requests.put_nowait(None)

            def stop_driver():
                # Don't wait for a generator that suppresses cancellation indefinitely.
                # Retrieve any late error so it isn't reported as an unhandled task failure.
                driver.cancel()
                driver.add_done_callback(lambda task: None if task.cancelled() else task.exception())
                if driver.done():
                    return
                # The event loop keeps only weak references to tasks: hold the driver until it finishes.
                _DETACHED_STREAM_DRIVERS.add(driver)
                driver.add_done_callback(_DETACHED_STREAM_DRIVERS.discard)
                # End the root observation now; the detached cleanup may run for much longer.
                for trace in traces:
                    trace.end(
                        error=Cancelled("cancelled: stream cleanup was still running when the caller left")
                    )
                    trace.close()

            if not driver.done():
                try:
                    # Let normal close finish deterministically. Give an already-cancelled
                    # pull only a short grace period to unwind before returning to its caller.
                    done, _ = await asyncio.wait({driver}, timeout=0.5 if advancing else None)
                except asyncio.CancelledError:
                    stop_driver()
                    raise
                if not done:
                    stop_driver()
            if driver.done():
                try:
                    driver.result()
                except asyncio.CancelledError:
                    if not advancing:
                        raise

    async def _stream_untraced(
        self,
        message: Union[str, List[BaseMessage], None] = None,
        thread_id: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        action_response: Optional[Any] = None,  # ActionResponse for resuming after HITL
        shortlister: Optional["Shortlister"] = None,
        execution_mode: Optional[str] = None,
        step_discipline: Optional[str] = None,
        resume: Optional[InteractionResume] = None,
    ):
        """
        Stream the agent's execution step by step.

        This method yields state updates as the agent processes the task,
        allowing you to monitor progress in real-time.
        Can also resume execution after a human-in-the-loop interaction.

        With ``CugaAgent(hooks=...)``, only the model, plan and tool hooks run here; session_start,
        on_user_message, before_reply and on_task_end run in ``invoke()`` only.

        Args:
            message: User message (string), list of messages, or None to resume execution
            thread_id: Thread ID (required for resume, auto-generated for new conversations)
            config: Optional LangGraph config
            action_response: Optional ActionResponse for resuming after approval/interruption
            shortlister: Overrides the agent's shortlister for this call only, e.g.
                `Shortlister(strategy="hybrid")`. None = use the agent default.
            execution_mode: `"codeact"` or `"function_calling"` for this call only.
                None = use the agent default.
            step_discipline: `"off"` or `"one_tool_per_step"` for this call only.
                None = use the agent default.

        Yields:
            State updates as the agent executes

        Example:
            ```python
            # Stream normal execution
            async for state in agent.stream("Calculate 10 factorial"):
                print(f"Step: {state.get('step_count', 0)}")
                if state.get('script'):
                    print(f"Code: {state['script']}")

            # Stream resume after approval
            approval = ActionResponse(...)
            async for state in agent.stream(None, thread_id="user-123", action_response=approval):
                print(f"Resuming: {state}")
            ```
        """
        from contextlib import aclosing

        # Before any work: a refused message or resume leaves the thread unchanged.
        action_response = await self._check_interaction(message, thread_id, action_response, resume)

        # Initialize OpenLit observability (idempotent, no-op if disabled or not installed)
        init_openlit()

        await self._ensure_initialized()

        # Initialize policy system if auto_load_policies is enabled and not yet initialized
        # This ensures policies are loaded before first stream
        if self._auto_load_policies and (not hasattr(self, '_policy_system') or self._policy_system is None):
            await self.policies._ensure_policy_system()
            logger.debug("Policy system auto-initialized during first stream()")

        # Setup config (shallow-copied so we don't mutate the caller's dict)
        run_config = self._prepare_run_config(config)
        self._apply_shortlister(run_config, shortlister)
        self._apply_execution_mode(run_config, execution_mode, step_discipline)

        # Pass skills configuration via configurable (overrides settings when set)
        if self._enable_skills is not None:
            run_config["configurable"]["skills_enabled"] = self._enable_skills
        if self._skills_folder is not None:
            run_config["configurable"]["skills_folder"] = str(self._skills_folder)

        # Handle resume case (message is None or action_response is provided)
        if message is None or action_response is not None:
            if not thread_id:
                raise ValueError(
                    "thread_id is required when resuming execution (message=None or action_response provided)"
                )

            run_config["configurable"]["thread_id"] = thread_id

            # Set session.id for OpenLit observability (if enabled)
            set_session_attribute(thread_id)

            # Add policy system to config if available
            if self._policy_system:
                run_config["configurable"]["policy_system"] = self._policy_system

            # Add callbacks (TokenUsageTracker + user callbacks merged with per-call callbacks)
            self._apply_callbacks(run_config)

            # Add knowledge engine for awareness injection
            self._inject_knowledge_to_config(run_config)

            from langgraph.types import Command

            resume_input = Command(resume=action_response.model_dump()) if action_response else None
            if action_response:
                logger.info(f"Streaming resume after HITL response (action_id: {action_response.action_id})")

            async with aclosing(
                self._in_hooks_run(
                    self.graph.astream(
                        resume_input,
                        config=run_config,
                        stream_mode="updates",
                        subgraphs=True,
                    ),
                    thread_id,
                )
            ) as updates:
                async for state in updates:
                    yield state
            async for state in self._pending_interaction_update(thread_id):
                yield state
            return

        # Normal streaming case
        # Convert message to list of BaseMessage
        if isinstance(message, str):
            from langchain_core.messages import HumanMessage

            messages = [HumanMessage(content=message)]
        else:
            messages = message

        # Auto-generate thread_id if not provided (required for checkpointer)
        if not thread_id:
            thread_id = f"sdk_{uuid.uuid4().hex[:8]}"
            logger.debug(f"Auto-generated thread_id: {thread_id}")

        # Create initial state for HITL wrapper graph (uses AgentState format)
        initial_state = {
            "chat_messages": messages,
            "thread_id": thread_id,
            "input": messages[-1].content if messages else "",
            "url": "",  # Required by AgentState (used for web navigation, empty for SDK)
            "cuga_lite_metadata": _reset_policy_decisions(None),
        }

        run_config["configurable"]["thread_id"] = thread_id

        # New user turn (the resume path returned above), as in invoke().
        _begin_citation_turn(thread_id)
        # As in invoke(): a session that the loop opens is there when the model is asked.
        for environment in getattr(self, "_environments", ()):
            await environment.ready(thread_id)

        # Set session.id for OpenLit observability (if enabled)
        set_session_attribute(thread_id)

        # Add policy system to config if available
        if self._policy_system:
            run_config["configurable"]["policy_system"] = self._policy_system

        # Add callbacks (TokenUsageTracker + user callbacks merged with per-call callbacks)
        self._apply_callbacks(run_config)

        # Add knowledge engine for awareness injection
        self._inject_knowledge_to_config(run_config)

        # Stream the graph with subgraph updates enabled
        logger.debug(f"Streaming agent with {len(messages)} messages")
        async with aclosing(
            self._in_hooks_run(
                self.graph.astream(
                    initial_state,
                    config=run_config,
                    stream_mode="updates",  # Stream node updates (including subgraph internals)
                    subgraphs=True,  # Include subgraph updates
                ),
                thread_id,
            )
        ) as updates:
            async for state in updates:
                yield state
        async for state in self._pending_interaction_update(thread_id):
            yield state

    async def _pending_interaction_update(self, thread_id: Optional[str]):
        """The last stream update when the run paused for a user interaction (none otherwise)."""
        pending = await self._read_pending_interaction(thread_id)
        if pending is not None:
            yield ((), {"pending_interaction": pending})

    def _in_hooks_run(self, updates: Any, thread_id: Optional[str]) -> Any:
        """The graph updates of one stream(), read inside a hook run of their own, as invoke() has one: tool notes
        carried to the next model call stay in this stream (a stream outside any run would share them with every
        other thread). The caller of stream() never runs inside that run (see ``HookRegistry.run_stream``)."""
        if getattr(self, "hooks", None) and not self.hooks.in_run():
            return self.hooks.run_stream(updates, thread_id)
        return updates

    def add_tool(self, tool: BaseTool):
        """
        Add a tool to the agent dynamically.

        Note: This only works if using DirectLangChainToolsProvider directly or
        wrapped by ToolGuardingToolProvider. The graph will need to be recreated
        on next invocation.

        Args:
            tool: LangChain tool to add

        Example:
            ```python
            agent = CugaAgent(tools=[tool1])

            @tool
            def new_tool(x: int) -> int:
                '''A new tool'''
                return x * 2

            agent.add_tool(new_tool)
            result = await agent.invoke("Use new_tool with 5")
            ```
        """
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import invalidate_toolguard_provider
        from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
        from cuga.backend.hooks.registry import (
            base_tool_provider,
            hook_wrapper_records,
            wrap_tools_with_hooks,
        )

        base_provider = base_tool_provider(self.tool_provider)
        if isinstance(base_provider, DirectLangChainToolsProvider) and hasattr(
            self.tool_provider, "add_tool"
        ):
            if self.hooks:  # the same tool-call hooks as the tools given at construction
                (tool,) = wrap_tools_with_hooks(
                    [tool], self.hooks, record=hook_wrapper_records(self.tool_provider, tool)
                )
            self.tool_provider.add_tool(tool)
            invalidate_toolguard_provider(self.tool_provider)  # noqa: F821
            # Reset graph so it gets recreated with new tools
            self._graph = None
            self._compiled_graph = None
            logger.info(f"Added tool '{tool.name}' - graph will be recreated on next invocation")
        else:
            raise ValueError(
                "add_tool() only works with DirectLangChainToolsProvider or compatible wrapped providers. "
                "Use a custom tool provider for dynamic tool management."
            )

    def add_tools(self, tools: List[BaseTool]):
        """
        Add multiple tools to the agent dynamically.

        Args:
            tools: List of LangChain tools to add

        Example:
            ```python
            agent = CugaAgent()
            agent.add_tools([tool1, tool2, tool3])
            ```
        """
        for tool in tools:
            self.add_tool(tool)

    invoke.__doc__ = _invoke_untraced.__doc__
    stream.__doc__ = (stream.__doc__ or "") + (_stream_untraced.__doc__ or "")


class CugaSupervisor:
    """
    Supervisor for orchestrating multiple CugaAgent instances.

    Supports both internal CugaAgent instances and external A2A agents.

    Example (Programmatic):
        from cuga import CugaAgent, CugaSupervisor
        from cuga.backend.tools_env.registry import ToolRegistry

        # Create supervisor with model configuration
        supervisor = CugaSupervisor(
            model_provider="groq",
            model_name="openai/gpt-oss-120b",
            description="Supervisor for coordinating multiple agents"
        )

        # Add internal agents
        crm_agent = CugaAgent(
            name="crm_agent",
            description="CRM specialist",
            tool_provider=ToolRegistry.get_tool_provider(),
            apps=["crm"]
        )
        supervisor.add_agent("crm_agent", crm_agent)

        # Add external A2A agent
        supervisor.add_agent("external_agent", {
            "name": "external_agent",
            "type": "external",
            "description": "External agent via A2A",
            "config": {
                "a2a_protocol": {
                    "endpoint": "http://localhost:8000",
                    "transport": "http"
                }
            }
        })

        # Execute task
        result = await supervisor.invoke("Get customer data and send email")
        print(result.answer)

        # Access variables
        variables = supervisor.variables_manager.get_variables_summary()
        print(variables)

    Example (YAML):
        supervisor = await CugaSupervisor.from_yaml("supervisor_config.yaml")
        result = await supervisor.invoke("Complex task requiring multiple agents")

    Checkpointer:
        Pass ``checkpointer=`` (keyword-only) to keep the supervisor graph's state in your own
        async-capable LangGraph saver (e.g. ``AsyncSqliteSaver``, ``AsyncPostgresSaver``). None
        (the default) uses a fresh in-process ``MemorySaver``; a sync-only saver raises
        ``TypeError`` on first compile. It is not passed on to internal ``CugaAgent``
        sub-agents, which keep their own checkpointers.
    """

    _given_name: Optional[str] = None  # ``name`` as the caller gave it, for the trace
    _stored_agent: Optional[Tuple[str, Optional[str]]] = None  # the server sets it: agent ID and version

    def __init__(
        self,
        agents: Optional[Dict[str, Union[CugaAgent, Dict[str, Any]]]] = None,
        model: Optional[BaseChatModel] = None,
        description: Optional[str] = None,
        callbacks: Optional[List[BaseCallbackHandler]] = None,
        cuga_lite_max_steps: Optional[int] = None,
        special_instructions: Optional[str] = None,
        tool_provider: "Optional[ToolProviderInterface]" = None,
        policy_system: "Optional[PolicyConfigurable]" = None,
        cuga_folder: Optional[str] = None,
        auto_load_policies: Optional[bool] = None,
        reset_policy_storage: bool = False,
        filesystem_sync: Optional[bool] = None,
        interactive: bool = True,
        name: Optional[str] = None,
        *,
        checkpointer: Optional["BaseCheckpointSaver"] = None,
    ):
        """
        Initialize supervisor.

        Args:
            agents: Dict mapping agent names to:
                - CugaAgent instances (internal agents)
                - Dict with A2A config (external agents)
                If None, agents can be added later via add_agent()
            model: Optional supervisor model override (BaseChatModel instance)
            description: Optional supervisor description
            callbacks: Optional callback handlers
            cuga_lite_max_steps: Optional cap on supervisor steps; defaults to settings
            special_instructions: Optional workflow instructions injected into the supervisor's
                system prompt. Use this to guide the supervisor's multi-turn behaviour
                (e.g. "search first, then present results, then wait for user selection").
            tool_provider: Optional provider for MCP/external tools the supervisor calls directly
            policy_system: Optional PolicyConfigurable instance (auto-created if not provided)
            cuga_folder: Path to .cuga folder containing policy markdown files
            auto_load_policies: If True, automatically loads policies from cuga_folder on first invoke
            reset_policy_storage: If True, clears all existing policies from storage on init
            filesystem_sync: If True, saves policies to .cuga when added/updated (default: True)
            name: Optional supervisor identity mixed into child sub-agent checkpoint keys
            checkpointer: Keyword-only LangGraph saver for the supervisor graph. None = a fresh
                `MemorySaver` (unchanged behavior). Must be async-capable; a sync-only saver
                (e.g. `SqliteSaver`) raises `TypeError` on first compile. Not passed on to
                internal sub-agents.
        """
        from cuga.config import settings

        self._agents = agents or {}
        self._model = model
        self._description = description
        self._callbacks = callbacks
        self._cuga_lite_max_steps = cuga_lite_max_steps
        self._special_instructions = special_instructions
        self._graph = None
        self._compiled_graph = None
        self._checkpointer = checkpointer
        self._supervisor_state = None
        self._interactive = interactive
        from cuga.backend.cuga_graph.nodes.cuga_supervisor.acp_client.pending import (
            PendingACPDelegationRegistry,
        )

        self._pending_acp_registry = PendingACPDelegationRegistry()
        self._policy_system = policy_system
        self._policies_manager = None

        self.cuga_folder = cuga_folder if cuga_folder is not None else settings.policy.cuga_folder
        self._auto_load_policies = (
            auto_load_policies if auto_load_policies is not None else settings.policy.auto_load_policies
        )
        self._filesystem_sync = (
            filesystem_sync if filesystem_sync is not None else settings.policy.filesystem_sync
        )
        self._reset_policy_storage = reset_policy_storage
        from cuga.backend.cuga_graph.nodes.cuga_supervisor.child_checkpoint import supervisor_instance_id

        self._name = supervisor_instance_id(name)
        self._given_name = name

        if tool_provider is not None:
            from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import ensure_toolguard_provider

            policy_storage = self._policy_system.storage if self._policy_system is not None else None
            self.tool_provider = ensure_toolguard_provider(
                tool_provider,
                policy_storage=policy_storage,
                cuga_folder=self.cuga_folder,
                enabled=settings.policy.enabled,
            )
        else:
            self.tool_provider = None

        # Initialize model from settings if not provided
        if not self._model:
            from cuga.config import settings

            from cuga.backend.llm.models import LLMManager

            llm_manager = LLMManager()
            self._model = llm_manager.get_model(settings.agent.code.model)
            logger.info(f"Using default model: {self._model.__class__.__name__}")

    @classmethod
    async def from_yaml(cls, yaml_path: str) -> "CugaSupervisor":
        """
        Load supervisor configuration from YAML file.

        Creates internal CugaAgent instances from YAML config.
        External agents are configured for A2A connection.

        Args:
            yaml_path: Path to YAML configuration file

        Returns:
            CugaSupervisor instance
        """
        from cuga.supervisor_utils.supervisor_config import load_supervisor_config

        config = await load_supervisor_config(yaml_path)

        return cls(
            agents=config.agents,
            model=None,
            special_instructions=config.supervisor.get("special_instructions"),
            name=config.supervisor.get("name"),
        )

    @property
    def policies(self) -> PoliciesManager:
        """Get the policies manager for this supervisor."""
        if self._policies_manager is None:
            self._policies_manager = PoliciesManager(self)
        return self._policies_manager

    async def initialize(self):
        """Initialize policy system and other lazy resources."""
        # Honor reset_policy_storage even without auto-load (parity with CugaAgent.initialize):
        # _ensure_policy_system clears storage when _reset_policy_storage is set.
        needs_init = self._auto_load_policies and (
            not hasattr(self, "_policy_system") or self._policy_system is None
        )
        if needs_init or self._reset_policy_storage:
            await self.policies._ensure_policy_system()
            logger.debug("Supervisor policy system initialized during initialize()")

    def _create_supervisor_hitl_wrapper_graph(self):
        """Wrap the supervisor subgraph with HITL + output-formatter callback (parity with CugaAgent)."""
        from typing import Literal

        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Command

        from cuga.backend.cuga_graph.nodes.cuga_supervisor.cuga_supervisor_graph import (
            create_cuga_supervisor_graph,
        )
        from cuga.backend.cuga_graph.nodes.cuga_supervisor.cuga_supervisor_state import (
            CugaSupervisorState,
        )
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.suggest_actions import SuggestHumanActions
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.wait_for_response import WaitForResponse
        from cuga.backend.cuga_graph.utils.nodes_names import ActionIds, NodeNames

        callback_name = "SupervisorSDKCallback"

        supervisor_subgraph = create_cuga_supervisor_graph(
            supervisor_model=self._model,
            agents=self._agents,
            special_instructions=self._special_instructions,
            tool_provider=self.tool_provider,
            callbacks=self._callbacks,
            supervisor_id=self._name,
            pending_acp_registry=self._pending_acp_registry,
            interactive=self._interactive,
        )
        compiled_subgraph = supervisor_subgraph.compile()

        async def supervisor_sdk_callback(
            state: CugaSupervisorState,
            config: Optional[RunnableConfig] = None,
        ) -> Command[Literal["SupervisorSubgraph", "SuggestHumanActions", "__end__"]]:
            if state.sender == NodeNames.WAIT_FOR_RESPONSE and state.hitl_response:
                if state.hitl_response.action_id == ActionIds.TOOL_APPROVAL:
                    permission = (state.supervisor_metadata or {}).get("acp_permission")
                    if isinstance(permission, dict):
                        from cuga.backend.cuga_graph.nodes.cuga_supervisor.acp_client.pending import (
                            permission_response_decision,
                        )

                        pending_id = permission.get("pending_id")
                        md = dict(state.supervisor_metadata or {})
                        md["acp_permission_resume"] = {
                            "pending_id": pending_id,
                            "agent_name": permission.get("agent_name"),
                            "approved": permission_response_decision(pending_id, state.hitl_response),
                        }
                        state.supervisor_metadata = md
                        state.hitl_action = None
                        state.hitl_response = None
                        state.final_answer = ""
                        state.execution_complete = False
                        state.sender = callback_name
                        return Command(update=state.model_dump(), goto="SupervisorSubgraph")
                    if state.hitl_response.confirmed:
                        md = dict(state.supervisor_metadata or {})
                        md.update({"approval_required": False, "user_approved": True})
                        state.supervisor_metadata = md
                        state.hitl_action = None
                        state.hitl_response = None
                        state.final_answer = ""
                        state.execution_complete = False
                        state.sender = callback_name
                        return Command(update=state.model_dump(), goto="SupervisorSubgraph")
                    policy_name = (state.supervisor_metadata or {}).get("policy_name", "Tool Approval")
                    state.supervisor_metadata = _record_denied_policy_decision(state.supervisor_metadata)
                    state.final_answer = (
                        f"❌ **Execution Cancelled**\n\nYou denied execution required by "
                        f"**{policy_name}**. The supervisor will not proceed with this task."
                    )
                    state.execution_complete = True
                    state.hitl_action = None
                    state.hitl_response = None
                    state.sender = callback_name
                    return Command(update=state.model_dump(), goto=END)

            if state.hitl_action and state.hitl_action.action_id == ActionIds.TOOL_APPROVAL:
                state.sender = callback_name
                return Command(update=state.model_dump(), goto=NodeNames.SUGGEST_HUMAN_ACTIONS)

            from cuga.backend.cuga_graph.policy.output_formatter_utils import apply_output_formatter_policies

            await apply_output_formatter_policies(
                state,
                config,
                context="Supervisor SDK Callback",
                metadata_key="supervisor_metadata",
            )

            # NOTE: no [final_answer].function application here — sub-agents
            # apply it in their own FinalAnswerNode (already-shaped text with
            # resolved [n] chips must not be re-shaped); supervisor-composed
            # synthesis is a documented v1 gap (#621).
            # NOTE: no citation resolution here — sub-agents resolve their own
            # answers via FinalAnswerNode; if supervisor-level retrieval is ever
            # added, resolve [sN] markers before END (see
            # FinalAnswerNode.apply_citation_resolution).
            state.sender = callback_name
            return Command(update=state.model_dump(), goto=END)

        suggest_actions = SuggestHumanActions()
        wait_for_response = WaitForResponse()

        async def dummy_route_to_callback(
            state: CugaSupervisorState,
            config: Optional[RunnableConfig] = None,
        ) -> Command:
            return Command(update=state.model_dump(), goto=callback_name)

        wrapper = StateGraph(CugaSupervisorState)
        wrapper.add_node("SupervisorSubgraph", compiled_subgraph)
        wrapper.add_node(callback_name, supervisor_sdk_callback)
        wrapper.add_node(suggest_actions.name, suggest_actions.node)
        wrapper.add_node(wait_for_response.name, wait_for_response.node)
        for node_name in (
            "FinalAnswerAgent",
            NodeNames.CHAT_AGENT,
            NodeNames.CUGA_LITE,
            NodeNames.ENTRY_ROUTER,
        ):
            wrapper.add_node(node_name, dummy_route_to_callback)

        wrapper.add_edge(START, "SupervisorSubgraph")
        wrapper.add_edge("SupervisorSubgraph", callback_name)

        return wrapper

    @property
    def graph(self):
        """
        Get the underlying LangGraph StateGraph (compiled).

        With observability.tracing = "otel", an application that uses its own tracer or meter provider sets it
        before it reads this property, because OpenTelemetry keeps the first one.

        Returns:
            Compiled LangGraph graph
        """
        init_otel()  # callers can run the graph directly; does nothing unless observability.tracing is "otel"
        if self._compiled_graph is None:
            from cuga.backend.cuga_graph.utils.nodes_names import NodeNames

            # Resolve (and validate) the saver before building, so a bad saver fails fast.
            checkpointer = _resolve_checkpointer(self._checkpointer, "CugaSupervisor")

            if self._graph is None:
                self._graph = self._create_supervisor_hitl_wrapper_graph()

            self._compiled_graph = self._graph.compile(
                checkpointer=checkpointer,
                interrupt_before=[NodeNames.WAIT_FOR_RESPONSE],
            )
            logger.debug("Compiled supervisor graph with HITL wrapper and checkpointer")

        return self._compiled_graph

    async def invoke(
        self,
        message: Optional[str],
        thread_id: Optional[str] = None,
        action_response: Optional[Any] = None,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        checkpoint_thread_id: Optional[str] = None,
    ) -> InvokeResult:
        init_otel()  # before the trace opens; does nothing unless observability.tracing is "otel"
        # One Langfuse trace per call when advanced_features.langfuse_tracing is on (see observability/langfuse_sdk.py).
        from cuga.backend.observability.langfuse_sdk import run_trace

        trace_config: Dict[str, Any] = {"callbacks": list(self._callbacks or [])}
        async with run_trace("cuga.supervisor", message, thread_id, trace_config) as trace:
            await trace.agent_run.identify(self._given_name, self._stored_agent)
            result = await self._invoke_untraced(
                message,
                thread_id=thread_id,
                action_response=action_response,
                user_id=user_id,
                tenant_id=tenant_id,
                checkpoint_thread_id=checkpoint_thread_id,
                _callbacks=trace_config["callbacks"] or None,
            )
            trace.end(result.answer, error=result.error, metadata={"thread_id": result.thread_id})
            return result

    async def _invoke_untraced(
        self,
        message: Optional[str],
        thread_id: Optional[str] = None,
        action_response: Optional[Any] = None,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        checkpoint_thread_id: Optional[str] = None,
        _callbacks: Optional[List[Any]] = None,
    ) -> InvokeResult:
        """
        Invoke the supervisor with a message.

        Args:
            message: User message (string) or None to resume execution
            thread_id: Thread ID (required for resume, auto-generated for new conversations)
            action_response: Optional ActionResponse for resuming after approval/interruption
            user_id: Caller identity mixed into child sub-agent checkpoint keys
            tenant_id: Optional tenant override; defaults to the process service tenant
            checkpoint_thread_id: Optional scoped storage key; thread_id remains the resource identity

        Returns:
            InvokeResult containing answer and metadata
        """
        # Initialize OpenLit observability (idempotent, no-op if disabled or not installed)
        init_openlit()

        needs_init = self._auto_load_policies and (
            not hasattr(self, "_policy_system") or self._policy_system is None
        )
        if needs_init or self._reset_policy_storage:
            await self.policies._ensure_policy_system()
            logger.debug("Supervisor policy system initialized during invoke()")

        import uuid
        from langchain_core.messages import HumanMessage

        is_resume = message is None or action_response is not None
        if is_resume and not thread_id:
            raise ValueError(
                "thread_id is required when resuming execution (message=None or action_response provided)"
            )

        config = {"configurable": {}}
        callbacks = _callbacks if _callbacks is not None else self._callbacks
        if callbacks:
            config["callbacks"] = callbacks
        if self._policy_system:
            config["configurable"]["policy_system"] = self._policy_system

        # Handle resume case
        if is_resume:
            config["configurable"]["thread_id"] = checkpoint_thread_id or thread_id
            if checkpoint_thread_id:
                config["configurable"]["logical_thread_id"] = thread_id
                config["configurable"]["workspace_thread_id"] = thread_id

            # Set session.id for OpenLit observability (if enabled)
            set_session_attribute(thread_id)

            from langgraph.types import Command

            if action_response:
                logger.info(
                    f"Resuming execution after HITL response (action_id: {action_response.action_id})"
                )
                result = await self.graph.ainvoke(
                    Command(resume=action_response.model_dump()),
                    config=config,
                )
            else:
                result = await self.graph.ainvoke(None, config=config)
        else:
            if not thread_id:
                thread_id = f"supervisor_{uuid.uuid4().hex[:8]}"
                logger.debug(f"Auto-generated thread_id: {thread_id}")

            config["configurable"]["thread_id"] = checkpoint_thread_id or thread_id
            if checkpoint_thread_id:
                config["configurable"]["logical_thread_id"] = thread_id
                config["configurable"]["workspace_thread_id"] = thread_id

            # Normal invocation
            from cuga.backend.cuga_graph.nodes.cuga_supervisor.cuga_supervisor_state import (
                CugaSupervisorState,
            )

            initial_state = CugaSupervisorState(
                supervisor_chat_messages=[HumanMessage(content=message)],
                input=message,
                thread_id=thread_id,
                user_id=user_id if user_id else "default",
                url="",  # Required by AgentState
                cuga_lite_max_steps=self._cuga_lite_max_steps,
            )
            from cuga.config import get_service_instance_id, get_tenant_id

            initial_state.service_scope = {
                "tenant_id": tenant_id if tenant_id is not None else get_tenant_id(),
                "instance_id": get_service_instance_id(),
            }

            result = await self.graph.ainvoke(initial_state, config=config)

        # Store state for variables_manager access
        self._supervisor_state = result if isinstance(result, dict) else result

        # Extract final answer
        final_answer = (
            result.get("final_answer", "")
            if isinstance(result, dict)
            else getattr(result, "final_answer", "")
        )
        error_msg = None

        if not final_answer and result.get("error"):
            error_msg = result["error"]
            final_answer = f"Error: {error_msg}"

        if not final_answer:
            try:
                state = await self.graph.aget_state(config)
                if state.next:
                    logger.info("Supervisor graph interrupted for human-in-the-loop interaction")
                    final_answer = (
                        "⏸️ Execution paused for approval. "
                        "Use supervisor.invoke(None, thread_id=..., action_response=...) to resume."
                    )
            except Exception as e:
                logger.debug(f"Could not check supervisor interrupt state: {e}")

        # Get tool calls if available
        tool_calls = (
            result.get("tool_calls", []) if isinstance(result, dict) else getattr(result, "tool_calls", [])
        )

        # Citation sources bridged from sub-agent state (empty when the
        # supervisor state doesn't carry them).
        sources = (
            result.get("sources", []) if isinstance(result, dict) else getattr(result, "sources", [])
        ) or []

        return InvokeResult(
            answer=final_answer,
            tool_calls=tool_calls,
            sources=sources,
            thread_id=thread_id,
            error=error_msg,
            policy_decisions=_policy_decisions_from_result(result, "supervisor_metadata"),
        )

    async def aclose(self) -> None:
        """Reject pending ACP permissions and release resources owned by this supervisor."""
        await self._pending_acp_registry.aclose()

    @property
    def variables_manager(self):
        """Get supervisor's variables manager for accessing collected variables."""
        if not self._supervisor_state:
            raise ValueError("No supervisor state available. Invoke the supervisor first.")

        # Use supervisor_variables_manager from state
        if isinstance(self._supervisor_state, dict):
            from cuga.backend.cuga_graph.nodes.cuga_supervisor.cuga_supervisor_state import (
                CugaSupervisorState,
            )

            state = CugaSupervisorState(**self._supervisor_state)
            return state.supervisor_variables_manager
        else:
            return self._supervisor_state.supervisor_variables_manager

    def add_agent(self, name: str, agent: Union[CugaAgent, Dict[str, Any]]) -> None:
        """
        Add an agent to the supervisor.

        Args:
            name: Agent name/identifier
            agent: CugaAgent instance (internal) or A2A config dict (external)
        """
        self._agents[name] = agent
        # Reset graph so it gets recreated with new agent
        self._graph = None
        self._compiled_graph = None
        logger.info(f"Added agent '{name}' - graph will be recreated on next invocation")

    def remove_agent(self, name: str) -> None:
        """Remove an agent from the supervisor."""
        if name in self._agents:
            del self._agents[name]
            # Reset graph so it gets recreated without removed agent
            self._graph = None
            self._compiled_graph = None
            logger.info(f"Removed agent '{name}' - graph will be recreated on next invocation")

    # Convenience function for quick usage

    invoke.__doc__ = _invoke_untraced.__doc__


async def run_agent(
    message: str,
    tools: Optional[List[BaseTool]] = None,
    model: Optional[BaseChatModel] = None,
) -> str:
    """
    Convenience function to quickly run an agent with a single message.

    This creates a new agent instance, runs it, and returns the result.
    For multiple invocations, create a CugaAgent instance instead.

    Args:
        message: User message to process
        tools: Optional list of tools
        model: Optional language model

    Returns:
        Agent's response as a string

    Example:
        ```python
        from cuga.sdk import run_agent
        from langchain_core.tools import tool

        @tool
        def calculator(expression: str) -> float:
            '''Evaluate a math expression'''
            return eval(expression)

        result = await run_agent(
            "What's 15 * 23?",
            tools=[calculator]
        )
        print(result)
        ```
    """
    agent = CugaAgent(tools=tools, model=model)
    return await agent.invoke(message)

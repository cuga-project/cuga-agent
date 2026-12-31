"""Shared agent-loop helpers and CoreGraphAdapter ABC.

``append_chat_messages_with_step_limit`` and ``create_error_command`` were
duplicated verbatim (modulo a couple of graph-specific bits) in
``cuga_lite_graph`` and ``cuga_supervisor_graph``. The graph-specific bits
are isolated behind :class:`CoreGraphAdapter`; the loop logic, the error
text and the log lines are shared and behavior-identical to the originals.

``CoreGraphAdapter`` also carries four optional call_model hooks that the
shared ``create_call_model_node`` factory (``shared_nodes.py``) delegates to.
Subclasses override only the hooks they need; defaults are no-ops.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.graph import END
from langgraph.types import Command
from loguru import logger
from cuga.backend.cuga_graph.utils.harmony import strip_harmony_tokens
from cuga.backend.cuga_graph.utils.tool_result_text import EXECUTION_OUTPUT_PREFIX as EXECUTION_OUTPUT_PREFIX
from cuga.backend.observability.otel.hooks import graph_failed

EMPTY_RESPONSE_CORRECTION_KEY = "_empty_response_correction"
EMPTY_RESPONSE_CORRECTION = (
    "Your last reply was empty. Continue the task: either emit the next code "
    "block, or state the final answer."
)
STEP_LIMIT_MESSAGE_PREFIX = "Maximum step limit ("


class CoreGraphAdapter(ABC):
    """Graph-specific seam for the shared loop helpers.

    Subsequent slices (4b) extend this with prepare/call/execute hooks; for
    now it only carries what the step-limit + error-command helpers need.
    """

    #: State key the error Command writes the message list back to.
    messages_key: str

    #: Approval seams — defaults are exactly the legacy Lite values so the
    #: shared ToolApprovalHandler stays byte-identical for Lite.
    metadata_key: str = "cuga_lite_metadata"
    execute_node_name: str = "sandbox"
    sender_name: str = "CugaLite"

    @abstractmethod
    def get_messages(self, state: Any) -> List[BaseMessage]:
        """Base message list to append onto (already None-safe)."""

    @abstractmethod
    def resolve_max_steps(self, state: Any, override: Optional[int]) -> int:
        """Resolve the step limit for this graph (override wins when given)."""

    def get_variable_manager(self, state: Any) -> Any:
        """Variable manager new execution vars are recorded into.

        Defaults to ``state.variables_manager`` (Lite). Supervisor must
        override to return ``state.supervisor_variables_manager`` — the
        seam phase 9 uses to fix the supervisor variable-coupling bug.
        """
        return getattr(state, "variables_manager", None)

    def get_metadata(self, state: Any) -> dict:
        """Approval/policy metadata dict (Lite: ``cuga_lite_metadata``;
        Supervisor overrides ``metadata_key`` to ``supervisor_metadata``)."""
        return getattr(state, self.metadata_key, None) or {}

    def set_metadata(self, state: Any, metadata: dict) -> None:
        setattr(state, self.metadata_key, metadata)

    # ── Optional call_model hooks ──────────────────────────────────────────
    # Defaults are no-ops so the Supervisor adapter (which has none of these
    # features) requires no changes.  AgentGraphAdapter (Lite) overrides all
    # hooks it needs to restore full Lite behaviour in the shared call_model.

    # ── Pre-invocation hooks ───────────────────────────────────────────────

    def get_few_shot_messages(self, state: Any) -> List[BaseMessage]:
        """Return graph-specific few-shot example messages prepended to the
        model call.  Default: empty list (Supervisor behaviour)."""
        return []

    def get_pi(self, state: Any) -> Optional[str]:
        """Return the Personal Instructions string to inject into the first
        user message, or ``None`` to skip injection.  Default: ``None``."""
        return None

    def prepare_system_content(self, state: Any, configurable: dict, base_prompt: str) -> str:
        """Augment the system prompt before the model call (e.g. add todos).
        Default: returns ``base_prompt`` unchanged (Supervisor behaviour)."""
        return base_prompt

    def prepare_call_content(
        self, state: Any, configurable: dict, base_prompt: str
    ) -> Tuple[str, Optional[str]]:
        """What ``call_model`` needs before every model call: the system prompt of
        the call, and text to send after the history. That text is the last message
        of this one call and is never kept in the history.

        Default: ``prepare_system_content`` and nothing after the history, so an
        adapter that only augments the system prompt needs no change."""
        return self.prepare_system_content(state, configurable, base_prompt), None

    async def aprepare_call_content(
        self, state: Any, configurable: dict, base_prompt: str
    ) -> Tuple[str, Optional[str]]:
        """``prepare_call_content`` for an adapter that waits for something, such as an async hook."""
        return self.prepare_call_content(state, configurable, base_prompt)

    def get_variables_storage(self, state: Any) -> Optional[Any]:
        """Return the variables-storage dict for context summarisation.
        Default: ``state.variables_storage``; Supervisor uses a different key."""
        return getattr(state, "variables_storage", None)

    def get_tracker(self) -> Optional[Any]:
        """Return the ActivityTracker for context summarisation, or ``None``.
        Default: ``None`` (Supervisor has no tracker)."""
        return None

    def get_invoke_config(self, configurable: dict) -> dict:
        """Return the ``config`` dict passed to ``model.ainvoke``.
        Default: ``{}``; Lite overrides to include Langfuse callbacks."""
        return {}

    async def resolve_bind_tools(
        self,
        state: Any,
        active_model: Any,
        configurable: dict,
        config: Any = None,
    ) -> Any:
        """Return a model instance with tools bound, or ``None`` to use the
        plain model without binding.  Default: ``None`` (Supervisor never
        binds tools; only AgentGraphAdapter overrides this).

        *config* is the LangGraph node ``RunnableConfig`` (Lite passes it for
        nested shortlister / bind-tools LLM calls).
        """
        return None

    async def ainvoke_model(self, bound: Any, messages: list, invoke_config: dict) -> Any:
        """Invoke the bound model and return its response.

        Default: ``await bound.ainvoke(messages, config=invoke_config)``.
        Lite overrides to handle ``tool_use_failed`` errors (proxy → native
        tool-call conversion) by extracting code from the exception payload.
        """
        return await bound.ainvoke(messages, config=invoke_config)

    async def execute_call_model_fc(
        self,
        *,
        state: Any,
        config: Any,
        configurable: dict,
        active_model: Any,
        bound: Any,
        invoke_config: dict,
        system_content: str,
        modified_messages: list,
        budget_exhausted: bool,
        playbook_fired: bool,
        variables_addendum: str = "",
        ephemeral_user_message: Optional[str] = None,
    ) -> Optional[Command]:
        """Native function-calling seam.

        Called by the shared ``call_model`` after the bound model is resolved and
        before it is invoked. Returning ``None`` means "not my turn": the CodeAct
        path below runs exactly as before. Returning a ``Command`` short-circuits
        ``call_model`` entirely.

        ``ephemeral_user_message`` is the second part of ``prepare_call_content``. It is
        passed only when there is such text, so an override that does not know
        it is called as before.

        The base returns ``None``, so the Supervisor graph and every CodeAct run
        never enter function-calling code. CugaLite overrides this to run the
        native ``tool_calls`` -> ``ToolMessage`` loop when
        ``cuga_lite_execution_mode`` resolves to ``function_calling``.
        """
        return None

    # ── Post-invocation hooks ──────────────────────────────────────────────

    def normalize_response(self, response: Any) -> Tuple[str, Optional[str]]:
        """Extract ``(content, reasoning)`` from the model response.

        Default passes through ``response.content`` and the
        ``reasoning_content`` or ``reasoning`` additional kwarg.
        Lite overrides to run ``normalize_assistant_text`` and recover
        tool-call code from proxy responses.

        ``content`` is stripped of harmony protocol framing here because this is
        the one point every user-visible surface derives from — the delivered
        answer, ``state.messages``, the streamed ``CodeAgent`` event, the chat
        copy, the trajectory step. Sanitizing per surface leaks: a new surface is
        a new leak. ``reasoning`` is left raw so ``call_model`` can still tell
        framing from a real answer when visible content is empty.
        """
        content = strip_harmony_tokens(response.content or "")
        additional_kwargs = getattr(response, "additional_kwargs", None) or {}
        reasoning = additional_kwargs.get("reasoning_content") or additional_kwargs.get("reasoning")
        return content, reasoning

    def get_tools_needing_probing(self) -> frozenset[str]:
        """Tool names that must be called alone in their own code block this
        turn (no declared output schema, not yet observed this session).
        Default: empty (Supervisor and any adapter that hasn't opted in)."""
        return frozenset()

    def on_response_processed(
        self,
        state: Any,
        code: Optional[str],
        content: str,
        reasoning: Optional[str] = None,
    ) -> None:
        """Side-effect hook called after code extraction.

        ``reasoning`` is the normalized model reasoning returned alongside
        ``content``. Default: no-op. Lite uses this to record tracker steps.
        """
        pass

    def build_metadata_update(self, state: Any, *, playbook_fired: bool) -> dict:
        """Return the *value* (not the full key/value pair) for the metadata
        state key after a call_model response.

        Clears the one-shot empty-reply marker so a later empty reply can
        retry again. Adds ``playbook_guidance_added: True`` when a playbook
        fired.
        """
        meta = dict(self.get_metadata(state) or {})
        meta.pop(EMPTY_RESPONSE_CORRECTION_KEY, None)
        if playbook_fired:
            meta["playbook_guidance_added"] = True
        return meta

    async def classify_auto_continue(
        self, state: Any, model: Any, content: str, reasoning: Optional[str]
    ) -> bool | str:
        """Return ``True`` when the NL response should loop back automatically.
        A truthy ``str`` also loops back, but is used verbatim as the synthetic
        user message instead of the plain ``"continue"`` (Lite's unverified-
        blocker retry, issue #610). Default: ``False`` (Supervisor never
        auto-continues). Lite overrides with ``classify_nl_auto_continue_decision``."""
        return False


def append_chat_messages_with_step_limit(
    adapter: CoreGraphAdapter,
    state: Any,
    new_messages: List[BaseMessage],
    max_steps: Optional[int] = None,
) -> Tuple[List[BaseMessage], Optional[AIMessage]]:
    """Append messages, counting a step and enforcing the limit.

    Returns ``(updated_messages, error_message_or_None)``. On limit breach
    the error AIMessage is also appended to the returned list.
    """
    limit = adapter.resolve_max_steps(state, max_steps)
    new_step_count = state.step_count + 1
    base = adapter.get_messages(state)

    if new_step_count > limit:
        error_msg = (
            f"{STEP_LIMIT_MESSAGE_PREFIX}{limit}) reached. "
            f"The task has exceeded the allowed number of execution cycles. "
            f"Please simplify your request or break it into smaller tasks."
        )
        logger.warning(f"Step limit reached: {new_step_count} > {limit}")
        error_ai_message = AIMessage(content=error_msg)
        return base + new_messages + [error_ai_message], error_ai_message

    logger.debug(f"Step count: {new_step_count}/{limit}")
    return base + new_messages, None


# Reflection appends its model-written summary to the execution message after this.
REFLECTION_SUMMARY_SEPARATOR = "\n\n---\n\nSummary:\n"


def execution_output_text(output: str) -> str:
    """The execution-feedback message body shared by both execute nodes."""
    return f"{EXECUTION_OUTPUT_PREFIX}\n{output}"


def sandbox_step_execution_output(messages: Any) -> str:
    """Output of this sandbox step only. Do not reuse an older Execution output: message."""
    if not messages:
        return ""
    for msg in reversed(messages):
        content = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", None)
        if not isinstance(content, str):
            return ""
        if content.startswith(EXECUTION_OUTPUT_PREFIX):
            # Strip only the leading marker: splitting on every occurrence
            # discarded everything before the last one when the sandbox output
            # itself contained the literal "Execution output:" sequence.
            return content[len(EXECUTION_OUTPUT_PREFIX) :].lstrip("\n")
        if content.startswith(STEP_LIMIT_MESSAGE_PREFIX):
            continue
        return ""
    return ""


def enforce_step_limit(
    adapter: CoreGraphAdapter,
    *,
    state: Any,
    messages: List[BaseMessage],
    new_step_count: int,
    limit: int,
) -> Optional[Command]:
    """In-``call_model`` step guard for the code / no-code branches.

    Unlike :func:`append_chat_messages_with_step_limit` (which rebuilds the
    base list from the adapter), the call_model branches have already built
    the post-response message list, so it is passed in explicitly. ``limit``
    is also passed explicitly so each callsite keeps its exact current
    resolution (Lite and Supervisor's call_model checks differ). Returns an
    END error Command (with the canned error appended) when the limit is
    exceeded, else ``None`` so the caller proceeds with its own routing.
    """
    if new_step_count > limit:
        error_msg = (
            f"{STEP_LIMIT_MESSAGE_PREFIX}{limit}) reached. "
            f"The task has exceeded the allowed number of execution cycles. "
            f"Please simplify your request or break it into smaller tasks."
        )
        logger.warning(f"Step limit reached: {new_step_count} > {limit}")
        error_ai_message = AIMessage(content=error_msg)
        return create_error_command(
            adapter, messages + [error_ai_message], error_ai_message, state.step_count
        )
    return None


def inject_playbook_guidance(
    messages: List[BaseMessage],
    metadata: Optional[dict],
) -> List[BaseMessage]:
    """Inject playbook guidance into the last HumanMessage (first call only).

    Returns the original list unchanged when conditions are not met.
    When injection fires, returns a new list so the caller's original is
    not mutated.
    """
    if not metadata:
        return messages
    if not metadata.get("policy_matched"):
        return messages
    if metadata.get("policy_type") != "playbook":
        return messages
    if metadata.get("playbook_guidance_added"):
        return messages
    guidance = metadata.get("playbook_guidance")
    if not guidance:
        return messages

    last_human_idx: Optional[int] = None
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, HumanMessage) or getattr(msg, "type", None) in ("human", "user"):
            last_human_idx = i
            break

    if last_human_idx is None:
        return messages

    result = list(messages)
    original = result[last_human_idx]
    result[last_human_idx] = original.model_copy(
        update={"content": f"{original.content}\n\n## Task Guidance\n{guidance}"}
    )
    return result


def create_error_command(
    adapter: CoreGraphAdapter,
    updated_messages: List[BaseMessage],
    error_message: AIMessage,
    step_count: int,
    additional_updates: Optional[Dict[str, Any]] = None,
) -> Command:
    """Create a Command routing to END with error state."""
    graph_failed(error_message.content)
    updates: Dict[str, Any] = {
        adapter.messages_key: updated_messages,
        "script": None,
        "final_answer": error_message.content,
        "execution_complete": True,
        "error": error_message.content,
        "step_count": step_count + 1,
    }
    if additional_updates:
        updates.update(additional_updates)

    return Command(goto=END, update=updates)

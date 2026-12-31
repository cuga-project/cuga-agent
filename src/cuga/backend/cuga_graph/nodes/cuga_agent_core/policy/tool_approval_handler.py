"""Tool approval detection, interruption, and resumption for agent graphs.

Shared by CugaLite and CugaSupervisor via :class:`CoreGraphAdapter` seams.
"""

import re
import traceback
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from langchain_core.messages import AIMessage
from langgraph.graph import END
from langgraph.types import Command
from loguru import logger

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
    CoreGraphAdapter,
    append_chat_messages_with_step_limit as _core_append_with_step_limit,
    create_error_command as _core_create_error_command,
)
from cuga.backend.cuga_graph.policy.models import PolicyDecisionOutcome
from cuga.backend.cuga_graph.policy.observability import (
    append_policy_decisions,
    decision_from_metadata,
)
from cuga.backend.observability.otel.hooks import checks_policies, policy_failed

# The approval asked for when the tool-approval check could not run (#880). The
# id stands in for a policy in the recorded decision; no stored policy has it.
APPROVAL_CHECK_FAILED_POLICY_ID = "tool_approval_check_failed"
APPROVAL_CHECK_FAILED_MESSAGE = (
    "The tool-approval policies could not be checked, so this code needs your approval before it runs."
)


# Whatever stands between one pair of braces. Whether it is an argument's name is asked of the call, so a
# name that is not a word, such as ``customer-id``, is found as well.
_ARGUMENT = re.compile(r"\{([^{}]+)\}")
# The longest value of an argument that a message shows. It is room for a few sentences: a value may be
# a summary of what the call does, and its last sentence may be the one that matters.
VALUE_LIMIT = 1000
# The signs that Markdown reads as formatting inside a line, and the start of a character reference.
_MARKDOWN_SIGN = re.compile(r"[\\`*_\[\]<>#|~]|&(?=#?\w+;)")
# What Markdown reads as formatting only where a line begins: the number of a list item, the hyphen or
# the plus of one, and a value that is nothing but hyphens or equals signs, which is a rule or makes a
# heading of the line above it. The backslash goes before the sign, which for a number is after its digits.
_LINE_START = re.compile(r"^(?:(\d{1,9})(?=[.)](?:\s|$))|(?=[-+](?:\s|$)|-+$|=+$))")


def _shown(value: Any) -> str:
    """One argument's value as a message shows it. The model wrote the value, and the person who approves
    reads the message as the policy's own words, as Markdown. So the value stays on one line, a sign that
    cannot be printed becomes a space, what is longer than VALUE_LIMIT is cut, and a sign that Markdown
    reads as formatting is written with a backslash, also one that is formatting only where a line begins.
    A value can then add no line, no heading, no list, no rule, no code block and no tag of its own to
    what the person reads. A name inside a code span of the message is filled the same way, and Markdown
    reads no backslash there: the backslashes are shown."""
    text = " ".join("".join(sign if sign.isprintable() else " " for sign in str(value)).split())
    if len(text) > VALUE_LIMIT:
        text = text[:VALUE_LIMIT].rstrip() + "…"
    text = _MARKDOWN_SIGN.sub(lambda sign: "\\" + sign.group(0), text)
    return _LINE_START.sub(lambda start: (start.group(1) or "") + "\\", text, count=1)


def approval_text(message: str, calls: Sequence[Tuple[str, Mapping[str, Any]]], tools: Sequence[str]) -> str:
    """The policy's message for one call. ``calls`` are the calls that the code makes, each as the real
    tool's name and its arguments. A name in braces that is an argument of the one call the policy names
    stands for that argument's value, so that a person reads what this very call will do. Any other text
    in braces stays as it is, and so does the whole message when the code makes no such call, or more than
    one. A CodeAct turn gives no calls: its code is checked as text."""
    named = [args for name, args in calls if "*" in tools or name in tools]
    if len(named) != 1:
        return message
    args = named[0]
    return _ARGUMENT.sub(
        lambda braces: _shown(args[braces.group(1)]) if braces.group(1) in args else braces.group(0), message
    )


class ToolApprovalHandler:
    """Handles tool approval detection, interruption, and resumption logic."""

    @staticmethod
    def should_skip_policy_check(adapter: CoreGraphAdapter, state: Any) -> bool:
        """
        Check if policy checking should be skipped.

        Returns True if we're returning from approval (user_approved=True),
        which preserves the approval state and prevents re-matching the same policy.
        """
        md = adapter.get_metadata(state)
        return bool(md and md.get("user_approved"))

    @staticmethod
    def is_returning_from_approval(adapter: CoreGraphAdapter, state: Any) -> bool:
        """Check if we're returning from tool approval."""
        md = adapter.get_metadata(state)
        return bool(md and md.get("user_approved") is True)

    @staticmethod
    def extract_approved_code(adapter: CoreGraphAdapter, state: Any) -> Optional[str]:
        """Extract the approved code from the last AI message."""
        from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import (
            extract_and_combine_codeblocks,
        )

        last_ai_message = None
        for msg in reversed(adapter.get_messages(state)):
            if msg.type == "ai":
                last_ai_message = msg
                break

        if not last_ai_message or not last_ai_message.content:
            return None

        code = extract_and_combine_codeblocks(last_ai_message.content)
        if code:
            logger.info(f"Extracted approved code from last AI message: {len(code)} chars")
            return code

        return None

    @staticmethod
    def clean_approval_metadata(metadata: dict) -> dict:
        """Remove temporary approval fields from metadata."""
        fields_to_remove = [
            "approval_required",
            "user_approved",
            "required_tools",
            "matched_tools",
            "required_apps",
            "full_code",
            "code_preview",
        ]

        return {k: v for k, v in metadata.items() if k not in fields_to_remove}

    @staticmethod
    def handle_approval_resumption(adapter: CoreGraphAdapter, state: Any) -> Optional[Command]:
        """Handle resumption after user approval: run the approved code."""
        logger.info("Returning from tool approval - skipping code generation, executing approved code")

        code = getattr(state, "script", None) or ToolApprovalHandler.extract_approved_code(adapter, state)

        if not code:
            logger.error("Could not extract code from last AI message after approval")
            return _core_create_error_command(
                adapter,
                adapter.get_messages(state),
                AIMessage(content="Failed to retrieve approved code for execution"),
                state.step_count,
            )

        metadata = dict(adapter.get_metadata(state) or {})
        append_policy_decisions(
            metadata,
            [decision_from_metadata(metadata, outcome=PolicyDecisionOutcome.APPROVED)],
        )
        cleaned_metadata = ToolApprovalHandler.clean_approval_metadata(metadata)

        return Command(
            goto=adapter.execute_node_name,
            update={
                "script": code,
                adapter.metadata_key: cleaned_metadata,
                "step_count": state.step_count + 1,
            },
        )

    @staticmethod
    @checks_policies("tool", "tool_approval", checked=lambda call: call["code"])
    async def check_and_create_approval_interrupt(
        adapter: CoreGraphAdapter,
        state: Any,
        code: str,
        content: str,
        config: dict = None,
        *,
        ai_message: Optional[AIMessage] = None,
        calls: Sequence[Tuple[str, Mapping[str, Any]]] = (),
    ) -> Optional[Command]:
        """Check if code requires approval and create an interrupt if needed.

        ``ai_message`` is the assistant turn to persist with the interrupt; the
        default is a text message carrying ``content``. A function-calling turn
        passes its own ``AIMessage`` so the ``tool_calls`` survive the pause.

        ``calls`` are the calls that ``code`` makes, each as the real tool's name
        and its arguments. A function-calling turn knows them from its plan, and
        the approval message names the arguments of the one that the policy names.
        A call of the turn that does not run is not among them.

        Fails closed: when the check itself fails (the policy store errors, or the
        check raises) the code is not run unapproved; the run pauses for approval
        as it does for a matched policy.
        """
        from cuga.backend.cuga_graph.policy.configurable import PolicyConfigurable

        try:
            logger.debug(f"Checking if code requires tool approval (code length: {len(code)} chars)")

            policy_system = PolicyConfigurable.from_config(config or {})
            logger.debug(f"Got policy system: {policy_system}")
            await policy_system.ensure_initialized()

            context = PolicyConfigurable.create_context_from_state(state, config or {})
            logger.debug(f"Created context with user_input: '{context.user_input}'")

            policy_match = await policy_system.agent.check_tool_approval_for_code(code, context)
            logger.debug(f"Policy match result: {policy_match}")

        except Exception as e:
            policy_failed(e)
            # The error and traceback go in as arguments, not into the template: loguru
            # formats the message, and braces in them (a pydantic error's input_value)
            # would otherwise raise here and skip the pause. The traceback is plain
            # text, not loguru's exception option, whose default diagnose mode would
            # log this frame's locals: the generated code and the user's input.
            logger.error(
                "Tool approval check failed - pausing for approval instead of running the code: {}\n{}",
                e,
                traceback.format_exc(),
            )
            return ToolApprovalHandler._pause_for_approval(
                adapter,
                state,
                code,
                content,
                {
                    "policy_id": APPROVAL_CHECK_FAILED_POLICY_ID,
                    "policy_name": "Tool approval check failed",
                    "policy_confidence": 0.0,
                    "policy_reasoning": "The tool-approval policies could not be checked.",
                    "required_tools": [],
                    "matched_tools": [],
                    "required_apps": [],
                    "approval_message": APPROVAL_CHECK_FAILED_MESSAGE,
                    "show_code_preview": True,
                },
                ai_message=ai_message,
            )

        if not policy_match or not policy_match.matched:
            logger.debug("No ToolApproval policy matched the generated code")
            return None

        policy = policy_match.policy
        logger.warning(f"Tool approval required by policy '{policy.name}' - routing to HITL")

        return ToolApprovalHandler._pause_for_approval(
            adapter,
            state,
            code,
            content,
            {
                "policy_id": policy.id,
                "policy_name": policy.name,
                "policy_confidence": policy_match.confidence,
                "policy_reasoning": policy_match.reasoning,
                "required_tools": policy.required_tools,
                "matched_tools": policy_match.trigger_details.get("matched_tools", []),
                "required_apps": policy.required_apps,
                "approval_message": approval_text(
                    policy.approval_message or "This tool requires your approval before execution.",
                    calls,
                    policy.required_tools,
                ),
                "show_code_preview": policy.show_code_preview,
            },
            ai_message=ai_message,
        )

    @staticmethod
    def _pause_for_approval(
        adapter: CoreGraphAdapter,
        state: Any,
        code: str,
        content: str,
        policy_fields: dict,
        *,
        ai_message: Optional[AIMessage] = None,
    ) -> Command:
        """Record the tool-approval decision on state and return the HITL interrupt."""
        approval_metadata = {
            **adapter.get_metadata(state),
            "policy_type": "tool_approval",
            **policy_fields,
        }

        append_policy_decisions(
            approval_metadata,
            [
                decision_from_metadata(
                    approval_metadata,
                    outcome=PolicyDecisionOutcome.APPROVAL_REQUIRED,
                )
            ],
        )

        adapter.set_metadata(state, approval_metadata)

        return ToolApprovalHandler._create_approval_interrupt(
            adapter, state, code, content, code.split("\n"), ai_message=ai_message
        )

    @staticmethod
    def _create_approval_interrupt(
        adapter: CoreGraphAdapter,
        state: Any,
        code: str,
        content: str,
        preview_lines: List[str],
        *,
        ai_message: Optional[AIMessage] = None,
    ) -> Command:
        """Create an interrupt Command for tool approval."""
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import create_tool_approval_action

        md = adapter.get_metadata(state)

        approval_metadata = {
            **md,
            "approval_required": True,
            "code_preview": preview_lines,
            "full_code": code if md.get("show_code_preview") else None,
        }

        policy_name = md.get("policy_name", "Tool Approval")
        approval_msg = md.get("approval_message", "This tool requires your approval before execution.")
        tools_list = md.get("required_tools", [])
        apps_list = md.get("required_apps", [])

        hitl_action = create_tool_approval_action(
            policy_name=policy_name,
            required_tools=tools_list,
            code_preview=preview_lines,
            full_code=code,
            approval_message=approval_msg,
            return_to=adapter.sender_name,
        )

        final_answer_text = ToolApprovalHandler._generate_approval_message(
            policy_name=policy_name,
            approval_msg=approval_msg,
            tools_list=tools_list,
            apps_list=apps_list,
            preview_lines=preview_lines,
        )

        updated_messages, error_message = _core_append_with_step_limit(
            adapter, state, [ai_message if ai_message is not None else AIMessage(content=content)]
        )
        if error_message:
            return _core_create_error_command(adapter, updated_messages, error_message, state.step_count)

        return Command(
            goto=END,
            update={
                adapter.messages_key: updated_messages,
                "script": code,
                "final_answer": final_answer_text,
                adapter.metadata_key: approval_metadata,
                "hitl_action": hitl_action,
                "sender": adapter.sender_name,
                "step_count": state.step_count + 1,
            },
        )

    @staticmethod
    def _generate_approval_message(
        policy_name: str,
        approval_msg: str,
        tools_list: List[str],
        apps_list: List[str],
        preview_lines: List[str],
    ) -> str:
        """Generate user-friendly markdown message for approval request."""
        content_lines = [f"## ✋ {policy_name}", "", approval_msg, ""]

        if tools_list:
            if tools_list == ["*"]:
                content_lines.append("**Tools requiring approval:** All tools")
            else:
                content_lines.append(f"**Tools requiring approval:** {', '.join(tools_list)}")
            content_lines.append("")

        if apps_list:
            content_lines.append(f"**Apps requiring approval:** {', '.join(apps_list)}")
            content_lines.append("")

        if preview_lines:
            content_lines.append("### Code Preview")
            content_lines.append("")
            content_lines.append("```python")
            content_lines.extend(preview_lines)
            content_lines.append("```")
            content_lines.append("")

        content_lines.append("---")
        content_lines.append("*Please review and approve to continue execution.*")

        return "\n".join(content_lines)

    @staticmethod
    def handle_denial(adapter: CoreGraphAdapter, state: Any) -> Optional[Command]:
        """Handle user denial of tool approval."""
        if adapter.get_metadata(state).get("user_approved") is False:
            logger.warning("User denied tool approval - skipping execution")
            meta_key = adapter.metadata_key
            metadata = dict(adapter.get_metadata(state) or {})
            append_policy_decisions(
                metadata,
                [decision_from_metadata(metadata, outcome=PolicyDecisionOutcome.DENIED)],
            )
            cleared_meta = {k: v for k, v in metadata.items() if k != "user_approved"}
            return Command(
                goto=END,
                update={
                    "execution_complete": True,
                    "final_answer": "Execution cancelled by user.",
                    "step_count": state.step_count + 1,
                    meta_key: cleared_meta,
                },
            )
        return None

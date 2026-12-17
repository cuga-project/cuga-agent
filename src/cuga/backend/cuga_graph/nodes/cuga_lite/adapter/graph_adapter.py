"""AgentGraphAdapter — CoreGraphAdapter implementation for CugaLite (single-agent).

Defines graph seams and call_model hook overrides. Prompt, tool, and execution
logic live in ``prepare_node.py`` and ``sandbox_node.py``.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END
from langgraph.types import Command
from loguru import logger

from cuga.backend.activity_tracker.tracker import Step
from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.todos import (
    format_current_plan_section,
    format_task_todos_system_block,
)
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.tool_approval_handler import ToolApprovalHandler
from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
    EMPTY_RESPONSE_CORRECTION,
    EMPTY_RESPONSE_CORRECTION_KEY,
    EXECUTION_OUTPUT_PREFIX,
    CoreGraphAdapter,
    create_error_command,
    enforce_step_limit,
)
from cuga.backend.cuga_graph.utils.harmony import contains_harmony_tokens, strip_harmony_tokens
from cuga.backend.cuga_graph.utils.tool_result_text import render_tool_result_text
from cuga.backend.cuga_graph.utils.surrogates import repair_message
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.fc_actions import (
    FC_PENDING_KEY,
    plan_tool_calls,
    replies_without_execution,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.prepare_node import create_prepare_tools_and_apps_node
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.response_utils import (
    clean_empty_response_retry_meta,
    extract_code_from_response_tool_calls,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.sandbox_node import create_sandbox_node
from cuga.backend.cuga_graph.nodes.cuga_lite.helpers.bind_tools import (
    _bind_tools_mode_from_settings,
    bind_tools_max_count_from_settings,
    resolve_model_with_bind_tools,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.model_runtime_profile import (
    EXECUTION_MODE_FUNCTION_CALLING,
    STEP_DISCIPLINE_ONE_TOOL_PER_STEP,
    resolve_execution_mode,
    resolve_step_discipline,
    resolved_runtime_model_name,
    runtime_defaults_for_model,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.helpers.find_tools import _first_user_message_text
from cuga.backend.cuga_graph.nodes.cuga_lite.bind_tools.tool_names import resolve_tool_names
from cuga.backend.cuga_graph.nodes.cuga_lite.nl_auto_continue_classifier import (
    BLOCKED_CLAIM_CORRECTION,
    BlockedClaimEvidence,
    classify_nl_auto_continue_decision,
    normalize_assistant_text,
)
from cuga.backend.cuga_graph.utils.token_counter import clamp_watsonx_completion_for_messages
from cuga.backend.llm.errors import (
    extract_code_from_tool_use_failed,
    is_ollama_tool_call_parse_error,
    is_tool_choice_none_tool_use_failed,
    parse_tool_use_failed_generation,
)
from cuga.config import settings


_REASONING_KEYS = ("reasoning_content", "reasoning")

FC_MODE_VIOLATION_CORRECTION = (
    "You wrote a code block, but this session executes tools through native function-calling only. "
    "Code is never run here. Issue the tool call natively instead, or give the final answer as plain text."
)

FC_BIND_FAILED = (
    "Function-calling mode could not advertise any tool natively (bind_tools failed or is unsupported "
    "by this model, or there is no executable tool to bind), so no native tool call is possible. "
    'It fails closed: no model call was made. Use cuga_lite_execution_mode = "codeact" for this model.'
)

FC_VARIABLES_NOTE = (
    "These are results of earlier tool calls in this conversation. Call a tool again only if you "
    "need more than the preview shows."
)
_CODEACT_VARIABLES_NOTE = "You can use these variables directly by their names."

FC_PROVIDER_REJECTED = (
    "The model provider rejected the request twice in a row ({error}). No tool ran. "
    'If this persists, use cuga_lite_execution_mode = "codeact" for this model.'
)

FC_STEP_LIMIT_CALL_REPLY = "Not executed: the step limit was reached before this call could run."
FC_BUDGET_CALL_REPLY = (
    "Not executed: the tool budget for this turn is spent. Answer from the data already retrieved."
)
FC_UNANSWERED_CALL_REPLY = "No result was recorded for this call."

# Metadata key: the tools found or called so far in the thread, for dynamic binding (cuga_lite_fc_dynamic_tools).
FC_FOUND_TOOLS_KEY = "fc_found_tools"


def _message_role(m: Any) -> str:
    if isinstance(m, dict):
        return str(m.get("role") or m.get("type") or "")
    return str(getattr(m, "type", "") or "")


def _message_text(m: Any) -> str:
    content = m.get("content") if isinstance(m, dict) else getattr(m, "content", None)
    if content is None:
        return ""
    return content if isinstance(content, str) else str(content)


def _message_name(m: Any) -> Optional[str]:
    return m.get("name") if isinstance(m, dict) else getattr(m, "name", None)


def _unanswered_call_replies(calls: List[Any], invalid: List[Any], reason: str) -> List[ToolMessage]:
    """One error ``ToolMessage`` per id the model issued when nothing will execute them.

    A persisted assistant turn whose ``tool_calls`` have no replies makes strict
    providers reject the next replay of the thread, so every id is answered even
    when the run ends here (step limit, spent budget).
    """
    out: List[ToolMessage] = []
    for index, call in enumerate(list(calls or []) + list(invalid or [])):
        call_id = (str(call.get("id") or "") if isinstance(call, dict) else "") or f"call_{index}"
        name = (call.get("name") if isinstance(call, dict) else None) or "unknown"
        out.append(ToolMessage(content=reason, tool_call_id=call_id, name=str(name), status="error"))
    return out


def _normalize_history_for_replay(messages: List[Any]) -> List[BaseMessage]:
    """Persisted history as a provider-valid function-calling transcript.

    Two things go wrong with history as persisted. State crosses the SDK and
    server boundary through ``state.model_dump()`` against ``List[BaseMessage]``,
    so pydantic serialises by the declared type: subclass fields are dropped and
    the messages come back as bare ``BaseMessage`` shells — an assistant turn
    without its ``tool_calls``, a tool turn without its ``tool_call_id``. And a
    turn can end on a call nobody answered. Either makes a strict provider
    reject the replay (or raise on the unknown message type), so rebuild it:

    - bare shells become typed messages; a lost tool result is rendered as user
      text, and an empty assistant shell (a lost tool-call turn) is dropped;
    - every ``tool_calls`` id is followed by its ``ToolMessage`` — a synthetic
      error reply when none was recorded;
    - a ``ToolMessage`` that answers no open call is rendered as user text;
    - assistant reasoning payloads are dropped and harmony framing stripped
      (gpt-oss emits both; strict OpenAI-compatible proxies 400 on them).
    """
    out: List[BaseMessage] = []
    pending: Dict[str, str] = {}  # call id -> tool name, from the last assistant turn

    def close_pending() -> None:
        for call_id, name in pending.items():
            out.append(
                ToolMessage(
                    content=FC_UNANSWERED_CALL_REPLY,
                    tool_call_id=call_id,
                    name=name or "unknown",
                    status="error",
                )
            )
        pending.clear()

    for m in messages or []:
        if isinstance(m, ToolMessage):
            if m.tool_call_id in pending:
                pending.pop(m.tool_call_id, None)
                out.append(m)
            else:
                close_pending()
                out.append(HumanMessage(content=render_tool_result_text(m.name, _message_text(m))))
            continue
        close_pending()
        if isinstance(m, AIMessage):
            ak = m.additional_kwargs or {}
            update: Dict[str, Any] = {}
            if any(k in ak for k in _REASONING_KEYS):
                update["additional_kwargs"] = {k: v for k, v in ak.items() if k not in _REASONING_KEYS}
            if isinstance(m.content, str) and "<|" in m.content:
                update["content"] = strip_harmony_tokens(m.content)
            msg = m.model_copy(update=update) if update else m
            if msg.tool_calls:
                for i, c in enumerate(msg.tool_calls):
                    pending[str(c.get("id") or f"call_{i}")] = str(c.get("name") or "")
                out.append(msg)
            elif _message_text(msg).strip():
                out.append(msg)
            continue  # an empty assistant shell is dropped
        if isinstance(m, (HumanMessage, SystemMessage)):
            out.append(m)
            continue
        role = _message_role(m)
        text = _message_text(m)
        if role in ("human", "user"):
            out.append(HumanMessage(content=text))
        elif role in ("ai", "assistant"):
            if "<|" in text:
                text = strip_harmony_tokens(text)
            if text.strip():
                out.append(AIMessage(content=text))
        elif role == "tool":
            out.append(HumanMessage(content=render_tool_result_text(_message_name(m), text)))
        elif role == "system":
            out.append(SystemMessage(content=text))
        elif text.strip():
            out.append(HumanMessage(content=text))
    close_pending()
    return out


_PYTHON_FENCE = re.compile(r"```(?:python|py)\b", re.IGNORECASE)
_UNTAGGED_FENCE = re.compile(r"```[ \t]*\n(.*?)```", re.DOTALL)


def _looks_like_python_block(content: str, tool_names: Any = ()) -> bool:
    """A fenced block the CodeAct sandbox would have executed.

    A ``python``/``py`` fence, or an untagged fence whose body ``await``s or
    calls one of the bound tools by name. Fences carrying JSON, text, shell
    output or plain notation (``f(x) = 2``) in a final answer are not violations.
    """
    if _PYTHON_FENCE.search(content):
        return True
    names = {n for n in (tool_names or ()) if n and not str(n).startswith("_")}
    for body in _UNTAGGED_FENCE.findall(content):
        if re.search(r"\bawait\b", body):
            return True
        if names and any(re.search(rf"\b{re.escape(n)}\s*\(", body) for n in names):
            return True
    return False


def _few_shot_to_messages(few_shot: List[Any]) -> List[BaseMessage]:
    """The prepare node's normalized ``{role, content}`` demos, as real chat messages."""
    msgs: List[BaseMessage] = []
    for ex in few_shot or []:
        if not isinstance(ex, dict):
            continue
        role = (ex.get("role") or "").strip().lower()
        content = ex.get("content") or ""
        if not content:
            continue
        if role in ("user", "human"):
            msgs.append(HumanMessage(content=content))
        elif role in ("assistant", "ai"):
            msgs.append(AIMessage(content=content))
    return msgs


def _format_observed_tool_shapes_block(shapes: Dict[str, str]) -> str:
    lines = ["", "---", "", "## Observed tool output shapes (this session)", ""]
    for name, description in shapes.items():
        lines.append(f"- `{name}`: {description}. Use this shape directly — no need to probe again.")
    return "\n".join(lines) + "\n"


# Sent when an answer cites sources but no knowledge search ran this turn (#1124).
SEARCH_BEFORE_CITING_CORRECTION = (
    "Your answer cites sources, but no knowledge search ran in this turn, so those citations "
    "would be removed. Even if earlier results already cover it, write code now that calls the "
    "knowledge search tool with a query for the user's latest question, then answer from its "
    "results and cite only those."
)


class AgentGraphAdapter(CoreGraphAdapter):
    """CoreGraphAdapter implementation for the CugaLite single-agent graph."""

    messages_key: str = "chat_messages"
    execute_node_name: str = "sandbox"
    metadata_key: str = "cuga_lite_metadata"
    sender_name: str = "CugaLite"

    def __init__(
        self,
        *,
        tracker: Any,
        base_callbacks: Optional[List[Any]],
        task_todos_ref: List[Dict[str, str]],
        tools_context_ref: Optional[Dict[str, Any]],
        base_tool_provider: Any,
        model: Any = None,
        prompt_template: Any = None,
        instructions: Any = None,
        special_instructions: Any = None,
        tools_context: Optional[Dict[str, Any]] = None,
        static_prompt: Any = None,
        thread_id: Any = None,
        spawn_futures_ref: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._tracker = tracker
        self._base_callbacks = base_callbacks or []
        self._task_todos_ref = task_todos_ref
        self._tools_context_ref = tools_context_ref
        self._base_tool_provider = base_tool_provider
        self._model = model
        self._prompt_template = prompt_template
        self._instructions = instructions
        self._special_instructions = special_instructions
        self._tools_context = tools_context if tools_context is not None else {}
        self._static_prompt = static_prompt
        self._thread_id = thread_id
        self._spawn_futures: Dict[str, Any] = spawn_futures_ref if spawn_futures_ref is not None else {}
        self._weak_schema_tool_names: frozenset = frozenset()
        self._observed_tool_shapes: Dict[str, str] = {}

    def get_messages(self, state: Any) -> List[BaseMessage]:
        return list(state.chat_messages or [])

    def resolve_max_steps(self, state: Any, override: Optional[int]) -> int:
        if override is not None:
            return override
        return (
            state.cuga_lite_max_steps
            if getattr(state, "cuga_lite_max_steps", None) is not None
            else getattr(settings.advanced_features, "cuga_lite_max_steps", 50)
        )

    def get_few_shot_messages(self, state: Any) -> List[Any]:
        return list(state.mcp_few_shot_messages or [])

    def get_pi(self, state: Any) -> Optional[str]:
        return getattr(state, "pi", None)

    def prepare_system_content(self, state: Any, configurable: dict, base_prompt: str) -> str:
        if self._task_todos_ref:
            content = base_prompt + format_task_todos_system_block(self._task_todos_ref)
        else:
            task_todos = getattr(state, "task_todos", None)
            content = base_prompt + format_current_plan_section(task_todos) if task_todos else base_prompt

        if self._observed_tool_shapes:
            content += _format_observed_tool_shapes_block(self._observed_tool_shapes)
        # Lifecycle hooks (before_llm_call): hooks attached to the run may add text to the system
        # prompt on every model call (e.g. a checklist or a reminder). No-op when the run has no hooks.
        hooks = (configurable or {}).get("cuga_hooks")
        if hooks:
            extra = hooks.before_llm_call((configurable or {}).get("thread_id"))
            if extra:
                content += "\n\n" + extra
        return content

    def get_tools_needing_probing(self) -> frozenset[str]:
        return self._weak_schema_tool_names - self._observed_tool_shapes.keys()

    def get_tracker(self) -> Any:
        return self._tracker

    def get_invoke_config(self, configurable: dict) -> dict:
        callbacks = configurable.get("callbacks", self._base_callbacks)
        return {"callbacks": callbacks}

    async def ainvoke_model(self, bound: Any, messages: list, invoke_config: dict) -> Any:
        try:
            clamp_watsonx_completion_for_messages(bound, messages)
            return await bound.ainvoke(messages, config=invoke_config)
        except Exception as exc:
            code = extract_code_from_tool_use_failed(exc)
            if code:
                logger.warning(
                    "Model attempted tool call without tools bound (tool_use_failed). "
                    "Using generated code in sandbox"
                )

                class _FakeResponse:
                    content = f"```python\n{code}\n```"
                    additional_kwargs: dict = {}

                return _FakeResponse()
            raise

    async def resolve_bind_tools(
        self,
        state: Any,
        active_model: Any,
        configurable: dict,
        config: Any = None,
    ) -> Any:
        # Function-calling mode is inert without advertised tools, and the shipped
        # default is bind mode "none". Upgrade only when the *resolved* mode is none
        # — an explicit non-none choice from configurable, a model profile or
        # settings is respected. Additive: no effect in codeact.
        if self._execution_mode(configurable) == EXECUTION_MODE_FUNCTION_CALLING:
            ctx = self._tools_context_ref or {}
            dyn = getattr(settings.advanced_features, "cuga_lite_fc_dynamic_tools", False)
            if (
                dyn
                and self._resolved_bind_mode(configurable) == "none"
                and ctx.get("_lc_bind_tools_find_tools") is not None
                and ctx.get("_lc_bind_tools_executable_names")
            ):
                # Dynamic binding: find_tools plus the tools found or called so far in this thread,
                # read from the history on every model call (no shortlister round-trip while under the cap).
                history = getattr(state, "chat_messages", None)
                executable = list(ctx["_lc_bind_tools_executable_names"])
                app_of = ctx.get("_lc_bind_tools_app_of") or {}
                # Context summarization replaces the early turns of the history, so the found and called
                # tools are also kept in the metadata, which call_model persists with each step and turn.
                meta = self.get_metadata(state)
                known = list(
                    dict.fromkeys(
                        [
                            *(meta.get(FC_FOUND_TOOLS_KEY) or []),
                            *found_tool_names(history, executable, app_of),
                        ]
                    )
                )
                self.set_metadata(state, {**meta, FC_FOUND_TOOLS_KEY: known})
                found = dynamic_tool_names(
                    history, executable, dyn, app_of, bind_tools_max_count_from_settings(), found=known
                )
                configurable = {
                    **(configurable or {}),
                    "cuga_lite_bind_tools_mode": "tools" if found else "find_tools",
                    "cuga_lite_bind_tools_tool_names": found,
                    "cuga_lite_bind_tools_include_find_tools": True,
                }
                logger.info(
                    "[fc] dynamic tools: binding find_tools + {} tool(s) (found, searched apps, no app)",
                    len(found),
                )
            if self._resolved_bind_mode(configurable) == "none":
                # Advertise exactly the executable set prepare built (filtered per
                # sub-task / relevant apps), not the registry-wide catalogue: a tool
                # the model can see but the sandbox could not call is an
                # "Unknown tool" reply waiting to happen.
                names = list((self._tools_context_ref or {}).get("_lc_bind_tools_executable_names") or [])
                if names:
                    configurable = {
                        **(configurable or {}),
                        "cuga_lite_bind_tools_mode": "tools",
                        "cuga_lite_bind_tools_tool_names": names,
                    }
                    # The FC prompt tells the model to call find_tools whenever prepare
                    # enabled it, so it has to be bound too; the cap merge strips it
                    # otherwise. An explicit per-invoke choice is respected.
                    if (self._tools_context_ref or {}).get(
                        "_lc_bind_tools_find_tools"
                    ) is not None and "cuga_lite_bind_tools_include_find_tools" not in configurable:
                        configurable["cuga_lite_bind_tools_include_find_tools"] = True
                    logger.info(
                        "[fc] bind_tools mode was 'none'; advertising the {} executable tool(s)", len(names)
                    )
                else:
                    # Nothing executable was recorded: advertising the full catalogue
                    # would offer tools the sandbox cannot run. Bind nothing; the turn
                    # then fails closed in execute_call_model_fc.
                    logger.error("[fc] no executable tools recorded by prepare; binding nothing")
                    return None
        try:
            return await resolve_model_with_bind_tools(
                active_model,
                configurable=configurable,
                tools_context_ref=self._tools_context_ref,
                tool_provider=self._base_tool_provider,
                query=_first_user_message_text(getattr(state, "chat_messages", None)),
                run_config=config,
            )
        except RuntimeError:
            # Cap/shortlist failures surface intentionally — do not silently fall back.
            raise
        except Exception as exc:
            logger.warning(f"AgentGraphAdapter.resolve_bind_tools failed: {exc}")
        return None

    def normalize_response(self, response: Any) -> Tuple[str, Optional[str]]:
        # Harmony framing is removed here, at the decode boundary, so every
        # downstream surface inherits clean text (see the base implementation).
        # Provider-safe tool aliases are mapped back to real names for the same reason.
        content = strip_harmony_tokens(normalize_assistant_text(response.content))
        if not content:
            tool_code = extract_code_from_response_tool_calls(response)
            if tool_code:
                logger.warning("Empty content with tool_calls detected; recovering tool call as Python code")
                content = tool_code
        additional_kwargs = getattr(response, "additional_kwargs", None) or {}
        reasoning = normalize_assistant_text(
            additional_kwargs.get("reasoning_content") or additional_kwargs.get("reasoning")
        )
        tools = self._tools_context
        return resolve_tool_names(content, tools), resolve_tool_names(reasoning, tools)

    def on_response_processed(
        self,
        state: Any,
        code: Optional[str],
        content: str,
        reasoning: Optional[str] = None,
    ) -> None:
        try:
            self._tracker.collect_step(step=Step(name="Raw_Assistant_Response", data=content))
            if reasoning:
                self._tracker.collect_step(step=Step(name="Assistant_reasoning", data=reasoning))
            if code:
                fenced_code = f"```python\n{code}\n```"
                self._tracker.collect_step(step=Step(name="Assistant_code", data=fenced_code))
            else:
                self._tracker.collect_step(step=Step(name="Assistant_nl", data=content))
        except Exception as exc:
            logger.debug(f"AgentGraphAdapter.on_response_processed tracker error: {exc}")

    def build_metadata_update(self, state: Any, *, playbook_fired: bool) -> dict:
        meta = clean_empty_response_retry_meta(self.get_metadata(state))
        if playbook_fired:
            return {**meta, "playbook_guidance_added": True}
        return meta

    async def classify_auto_continue(
        self, state: Any, model: Any, content: str, reasoning: Optional[str]
    ) -> bool | str:
        """Bool as in the base contract; a non-empty ``str`` means "continue, and
        use this text as the synthetic user message" (unverified-blocker retry,
        issue #610)."""
        from cuga.backend.knowledge.sources import KNOWLEDGE_SEARCH_TOOL, needs_search_before_citing

        if KNOWLEDGE_SEARCH_TOOL in self._tools_context and needs_search_before_citing(
            content, getattr(state, "thread_id", None)
        ):
            return SEARCH_BEFORE_CITING_CORRECTION
        evidence = BlockedClaimEvidence(
            tools_available=bool(self._tools_context),
            code_executed=self._any_execution_ran(state),
            retry_used=bool(self.get_metadata(state).get("_blocked_claim_retry")),
        )
        decision = await classify_nl_auto_continue_decision(model, content, reasoning, evidence=evidence)
        if decision.blocked_override:
            # One-shot: record the spent retry so a second refusal finalizes.
            # shared_nodes re-reads metadata after this call, so the marker
            # persists through the auto-continue Command update.
            self.set_metadata(state, {**self.get_metadata(state), "_blocked_claim_retry": True})
            return BLOCKED_CLAIM_CORRECTION
        return decision.auto_continue

    def _any_execution_ran(self, state: Any) -> bool:
        """Has any sandbox execution produced feedback this task? Detected via the
        shared ``EXECUTION_OUTPUT_PREFIX`` emitted by ``execution_output_text``."""
        for msg in self.get_messages(state):
            if not isinstance(msg, HumanMessage):
                continue
            content = getattr(msg, "content", None)
            if isinstance(content, str) and content.startswith(EXECUTION_OUTPUT_PREFIX):
                return True
        return False

    # ── Native function-calling mode ──────────────────────────────────────

    def _runtime_model_name(self, configurable: dict) -> str:
        return resolved_runtime_model_name(
            configurable_llm=(configurable or {}).get("llm"), graph_default_model=self._model
        )

    def _execution_mode(self, configurable: dict) -> str:
        return resolve_execution_mode(configurable, self._runtime_model_name(configurable))

    def _resolved_bind_mode(self, configurable: dict) -> str:
        cfg = configurable or {}
        prof = runtime_defaults_for_model(self._runtime_model_name(configurable))
        for candidate in (cfg.get("cuga_lite_bind_tools_mode"), prof.get("cuga_lite_bind_tools_mode")):
            if candidate is not None and str(candidate).strip():
                return str(candidate).strip().lower()
        return _bind_tools_mode_from_settings()

    async def _invoke_fc_model(
        self, bound: Any, msgs: list, invoke_config: dict
    ) -> Tuple[Any, Optional[str]]:
        """``bound.ainvoke`` with the recovery the CodeAct path has, in native terms.

        - a provider that rejects a malformed native call but returns the attempt
          (Groq ``tool_use_failed`` + ``failed_generation``) gets it back as a real
          tool call (or an invalid one when the arguments do not parse), so the
          loop answers it instead of dying; a ``python`` attempt is handed to the
          mode-violation correction;
        - a retryable rejection (``tool_choice`` none, Ollama's tool-call parser) is
          retried once; a second failure ends the turn with a clear error, returned
          as ``(None, text)``;
        - anything else propagates, exactly as on the CodeAct path.
        """
        clamp_watsonx_completion_for_messages(bound, msgs)
        try:
            return await bound.ainvoke(msgs, config=invoke_config), None
        except Exception as exc:
            failed = parse_tool_use_failed_generation(exc)
            name = str(failed.get("name") or "") if isinstance(failed, dict) else ""
            if name == "python":
                logger.warning(
                    "[fc] provider rejected a code attempt sent as a tool call; one corrective turn"
                )
                return AIMessage(content=f"```python\n{failed.get('arguments') or ''}\n```"), None
            if name:
                args = failed.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        pass
                logger.warning(
                    "[fc] provider rejected a malformed tool call; recovering it from failed_generation"
                )
                if isinstance(args, dict) or args is None:
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {"name": name, "args": args or {}, "id": "call_recovered_1", "type": "tool_call"}
                        ],
                    ), None
                return AIMessage(
                    content="",
                    invalid_tool_calls=[
                        {
                            "name": name,
                            "args": str(args),
                            "id": "call_recovered_1",
                            "error": "arguments are not a JSON object",
                            "type": "invalid_tool_call",
                        }
                    ],
                ), None
            if is_tool_choice_none_tool_use_failed(exc) or is_ollama_tool_call_parse_error(exc):
                logger.warning("[fc] retrying once after a retryable provider tool-call error: {}", exc)
                try:
                    return await bound.ainvoke(msgs, config=invoke_config), None
                except Exception as again:
                    return None, str(again)
            raise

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
    ) -> Optional[Command]:
        """Function-calling turn: invoke with real message objects, route on ``tool_calls``.

        Returns ``None`` in codeact mode so the shared CodeAct path runs untouched.
        Otherwise builds the outbound list from ``system_content`` (the FC prompt
        that ``prepare`` selected), the few-shot demos as chat messages, and the
        history normalised into a provider-valid transcript — hands them straight
        to ``bound.ainvoke`` so the shared dict serializer is never involved — then:

        - ``tool_calls`` present  -> translated into a block (``fc_actions``) and routed
          to the sandbox like CodeAct code, assistant turn kept verbatim; the sandbox
          answers every id with a ``ToolMessage``
        - otherwise               -> final answer, ``END``
        - an empty reply gets one corrective turn, like the CodeAct path
        - a fenced code block with no ``tool_calls`` is a mode violation: it is
          never executed; the model gets one corrective turn instead.

        Tool approval is the CodeAct check run on the translated block: the real
        tool names are in its text, so a matching policy interrupts before the
        sandbox, and the approved block resumes into it.
        """
        if self._execution_mode(configurable) != EXECUTION_MODE_FUNCTION_CALLING:
            return None

        from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import (
            TOOL_BUDGET_EXHAUSTED_INSTRUCTION,
        )

        cfg = configurable or {}
        history: list = list(modified_messages)

        if not budget_exhausted and bound is active_model:
            # bind_tools failed, is unsupported by the model, or had nothing to bind —
            # call_model fell back to the unbound model. That run cannot make a native
            # tool call, so stop with a clear error instead of degrading to text.
            logger.error("[fc] refusing to start: no tools are bound to the model")
            return create_error_command(self, history, AIMessage(content=FC_BIND_FAILED), state.step_count)

        msgs: List[BaseMessage] = [SystemMessage(content=system_content)]
        msgs.extend(_few_shot_to_messages(self.get_few_shot_messages(state)))
        history_start = len(msgs)
        replay_history = _normalize_history_for_replay(history)
        msgs.extend(replay_history)
        if variables_addendum:
            # Outbound only, like call_model's CodeAct path (#600): never persisted. The
            # variables are earlier tool results; the CodeAct closing line would invite
            # the very code block this mode treats as a violation.
            fc_addendum = variables_addendum.replace(_CODEACT_VARIABLES_NOTE, FC_VARIABLES_NOTE)
            for i in range(len(msgs) - 1, -1, -1):
                if isinstance(msgs[i], HumanMessage):
                    msgs[i] = msgs[i].model_copy(update={"content": _message_text(msgs[i]) + fc_addendum})
                    break
        if budget_exhausted:
            # Outbound only as well.
            msgs.append(HumanMessage(content=TOOL_BUDGET_EXHAUSTED_INSTRUCTION))

        from cuga.backend.cuga_graph.utils.context_overflow_recovery import (
            ContextWindowOverflowError,
            active_user_task_index,
            ainvoke_with_overflow_recovery,
        )

        task_index = active_user_task_index(replay_history)
        try:
            (response, provider_error), _, _ = await ainvoke_with_overflow_recovery(
                bound,
                msgs,
                ainvoke_fn=lambda payload: self._invoke_fc_model(bound, payload, invoke_config),
                history_start=history_start,
                active_task_index=history_start + task_index if task_index is not None else None,
            )
        except ContextWindowOverflowError as overflow_exc:
            logger.error("[fc] context window exceeded after recovery retry")
            return create_error_command(
                self,
                history,
                AIMessage(content=str(overflow_exc)),
                state.step_count,
            )
        if response is None:
            logger.error("[fc] provider rejected the request twice; ending the turn: {}", provider_error)
            return create_error_command(
                self,
                history,
                AIMessage(content=FC_PROVIDER_REJECTED.format(error=provider_error)),
                state.step_count,
            )

        # Same reply repair as call_model's CodeAct path (content, reasoning and
        # tool-call arguments), before the reply is kept verbatim (#963).
        response = repair_message(response)
        tool_calls = list(getattr(response, "tool_calls", None) or [])
        invalid_tool_calls = list(getattr(response, "invalid_tool_calls", None) or [])
        content = strip_harmony_tokens(normalize_assistant_text(getattr(response, "content", "")) or "")
        _ak = getattr(response, "additional_kwargs", None) or {}
        # Both spellings, same as normalize_response: WatsonX reports "reasoning" (#796).
        reasoning = normalize_assistant_text(_ak.get("reasoning_content") or _ak.get("reasoning"))
        if not isinstance(response, AIMessage):
            response = AIMessage(content=content, tool_calls=tool_calls)

        max_steps = self.resolve_max_steps(state, cfg.get("cuga_lite_max_steps"))
        new_step_count: int = state.step_count + 1
        final_messages: list = history + [response]

        if budget_exhausted and (tool_calls or invalid_tool_calls):
            # No tools were bound for the grace turn, so the calls are noise — but
            # every id still gets a reply, or the persisted thread cannot be replayed.
            final_messages += _unanswered_call_replies(tool_calls, invalid_tool_calls, FC_BUDGET_CALL_REPLY)
            tool_calls, invalid_tool_calls = [], []

        has_calls = bool(tool_calls or invalid_tool_calls)
        if has_calls:
            try:
                self._tracker.collect_step(
                    step=Step(
                        name="Assistant_tool_calls",
                        data=json.dumps(tool_calls, ensure_ascii=False, default=str),
                    )
                )
            except Exception as exc:
                logger.debug(f"AgentGraphAdapter fc tracker error: {exc}")
        else:
            self.on_response_processed(state, None, content, reasoning)

        # Step limit. On a breach with calls pending they are answered first, so
        # the persisted transcript never ends on a dangling tool_calls turn.
        limit_cmd = (
            None
            if budget_exhausted
            else enforce_step_limit(
                self,
                state=state,
                messages=final_messages
                + (
                    _unanswered_call_replies(tool_calls, invalid_tool_calls, FC_STEP_LIMIT_CALL_REPLY)
                    if has_calls
                    else []
                ),
                new_step_count=new_step_count,
                limit=max_steps,
            )
        )
        if limit_cmd is not None:
            return limit_cmd

        base_meta = dict(self.build_metadata_update(state, playbook_fired=playbook_fired) or {})

        if has_calls:
            one_per_step = (
                resolve_step_discipline(cfg, self._runtime_model_name(cfg))
                == STEP_DISCIPLINE_ONE_TOOL_PER_STEP
            )
            tools = self._tools_context
            block, plan = plan_tool_calls(
                tool_calls,
                invalid_tool_calls,
                tools,
                one_per_step=one_per_step,
                # A provider-safe alias is what the model was shown; the block, and so
                # the approval scan and VERIFY, call the real tool. The reply keeps the alias.
                resolve_name=lambda issued: resolve_tool_names(issued, tools),
            )
            if block is None:
                # Every call was answered at planning time (no name, unknown tool, bad
                # arguments, provider-rejected, deferred): nothing to execute. Charge the
                # execute step the sandbox would have taken and hand the replies back.
                replies = replies_without_execution(plan, "")
                exec_step = new_step_count + 1
                limit_cmd = enforce_step_limit(
                    self,
                    state=state,
                    messages=final_messages + replies,
                    new_step_count=exec_step,
                    limit=max_steps,
                )
                if limit_cmd is not None:
                    return limit_cmd
                logger.info("[fc] {} native tool_call(s), none executable -> call_model", len(plan))
                return Command(
                    goto="call_model",
                    update={
                        self.messages_key: final_messages + replies,
                        "script": None,
                        "step_count": exec_step,
                        self.metadata_key: base_meta,
                    },
                )
            if settings.policy.enabled:
                # The approval check CodeAct runs on its block. The tool names are in
                # the block text, so a policy on them interrupts here; the approved
                # block resumes into the sandbox with the plan still in metadata.
                approval_cmd = await ToolApprovalHandler.check_and_create_approval_interrupt(
                    self, state, block, content, config, ai_message=response
                )
                if approval_cmd is not None:
                    approval_cmd.update[self.metadata_key] = {
                        **(approval_cmd.update.get(self.metadata_key) or {}),
                        FC_PENDING_KEY: plan,
                    }
                    return approval_cmd
            logger.info("[fc] {} native tool_call(s) -> sandbox", len(plan))
            return Command(
                goto=self.execute_node_name,
                update={
                    self.messages_key: final_messages,
                    "script": block,
                    "step_count": new_step_count,
                    self.metadata_key: {**base_meta, FC_PENDING_KEY: plan},
                },
            )

        # Empty reply: one retry, same contract as the CodeAct path (#756).
        both_blank = not content.strip() and not (reasoning or "").strip()
        already_retried = bool(self.get_metadata(state).get(EMPTY_RESPONSE_CORRECTION_KEY))
        if both_blank and not already_retried and not budget_exhausted and new_step_count < max_steps:
            logger.warning(
                "[fc] model returned an empty reply (no content, no reasoning, no tool_calls) — retrying once"
            )
            retry_meta = {**base_meta, EMPTY_RESPONSE_CORRECTION_KEY: True}
            return Command(
                goto="call_model",
                update={
                    self.messages_key: final_messages + [HumanMessage(content=EMPTY_RESPONSE_CORRECTION)],
                    "script": None,
                    "final_answer": "",
                    "execution_complete": False,
                    "step_count": new_step_count,
                    self.metadata_key: retry_meta,
                },
            )

        prior_violations = int(base_meta.get("fc_mode_violations", 0) or 0)
        if (
            _looks_like_python_block(content, self._tools_context)
            and not budget_exhausted
            and prior_violations == 0
        ):
            # Mode violation: never execute code here. Exactly one corrective turn
            # (charged as a step); a second fence is delivered as the answer, so a
            # fence-happy model cannot loop to cuga_lite_max_steps. Only Python
            # blocks count — a ```json or ```text snippet in an answer is fine.
            violations = prior_violations + 1
            logger.warning(
                "[fc] mode violation: python block emitted in function-calling mode — one corrective turn"
            )
            return Command(
                goto="call_model",
                update={
                    self.messages_key: final_messages + [HumanMessage(content=FC_MODE_VIOLATION_CORRECTION)],
                    "script": None,
                    "final_answer": "",
                    "execution_complete": False,
                    "step_count": new_step_count,
                    self.metadata_key: {**base_meta, "fc_mode_violations": violations},
                },
            )

        final_answer = content
        if not final_answer.strip() and reasoning and not contains_harmony_tokens(reasoning):
            final_answer = reasoning.strip()
        if not final_answer.strip():
            for m in reversed(history):
                if _message_role(m) == "tool" and _message_text(m).strip():
                    final_answer = _message_text(m)
                    break
        if not content.strip() and final_answer:
            final_messages = history + [AIMessage(content=final_answer)]

        logger.info("[fc] no tool_calls -> final answer (END)")
        return Command(
            goto=END,
            update={
                self.messages_key: final_messages,
                "script": None,
                "final_answer": final_answer,
                "execution_complete": True,
                "step_count": new_step_count,
                self.metadata_key: base_meta,
            },
        )

    def build_prepare_node(self, lc_bind_tools_meta: dict):
        return create_prepare_tools_and_apps_node(self, lc_bind_tools_meta)

    def build_sandbox_node(self, base_thread_id: Any, base_apps_list: Any):
        return create_sandbox_node(self, base_thread_id, base_apps_list)


def dynamic_tool_names(
    messages: Any,
    executable: List[str],
    mode: Any,
    app_of: Optional[Dict[str, str]] = None,
    max_count: int = 0,
    found: Optional[List[str]] = None,
) -> List[str]:
    """Tools to bind next to find_tools: ``True`` = the tools found or called so far; ``"apps"`` = every
    executable tool of each app searched (find_tools ``app_name``) or used so far. Executable tools of no app
    are always included.

    ``found`` is the thread's found and called tools when the caller keeps them (they can outlive the history
    turns that named them); by default they are read from ``messages``.

    When the ``"apps"`` set plus find_tools would exceed the bind cap ``max_count`` (> 0), the found and called
    tools are bound instead: over the cap, the shortlister re-ranks against the first user message and could
    drop a tool the thread has already found or used.
    """
    if found is None:
        found = found_tool_names(messages, executable, app_of)
    else:
        found = [n for n in found if n in executable]
    # Tools of no app (spawn_agent, get_agent_result and other in-graph tools) are never found by an app
    # search, so they are bound always; without this the prompt names a tool the model cannot call.
    # find_tools itself is bound through cuga_lite_bind_tools_include_find_tools.
    no_app = [n for n in executable if n != "find_tools" and not tool_app_name(n, app_of)]
    if str(mode).lower() == "apps":
        apps = {tool_app_name(n, app_of) for n in found} | searched_apps(messages)
        apps.discard("")
        app_wide = [n for n in executable if tool_app_name(n, app_of) in apps]
        if max_count > 0 and len(app_wide) + len(no_app) + 1 > max_count:
            logger.warning(
                "[fc] dynamic tools: the {} tool(s) of the searched apps do not fit the bind cap {}; "
                "binding the {} found or called tool(s) instead",
                len(app_wide),
                max_count,
                len(found),
            )
        else:
            found = app_wide
    return found + [n for n in no_app if n not in found]


def tool_app_name(name: str, app_of: Optional[Dict[str, str]] = None) -> str:
    """The app a tool belongs to: the provider's grouping when known, else the ``app__`` name prefix, else ''."""
    if app_of and app_of.get(name):
        return str(app_of[name])
    return name.split("__", 1)[0] if "__" in name else ""


# One tool entry of a find_tools result, as ``_render_find_tools_markdown`` writes it: "## 1. `tool_name`".
_FIND_TOOLS_ENTRY = re.compile(r"^## \d+\. `([^`\n]+)`", re.MULTILINE)


def found_tool_names(
    messages: Any, executable: List[str], app_of: Optional[Dict[str, str]] = None
) -> List[str]:
    """Executable tool names the thread has found (find_tools results) or called so far, in first-seen order.

    A find_tools result is matched to the app it searched (its ``app_name`` argument): a tool counts as found when its
    full name, or its name without the ``app__`` prefix, is one of the result's tool entries. The query, descriptions
    and reasoning in the result do not count. ``app_of`` maps tool name to app for providers whose names carry no
    prefix.
    """
    exe = list(executable)
    by_app: Dict[str, List[str]] = {}
    for n in exe:
        by_app.setdefault(tool_app_name(n, app_of), []).append(n)
    calls: Dict[str, Dict[str, Any]] = {}
    out: List[str] = []

    def add(n: str) -> None:
        if n in exe and n not in out:
            out.append(n)

    for m in messages or []:
        for tc in getattr(m, "tool_calls", None) or []:
            name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
            if name and "find_tools" in str(name):
                calls[str(tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", ""))] = (
                    tc.get("args") if isinstance(tc, dict) else {}
                )
            elif name:
                add(str(name))
        if isinstance(m, ToolMessage) and "find_tools" in str(getattr(m, "name", "") or ""):
            returned = set(_FIND_TOOLS_ENTRY.findall(_message_text(m)))
            app = str((calls.get(str(getattr(m, "tool_call_id", ""))) or {}).get("app_name") or "")
            pool = by_app.get(app) or exe
            for n in pool:
                short = n.split("__", 1)[1] if "__" in n else n
                if n in returned or short in returned:
                    add(n)
    return out


def searched_apps(messages: Any) -> set:
    """The ``app_name`` arguments of the find_tools calls in the history."""
    out = set()
    for m in messages or []:
        for tc in getattr(m, "tool_calls", None) or []:
            name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
            args = tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", None)
            if name and "find_tools" in str(name) and isinstance(args, dict) and args.get("app_name"):
                out.add(str(args["app_name"]))
    return out

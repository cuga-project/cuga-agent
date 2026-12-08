"""Shared call_model node factory.

``create_call_model_node`` produces the async ``call_model`` node used by
both CugaLite and CugaSupervisor graphs.  Graph-specific behaviour is
delegated through :class:`CoreGraphAdapter` hooks so the factory itself
contains only logic that is identical across both graphs.

Differences handled via hooks:
- Few-shot messages: ``adapter.get_few_shot_messages``
- Personal Instructions: ``adapter.get_pi``
- System content augmentation (todos): ``adapter.prepare_system_content``
- Variable storage key: ``adapter.get_variables_storage``
- Activity tracker: ``adapter.get_tracker``
- Langfuse: pass full LangGraph ``config`` into ``ainvoke`` (preserves parent run ids)
- Bind-tools model: ``adapter.resolve_bind_tools``
- Response normalisation: ``adapter.normalize_response``
- Tracker side-effects: ``adapter.on_response_processed``
- Metadata update: ``adapter.build_metadata_update``
- NL auto-continue: ``adapter.classify_auto_continue``
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END
from langgraph.types import Command
from loguru import logger

from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import (
    extract_code_from_model_response,
)
from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
    EMPTY_RESPONSE_CORRECTION,
    EMPTY_RESPONSE_CORRECTION_KEY,
    EXECUTION_OUTPUT_PREFIX,
    CoreGraphAdapter,
    create_error_command,
    enforce_step_limit,
)
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.tool_approval_handler import ToolApprovalHandler
from cuga.backend.cuga_graph.utils.harmony import contains_harmony_tokens
from cuga.backend.cuga_graph.utils.surrogates import repair_message
from cuga.backend.cuga_graph.utils.context_management_utils import (
    apply_context_summarization,
    truncate_text_for_context,
)
from cuga.backend.cuga_graph.utils.context_overflow_recovery import (
    ContextWindowOverflowError,
    active_user_task_index,
    ainvoke_with_overflow_recovery,
)
from cuga.backend.cuga_graph.utils.tool_result_text import render_tool_result_text


TOOL_BUDGET_EXHAUSTED_INSTRUCTION = (
    "The tool-call budget for this task is spent, so no further tool calls are possible "
    "and no tools are available to you on this turn. Write the final answer now, in prose, "
    "using only the data already retrieved. Do not write code. If the data is incomplete, "
    "answer with what you have and state plainly what is missing and why."
)


def create_call_model_node(
    adapter: CoreGraphAdapter,
    base_model: Any,
    settings: Any,
) -> Callable:
    """Return an async ``call_model`` node function parameterised by *adapter*.

    Args:
        adapter: Graph-specific seam providing hook implementations.
        base_model: Default LLM; can be overridden at runtime via
            ``config["configurable"]["llm"]``.
        settings: Application settings object (policy, advanced_features, …).
    """

    async def call_model(state: Any, config: RunnableConfig = None) -> Command:
        configurable: dict = config.get("configurable", {}) if config else {}

        from cuga.backend.cuga_graph.utils.langfuse_tracing import sync_langfuse_callbacks_from_config

        sync_langfuse_callbacks_from_config(config)

        # ── Tool-approval HITL resumption ──────────────────────────────────
        if settings.policy.enabled and ToolApprovalHandler.is_returning_from_approval(adapter, state):
            return ToolApprovalHandler.handle_approval_resumption(adapter, state)

        # ── Resolve active model ───────────────────────────────────────────
        active_model = configurable.get("llm") or base_model

        # ── System content (may be augmented, e.g. with todos) ─────────────
        base_prompt: str = getattr(state, "prepared_prompt", "") or ""
        system_content: str = adapter.prepare_system_content(state, configurable, base_prompt)

        # ── Variables summary (count toward context before summarization) ──
        var_manager = adapter.get_variable_manager(state)
        variables_summary_text: Optional[str] = None
        variables_addendum = ""
        if var_manager is not None:
            existing_var_names = var_manager.get_variable_names()
            if existing_var_names:
                variables_summary_text = var_manager.get_variables_summary(variable_names=existing_var_names)
                variables_summary_text = truncate_text_for_context(
                    variables_summary_text,
                    settings.advanced_features.variables_summary_max_length,
                    label="Variables summary",
                )
                variables_addendum = (
                    f"\n\n## Available Variables\n\n{variables_summary_text}"
                    f"\n\nYou can use these variables directly by their names."
                )

        # ── Playbook guidance (first call only) ────────────────────────────
        metadata = adapter.get_metadata(state)
        playbook_guidance: Optional[str] = None
        if (
            settings.policy.enabled
            and metadata.get("policy_matched")
            and metadata.get("policy_type") == "playbook"
            and not metadata.get("playbook_guidance_added")
        ):
            playbook_guidance = metadata.get("playbook_guidance")
            if playbook_guidance:
                logger.info("Will inject playbook guidance into last user message (first time only)")

        summarization_system_prompt = system_content + variables_addendum
        if playbook_guidance:
            summarization_system_prompt += f"\n\n## Task Guidance\n{playbook_guidance}"

        # ── Context summarisation ──────────────────────────────────────────
        # A caller's instructions are the system messages it sent last: a turn that sends one or
        # more replaces the earlier ones, a turn that sends none keeps them, and SystemMessage("")
        # clears them. They hold for the whole thread, but summarization keeps only recent turns,
        # so they stay out of it and go back in front, one per text: an SDK caller resends its
        # SystemMessage with every turn. Earlier ones are dropped, from the prompt and the history.
        history = adapter.get_messages(state) or []
        system_messages: dict = {}
        after_system = False
        for m in history:
            is_system = getattr(m, "type", None) == "system"
            if is_system and not after_system:
                system_messages = {}  # a new group of instructions replaces the last one
            if is_system:
                system_messages.setdefault(m.text, m)
            after_system = is_system
        summarization_system_prompt += "".join(f"\n\n{text}" for text in system_messages if text)
        effective_messages = list(system_messages.values()) + await apply_context_summarization(
            [m for m in history if getattr(m, "type", None) != "system"],
            active_model,
            system_prompt=summarization_system_prompt,
            tools=None,
            tracker=adapter.get_tracker(),
            variables_storage=adapter.get_variables_storage(state),
            variable_counter_state=getattr(state, "variable_counter_state", None),
            variable_creation_order=getattr(state, "variable_creation_order", None),
            message_list_name=adapter.messages_key,
        )

        # ── Build messages_for_model: [system] + few-shot + conversation ───
        messages_for_model: list = [{"role": "system", "content": system_content}]

        for example in adapter.get_few_shot_messages(state):
            if isinstance(example, dict):
                role = (example.get("role") or "").strip().lower()
                ex_content = example.get("content") or ""
                if role in {"user", "assistant"} and ex_content:
                    messages_for_model.append({"role": role, "content": ex_content})

        history_start = len(messages_for_model)
        task_index = active_user_task_index(effective_messages)
        outbound_task_index = None

        # ── Process messages: inject PI / playbook / variables ─────────────
        pi = adapter.get_pi(state)
        pi_added = False
        playbook_fired = False
        modified_messages: list = []
        system_texts_added: set = set()

        for i, msg in enumerate(effective_messages):
            is_last = i == len(effective_messages) - 1
            msg_role = getattr(msg, "type", None)
            is_human = isinstance(msg, HumanMessage) or msg_role in ("human", "user")
            is_ai = isinstance(msg, AIMessage) or msg_role in ("ai", "assistant")

            if is_human:
                content = msg.content if hasattr(msg, "content") else (msg.get("content") or "")
                modified = False

                if pi and not pi_added and "## User Context" not in content and len(effective_messages) == 1:
                    content = f"{content}\n\n## User Context\n{pi}"
                    pi_added = True
                    modified = True

                if playbook_guidance and is_last:
                    content = f"{content}\n\n## Task Guidance\n{playbook_guidance}"
                    modified = True
                    playbook_fired = True

                # The variables addendum is rebuilt from live state on every turn, so it must
                # stay OUT of persisted history (#600). Persisting it left every message that
                # was once `is_last` holding its own copy (capped at
                # variables_summary_max_length each, but unbounded in count), which grew the
                # context ~5x faster than the conversation itself and eventually tripped the
                # provider's context limit mid-task. Unlike `pi` and `playbook_guidance` —
                # which are guarded to fire once per conversation/task — this one has no
                # such guard, so it is the only addendum that accumulates.
                outbound_content = content
                if variables_summary_text and is_last:
                    outbound_content = content + variables_addendum

                modified_messages.append(msg.model_copy(update={"content": content}) if modified else msg)
                if i == task_index:
                    outbound_task_index = len(messages_for_model)
                messages_for_model.append({"role": "user", "content": outbound_content})

            elif is_ai:
                modified_messages.append(msg)
                ai_content = msg.content if hasattr(msg, "content") else (msg.get("content") or "")
                messages_for_model.append({"role": "assistant", "content": ai_content})

            elif msg_role == "tool":
                # A native tool result left by a function-calling turn on this thread.
                # Matched on ``type``: persisted history crosses the SDK boundary as bare
                # BaseMessage shells. Rendered like an execution output so a CodeAct
                # turn on the same thread still sees what the tool returned.
                modified_messages.append(msg)
                tool_name = getattr(msg, "name", None) or (msg.get("name") if isinstance(msg, dict) else None)
                tool_content = msg.content if hasattr(msg, "content") else (msg.get("content") or "")
                messages_for_model.append(
                    {"role": "user", "content": render_tool_result_text(tool_name, tool_content)}
                )

            elif msg_role == "system":
                # A caller's instructions, e.g. invoke([SystemMessage(...), HumanMessage(...)]).
                # Appended to the system prompt, the one place every provider accepts them.
                modified_messages.append(msg)
                # Once each: an SDK caller sends it with every turn. Only an exact repeat is
                # skipped; a text found inside the prompt or a longer instruction is still added.
                if msg.text and msg.text not in system_texts_added:
                    system_texts_added.add(msg.text)
                    messages_for_model[0]["content"] += f"\n\n{msg.text}"

            else:
                modified_messages.append(msg)
                logger.warning("call_model: skipping message {} with unknown role: {}", i, msg_role)

        logger.info(
            "call_model: {} messages → model ({})",
            len(messages_for_model),
            adapter.sender_name,
        )

        # ── Tool budget exhausted: one final synthesis pass, then END ──────
        # A spent turn/conversation budget makes every tool call raise, so
        # letting the model keep trying burns a step per attempt until the step
        # limit trips and the task ends in an error — with an answer the model
        # could have written from data it already had. Instead: withhold the
        # tools, ask for the answer, and end the turn whatever comes back.
        # Asking nicely is not a constraint; an empty tool list is.
        budget_exhausted = bool(getattr(state, "tool_budget_exhausted", False))
        if budget_exhausted:
            logger.warning("{}: tool budget exhausted — final synthesis pass, no tools", adapter.sender_name)
            # Outbound only, like the variables addendum: this instruction is
            # rebuilt per turn and must not accumulate in persisted history.
            messages_for_model.append({"role": "user", "content": TOOL_BUDGET_EXHAUSTED_INSTRUCTION})

        # ── Resolve bound model (bind-tools, Lite-only) ────────────────────
        bound = (
            active_model
            if budget_exhausted
            else (await adapter.resolve_bind_tools(state, active_model, configurable, config) or active_model)
        )

        # ── Model invocation ───────────────────────────────────────────────
        # Pass the full node config so LangChain keeps parent_run_id linkage for
        # Langfuse. Passing only {"callbacks": [...]} starts orphan root traces.
        invoke_config = config if config is not None else {}

        # ── Native function-calling seam ───────────────────────────────────
        # The base adapter returns None, so this is a no-op for the Supervisor
        # graph and for every CodeAct run. CugaLite returns a Command here when
        # cuga_lite_execution_mode resolves to function_calling, and the CodeAct
        # path below is skipped entirely — never blended.
        fc_command = await adapter.execute_call_model_fc(
            state=state,
            config=config,
            configurable=configurable,
            active_model=active_model,
            bound=bound,
            invoke_config=invoke_config,
            system_content=system_content,
            modified_messages=modified_messages,
            budget_exhausted=budget_exhausted,
            playbook_fired=playbook_fired,
            variables_addendum=variables_addendum,
        )
        if fc_command is not None:
            return fc_command

        try:
            response, _, _ = await ainvoke_with_overflow_recovery(
                bound,
                messages_for_model,
                ainvoke_fn=lambda payload: adapter.ainvoke_model(bound, payload, invoke_config),
                history_start=history_start,
                active_task_index=outbound_task_index,
            )
        except ContextWindowOverflowError as overflow_exc:
            logger.error("{}: context window exceeded after recovery retry", adapter.sender_name)
            return create_error_command(
                adapter,
                modified_messages,
                AIMessage(content=str(overflow_exc)),
                state.step_count,
            )
        # A lone surrogate (half an emoji) cannot be encoded as UTF-8: it breaks
        # compile(), the next request and every later serializer. Repair the reply
        # before anything reads it, so the history stays encodable (#963).
        response = repair_message(response)

        # ── Normalise response ─────────────────────────────────────────────
        content, reasoning = adapter.normalize_response(response)

        # ── Extract code ───────────────────────────────────────────────────
        code = extract_code_from_model_response(
            content, reasoning, tools_needing_probing=adapter.get_tools_needing_probing()
        )

        adapter.on_response_processed(state, code, content, reasoning)

        # ── Build final message list + step count ──────────────────────────
        final_messages: list = modified_messages + [AIMessage(content=content)]
        new_step_count: int = state.step_count + 1

        # ── Step limit enforcement ─────────────────────────────────────────
        # Exempt the grace turn. It is the LAST model call of the turn — it has
        # no tools and routes straight to END below — so the step limit has
        # nothing left to protect against, and enforcing it here would replace
        # the answer the model just synthesised with "Maximum step limit
        # reached". That is the case the grace turn exists for: summarization is
        # what lets a looping turn reach the step wall at all, so a runaway
        # arrives here having already exhausted its budget.
        max_steps = adapter.resolve_max_steps(state, configurable.get("cuga_lite_max_steps"))
        limit_cmd = (
            None
            if budget_exhausted
            else enforce_step_limit(
                adapter,
                state=state,
                messages=final_messages,
                new_step_count=new_step_count,
                limit=max_steps,
            )
        )
        if limit_cmd is not None:
            return limit_cmd

        # ── Tool-approval interrupt for generated code ─────────────────────
        if code and settings.policy.enabled:
            approval_command = await ToolApprovalHandler.check_and_create_approval_interrupt(
                adapter, state, code, content, config
            )
            if approval_command:
                return approval_command

        # ── Metadata update ────────────────────────────────────────────────
        meta_update = {
            adapter.metadata_key: adapter.build_metadata_update(state, playbook_fired=playbook_fired)
        }

        # ── Route: code → execute node; text → END or auto-continue ────────
        # With the budget spent, any code the model still emitted would only hit
        # the same wall, and auto-continue would loop forever — fall through to
        # the END path below, which already handles empty/reasoning-only content.
        if budget_exhausted:
            code = None

        if code:
            return Command(
                goto=adapter.execute_node_name,
                update={
                    adapter.messages_key: final_messages,
                    "script": code,
                    "step_count": new_step_count,
                    **meta_update,
                },
            )

        # ── Empty reply: retry once before finalizing ──────────────────────
        # A reply with neither visible content nor reasoning carries no answer
        # and no continuation signal — the model simply returned nothing. Ending
        # the turn here delivers whatever happens to be left over (the previous
        # execution output, or "No answer found"). Ask once for a real reply.
        #
        # This sits ahead of classify_auto_continue deliberately: an empty reply
        # is a transport anomaly, not a continuation judgement, so it must not be
        # gated behind the NL auto-continue feature flag.
        #
        # Reasoning counts as content. A reply with empty visible text but real
        # reasoning is finalized from the reasoning below, and retrying it would
        # discard a usable answer.
        both_blank = not (content or "").strip() and not (reasoning or "").strip()
        already_retried = bool(adapter.get_metadata(state).get(EMPTY_RESPONSE_CORRECTION_KEY))
        # A retry costs a step. On the last allowed one it would route to
        # call_model only to trip the step limit there, replacing whatever
        # answer we could still give with the limit message.
        step_remains = new_step_count < max_steps
        if both_blank and not already_retried and not budget_exhausted and step_remains:
            logger.warning(
                f"{adapter.sender_name}: model returned an empty reply "
                "(no content, no reasoning) — retrying once"
            )
            retry_meta = dict(adapter.build_metadata_update(state, playbook_fired=playbook_fired) or {})
            # build_metadata_update clears this key every turn, so set it after:
            # the marker survives exactly one turn and the retry cannot repeat.
            retry_meta[EMPTY_RESPONSE_CORRECTION_KEY] = True
            return Command(
                goto="call_model",
                update={
                    adapter.messages_key: final_messages + [HumanMessage(content=EMPTY_RESPONSE_CORRECTION)],
                    "script": None,
                    "final_answer": "",
                    "execution_complete": False,
                    "step_count": new_step_count,
                    adapter.metadata_key: retry_meta,
                },
            )

        should_continue = (
            False
            if budget_exhausted
            else await adapter.classify_auto_continue(state, active_model, content, reasoning)
        )
        if should_continue:
            # A str result is a corrective directive (e.g. Lite's unverified-blocker
            # retry, issue #610) — use it as the synthetic user message.
            continue_text = should_continue if isinstance(should_continue, str) else "continue"
            # Rebuild metadata unconditionally: classify_auto_continue may mutate
            # state (Lite's spent-retry marker), and the meta_update above was
            # snapshotted before the classify call. build_metadata_update re-reads
            # state, so this is a no-op when nothing changed.
            meta_update = {
                adapter.metadata_key: adapter.build_metadata_update(state, playbook_fired=playbook_fired)
            }
            logger.info(f"{adapter.sender_name}: NL response classified as interim — auto-continuing")
            return Command(
                goto="call_model",
                update={
                    adapter.messages_key: final_messages + [HumanMessage(content=continue_text)],
                    "script": None,
                    "final_answer": "",
                    "execution_complete": False,
                    "step_count": new_step_count,
                    **meta_update,
                },
            )

        # ponytail: reasoning-only models may finalize with empty visible content
        final_answer = content
        if not (final_answer or "").strip() and reasoning:
            candidate = (reasoning or "").strip()
            # Never surface raw harmony protocol framing as an answer. Detection
            # is gated + vocabulary-driven (see utils.harmony), so reasoning that
            # merely mentions other special tokens is still usable.
            if not contains_harmony_tokens(candidate):
                final_answer = candidate
        if not (final_answer or "").strip():
            exec_prefix = EXECUTION_OUTPUT_PREFIX + "\n"
            for msg in reversed(modified_messages):
                if isinstance(msg, HumanMessage):
                    text = msg.content or ""
                    if text.startswith(exec_prefix):
                        body = text[len(exec_prefix) :].strip()
                        if body:
                            final_answer = body
                            break
        if not (content or "").strip() and final_answer:
            final_messages = modified_messages + [AIMessage(content=final_answer)]

        return Command(
            goto=END,
            update={
                adapter.messages_key: final_messages,
                "script": None,
                "final_answer": final_answer,
                "execution_complete": True,
                "step_count": new_step_count,
                **meta_update,
            },
        )

    return call_model

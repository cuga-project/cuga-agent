import asyncio
import json
import uuid
import time
from uuid import UUID

from langgraph.types import Command

from cuga.backend.activity_tracker.tracker import ActivityTracker
from cuga.backend.browser_env.browser.extension_env_async import ExtensionEnv
from cuga.backend.cuga_graph.nodes.browser.action_agent.tools.tools import format_tools
from cuga.backend.cuga_graph.nodes.cuga_agent_core.schemas.browser_models import NextAgentPlan
from cuga.backend.cuga_graph.nodes.browser.qa_agent.prompts.load_prompt import QaAgentOutput
from cuga.backend.browser_env.browser.gym_env_async import BrowserEnvGymAsync
from cuga.config import settings
import logging
from typing import Any, Awaitable, Callable, Dict, Generator, List, Optional

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage, ToolCall
from langchain_core.outputs import LLMResult
from langgraph.graph.state import CompiledStateGraph
from loguru import logger
from pydantic import BaseModel, Field
from enum import Enum

from cuga.backend.cuga_graph.state.agent_state import AgentState
from cuga.backend.observability.openlit_init import set_session_attribute
from cuga.backend.observability.otel.hooks import server_event


def _native_tool_calls(messages: Any) -> list:
    """``tool_calls`` on the last message of a function-calling turn (object or dict), else []."""
    if not messages:
        return []
    last = messages[-1]
    calls = last.get("tool_calls") if isinstance(last, dict) else getattr(last, "tool_calls", None)
    return list(calls or [])


def _tool_results_of_step(messages: Any) -> list:
    """``(tool name, content)`` of the trailing run of tool results (one per native call), in order.

    Empty when the step did not end on tool results, e.g. a CodeAct block."""
    results: list = []
    for msg in reversed(messages or []):
        role = msg.get("type") if isinstance(msg, dict) else getattr(msg, "type", None)
        if role != "tool":
            break
        name = (msg.get("name") if isinstance(msg, dict) else getattr(msg, "name", None)) or "tool"
        content = msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")
        results.append((name, content))
    return list(reversed(results))


def _tool_results_step_output(messages: Any) -> str:
    """Render the trailing run of tool results (one per native call) as execution output.

    Empty when the step did not end on tool results, e.g. a CodeAct block."""
    return "\n".join(f"{name}: {content}" for name, content in _tool_results_of_step(messages))


# The key under which a run carries the tools that act on an environment through its screen, as
# ``{tool name: (environment, action)}``. A step whose tools all act on one environment names the
# environment and each action in its event, so the chat page can show the step as that environment's.
ENVIRONMENT_TOOLS = "cuga_environment_tools"


def _on_one_environment(named: list, environment_tools: Any) -> dict:
    """``{"environment": ..., "actions": [...]}`` when every ``(tool name, details)`` of a step is a tool of
    one environment, each action with its details. Empty otherwise."""
    known = environment_tools if isinstance(environment_tools, dict) else {}
    found = [known.get(name) for name, _ in named]
    if not found or None in found or len({environment for environment, _ in found}) != 1:
        return {}
    return {
        "environment": found[0][0],
        "actions": [{"action": action, **details} for (_, action), (_, details) in zip(found, named)],
    }


class OutputFormat(str, Enum):
    WXO = "wxo"
    DEFAULT = "default"


class TokenUsageTracker(AsyncCallbackHandler):
    def __init__(self, tracker: ActivityTracker):
        self.tracker = tracker

    async def on_llm_end(self, response: LLMResult, **kwargs):
        # generations can be empty on malformed provider responses — the same
        # silent-loss class as the llm_output guard below.
        generations = response.generations or []
        first = generations[0][0] if generations and generations[0] else None
        if first is not None:
            self.tracker.collect_prompt(role="assistant", value=first.text)
        # llm_output is None (or lacks token_usage) for LiteLLM/watsonx/streaming
        # responses; fall back to the message's usage_metadata before giving up.
        token_usage = (response.llm_output or {}).get("token_usage") or {}
        total_tokens = token_usage.get("total_tokens")
        if total_tokens is None and first is not None:
            usage_metadata = getattr(getattr(first, "message", None), "usage_metadata", None)
            if usage_metadata:
                total_tokens = usage_metadata.get("total_tokens")
        if total_tokens:
            self.tracker.collect_tokens_usage(total_tokens)

    def split_system_human(self, text):
        """
        Splits text into system and human parts based on 'System: ' and '\nHuman: ' markers.

        Args:
            text (str): Input text to split

        Returns:
            tuple: (system_part, human_part) where markers and newlines are removed
        """
        system_part = ""
        human_part = ""

        # Check if text contains the required markers
        has_system = "System: " in text
        has_human = "\nHuman: " in text

        if has_system and has_human:
            # Find the positions of the markers
            system_pos = text.find("System: ")
            human_pos = text.find("\nHuman: ")

            # Extract system part (remove "System: ")
            if system_pos < human_pos:
                system_start = system_pos + len("System: ")
                system_part = text[system_start:human_pos].strip()

            # Extract human part (remove "\nHuman: ")
            human_start = human_pos + len("\nHuman: ")
            human_part = text[human_start:].strip()

        elif has_system:
            # Only system marker found
            system_pos = text.find("System: ")
            system_start = system_pos + len("System: ")
            system_part = text[system_start:].strip()

        elif has_human:
            # Only human marker found
            human_pos = text.find("\nHuman: ")
            human_start = human_pos + len("\nHuman: ")
            human_part = text[human_start:].strip()

        return system_part, human_part

    async def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        tags: Optional[list[str]] = None,
        metadata: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        pmt = prompts[0]
        result1 = self.split_system_human(pmt)
        if result1:
            system1, human1 = result1
            self.tracker.collect_prompt(role="system", value=system1)
            self.tracker.collect_prompt(role="human", value=human1)
        else:
            self.tracker.collect_prompt(role="system", value=pmt)


class AgentLoopAnswer(BaseModel):
    """
    Model representing the answer from the agent loop.
    """

    end: bool
    interrupt: bool = False
    answer: Optional[Any] = None
    has_tools: bool = False
    tools: List[ToolCall]
    flow_generalized: Optional[bool] = False
    # Per-message citation source snapshots (see knowledge/sources.py) — only
    # populated on the terminal answer; empty on interrupts/intermediate steps.
    sources: List[Dict[str, Any]] = Field(default_factory=list)


class StreamEvent(BaseModel):
    """
    Model representing a stream event.
    """

    name: str
    data: str

    @staticmethod
    def format_data(data_str: str) -> str:
        """
        - If data_str isn’t valid JSON, returns it unchanged.
        - If it’s a JSON object with exactly one key whose value is a string, returns that string.
        - Otherwise, returns a markdown-formatted JSON code block.
        """
        try:
            parsed: Any = json.loads(data_str)
        except (ValueError, TypeError):
            return data_str

        if isinstance(parsed, dict) and len(parsed.keys()) == 1:
            value = next(iter(parsed.values()))
            if isinstance(value, str):
                return value

        pretty = json.dumps(parsed, indent=2, ensure_ascii=False)
        return f"```json\n{pretty}\n```"

    @staticmethod
    def parse(formatted_str: str) -> 'StreamEvent':
        """Inverse of :meth:`format`. Collects all ``data:`` lines (preserving
        blank ones, which the SSE spec requires for multi-line bodies) and
        joins them with newlines.
        """
        # Strip the trailing blank line (event terminator) so we don't pick up
        # a phantom empty data line.
        event_block = formatted_str.rstrip("\n")

        name: Optional[str] = None
        data_lines: List[str] = []
        for line in event_block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].lstrip()
            elif line.startswith("data:"):
                # Per the SSE spec a single leading space after the colon is
                # syntactic, not part of the value — strip exactly one if present.
                value = line[5:]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)

        if name is None:
            raise ValueError("No 'event:' line found in formatted string")

        return StreamEvent(name=name, data="\n".join(data_lines))

    @staticmethod
    def format_event(raw_event: str) -> str:
        """
        Takes a string like:
            event: Foo
            data: {...}

        Parses only what comes after 'data: ', runs format_data on it,
        and then reconstructs the full event block.
        """
        if not hasattr(raw_event, "partition"):
            if hasattr(raw_event, "answer"):
                head = "FinalAnswer"
                answer = StreamEvent.format_data(raw_event.answer)
                return f"---\n\n{head}data: \n\n{answer}"

        head, sep, tail = raw_event.partition("data: ")
        if not sep:
            return raw_event

        data_part, nl, rest = tail.partition("\n")
        formatted = StreamEvent.format_data(data_part)
        head = head.split(":")[1]
        return f"---\n\n{head}\n\ndata: {formatted}{nl}{rest}"

    @staticmethod
    def prepare_message(event, thread_id):
        message = {
            "id": f"msg-{uuid.uuid4()}",
            "object": "thread.message.delta",
            "thread_id": thread_id,
            "model": "langgraph-agent",
            "created": int(time.time()),
            "choices": [{"delta": {"role": "assistant", "content": StreamEvent.format_event(event)}}],
        }
        return message

    def format(self, format: OutputFormat = None, **kwargs) -> str:
        """Formats the stream event for output.

        Per the SSE spec, a blank line terminates the event, so multi-line
        ``data`` must split on newlines and prefix each line with ``data: ``
        (including empty lines). Without that, a body containing ``\\n\\n``
        (e.g. markdown with a blank line between heading and bullets) is
        truncated at the first blank line and the rest is dropped by the
        client.
        """
        server_event(self.name, self.data)
        if format is OutputFormat.WXO:
            thread_id = kwargs.get("thread_id")
            message = StreamEvent.prepare_message(self.data, thread_id)
            # The data here is JSON-encoded by ``prepare_message``, so it
            # never contains a bare newline.
            return f"data: {json.dumps(message)}\n\n"
        # For ``OutputFormat.DEFAULT`` and ``format=None`` we emit a fully
        # SSE-conformant block: ``event: <name>\n``, one ``data:`` line per
        # logical line of ``self.data``, then a blank line terminator. The
        # earlier short-circuit that returned bare ``self.data`` for non-Answer
        # events under DEFAULT was a leftover from when this method only
        # produced the final answer payload; slash-command events (and any
        # other caller passing ``app_state.output_format``) need the wrapper
        # too — otherwise the SSE client sees raw JSON glued to the next event.
        data_lines = self.data.split("\n")
        data_block = "\n".join(f"data: {line}" for line in data_lines)
        return f"event: {self.name}\n{data_block}\n\n"


def _spawn_to_stream_event(name: str, data: dict) -> Optional["StreamEvent"]:
    """Convert a runtime spawn event to an SSE StreamEvent for the UI."""
    if name == "SpawnAgent":
        payload = json.dumps(
            {
                "type": "start",
                "agent_name": data.get("agent_name", ""),
                "task": data.get("task", ""),
                "spawn_id": data.get("spawn_id", ""),
            }
        )
        return StreamEvent(name="SubAgent", data=payload)
    if name == "SpawnAgentResult":
        payload = json.dumps(
            {
                "type": "result",
                "agent_name": data.get("agent_name", ""),
                "status": data.get("status", ""),
                "answer": data.get("answer", ""),
                "spawn_id": data.get("spawn_id", ""),
            }
        )
        return StreamEvent(name="SubAgent", data=payload)
    if name == "CodeAgent":
        agent_name = data.get("subagent", "sub-agent")
        safe_data: dict = {}
        # CugaLite state uses 'script'; the frontend CodeAgent renderer expects 'code'
        script = data.get("script")
        if script and isinstance(script, str):
            safe_data["code"] = script
        for key in ("execution_output", "summary"):
            val = data.get(key)
            if val and isinstance(val, str):
                safe_data[key] = val
        payload = json.dumps(
            {
                "type": "step",
                "agent_name": agent_name,
                "spawn_id": data.get("spawn_id", ""),
                **safe_data,
            }
        )
        return StreamEvent(name="SubAgent", data=payload)
    return None


class AgentLoop:
    """
    A class to handle the agent loop process, managing events, streaming responses,
    and interacting with the compiled state graph.
    """

    def __init__(
        self,
        thread_id: str,
        langfuse_handler: Optional[Any],
        graph: CompiledStateGraph,
        tracker: ActivityTracker,
        env_pointer: Optional[BrowserEnvGymAsync | ExtensionEnv] = None,
        logger_name: str = 'agent_loop',
        policy_system: Optional[Any] = None,
        enable_todos: Optional[bool] = None,
        reflection_enabled: Optional[bool] = None,
        shortlisting_tool_threshold: Optional[int] = None,
        cuga_lite_max_steps: Optional[int] = None,
        enable_filesystem_tools: Optional[bool] = None,
        current_llm: Optional[Any] = None,
        knowledge_context: Optional[dict[str, Any]] = None,
        upload_context: Optional[str] = None,
        special_instructions: Optional[str] = None,
        agent_id: Optional[str] = None,
        knowledge_user_id: Optional[str] = None,
        checkpoint_thread_id: Optional[str] = None,
        child_checkpoint_recorder: Optional[Callable[[str], Awaitable[None]]] = None,
        run_configurable: Optional[dict[str, Any]] = None,
    ):
        self.env_pointer = env_pointer
        self.thread_id = thread_id
        self.checkpoint_thread_id = checkpoint_thread_id or thread_id
        self.langfuse_handler = langfuse_handler
        self.graph = graph
        self.tracker = tracker
        self.logger = logging.getLogger(logger_name)
        self.policy_system = policy_system
        self.enable_todos = enable_todos
        self.reflection_enabled = reflection_enabled
        self.shortlisting_tool_threshold = shortlisting_tool_threshold
        self.cuga_lite_max_steps = cuga_lite_max_steps
        self.enable_filesystem_tools = enable_filesystem_tools
        self.current_llm = current_llm
        self.knowledge_context = knowledge_context
        self.upload_context = upload_context
        self.special_instructions = special_instructions
        self.agent_id = agent_id
        self.knowledge_user_id = knowledge_user_id
        self.child_checkpoint_recorder = child_checkpoint_recorder
        # What the graph says every run of it carries, such as the hooks and the way of calling tools of
        # the environments it operates. A key that this loop sets from the request is never replaced.
        self.run_configurable = dict(run_configurable or {})

    async def stream_event(self, event: StreamEvent) -> Generator[str, None, None]:
        yield event.format()

    def get_event_message(self, event) -> StreamEvent:
        # When subgraphs=True, event is a tuple: (namespace_tuple, state_dict)
        # namespace_tuple is like () for root or (node_name,) for subgraph
        if isinstance(event, tuple):
            namespace, state_dict = event
            logger.info(f"Subgraph event - namespace: {namespace}, state keys: {list(state_dict.keys())}")

            # Get the node name from state_dict keys
            if not state_dict:
                return StreamEvent(name="unknown", data="")

            node_name = list(state_dict.keys())[0]
            state_data = state_dict[node_name]

            logger.debug(
                f"Node: {node_name}, namespace empty: {not namespace}, state_data keys: {list(state_data.keys()) if isinstance(state_data, dict) else 'not a dict'}"
            )

            # Check if this is from a subgraph (namespace is not empty)
            if namespace:
                logger.info(f"Processing subgraph node: {node_name} from namespace: {namespace}")

                # Messages live under different state keys per subgraph: CugaLite uses
                # ``chat_messages``; the CugaSupervisor subgraph uses ``supervisor_chat_messages``.
                # Read whichever is populated so supervisor steps stream to the UI too (#101).
                subgraph_messages = (
                    state_data.get("chat_messages") or state_data.get("supervisor_chat_messages") or []
                )

                # Handle call_model node (shared by CugaLite and CugaSupervisor subgraphs)
                if node_name == "call_model":
                    logger.debug("Detected call_model node")
                    # Check if it generated native tool calls, code, or text. Native calls come
                    # first: a function-calling turn also carries the translated block in
                    # ``script``, and that block is internal — the UI shows the calls, never it.
                    native_calls = _native_tool_calls(subgraph_messages)
                    if native_calls:
                        calls_text = "\n".join(
                            f"{c.get('name')}({json.dumps(c.get('args') or {}, ensure_ascii=False, default=str)})"
                            for c in native_calls
                            if isinstance(c, dict)
                        )
                        output = {
                            "code": calls_text,
                            "execution_output": "",
                            "steps_summary": [],
                            "summary": "Tool calls issued, preparing to execute",
                            "variables": state_data.get("variables_storage", {}),
                            **_on_one_environment(
                                [
                                    (c.get("name"), {"args": c.get("args") or {}})
                                    for c in native_calls
                                    if isinstance(c, dict)
                                ],
                                self.run_configurable.get(ENVIRONMENT_TOOLS),
                            ),
                        }
                        return StreamEvent(name="CodeAgent", data=json.dumps(output))
                    elif "script" in state_data and state_data["script"] and state_data["script"].strip():
                        # Code generated - show as CodeAgent with JSON
                        logger.info(f"call_model generated script of length {len(state_data['script'])}")
                        output = {
                            "code": state_data["script"],
                            "execution_output": "",
                            "steps_summary": [],
                            "summary": "Code generated, preparing to execute",
                            "variables": state_data.get("variables_storage", {}),
                        }
                        return StreamEvent(name="CodeAgent", data=json.dumps(output))
                    else:
                        # Text/reasoning output - only when last chat turn is a non-empty assistant message
                        logger.info("call_model generated text response (no code)")
                        messages = subgraph_messages
                        if messages:
                            last_msg = messages[-1]
                            if hasattr(last_msg, 'content'):
                                content = last_msg.content
                            elif isinstance(last_msg, dict):
                                content = last_msg.get("content", "")
                            else:
                                content = str(last_msg)
                            # Only return if content is not empty
                            if content and content.strip():
                                return StreamEvent(name="CodeAgent_Reasoning", data=content)
                        # Skip empty events
                        logger.debug("Skipping empty call_model event")
                        return StreamEvent(name="", data="")

                # Handle the execute node: ``sandbox`` for CugaLite, ``execute_agent_tool`` for
                # the CugaSupervisor subgraph. Both append an "Execution output:\n..." message.
                elif node_name in ("sandbox", "execute_agent_tool"):
                    logger.info(f"Detected execute node '{node_name}' - formatting execution output")

                    # Extract execution output from THIS sandbox step only.
                    # Scanning older messages re-emits a stale Execution output:
                    # event when VERIFY blocked the current block.
                    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
                        sandbox_step_execution_output,
                    )

                    execution_output = sandbox_step_execution_output(subgraph_messages or [])

                    # Only return event if we have meaningful execution output
                    if execution_output and execution_output.strip():
                        output = {
                            "code": "",
                            "execution_output": execution_output,
                            "steps_summary": [],
                            "summary": "Code execution completed",
                            "variables": state_data.get("variables_storage", {}),
                        }
                        logger.info(
                            f"Returning sandbox output with execution_output length: {len(execution_output)}"
                        )
                        return StreamEvent(name="CodeAgent", data=json.dumps(output))
                    # Function-calling turn through the sandbox: the step appended one
                    # ToolMessage per native call instead of an "Execution output:" message.
                    results = _tool_results_of_step(subgraph_messages or [])
                    tool_output = "\n".join(f"{name}: {content}" for name, content in results)
                    if tool_output.strip():
                        output = {
                            "code": "",
                            "execution_output": tool_output,
                            "steps_summary": [],
                            "summary": "Tool calls completed",
                            "variables": state_data.get("variables_storage", {}),
                            **_on_one_environment(
                                [(name, {"said": content}) for name, content in results],
                                self.run_configurable.get(ENVIRONMENT_TOOLS),
                            ),
                        }
                        return StreamEvent(name="CodeAgent", data=json.dumps(output))
                    # Skip empty sandbox events
                    logger.debug("Skipping empty sandbox event")
                    return StreamEvent(name="", data="")

                # Default handling for other subgraph nodes
                logger.debug(f"Unhandled subgraph node: {node_name}")
                return StreamEvent(name=str(node_name), data="")

            # Root level node (namespace is empty tuple)
            logger.debug(f"Processing root level node: {node_name}")
            event = state_dict  # Use the state_dict as event for regular processing

        # Regular node handling (when event is a dict)
        first_key = list(event.keys())[0]
        logger.info("Current Node: {}".format(first_key))
        if first_key == "__interrupt__":
            return StreamEvent(name=str(first_key), data="")

        # Skip events with None state (routing commands without updates)
        if event[first_key] is None:
            logger.debug(f"Skipping event with None state for node: {first_key}")
            return StreamEvent(name=str(first_key), data="")

        # Handle subgraph events (CugaLiteSubgraph, CugaLiteCallback) that don't have full AgentState
        # These only have shared keys like chat_messages, final_answer, variables_storage
        event_data = event[first_key]
        is_subgraph_event = first_key in ["CugaLiteSubgraph", "CugaLiteCallback"]

        # Check if this looks like a subgraph event (missing required AgentState fields)
        if not is_subgraph_event and isinstance(event_data, dict):
            is_subgraph_event = "input" not in event_data or "url" not in event_data

        if is_subgraph_event:
            logger.debug(f"Detected subgraph event for node: {first_key}")
            # For subgraph events, extract final_answer or last chat message
            event_val = ""
            if isinstance(event_data, dict):
                # Check if this is any policy event (unified handling)
                metadata = event_data.get("cuga_lite_metadata", {})
                if metadata.get("policy_blocked") or metadata.get("policy_matched"):
                    policy_type = metadata.get("policy_type", "unknown")
                    policy_name = metadata.get("policy_name", "Unknown Policy")

                    logger.info(f"Detected policy event: {policy_name} (type: {policy_type})")

                    # Create a unified Policy event with all metadata as JSON
                    policy_event = {
                        "type": "policy",
                        "policy_type": policy_type,
                        "policy_name": policy_name,
                        "policy_blocked": metadata.get("policy_blocked", False),
                        "policy_matched": metadata.get("policy_matched", False),
                        "content": event_data.get("final_answer", ""),
                        "metadata": metadata,
                    }
                    return StreamEvent(name="Policy", data=json.dumps(policy_event))

                if event_data.get("final_answer"):
                    event_val = event_data["final_answer"]
                elif event_data.get("chat_messages"):
                    last_msg = event_data["chat_messages"][-1]
                    if hasattr(last_msg, 'content'):
                        event_val = last_msg.content
            # Display subgraph completions as CodeAgent for consistency
            return StreamEvent(name="CodeAgent", data=event_val or "")

        state_obj = AgentState(**event[first_key])
        messages = state_obj.messages
        if messages:
            event_val = messages[-1].content
        else:
            event_val = None
        if first_key == "BrowserPlannerAgent":
            event_val = json.dumps(state_obj.previous_steps[-1].model_dump())
        if first_key == "ActionAgent":
            event_val = json.dumps(messages[-1].tool_calls)
        if first_key == "CugaLite":
            first_key = "CodeAgent"
        logger.debug("Current Agent: {}".format(list(event.keys())))
        return StreamEvent(name=str(first_key), data=event_val or "")

    def get_stream(self, state, resume=None):
        both_none = state is None and resume is None

        callbacks = [TokenUsageTracker(self.tracker)]
        if settings.advanced_features.langfuse_tracing and self.langfuse_handler is not None:
            callbacks.insert(0, self.langfuse_handler)

        config = {
            "recursion_limit": 135,
            "callbacks": callbacks,
            "configurable": {
                "thread_id": self.checkpoint_thread_id,
                "logical_thread_id": self.thread_id,
                "workspace_thread_id": self.thread_id,
            },
        }

        if self.child_checkpoint_recorder is not None:
            config["configurable"]["child_checkpoint_recorder"] = self.child_checkpoint_recorder
        if self.agent_id:
            config["configurable"]["knowledge_agent_id"] = self.agent_id
        if self.knowledge_user_id:
            config["configurable"]["knowledge_user_id"] = self.knowledge_user_id
        if self.policy_system:
            config["configurable"]["policy_system"] = self.policy_system
        if self.enable_todos is not None:
            config["configurable"]["enable_todos"] = self.enable_todos
        if self.reflection_enabled is not None:
            config["configurable"]["reflection_enabled"] = self.reflection_enabled
        if self.shortlisting_tool_threshold is not None:
            config["configurable"]["shortlisting_tool_threshold"] = self.shortlisting_tool_threshold
        if self.cuga_lite_max_steps is not None:
            config["configurable"]["cuga_lite_max_steps"] = self.cuga_lite_max_steps
        if self.enable_filesystem_tools is not None:
            config["configurable"]["enable_filesystem_tools"] = self.enable_filesystem_tools
        if self.current_llm is not None:
            config["configurable"]["llm"] = self.current_llm
        if self.special_instructions:
            config["configurable"]["special_instructions"] = self.special_instructions
        if self.knowledge_context:
            if "agent_knowledge" in self.knowledge_context:
                config["configurable"]["agent_knowledge"] = self.knowledge_context["agent_knowledge"]
            if "session_knowledge" in self.knowledge_context:
                config["configurable"]["session_knowledge"] = self.knowledge_context["session_knowledge"]
        if self.upload_context:
            config["configurable"]["upload_context"] = self.upload_context
        for key, value in self.run_configurable.items():
            config["configurable"].setdefault(key, value)

        stream = self.graph.astream(
            state if state else Command(resume=resume.model_dump()) if not both_none else None,
            config=config,
            stream_mode="updates",
            subgraphs=True,
        )
        hooks = config["configurable"].get("cuga_hooks")
        if hooks:
            # The hooks get a run of their own, as the SDK gives one to invoke() and stream(): a tool then
            # reads the conversation of its own request, and not of one that is under way next to it.
            return hooks.run_stream(stream, self.checkpoint_thread_id)
        return stream

    def get_langfuse_trace_id(self) -> Optional[str]:
        """Get the current Langfuse trace ID if available."""
        if self.langfuse_handler and hasattr(self.langfuse_handler, 'last_trace_id'):
            return self.langfuse_handler.last_trace_id
        return None

    async def get_output(self, event):
        logger.debug(f"get_output called with event type: {type(event)}")

        snapshot = await self.graph.aget_state({"configurable": {"thread_id": self.checkpoint_thread_id}})
        state: AgentState = AgentState(**snapshot.values)
        msg: AIMessage = state.messages[-1] if len(state.messages) > 0 else None

        # Handle tuple format from subgraphs=True
        if isinstance(event, tuple):
            namespace, state_dict = event
            event_keys = list(state_dict.keys())
            logger.debug(f"Event is tuple - namespace: {namespace}, keys: {event_keys}")
        else:
            event_keys = list(event.keys())
            logger.debug(f"Event is dict - keys: {event_keys}")

        logger.info("Calling get output {}".format(",".join(event_keys)))

        # Print Langfuse trace ID if available
        trace_id = self.get_langfuse_trace_id()
        if trace_id:
            print(f"Langfuse Trace ID: {trace_id}")
            logger.info(f"Langfuse Trace ID: {trace_id}")
        if "__interrupt__" in event_keys:
            logger.debug("Detected __interrupt__ in event_keys")
            answer = ""
            if msg.tool_calls and len(msg.tool_calls) > 0:
                return AgentLoopAnswer(
                    end=False, interrupt=True, has_tools=True, answer=msg.content, tools=msg.tool_calls
                )
            else:
                return AgentLoopAnswer(end=True, interrupt=True, has_tools=False, answer=answer, tools=[])

        if "FinalAnswerAgent" in event_keys or "CodeAgent" in event_keys:
            logger.debug(
                f"Detected FinalAnswerAgent or CodeAgent in event_keys. final_answer: {state.final_answer[:100] if state.final_answer else 'None'}..."
            )
            # Check if this is a policy event by looking at cuga_lite_metadata (unified handling)
            answer = state.final_answer
            # Do not insert policies into appworld answer
            if (
                hasattr(state, 'cuga_lite_metadata')
                and state.cuga_lite_metadata
                and settings.advanced_features.benchmark != "appworld"
            ):
                metadata = state.cuga_lite_metadata
                if metadata.get('policy_blocked') or metadata.get('policy_matched'):
                    policy_type = metadata.get('policy_type', 'unknown')
                    policy_name = metadata.get('policy_name', 'Unknown Policy')
                    is_blocked = metadata.get('policy_blocked', False)

                    logger.info(
                        f"Wrapping final answer with policy metadata: {policy_name} (type: {policy_type})"
                    )

                    # Generate user-friendly markdown message based on policy type
                    if policy_type == "tool_approval" and metadata.get('approval_required'):
                        # Tool approval message
                        approval_msg = metadata.get(
                            'approval_message', 'This tool requires your approval before execution.'
                        )
                        tools_list = metadata.get('required_tools', [])
                        apps_list = metadata.get('required_apps', [])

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

                        code_preview = metadata.get('code_preview', [])
                        if code_preview:
                            content_lines.append("### Code Preview")
                            content_lines.append("")
                            content_lines.append("```python")
                            content_lines.extend(code_preview)
                            content_lines.append("```")
                            content_lines.append("")

                        content_lines.append("---")
                        content_lines.append("*Please review and approve to continue execution.*")
                        user_content = "\n".join(content_lines)

                    elif is_blocked:
                        # Blocked policy message
                        response_content = metadata.get(
                            'response_content',
                            state.final_answer or 'This action was blocked by a security policy.',
                        )
                        user_content = f"## 🛑 {policy_name}\n\n{response_content}"

                    elif policy_type == "playbook":
                        # Playbook message
                        playbook_content = metadata.get('playbook_content', state.final_answer)
                        if playbook_content and playbook_content != "No answer found":
                            user_content = f"## 📖 {policy_name}\n\n{playbook_content}"
                        else:
                            user_content = f"## 📖 {policy_name}\n\nFollowing the playbook to guide you through this process."

                    elif policy_type == "tool_guide":
                        # Tool guide message
                        user_content = f"## 🔧 {policy_name}\n\nTool descriptions have been enhanced with additional guidelines."

                    else:
                        # Generic policy message
                        user_content = state.final_answer or f"## 📋 {policy_name}\n\nPolicy is active."

                    # Create unified policy event
                    answer = {
                        "type": "policy",
                        "policy_type": policy_type,
                        "policy_name": policy_name,
                        "policy_blocked": is_blocked,
                        "policy_matched": metadata.get('policy_matched', False),
                        "content": user_content,
                        "metadata": metadata,
                    }
                    answer = json.dumps(answer)

            return AgentLoopAnswer(
                end=True,
                has_tools=False,
                answer=answer,
                tools=msg.tool_calls,
                sources=state.sources or [],
            )
        else:
            logger.debug(
                f"No terminal agent detected. Returning intermediate answer with msg.content: {msg.content[:100] if msg and msg.content else 'None'}..."
            )
            return AgentLoopAnswer(end=False, has_tools=True, answer=msg.content, tools=msg.tool_calls)

    async def run_stream(self, state: Optional[AgentState] = None, resume=None):
        from cuga.backend.agent_spawn import runtime as _spawn_runtime

        _SPAWN_TAG = "spawn"
        _GRAPH_TAG = "graph"
        _DONE_TAG = "done"

        unified_queue: asyncio.Queue = asyncio.Queue()
        agent_spawn_enabled = getattr(settings.agent_spawn, "enabled", False)
        cb_token = None

        def _on_spawn_event(name: str, data: dict) -> None:
            unified_queue.put_nowait((_SPAWN_TAG, name, data))

        if agent_spawn_enabled:
            cb_token = _spawn_runtime.set_event_callback(_on_spawn_event)

        async def _feed_graph():
            exc_to_raise = None
            try:
                async for graph_event in self.get_stream(state, resume):
                    await unified_queue.put((_GRAPH_TAG, graph_event))
            except Exception as exc:
                exc_to_raise = exc
            finally:
                await unified_queue.put((_DONE_TAG, exc_to_raise))

        graph_task = asyncio.create_task(_feed_graph())
        event = {}
        session_tagged = False

        try:
            while True:
                item = await unified_queue.get()
                tag = item[0]

                if tag == _DONE_TAG:
                    _, exc = item
                    if exc is not None:
                        raise exc
                    break

                if tag == _SPAWN_TAG:
                    _, sname, sdata = item
                    spawn_evt = _spawn_to_stream_event(sname, sdata)
                    if spawn_evt:
                        yield spawn_evt.format()
                    continue

                # _GRAPH_TAG
                _, graph_event = item
                event = graph_event

                if not session_tagged:
                    set_session_attribute(self.thread_id)
                    session_tagged = True

                event_msg = self.get_event_message(event)
                if not event_msg.name or (not event_msg.data and event_msg.name != "__interrupt__"):
                    logger.debug(
                        f"Skipping empty event: name='{event_msg.name}', data='{event_msg.data[:50] if event_msg.data else ''}'"
                    )
                    continue
                yield event_msg.format()

            # Wait for fire-and-forget async spawns so late SubAgent events still
            # reach this stream, then drain whatever is left (get_nowait, not empty()).
            # Residual tasks are cancelled so the stream can end cleanly.
            if agent_spawn_enabled:
                await _spawn_runtime.wait_pending_spawns(self.thread_id, timeout=5.0)

            while True:
                try:
                    item = unified_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item[0] == _SPAWN_TAG:
                    _, sname, sdata = item
                    spawn_evt = _spawn_to_stream_event(sname, sdata)
                    if spawn_evt:
                        yield spawn_evt.format()

            yield await self.get_output(event)
        finally:
            if cb_token is not None:
                _spawn_runtime.reset_event_callback(cb_token)
            if not graph_task.done():
                graph_task.cancel()
                try:
                    await graph_task
                except (asyncio.CancelledError, Exception):
                    pass

    def get_output_of_obj(self, dict):
        msg = ""
        for key, val in dict.items():
            if isinstance(val, list):
                list_items = '\n'.join([f'{i}. {va}' for i, va in enumerate(val)])
                msg += f"**{key}**: {list_items}\n\n"
            else:
                msg += f"**{key}**: {val}\n\n"
        return msg

    async def show_chat_even(self, event: StreamEvent):
        if self.env_pointer and self.env_pointer.chat:
            if event.name == "BrowserPlannerAgent":
                msg = "PlannerAgent:\n"
                p = NextAgentPlan(**json.loads(event.data))
                msg += self.get_output_of_obj(p.model_dump())
                await self.env_pointer.send_chat_message(
                    role="assistant",
                    content=msg,
                )
            if event.name == "ActionAgent":
                p = json.loads(event.data)
                await self.env_pointer.send_chat_message(
                    role="assistant", content="Actions:\n {}".format(format_tools(p))
                )
            if event.name == "QaAgent":
                p = QaAgentOutput(**json.loads(event.data))
                await self.env_pointer.send_chat_message(
                    role="assistant", content="{} - {}".format(p.name, p.answer)
                )

    async def run(self, state: Optional[AgentState] = None, resume=None):
        event_stream = self.get_stream(state, resume)
        event = {}
        session_tagged = False  # Track if we've set session.id yet

        async for event in event_stream:
            # Tag session.id on the first event (when spans are active)
            if not session_tagged:
                set_session_attribute(self.thread_id)
                session_tagged = True

            event_msg = self.get_event_message(event)
            await self.show_chat_even(event_msg)
            # logger.debug(f"current event: {event_msg.format()}")
        return await self.get_output(event)

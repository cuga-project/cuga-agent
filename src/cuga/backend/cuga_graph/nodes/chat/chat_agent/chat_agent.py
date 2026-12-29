import asyncio
import json
import os
from typing import Any, List, Literal, Optional

import aiohttp
from langchain.mcp import MCPAdapter
from fastmcp.client.transports import SSETransport
from langchain_core.messages import ToolCall, BaseMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.language_models import BaseChatModel
from cuga.backend.activity_tracker.tracker import ActivityTracker

from cuga.backend.cuga_graph.nodes.shared.base_agent import BaseAgent
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.combined import CombinedToolProvider
from cuga.backend.cuga_graph.state.agent_state import AgentState
from cuga.backend.cuga_graph.utils.context_management_utils import apply_context_summarization

from cuga.backend.llm.models import LLMManager
from cuga.backend.llm.utils.helpers import load_prompt_chat
from cuga.config import settings

from langchain_core.tools import tool, BaseTool
from loguru import logger

llm_manager = LLMManager()
tracker = ActivityTracker()


@tool
def execute_task(
    task: str,
    relevant_variables: List[str],
    task_type: Literal["api", "web", "hybrid"] = "api",
    api_task: str = "",
    web_task: str = "",
) -> str:
    """
    :param task: task to execute
    :param relevant_variables: relevant variables from history
    :param task_type: execution target: API tools, browser, or both
    :param api_task: API/tool portion when task_type is hybrid
    :param web_task: browser portion when task_type is hybrid
    :return:
    """
    logger.debug(f"called execute task {task}")
    return "success"


@tool
def run_new_flow(user_task: str) -> str:
    """
    :param user_task: user_task to execute
    :return:
    """
    logger.debug(f"called execute task {user_task}")
    return "success"


async def check_sse_availability(url: str, timeout: int = 5) -> bool:
    """
    Asynchronously check if the SSE endpoint is available by pinging it.

    Args:
        url: The SSE URL to check
        timeout: Request timeout in seconds

    Returns:
        bool: True if SSE endpoint is available, False otherwise
    """
    try:
        timeout_config = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=timeout_config) as session:
            async with session.get(url) as response:
                return response.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception):
        return False


class ChatAgent(BaseAgent):
    def __init__(
        self, prompt_template: ChatPromptTemplate = None, llm: BaseChatModel = None, tools: Any = None
    ):
        super().__init__()
        self.name = "ChatAgent"
        self.sse_url = f"http://localhost:{settings.server_ports.saved_flows}/sse"
        self.agent = None
        self.session = None
        self._connection = None
        self.tools: Optional[List[BaseTool]] = None
        self.base_tools: List[BaseTool] = []
        self.prompt_template = prompt_template
        self.use_regular_chat = None
        self.llm = llm
        self.chain = None
        self.sse_available = None
        self.agent = None
        self._is_setup = False
        self.tool_provider = CombinedToolProvider()

        # Context management metadata (extracted during setup)
        self.model = None
        self.model_name = None
        self.tools_for_context = None
        self.system_prompt_text = None

    async def setup(self):
        """Initialize the connection and agent"""
        # Clean up any existing connections first
        await self.cleanup()

        self.sse_available = await check_sse_availability(self.sse_url)
        self.use_regular_chat = os.getenv('USE_LEGACY_EXECUTION', 'false').lower() == 'true'

        if not self.sse_available:
            logger.info(
                f"SSE endpoint at {self.sse_url} is not available. Falling back to regular chat mode."
            )
            self.use_regular_chat = True

        if self.use_regular_chat:
            self.base_tools = [execute_task]

            # Store metadata for context management (used in context summarization)
            model = llm_manager.get_model(settings.agent.planner.model)
            self.model = model
            self.model_name = getattr(model, 'model_name', None)
            self.tools_for_context = [execute_task]

            # Extract system prompt text from the prompt template for context management
            try:
                prompt = load_prompt_chat("./prompts/pmt_chat.jinja2")
                if hasattr(prompt, 'messages'):
                    for msg_template in prompt.messages:
                        if hasattr(msg_template, 'prompt') and hasattr(msg_template.prompt, 'template'):
                            self.system_prompt_text = msg_template.prompt.template
                            break
            except Exception as e:
                logger.debug(f"Could not extract system prompt during setup: {e}")
                self.system_prompt_text = None

            logger.info("Using regular chat mode (legacy execution)")
        else:
            # Connect via SSE for MCP client mode
            additional_tool = [run_new_flow]
            if self.sse_available:
                try:
                    adapter = MCPAdapter(SSETransport(self.sse_url))
                    await adapter.__aenter__()
                    self._connection = adapter
                    # MCPAdapter may clone a supplied client. Its client is the
                    # actual owner of discovery, calls, and the held SSE session.
                    self.session = adapter.client
                    self.base_tools = await adapter.list_tools()
                    for remote_tool in self.base_tools:
                        # Keep the previous adapter's exception contract for
                        # direct execute_tool callers and LangGraph error handling.
                        remote_tool.handle_tool_error = False
                    self.base_tools.extend(additional_tool)
                    logger.debug("Loaded base tools, {}".format(len(self.base_tools)))
                    logger.info("MCP client mode initialized successfully")
                except asyncio.CancelledError:
                    await self.cleanup()
                    raise
                except Exception as e:
                    await self.cleanup()
                    logger.error(f"Failed to initialize MCP client: {e}")
                    # Fallback to tools-only mode
                    self.base_tools = additional_tool
                    logger.info("Initialized with basic tools only due to MCP connection failure")
            else:
                self.base_tools = additional_tool
                logger.debug("Loaded base tools, {}".format(len(self.base_tools)))
                logger.info("Initialized without MCP connection")

        self._is_setup = True

    @staticmethod
    def _dedupe_tools(tools: List[BaseTool]) -> List[BaseTool]:
        deduped: List[BaseTool] = []
        seen: set[str] = set()

        for base_tool in tools:
            tool_name = getattr(base_tool, "name", None)
            if not tool_name or tool_name in seen:
                continue
            seen.add(tool_name)
            deduped.append(base_tool)

        return deduped

    @staticmethod
    def should_auto_execute_tool(tool_name: Optional[str]) -> bool:
        return bool(tool_name and tool_name.startswith("knowledge_"))

    @staticmethod
    def requires_human_approval(tool_name: Optional[str]) -> bool:
        return bool(tool_name and not ChatAgent.should_auto_execute_tool(tool_name))

    @staticmethod
    def _load_knowledge_instructions(max_search_attempts: int | None = None) -> str:
        """Thin wrapper around the shared loader so the chat-agent and
        cuga_lite paths produce identical contract text given the same
        ``max_search_attempts`` — drift between them would mean the same
        user gets different prompts depending on which agent loop runs.
        """
        try:
            from cuga.backend.knowledge.awareness import load_knowledge_instructions

            return load_knowledge_instructions(max_search_attempts=max_search_attempts)
        except Exception as exc:
            logger.debug(f"Failed to load chat knowledge instructions: {exc}")
            return ""

    @staticmethod
    def _knowledge_enabled(app_state: Any) -> bool:
        engine = getattr(app_state, "knowledge_engine", None) if app_state else None
        config = getattr(engine, "_config", None) if engine else None
        return bool(config and getattr(config, "enabled", False))

    @staticmethod
    def _serialize_tool_result(result: Any) -> str:
        if isinstance(result, str):
            return result

        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            return str(result)

    async def _build_runtime_context(self, state: AgentState) -> tuple[List[BaseTool], dict[str, Any]]:
        apps = await self.tool_provider.get_apps()
        apps_list = "\n".join([f"- {app.name}: {app.description or 'No description'}" for app in apps])

        knowledge_tools: List[BaseTool] = []
        knowledge_block = ""
        knowledge_instructions = ""

        try:
            from cuga.backend.server.main import app as backend_app
            from cuga.backend.knowledge.awareness import assemble_system_prompt_section
            from cuga.backend.knowledge.client import KnowledgeClient

            app_state = getattr(backend_app.state, "app_state", None)
            engine = getattr(app_state, "knowledge_engine", None) if app_state else None
            agent_id = getattr(app_state, "agent_id", None) if app_state else None
            knowledge_config_hash = getattr(app_state, "knowledge_config_hash", None) if app_state else None

            if engine and self._knowledge_enabled(app_state):
                knowledge_client = KnowledgeClient(
                    engine,
                    default_agent_id=agent_id or "cuga-default",
                    agent_collection_hash=knowledge_config_hash,
                )
                knowledge_tools = knowledge_client.get_langchain_tools(thread_id=state.thread_id)

                # Single seam — the helper handles every step (collection
                # resolution, doc-list rendering, contract load,
                # composition, audit hash) and returns the ready-to-inject
                # block. Identical input → identical prompt_hash here and
                # in cuga_lite_graph, by construction.
                assembled = await assemble_system_prompt_section(
                    engine,
                    agent_id=agent_id or "cuga-default",
                    thread_id=state.thread_id,
                    base_instructions="",  # base prompt is layered by the Jinja template
                    agent_config_hash=knowledge_config_hash,
                )
                if assembled.has_knowledge:
                    # Split back into the two template slots the Jinja
                    # expects. ``assembled.text`` is "contract + doc_list"
                    # (no base) and the contract/doc-list characters are
                    # in the dataclass, so we don't need to re-parse.
                    # ``client_adaptation_text`` + ``client_adaptation_glossary``
                    # are picked up inside ``assemble_system_prompt_section``
                    # from the engine config; nothing to plumb here.
                    knowledge_block = assembled.text
                    knowledge_instructions = ""  # already inside ``text``
        except Exception as exc:
            logger.debug(f"Chat knowledge context unavailable: {exc}")

        # Filesystem tools — only when enable_filesystem_tools is on.
        # Any stale ``filesystem_*`` MCP tools from base_tools are always stripped.
        base_without_mcp_fs = [
            t for t in self.base_tools if not getattr(t, "name", "").startswith("filesystem_")
        ]
        _fs_on = getattr(settings.advanced_features, "enable_filesystem_tools", False)
        if _fs_on:
            from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import (
                create_filesystem_tools,
            )

            fs_tools = create_filesystem_tools(state.thread_id)
        else:
            fs_tools = []
        runtime_tools = self._dedupe_tools([*base_without_mcp_fs, *fs_tools, *knowledge_tools])
        tools_list = "\n".join(
            [f"- {tool.name}: {tool.description or 'No description'}" for tool in runtime_tools]
        )

        return runtime_tools, {
            "conversation": self.map_chat_messages(state.chat_agent_messages),
            "variables_history": state.variables_manager.get_variables_summary(last_n=10),
            "apps_list": apps_list or "No apps available",
            "tools_list": tools_list or "No tools available",
            "knowledge_block": knowledge_block,
            "knowledge_instructions": knowledge_instructions,
        }

    async def _build_bound_agent(self, state: AgentState):
        runtime_tools, prompt_inputs = await self._build_runtime_context(state)
        model = self.llm or llm_manager.get_model(settings.agent.planner.model)
        prompt_path = "./prompts/pmt_chat.jinja2" if self.use_regular_chat else "./prompts/pmt.jinja2"
        bound_agent = load_prompt_chat(prompt_path) | model.bind_tools(runtime_tools)
        self.tools = runtime_tools
        return bound_agent, prompt_inputs

    async def _is_session_valid(self) -> bool:
        """Check liveness through the public protocol, including MCP 2 sessions."""
        if self.session is None:
            return False
        try:
            return await asyncio.wait_for(self.session.ping(), timeout=5)
        except Exception:
            return False

    async def execute_tool(self, tool_call: ToolCall):
        """Execute a tool call with proper session validation"""
        if not self._is_setup:
            raise RuntimeError("Agent not setup. Call setup() first.")

        # Check if we need to reconnect for MCP tools
        if not self.use_regular_chat and not await self._is_session_valid():
            logger.warning("MCP session is invalid, attempting to reconnect...")
            try:
                await self.setup()
            except Exception as e:
                logger.error(f"Failed to reconnect MCP session: {e}")
                raise RuntimeError("Cannot execute tool: MCP session is closed and reconnection failed")

        # Find and execute the tool
        tool_name = tool_call.get("name")
        tool_args = tool_call.get("args", {})

        from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.user_interaction_pause import (
            UserInteractionPause,
        )
        from cuga.backend.hooks import HookBlocked, wrap_tools_with_hooks
        from cuga.backend.hooks.server import server_hooks

        async def run(tool: BaseTool):
            if server_hooks():
                (tool,) = wrap_tools_with_hooks([tool], server_hooks())
            try:
                return await tool.ainvoke(tool_args)
            except HookBlocked as blocked:
                return str(blocked)  # the model reads why the call did not run
            except UserInteractionPause:  # this mode has no pause
                return "Not run: it needs a yes of the user, who cannot be asked here."

        for tool_i in self.tools or self.base_tools or []:
            if tool_i.name == tool_name:
                try:
                    return await run(tool_i)
                except Exception as e:
                    logger.error(f"Error executing tool {tool_name}: {e}")
                    # If it's a connection error and we're using MCP, try to reconnect once
                    if not self.use_regular_chat and "ClosedResourceError" in str(type(e)):
                        logger.info("Attempting to reconnect due to closed resource error...")
                        await self.setup()
                        # Retry the tool execution with fresh session
                        for fresh_tool in self.tools or self.base_tools or []:
                            if fresh_tool.name == tool_name:
                                return await run(fresh_tool)
                    raise e

        logger.error(f"Tool {tool_name} not found in available tools")
        return None

    async def invoke(self, chat_messages: List[BaseMessage], state: AgentState):
        """Invoke the agent with a message"""
        if not self._is_setup:
            raise RuntimeError("Agent not setup. Call setup() first.")

        if self.use_regular_chat:
            # Use regular run method logic
            return await self._run_regular(chat_messages, state)
        else:
            # Validate session before invoking
            if not await self._is_session_valid():
                logger.warning("MCP session invalid during invoke, reconnecting...")
                await self.setup()

            try:
                state.chat_agent_messages = chat_messages
                agent, prompt_inputs = await self._build_bound_agent(state)
                return await agent.ainvoke(prompt_inputs)
            except Exception as e:
                if "ClosedResourceError" in str(type(e)):
                    logger.warning("Connection closed during invoke, attempting reconnect...")
                    await self.setup()
                    state.chat_agent_messages = chat_messages
                    agent, prompt_inputs = await self._build_bound_agent(state)
                    return await agent.ainvoke(prompt_inputs)
                raise e

    def map_chat_messages(self, chat_messages: List[BaseMessage]):
        """
        Process chat messages and return tuples of (role, content).
        Handles HumanMessage, AIMessage, and ToolMessage types properly.
        """
        result = []

        for msg in chat_messages:
            # Determine the role
            if msg.type == "human":
                role = 'human'
            elif msg.type == "ai":
                role = 'ai'
            elif msg.type == "tool":
                role = 'tool'
            else:
                logger.debug(f"Unknown message type: {msg}")
                role = 'unknown'

            # Extract content based on message type and available attributes
            content = ""

            if hasattr(msg, 'content') and msg.content:
                content = msg.content
            elif hasattr(msg, 'tool_calls') and msg.tool_calls:
                # Handle tool calls - could be a list of tool call objects
                if isinstance(msg.tool_calls, list):
                    content = [call for call in msg.tool_calls]
                else:
                    content = msg.tool_calls
            elif isinstance(msg, ToolMessage):
                # For ToolMessage, might have different attribute names
                if hasattr(msg, 'content') and msg.content:
                    content = msg.content
                elif hasattr(msg, 'result'):
                    content = msg.result

            result.append((role, content))

        logger.debug(f"Mapped chat messages: {result}")
        return result

    async def _run_regular(self, chat_messages: List[BaseMessage], state: AgentState) -> BaseMessage:
        """Regular run method implementation with context summarization"""
        # Apply context summarization using metadata extracted during setup
        logger.info(
            f"ChatAgent: Applying context summarization with model_name={self.model_name}, "
            f"tools={len(self.tools_for_context) if self.tools_for_context else 0}, "
            f"system_prompt={len(self.system_prompt_text) if self.system_prompt_text else 0} chars"
        )

        effective_chat_messages = await apply_context_summarization(
            chat_messages,
            self.model,
            system_prompt=self.system_prompt_text,
            tools=self.tools_for_context,
            tracker=tracker,
            variables_storage=state.variables_storage,
            variable_counter_state=state.variable_counter_state,
            variable_creation_order=state.variable_creation_order,
        )

        logger.info("ChatAgent: Context summarization completed successfully")

        # Use the _build_bound_agent pattern with summarized messages
        state.chat_agent_messages = effective_chat_messages
        chain, prompt_inputs = await self._build_bound_agent(state)
        return await chain.ainvoke(prompt_inputs)

    async def _run_mcp_client(self, chat_messages: List[BaseMessage], state: AgentState):
        """MCP client run method implementation"""
        return await self.invoke(chat_messages, state)

    async def run(self, chat_messages: List[BaseMessage], state: AgentState) -> BaseMessage:
        """Public run method that delegates based on environment variable"""
        if not self._is_setup:
            await self.setup()

        if self.use_regular_chat:
            return await self._run_regular(chat_messages, state)
        else:
            return await self._run_mcp_client(chat_messages, state)

    async def cleanup(self):
        """Cleanup connections"""
        logger.debug("Cleaning up ChatAgent connections...")

        try:
            if not self.use_regular_chat:
                # Only cleanup MCP client connections
                # The adapter owns this client; exit it exactly once below.
                self.session = None

                if self._connection:
                    try:
                        await self._connection.__aexit__(None, None, None)
                    except Exception as e:
                        logger.debug(f"Error during connection cleanup: {e}")
                    finally:
                        self._connection = None

            # Reset state
            self.tools = None
            self.base_tools = []
            self.agent = None
            self._is_setup = False
            logger.debug("ChatAgent cleanup completed")

        except Exception as e:
            logger.error(f"Error during cleanup: {e}")
            # Force reset even if cleanup fails
            self.session = None
            self._connection = None
            self.tools = None
            self.base_tools = []
            self.agent = None
            self._is_setup = False

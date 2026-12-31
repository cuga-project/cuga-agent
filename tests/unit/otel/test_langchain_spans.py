"""Spans of graph steps, model calls and LangChain tools, on a small real LangGraph graph.

These tests also guard against a LangGraph upgrade: the handler finds a step by its ``langgraph_node`` metadata
and its ``graph:step:`` tag.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

GRAPH = """
import operator
from typing import Annotated, Any, TypedDict
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from cuga.backend.observability.otel.langchain_handler import CugaTracingHandler, active_handler

active_handler.set(CugaTracingHandler())
USAGE = {
    "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
    "input_token_details": {"cache_read": 4, "cache_creation": 0}, "output_token_details": {"reasoning": 3},
}

class Model(BaseChatModel):
    model: str = "model-1"
    error: Any = None

    @property
    def _llm_type(self):
        return "fake"

    @property
    def _identifying_params(self):
        return {"temperature": 0.5}

    def _get_ls_params(self, stop=None, **kwargs):
        return {"ls_provider": "azure", "ls_model_name": self.model, "ls_model_type": "chat"}

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.error:
            raise self.error
        details = {"model_name": "model-1-2026", "finish_reason": "stop", "id": "answer-1"}
        answer = AIMessage("TEXT-ANSWER api_key='SECRET'", response_metadata=details, usage_metadata=USAGE)
        return ChatResult(generations=[ChatGeneration(message=answer)])

class StreamingModel(Model):
    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        for part in ("a", "b"):
            yield ChatGenerationChunk(message=AIMessageChunk(part))

class State(TypedDict):
    log: Annotated[list, operator.add]

def graph(edges=None, checkpointer=None, **nodes):
    built = StateGraph(State)
    for name, node in nodes.items():
        built.add_node(name, node)
    names = [START, *nodes, END]
    for edge in edges if edges is not None else zip(names, names[1:]):
        built.add_edge(*edge)
    return built.compile(checkpointer=checkpointer)

async def turn(graph, config=None):
    with hooks.agent_run("cuga.invoke", "x", "t"):
        return await graph.ainvoke({"log": []}, config)

def run(graph, config=None):
    return asyncio.run(turn(graph, config))
"""


@pytest.fixture
def run_graph(run_traced):
    return lambda code, **options: run_traced(GRAPH + code, **options)


def test_steps_model_calls_and_tools_nest(run_graph):
    run_graph(
        """
async def lookup(q):
    with host.start_as_current_span("in lookup"):
        return "r"
tool = StructuredTool.from_function(coroutine=lookup, name="lookup", description="d")

async def think(state):
    await Model().ainvoke([HumanMessage("x")])
    await tool.ainvoke({"q": 1})
    with host.start_as_current_span("in think"):
        return {"log": ["t"]}

def sync_step(state):
    Model().invoke("x")
    with host.start_as_current_span("in sync_step"):
        return {}

async def main():
    with host.start_as_current_span("caller") as caller:
        await turn(graph(CugaLiteSubgraph=graph(prepare=think, call_model=think), FinalAnswerAgent=sync_step))
        with host.start_as_current_span("in main"):
            pass

asyncio.run(main())
loop, prepare, final = "cuga.node CugaLite", "prepare_context", "prepare_final_answer"
found = tree()
assert sorted(found.pop("chat model-1")) == [loop, prepare, final], found
assert sorted(found.pop("execute_tool lookup")) == [loop, prepare], found  # call_model has no span
assert found == {
    "invoke_agent CugaAgent": "caller",
    loop: "invoke_agent CugaAgent", prepare: loop, final: "invoke_agent CugaAgent",
    "in lookup": ["execute_tool lookup"] * 2,
    "in sync_step": final,
    # LangChain gives the handler no way to restore the context after the end of a step or a tool. CUGA's own
    # spans look past an ended one ("final" above). A span of others gets it as parent, until agent_run ends.
    "in think": ["execute_tool lookup"] * 2,
    "in main": "caller",
    "caller": None,
}, found
for name, node in ((loop, "CugaLiteSubgraph"), (prepare, "prepare"), (final, "FinalAnswerAgent")):
    step = one(name)
    operation = None if name == loop else name
    assert step.attributes["cuga.node.name"] == node and step.kind.name == "INTERNAL"
    assert step.attributes.get("gen_ai.operation.name") == operation, name
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
"""
    )


def test_parallel_steps_have_their_own_children(run_graph):
    run_graph(
        """
def node(name):
    async def step(state):
        await asyncio.sleep(0.01)
        await Model(model=name).ainvoke("x")
        return {}
    return step

steps = {"prepare": "prepare_context", "EntryRouter": "route", "CugaLiteSubgraph": "cuga.node CugaLite"}
edges = [(START, n) for n in steps] + [([*steps], "BrowserPlannerAgent"), ("BrowserPlannerAgent", END)]
steps["BrowserPlannerAgent"] = "plan CugaAgent"
run(graph(edges, **{n: node(n) for n in steps}))
assert tree() == {
    "invoke_agent CugaAgent": None,
    **{name: "invoke_agent CugaAgent" for name in steps.values()},
    **{f"chat {node}": name for node, name in steps.items()},
}, tree()
"""
    )


def test_only_the_listed_steps_of_the_agents_own_graph(run_graph):
    run_graph(
        """
from cuga.config import settings

async def step(state):
    return {}

HIDDEN = (
    "call_model", "sandbox", "execute_agent_tool", "CugaLite", "CugaLiteCallback", "CugaBrowser", "CugaBrowserCallback",
    "CugaSupervisorCallback", "SDKCallbackNode", "WaitForResponse", "InterruptToolNode", "ActionAgent", "QaAgent",
    "ChatAgent",
)
run(graph(**{name: step for name in HIDDEN}))
assert set(tree()) == {"invoke_agent CugaAgent"}, tree()

memory.clear()
settings.features.chat = True  # then ChatAgent decides whether to answer
run(graph(ChatAgent=step))
assert tree() == {"route": "invoke_agent CugaAgent", "invoke_agent CugaAgent": None}, tree()

# The three ways into the loop of a supervisor.
for name in ("SupervisorSubgraph", "CugaSupervisorSubgraph", "CugaSupervisor"):
    memory.clear()
    run(graph(**{name: step}))
    assert one("cuga.node CugaSupervisor").attributes["cuga.node.name"] == name

# A graph of the application inside a tool can have the same names.
memory.clear()
async def other():
    "Other."
    return await graph(prepare=think).ainvoke({"log": []})
async def think(state):
    await Model().ainvoke("x")
    return {}
async def calls(state):
    await StructuredTool.from_function(coroutine=other, name="other").ainvoke({})
    return {}
run(graph(prepare=calls))
assert tree() == {
    "invoke_agent CugaAgent": None, "prepare_context": "invoke_agent CugaAgent", "execute_tool other": "prepare_context",
    "chat model-1": "execute_tool other",
}, tree()
"""
    )


def test_control_flow_of_the_graph_is_not_an_error(run_graph):
    run_graph(
        """
async def leave(state):
    return Command(goto="EntryRouter", graph=Command.PARENT)

async def ask(state):
    interrupt("question")

async def fail(state):
    raise ValueError("SECRET")

built = StateGraph(State)
built.add_node("CugaLiteSubgraph", graph(prepare=leave), destinations=("EntryRouter",))
built.add_node("EntryRouter", ask)
built.add_edge(START, "CugaLiteSubgraph")
built = built.compile(checkpointer=MemorySaver())
config = {"configurable": {"thread_id": "t"}}
run(built, config)
assert set(tree()) == {"invoke_agent CugaAgent", "cuga.node CugaLite", "prepare_context", "route"}, tree()
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
assert not [e for s in recorded() for e in s.events]
memory.clear()

try:
    run(graph(prepare=fail))
except ValueError:
    pass
failed = one("prepare_context")
assert failed.status.status_code.name == "ERROR" and failed.attributes["error.type"] == "ValueError"
assert "SECRET" not in text()
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_a_model_call(run_graph, capture):
    run_graph(
        f"capture = {capture}"
        + """
call = {"id": "1", "name": "lookup", "args": {"password": "SECRET", "q": "TEXT-ARGUMENT"}, "type": "tool_call"}
messages = [
    SystemMessage("TEXT-SYSTEM"),
    HumanMessage([{"type": "text", "text": "TEXT-QUESTION"}, {"type": "image_url", "image_url": "data:SECRET"}]),
    AIMessage("", tool_calls=[call]),
    ToolMessage("TEXT-RESULT", tool_call_id="1"),
]
Model().invoke(messages, tools=[{"name": "TEXT-TOOL"}], max_tokens=7)
chat = one("chat model-1")
content = {k: v for k, v in chat.attributes.items() if "messages" in k or "instructions" in k or "definitions" in k}
rest = {k: v for k, v in chat.attributes.items() if k not in content}
assert rest == {
    "gen_ai.operation.name": "chat", "gen_ai.provider.name": "azure.ai.openai",
    "gen_ai.request.model": "model-1", "gen_ai.request.temperature": 0.5, "gen_ai.request.max_tokens": 7,
    "cuga.tools.bound_count": 1,
    "gen_ai.response.id": "answer-1", "gen_ai.response.model": "model-1-2026",
    "gen_ai.response.finish_reasons": ("stop",),
    "gen_ai.usage.input_tokens": 10, "gen_ai.usage.output_tokens": 5,
    "gen_ai.usage.cache_read.input_tokens": 4, "gen_ai.usage.reasoning.output_tokens": 3,
}, rest
assert chat.kind.name == "CLIENT"
assert "SECRET" not in text()
if not capture:
    assert not content and "TEXT" not in text()
else:
    plain = json.loads(chat.to_json())["attributes"]
    assert plain["gen_ai.system_instructions"] == [{"type": "text", "content": "TEXT-SYSTEM"}]
    assert plain["gen_ai.input.messages"] == [
        {"role": "user", "parts": [{"type": "text", "content": "TEXT-QUESTION"}, {"type": "image_url"}]},
        {"role": "assistant", "parts": [
            {"type": "tool_call", "id": "1", "name": "lookup",
             "arguments": {"password": "***", "q": "TEXT-ARGUMENT"}},
        ]},
        {"role": "tool", "parts": [{"type": "tool_call_response", "id": "1", "response": "TEXT-RESULT"}]},
    ]
    assert plain["gen_ai.output.messages"] == [
        {"role": "assistant", "finish_reason": "stop",
         "parts": [{"type": "text", "content": "TEXT-ANSWER api_key='***'"}]},
    ]
    assert plain["gen_ai.tool.definitions"] == [{"name": "TEXT-TOOL"}]

for name, value in (("operation.input_tokens", 10), ("operation.output_tokens", 5)):
    (point,) = points("gen_ai.client.inference." + name)
    assert point.sum == value and point.attributes["gen_ai.response.model"] == "model-1-2026"
(duration,) = points("gen_ai.client.inference.duration")
assert duration.count == 1 and duration.attributes["gen_ai.provider.name"] == "azure.ai.openai"
""",
        capture=capture,
    )


def test_streamed_failed_and_cancelled_model_calls(run_graph):
    run_graph(
        """
for _ in StreamingModel(model="s").stream("x"):
    pass
streamed = one("chat s").attributes
assert streamed["gen_ai.request.stream"] is True and streamed["gen_ai.response.time_to_first_chunk"] >= 0

try:
    Model(model="f", error=ConnectionError("SECRET")).invoke("x")
except ConnectionError:
    pass
failed = one("chat f")
assert failed.status.status_code.name == "ERROR" and failed.attributes["error.type"] == "ConnectionError"
assert "SECRET" not in text()

class Slow(Model):
    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(60)

async def step(state):
    await Slow(model="c").ainvoke("x")

async def main():
    task = asyncio.create_task(turn(graph(prepare=step)))
    await asyncio.sleep(0.3)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

asyncio.run(main())
step, chat = one("prepare_context"), one("chat c")
assert step.attributes["cuga.outcome"] == "cancelled" and step.status.status_code.name == "UNSET"
assert chat.attributes["cuga.outcome"] == "unknown"
"""
    )


def test_the_response_of_a_streamed_model_call(run_graph):
    run_graph(
        """
import httpx
from langchain_openai import ChatOpenAI

def response(name):
    names = ("id", "model", "finish_reasons")
    found = [one(f"chat {name}").attributes.get("gen_ai.response." + n) for n in names]
    memory.clear()
    return found

class Streams(Model):
    streaming: bool = False
    ids: tuple = ()

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        details = {"finish_reason": "stop", "model_name": "model-1-2026"}
        for id_, info in zip(self.ids, (None, details)):
            yield ChatGenerationChunk(message=AIMessageChunk("a", id=id_), generation_info=info)

async def read(model, question):
    return [part async for part in model.astream(question)]

# Some libraries give the ID of the provider only as that of the message. LangChain invents one if there is none.
for ids, expected in ((("answer-2", "answer-2"), "answer-2"), ((None, None), None), (("run-1", "run-1"), None)):
    model = Streams(model="s", ids=ids, streaming=True)
    for call in (model.invoke, lambda x: list(model.stream(x)), lambda x: asyncio.run(read(model, x))):
        call("x")
        found = response("s")
        assert found == [expected, "model-1-2026", ("stop",)], (ids, found)

# The real OpenAI client, without a network. It drops the ID of a streamed chat completion: then there is none.
def chunk(delta, reason=None):
    choice = {"index": 0, "delta": delta, "finish_reason": reason}
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "model-1-2026", "choices": [choice]}
chunks = [chunk({"role": "assistant", "content": "a"}), chunk({}, "length")]
body = "".join(f"data: {json.dumps(c)}\\n\\n" for c in chunks) + "data: [DONE]\\n\\n"
answers = httpx.MockTransport(lambda _: httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}))
ChatOpenAI(model="m", streaming=True, http_client=httpx.Client(transport=answers)).invoke("x")
assert response("m") == [None, "model-1-2026", ("length",)]

# Without streaming, the client passes the ID on.
choice = {"index": 0, "message": {"role": "assistant", "content": "a"}, "finish_reason": "stop"}
whole = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "model-1-2026", "choices": [choice]}
answers = httpx.MockTransport(lambda _: httpx.Response(200, json=whole))
ChatOpenAI(model="m", http_client=httpx.Client(transport=answers)).invoke("x")
assert response("m") == ["chatcmpl-1", "model-1-2026", ("stop",)]
"""
    )


def test_a_model_call_whose_end_nobody_reports(run_graph):
    run_graph(
        """
class Slow(Model):
    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(60)

late = []
class Background(Model):
    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(0.3)
        return self._generate(None)

async def step(state):
    try:
        await asyncio.wait_for(Slow(model="timeout").ainvoke("x"), 0.05)
    except TimeoutError:
        pass
    late.append(asyncio.create_task(Background(model="background").ainvoke("x")))
    await asyncio.sleep(0.1)
    return {}

async def main():
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await graph(step=step).ainvoke({"log": []})
    (answer,) = await asyncio.gather(*late)
    assert "TEXT-ANSWER" in answer.content

asyncio.run(main())
for name in ("chat timeout", "chat background"):
    attributes = one(name).attributes
    assert attributes["cuga.outcome"] == "unknown", name
    assert "gen_ai.usage.output_tokens" not in attributes
assert not points("gen_ai.client.inference.duration") and not points("gen_ai.client.inference.operation.output_tokens")
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
"""
    )


def test_everything_in_a_tool_whose_end_nobody_reports_ends(run_graph):
    # LangChain reports no end for a tool that is cancelled, and none for the model call inside it.
    run_graph(
        """
class Slow(Model):
    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(60)
async def asks():
    "Ask."
    return await Slow(model="inner").ainvoke("x")

async def step(state):
    try:
        await asyncio.wait_for(StructuredTool.from_function(coroutine=asks, name="asks").ainvoke({}), 0.1)
    except TimeoutError:
        pass
    return {}

async def main():
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await graph(step=step).ainvoke({"log": []})

asyncio.run(main())
assert tree()["chat inner"] == "execute_tool asks"
for name in ("chat inner", "execute_tool asks"):
    assert one(name).attributes["cuga.outcome"] == "unknown", name
"""
    )


def test_a_tool_of_cuga_that_langchain_also_reports_is_one_span(run_graph):
    run_graph(
        """
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import counted_tool_call

async def lookup(q):
    if q == "again":
        return "r"
    return await tool.ainvoke({"q": "again"})
tool = StructuredTool.from_function(coroutine=lookup, name="lookup", description="d")

async def by_cuga(q):  # as ActivityTracker.invoke_tool calls a provider's tool
    return await tool.ainvoke({"q": q})

asyncio.run(counted_tool_call(by_cuga, "lookup")(q="again"))
assert tree() == {"execute_tool lookup": None}, tree()

# A second call inside it, or a tool with another name, is a call of its own.
memory.clear()
asyncio.run(counted_tool_call(by_cuga, "lookup")(q="x"))
assert tree() == {"execute_tool lookup": ["execute_tool lookup", None]}, tree()
memory.clear()
asyncio.run(counted_tool_call(by_cuga, "other")(q="again"))
assert tree() == {"execute_tool lookup": "execute_tool other", "execute_tool other": None}, tree()

# Agent hooks put the tool in another one with the same name. Nobody else records this call.
from cuga.backend.hooks import AgentHooks, HookRegistry, wrap_tools_with_hooks
(hooked,) = wrap_tools_with_hooks([tool], HookRegistry([AgentHooks()]))
memory.clear()
asyncio.run(hooked.ainvoke({"q": "again"}))
assert tree() == {"execute_tool lookup": None}, tree()
memory.clear()
asyncio.run(hooked.ainvoke({"q": "x"}))
assert tree() == {"execute_tool lookup": ["execute_tool lookup", None]}, tree()
"""
    )


def test_the_thread_of_a_sync_tool_keeps_the_handler(run_graph):
    run_graph(
        """
from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import make_tool_awaitable
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import counted_tool_call

def summarize():
    return Model().invoke("x").content

asyncio.run(counted_tool_call(make_tool_awaitable(summarize), "summarize")())
assert tree() == {"chat model-1": "execute_tool summarize", "execute_tool summarize": None}, tree()
"""
    )


def test_model_calls_outside_a_run_of_cuga_are_not_recorded(run_graph):
    run_graph(
        """
active_handler.set(None)
Model().invoke("x")
assert not recorded()
"""
    )


def test_the_provider_and_the_address(run_graph):
    run_graph(
        """
from cuga.backend.observability.otel.langchain_handler import _request_attributes

def attributes(provider, **settings):
    return _request_attributes({"kwargs": settings}, {"ls_provider": provider}, {})

found = attributes("openai", openai_api_base="https://user:SECRET@openrouter.ai/api/v1")
assert found["gen_ai.provider.name"] == "openrouter"
assert found["server.address"] == "openrouter.ai" and found["server.port"] == 443
assert "SECRET" not in str(found)
found = attributes("ibm", url="http://host:8080/x")
assert found["gen_ai.provider.name"] == "ibm.watsonx.ai" and found["server.port"] == 8080
assert "server.address" not in attributes("openai") | attributes("openai", openai_api_base="http://[bad")
"""
    )


def test_the_models_that_cuga_creates(run_graph):
    run_graph(
        """
import os, socket
import langchain_ibm
from cuga.backend.llm.models import LLMManager

def no_network(*args, **kwargs):
    raise AssertionError("a request")
socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = no_network
for name in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "GROQ_BASE_URL", "GROQ_API_BASE", "WATSONX_URL"):
    os.environ.pop(name, None)  # from the shell of the developer

class Watsonx(Model):  # the real one logs in when it is created
    def _get_ls_params(self, **kwargs):
        return {"ls_provider": "ibm", "ls_model_type": "chat"}
langchain_ibm.ChatWatsonx = Watsonx

def seen(platform, env=(), **settings):
    memory.clear()
    added = {"MINIMAX_API_KEY": "SECRET", "OPENROUTER_API_KEY": "SECRET", "GROQ_API_KEY": "SECRET", "WATSONX_PROJECT_ID": "p"}
    added.update(env)
    os.environ.update(added)
    try:
        model = LLMManager()._create_llm_instance({"platform": platform, "model_name": "m", "max_tokens": 9, **settings})
        type(model)._generate = lambda *args, **kwargs: ChatResult(generations=[ChatGeneration(message=AIMessage("x"))])
        with hooks.agent_run("cuga.invoke", "x", "t"):
            model.invoke("x")
    finally:
        for name in added:
            del os.environ[name]
    (chat,) = [s.attributes for s in recorded() if s.name.startswith("chat")]
    assert "SECRET" not in text()
    return tuple(chat.get(name) for name in ("gen_ai.provider.name", "server.address", "server.port"))

own = "https://user:SECRET@gateway.test:8443/v1"
for expected, platform, options in (
    (("openai", "api.openai.com", 443), "openai", {}),
    (("openai", "gateway.test", 8443), "openai", {"url": own}),
    (("openai", "gateway.test", 8443), "openai", {"env": {"OPENAI_BASE_URL": own}}),
    (("groq", "api.groq.com", 443), "groq", {}),
    (("minimax", "api.minimax.io", 443), "minimax", {}),
    (("openrouter", "openrouter.ai", 443), "openrouter", {}),
    (("litellm", None, None), "litellm", {}),
    (("ibm.watsonx.ai", "gateway.test", 8443), "watsonx", {"url": own, "env": {"WATSONX_URL": "https://other.test"}}),
    (("ibm.watsonx.ai", "other.test", 443), "watsonx", {"env": {"WATSONX_URL": "https://other.test"}}),
):
    assert (found := seen(platform, **options)) == expected, (platform, options, found)
""",
    )

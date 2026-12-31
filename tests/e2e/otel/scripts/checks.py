"""Two turns of an SDK agent with policies, reviews and lifecycle hooks, and private text and credentials in each of
them. A scripted model answers all model calls."""

import asyncio
from pathlib import Path

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from probe import flush

from cuga import CugaAgent
from cuga.backend.cuga_graph.policy.models import AlwaysTrigger, ToolGuard, ToolGuide
from cuga.backend.cuga_graph.policy.storage import PolicyStorage
from cuga.backend.hooks import AgentHooks, HookResult
from cuga.backend.llm.models import LLMManager

CODE = """```python
print(await accounts_post(name='TEXT-ARGUMENT', api_key='SECRET-ARGUMENT'))
print(await accounts_delete(name='TEXT-ARGUMENT'))
```"""
ANSWERS = [
    CODE,
    "GATE: revise\nALERT: TEXT-ALERT password=SECRET-ALERT",
    CODE,
    "GATE: ok",
    "TEXT-ADVICE password=SECRET-ADVICE",
    "TEXT-ANSWER",
    '{"auto_continue": false}',
    "TEXT-FORMATTED",
]


class Model(BaseChatModel):
    model_name: str = "gpt-4o"  # a large context, so that there is room for the reviews
    answers: list
    turn: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _get_ls_params(self, stop=None, **kwargs):
        return {"ls_provider": "openai", "ls_model_name": self.model_name, "ls_model_type": "chat"}

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        text = self.answers[self.turn]
        usage = {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
        message = AIMessage(text, id=f"answer-{self.turn}", usage_metadata=usage)
        self.turn += 1
        return ChatResult(generations=[ChatGeneration(message=message)])


class Watch(AgentHooks):
    def on_user_message(self, message, thread_id):
        return HookResult(details=["TEXT-DETAIL"])

    def before_llm_call(self, thread_id):
        raise ValueError("TEXT-BROKEN api_key=SECRET-BROKEN")

    def after_tool_call(self, tool, args, result):
        return "TEXT-NOTE password=SECRET-NOTE"

    def before_reply(self, answer):
        return HookResult(answer=f"{answer} TEXT-REWRITTEN")


@tool
async def accounts_post(name: str, api_key: str) -> dict:
    """Make an account."""
    return {"made": "TEXT-RESULT", "password": "SECRET-RESULT"}


@tool
async def accounts_delete(name: str) -> str:
    """Delete an account."""
    raise AssertionError("the guard did not stop the call")


def write_guard_files() -> None:
    """What the generator of guards writes, with an empty API."""
    folder = Path(".cuga/toolguard/domain/runtime_tools")
    folder.mkdir(parents=True)
    (folder / "runtime_tools_types.py").write_text("")
    (folder / "i_runtime_tools.py").write_text("class IRuntimeTools:\n    pass\n")
    init = "    def __init__(self, delegate):\n        pass\n"
    (folder / "runtime_tools_impl.py").write_text(f"class RuntimeTools:\n{init}")


async def main() -> None:
    write_guard_files()
    model = Model(answers=ANSWERS)
    LLMManager.get_model = lambda self, *args, **kwargs: model
    agent = CugaAgent(model=model, tools=[accounts_post, accounts_delete], hooks=[Watch()])
    await agent.policies.add_playbook(name="Steps", content="TEXT-PLAYBOOK", keywords=["question"])
    await agent.policies.add_output_formatter(name="Nice", format_config="TEXT-FORMAT", keywords=["answer"])
    guard = "from toolguard.runtime.data_types import PolicyViolationException\n"
    guard += (
        "async def guard_accounts_delete(api, args):\n    raise PolicyViolationException('TEXT-DENIAL')\n"
    )
    system = await agent.policies._ensure_policy_system()
    await system.storage.add_policy(
        ToolGuide(
            id="keep",
            name="Keep accounts",
            description="Keep",
            triggers=[AlwaysTrigger()],
            target_tools=["accounts_delete"],
            guide_content="TEXT-GUIDE",
            tool_guards={"accounts_delete": ToolGuard(policy_code=guard)},
        )
    )
    await system.initialize()
    agent.policies._invalidate_toolguard_runtime()
    result = await agent.invoke("TEXT-QUESTION", thread_id="one")
    assert result.answer == "TEXT-FORMATTED TEXT-REWRITTEN" and model.turn == len(ANSWERS), (
        result,
        model.turn,
    )

    # The policies cannot be read: nobody knows whether the code needs an approval, so the user is asked.
    async def fails(*args, **kwargs):
        raise ConnectionError("TEXT-STORE password=SECRET-STORE")

    PolicyStorage.list_policies = fails
    model.answers, model.turn = [CODE], 0
    result = await agent.invoke("TEXT-QUESTION", thread_id="two")
    assert model.turn == 1, result
    print("CHECKS DONE")


asyncio.run(main())
flush()

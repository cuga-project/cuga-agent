"""Checks, reviews and hooks that are cancelled, or that belong to agents that run at the same time."""

from __future__ import annotations

import pytest

from .test_agent_spans import SDK

pytestmark = pytest.mark.unit

FLAGS = "DYNACONF_ADVANCED_FEATURES__"
ENV = {
    "DYNACONF_POLICY__ENABLED": "true",
    "DYNACONF_EVOLVE__ENABLED": "false",
    "CUGA_DBS_DIR": ".",
    f"{FLAGS}REFLECTION_ENABLED": "true",
    f"{FLAGS}PRE_EXECUTE_VERIFY_ENABLED": "true",
}

STEPS = """
from cuga.backend.hooks import AgentHooks, HookResult
from cuga.backend.llm.models import LLMManager

class Waits(Model):
    # The model call with the number ``waits_at`` never answers.
    waits_at: int
    model_name: str = "gpt-4o"

    async def _agenerate(self, *args, **kwargs):
        if (self.turn if self.turn is not None else -1) + 1 == self.waits_at:
            waiting.set()
            await asyncio.sleep(60)
        return self._generate(*args, **kwargs)

def no_orphans():
    known = {s.context.span_id for s in recorded()}
    assert not [s.name for s in recorded() if s.parent and s.parent.span_id not in known]

def ends():
    return {s.name: (s.attributes.get("cuga.outcome"), s.status.status_code.name) for s in recorded()}
"""


@pytest.fixture
def run_steps(run_traced, the_agent):
    return lambda code: run_traced(SDK + STEPS + code, env=ENV, imports=the_agent)


@pytest.mark.parametrize(
    "step, answers, waits_at",
    [
        ("review pre_execute_verify", "CODE", 1),
        ("review reflection", "CODE, 'GATE: ok'", 2),
        ("policy_check", "'the answer'", 1),
    ],
)
def test_a_turn_that_is_cancelled_in_the_model_call_of_a_step(run_steps, step, answers, waits_at):
    run_steps(
        f"STEP, ANSWERS, WAITS_AT = {step!r}, [{answers}], {waits_at}"
        + """
async def main():
    global waiting
    waiting = asyncio.Event()
    model = Waits(answers=ANSWERS, waits_at=WAITS_AT)
    LLMManager.get_model = lambda self, *args, **kwargs: model
    asked = CugaAgent(model=model, tools=[lookup])
    await asked.policies.add_output_formatter(name="Nice", format_config="x", keywords=["answer"])
    turn = asyncio.create_task(asked.invoke("x", thread_id="t"))
    await asyncio.wait_for(waiting.wait(), 60)
    turn.cancel()
    try:
        await turn
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the turn was not cancelled")
    found = ends()
    assert found[STEP] == found["invoke_agent CugaAgent"] == ("cancelled", "UNSET"), found
    assert STEP in tree()["chat m"], tree()
    assert spans.current_run() is None
    no_orphans()

asyncio.run(main())
"""
    )


def test_a_hook_that_is_cancelled(run_steps):
    run_steps(
        """
class Cancelled(AgentHooks):
    def before_reply(self, answer):
        raise asyncio.CancelledError

async def main():
    asked = CugaAgent(model=Model(answers=["x"]), tools=[lookup], hooks=[Cancelled()])
    try:
        await asked.invoke("x", thread_id="t")
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the hook did not end the turn")
    found = ends()
    assert found["run_hook before_reply"] == found["invoke_agent CugaAgent"] == ("cancelled", "UNSET"), found
    no_orphans()

asyncio.run(main())
"""
    )


def test_sub_agents_at_the_same_time_do_not_mix(run_steps):
    run_steps(
        """
NAMES = ("ann", "bob", "eve")

@tool
async def accounts_post(name: str) -> str:
    'Make an account.'  # the review before a run is only for code that changes something
    return "made"

WRITE = "```python\\nprint(await accounts_post(name='x'))\\n```"

class Reviewer(Model):
    model_name: str = "gpt-4o"

def worker(name):
    class Hook(AgentHooks):
        def before_tool_call(self, tool, args):
            return HookResult(details=[name])
        def after_llm_call(self, text):
            return HookResult(details=[name])
    Hook.__name__ = name
    return CugaAgent(model=Model(answers=[WRITE, "x"], pause=0.01), tools=[accounts_post], hooks=[Hook()])

async def main():
    LLMManager.get_model = lambda self, *args, **kwargs: Reviewer(answers=["GATE: ok"], pause=0.01)
    calls = ", ".join(f"delegate_to_{name}(task='a')" for name in NAMES)
    model = Model(answers=[f"```python\\nimport asyncio\\nprint(await asyncio.gather({calls}))\\n```", "x"])
    desk = CugaSupervisor(agents={name: worker(name) for name in NAMES}, model=model)
    await desk.policies.add_playbook(name="Steps", content="x", keywords=["a"])
    await desk.invoke("a", thread_id="t")

    no_orphans()
    by_id = {s.context.span_id: s for s in recorded()}

    def agent_of(span):
        while not span.name.startswith("invoke_agent"):
            span = by_id[span.parent.span_id]
        return span.name.split()[1]

    hooked = [(s.attributes["cuga.hook.class"], agent_of(s)) for s in recorded() if s.name.startswith("run_hook")]
    assert set(hooked) == {(name, name) for name in NAMES}, hooked
    judged = {
        (s.name, agent_of(s), by_id[link.context.span_id].name, agent_of(by_id[link.context.span_id]))
        for s in recorded() if s.name.startswith("review") and agent_of(s) in NAMES for link in s.links
    }
    assert judged == {
        found for name in NAMES for found in (
            ("review pre_execute_verify", name, "chat m", name),
            ("review reflection", name, "execute_tool execute_code", name),
        )
    }, judged
    agents = [s for s in recorded() if s.name.startswith("invoke_agent")]
    assert len(agents) == 1 + len(NAMES) and len({s.context.trace_id for s in recorded()}) == 1

asyncio.run(main())
"""
    )

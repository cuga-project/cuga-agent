"""The outcome of a turn is that of this turn only: not of an earlier one in the thread, and not of a sub-agent."""

from __future__ import annotations

import pytest

from .test_agent_spans import OUTCOMES, SDK

pytestmark = pytest.mark.unit

ENV = {"DYNACONF_POLICY__ENABLED": "true", "DYNACONF_EVOLVE__ENABLED": "false", "CUGA_DBS_DIR": "."}


def test_a_turn_after_a_block_or_a_denial_has_its_own_outcome(run_traced, the_agent):
    run_traced(
        SDK
        + OUTCOMES
        + """
def outcome():
    (found,) = outcomes().values()
    return found[0]

async def main():
    guard = agent("fine")
    await guard.policies.add_intent_guard(name="No", keywords=["forbidden"], response="No.")
    for message, expected in (("forbidden", "blocked"), ("hello", "answered"), ("forbidden", "blocked")):
        await guard.invoke(message, thread_id="guard")
        assert (found := outcome()) == expected, (message, found)

    asks = await guarded(agent(CODE, "done"), "lookup")
    await asks.invoke("x", thread_id="ask")
    assert outcome() == "paused"
    await asks.invoke(None, thread_id="ask", action_response=user_says(False))
    assert outcome() == "blocked"
    asks._model.turn = 0  # the next answer is "done", without a tool
    await asks.invoke("hello", thread_id="ask")
    assert (found := outcome()) == "answered", found

asyncio.run(main())
""",
        env=ENV,
        imports=the_agent,
    )


def test_a_sub_agent_that_fails_or_is_blocked_does_not_change_the_outcome_of_its_supervisor(
    run_traced, the_agent
):
    run_traced(
        SDK
        + OUTCOMES
        + """
from cuga.config import settings
settings.advanced_features.cuga_lite_max_steps = 3
CALL = "```python\\ntry:\\n    print(await delegate_to_crm(task='forbidden'))\\nexcept Exception:\\n    print('caught')\\n```"

started = asyncio.Event()
class Working(Model):
    async def _agenerate(self, *args, **kwargs):
        started.set()
        await asyncio.sleep(60)

async def turn(crm, thread_id, stop=False):
    desk = CugaSupervisor(agents={"crm": crm}, model=Model(answers=[CALL, "x"]), name="desk")
    task = asyncio.ensure_future(desk.invoke("x", thread_id=thread_id))
    if stop:
        await asyncio.wait_for(started.wait(), 60)
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    found = outcomes()
    return found["invoke_agent crm"][0], found["invoke_agent desk"][0]

async def main():
    assert (found := await turn(agent(ConnectionError("x")), "fails")) == ("failed", "answered"), found
    assert (found := await turn(agent(CODE), "limit")) == ("step_limit", "answered"), found
    # The user stops the turn while the sub-agent works: both were cancelled.
    works = CugaAgent(model=Working(answers=["x"]), tools=[lookup])
    assert (found := await turn(works, "stop", stop=True)) == ("cancelled", "cancelled"), found
    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", keywords=["forbidden"], response="No.")
    assert (found := await turn(guard, "guard")) == ("blocked", "answered"), found

asyncio.run(main())
""",
        env=ENV,
        imports=the_agent,
    )

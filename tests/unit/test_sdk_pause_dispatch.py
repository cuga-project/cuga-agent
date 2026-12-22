"""The trusted dispatch layer latches a pause and blocks queued tool work."""

import asyncio

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.base_executor import BlockPause
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.pause_gate import BlockStopping, PauseGate
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import tool_callback

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_local_dispatch_stops_queued_work_when_tool_signals_pause():
    entered, finish = asyncio.Event(), asyncio.Event()
    saved = []

    async def first():
        entered.set()
        await finish.wait()
        raise BlockPause()

    async def next_tool():
        pytest.fail("a tool was dispatched after the pause")

    gate = PauseGate(lambda: saved.append("pre-pause state"))
    active = asyncio.create_task(gate.wrap(first)())
    await entered.wait()
    following = asyncio.create_task(gate.wrap(next_tool)())
    await asyncio.sleep(0)
    finish.set()
    with pytest.raises(BlockPause) as stopped:
        await active
    with pytest.raises(RuntimeError, match="did not run"):
        await following
    assert gate.ready.is_set()
    assert gate.pause is stopped.value
    assert saved == ["pre-pause state"]


@pytest.mark.asyncio
async def test_execd_dispatch_checks_pause_again_after_waiting():
    entered, finish = asyncio.Event(), asyncio.Event()

    async def first():
        entered.set()
        await finish.wait()
        raise BlockPause()

    first._cuga_can_pause = True

    async def next_tool():
        pytest.fail("a tool callback was dispatched after the pause")

    async with tool_callback.registered_block({"first": first, "next": next_tool}, "thread", 5) as block:

        async def call(name):
            return await tool_callback.handle_call(
                {"block": block.block_id, "token": block.token, "name": name}
            )

        active = asyncio.create_task(call("first"))
        await entered.wait()
        following = asyncio.create_task(call("next"))
        await asyncio.sleep(0)
        finish.set()
        assert (await active)[1]["stop"] is True
        assert (await following)[0] == 409
        with pytest.raises(BlockPause):
            block.raise_pending_signal()


@pytest.mark.asyncio
async def test_calls_to_tools_that_cannot_pause_run_in_parallel():
    gate = PauseGate()
    both_entered = asyncio.Barrier(2)

    async def fetch():
        await asyncio.wait_for(both_entered.wait(), timeout=1)  # fails if the calls run one at a time
        return "ok"

    assert await asyncio.gather(gate.wrap(fetch, alone=False)(), gate.wrap(fetch, alone=False)()) == [
        "ok",
        "ok",
    ]


@pytest.mark.asyncio
async def test_a_pause_capable_call_waits_for_running_calls_and_holds_later_ones():
    gate = PauseGate()
    events: list = []
    release_before = asyncio.Event()

    async def before():
        events.append("before started")
        await release_before.wait()
        events.append("before returned")

    async def marked():
        events.append("marked started")
        raise BlockPause()

    async def after():
        pytest.fail("a call that came after the pause-capable call ran after its pause")

    running = asyncio.create_task(gate.wrap(before, alone=False)())
    await asyncio.sleep(0)
    pausing = asyncio.create_task(gate.wrap(marked, alone=True)())
    following = asyncio.create_task(gate.wrap(after, alone=False)())
    await asyncio.sleep(0.05)
    assert events == ["before started"], "the marked call waits for the running call"

    release_before.set()
    await running
    with pytest.raises(BlockPause):
        await pausing
    with pytest.raises(BlockStopping):
        await following
    assert events == ["before started", "before returned", "marked started"]


@pytest.mark.asyncio
async def test_execd_runs_calls_to_tools_that_cannot_pause_in_parallel():
    both_entered = asyncio.Barrier(2)

    async def marked():
        raise BlockPause()

    marked._cuga_can_pause = True

    async def fetch():
        await asyncio.wait_for(both_entered.wait(), timeout=1)
        return "ok"

    namespace = {"marked": marked, "fetch_a": fetch, "fetch_b": fetch}
    async with tool_callback.registered_block(namespace, "thread", 5) as block:

        async def call(name):
            return await tool_callback.handle_call(
                {"block": block.block_id, "token": block.token, "name": name}
            )

        replies = await asyncio.gather(call("fetch_a"), call("fetch_b"))
    assert [body["result"] for _, body in replies] == ["ok", "ok"]

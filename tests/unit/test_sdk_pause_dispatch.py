"""The trusted dispatch layer latches a pause and blocks queued tool work."""

import asyncio

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.base_executor import BlockPause
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.pause_gate import PauseGate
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

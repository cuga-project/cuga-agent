"""A silent step has a span only when there is something to show, and what runs in it never loses its parent."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

STEP = """
import time
from contextlib import contextmanager

@contextmanager
def step(name="check", silent=True):
    run = spans.open_run("step", name, {}, name=name, silent=silent)
    token = spans.attach(run)
    try:
        yield run
    except BaseException as e:
        spans.end_run(run, e)
        raise
    finally:
        spans.detach(token)
    spans.end_run(run)
"""


def test_the_span_appears_with_the_first_span_of_cuga_inside(run_traced):
    run_traced(
        STEP
        + """
with step("outer", silent=False):
    with step("nothing"):
        pass
    with step("library"):
        with host.start_as_current_span("of a library"):  # its parent must be a span that is sent
            pass
    with step("first"), step("second"):
        before = time.time_ns()
        time.sleep(0.01)
        for name in ("a", "b"):
            with step(name, silent=False):
                pass
    assert trace.get_current_span().name == "outer"
found = tree()
assert found == {
    "outer": None, "of a library": "outer", "first": "outer", "second": "first", "a": "second", "b": "second",
}, found
assert one("second").start_time <= before < one("a").start_time  # the time of the step, not of its span
"""
    )


def test_a_failure_is_something_to_show_and_a_stop_is_not(run_traced):
    run_traced(
        STEP
        + """
from cuga.backend.hooks import HookBlocked

for error in (ValueError("SECRET"), asyncio.CancelledError(), HookBlocked("SECRET")):
    try:
        with step(type(error).__name__):
            raise error
    except type(error) as e:
        assert e is error
(failed,) = recorded()
assert (failed.name, failed.status.status_code.name) == ("ValueError", "ERROR"), failed.to_json()
assert failed.attributes["error.type"] == "ValueError" and "SECRET" not in text()
"""
    )


def test_work_that_outlives_a_step_without_a_span(run_traced):
    run_traced(
        STEP
        + """
async def late():
    await asyncio.sleep(0.01)
    with step("late", silent=False):
        pass

async def main():
    with step("outer", silent=False):
        with step("check"):
            task = asyncio.create_task(late())
        await task

asyncio.run(main())
assert tree() == {"late": "outer", "outer": None}, tree()
"""
    )

"""Keyless check: the demo runs to its end on its three order desks, in each of the three ways, and on the
web desk by pictures, with a stand-in model and with nobody asked. One line per run."""

import asyncio
import io
import tempfile

from main import options, prepare

# (the order desk, the way) -> (model calls, approvals asked)
EXPECTED = {
    ("text", "procedure"): (3, 1),
    ("text", "steps"): (11, 1),
    ("text", "surprise"): (6, 2),
    ("terminal", "procedure"): (3, 1),
    ("terminal", "steps"): (11, 1),
    ("terminal", "surprise"): (6, 2),
    ("web", "procedure"): (3, 1),
    ("web", "steps"): (9, 1),
    ("web", "surprise"): (6, 2),
    ("web", "pictures"): (9, 1),
}


async def check() -> None:
    from demo import ORDER, REASON, CannotRun, run

    for (screen, way), expected in EXPECTED.items():
        args = options(["--screen", screen, "--way", way, "--headless", "--yes", "--pause", "0"])
        told = io.StringIO()
        try:
            outcome = await run(args, terminal=told)
        except CannotRun as problem:  # no browser on this machine, or no terminals on this system
            print(f"SKIPPED: {screen} {way}: {problem}")
            continue
        assert outcome.error is None, f"{screen} {way}: {outcome.error}\n{told.getvalue()}"
        assert outcome.cancellations == [(ORDER, REASON)], (
            f"{screen} {way}: not cancelled once\n{told.getvalue()}"
        )
        assert (outcome.model_calls, outcome.approvals) == expected, f"{screen} {way}\n{told.getvalue()}"
        print(
            f"OK: {screen:<8} {way:<9} model calls {outcome.model_calls:>2}, actions {outcome.actions:>2}, "
            f"approvals asked {outcome.approvals}"
        )


with tempfile.TemporaryDirectory(prefix="cuga-computer-use-") as work:
    prepare(options([]), work)
    asyncio.run(check())

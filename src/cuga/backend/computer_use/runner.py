"""Starts a procedure that somebody else chose, and goes on with it.

The executor runs a procedure. The runner is what the chooser, in practice a
model, talks to: it offers the procedures of a deployment by name, starts one
with parameters, goes on with one that stopped, passes on a person's approval,
and says in a line or two how it went.

It also keeps the two ways of taking a step consistent within a conversation:

- A run that stopped is put right by the chooser, one action at a time, in the
  same session. Then it goes on from where it stood.
- A grant for a procedure covers the steps of that procedure. It never covers
  an action the chooser takes itself: that one is asked for on its own.
- When it is not known whether an action that changes something took effect,
  the next change by either way asks a person first, and tells them first what
  is not known. Their approval settles it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Sequence, Set

from .environment import Environment
from .executor import (
    FINAL,
    Approval,
    ApprovalRequest,
    Executor,
    RunBusy,
    RunInProgress,
    RunResult,
    StaleApproval,
    Status,
    lost_for_good,
)
from .journal import RunRecord, params_digest
from .procedure import ParamError, Procedure
from .profile import Profile
from .sessions import SessionKey
from .stepper import Stepper, outcome_unknown_text, run_not_known, where_it_stands

# What the chooser does next.
NOTHING = ""
CONFIRM = "confirm"  # have the person asked, then confirm the request
GO_ON = "go_on"  # go on as things are
PUT_RIGHT = "put_right"  # bring the application to where the step expects it, then go on
WAIT = "wait"  # give the application time, then go on
LATER = "later"  # the application cannot be used now: say so, and go on when it can

# Where a report asks the chooser to look: see the same words of the stepper.
LOOK_AT_IT = "Look at the application to see what was done before you start anything again."

REFUSED = "refused"
BUSY = "busy"

# The most that one reply repeats of one value. The values themselves are kept whole.
_VALUE = 120


@dataclass(frozen=True, slots=True)
class RunReport:
    """How it went, the line or two the chooser is told, and what the chooser does next.

    ``outcome`` is the status of the run. It is "refused" or "busy" when no run was touched.
    ``note`` is the sentence ``text`` begins with when another run was ended to make room.
    """

    outcome: str
    text: str
    next: str = NOTHING
    result: Optional[RunResult] = None
    note: str = ""

    @property
    def request(self) -> Optional[ApprovalRequest]:
        return self.result.request if self.result is not None else None

    @property
    def done(self) -> bool:
        return self.outcome == Status.DONE.value


def _values(values: Mapping[str, str]) -> str:
    if not values:
        return ""
    shown = (
        f"{name}={value if len(value) <= _VALUE else value[: _VALUE - 3] + '...'}"
        for name, value in values.items()
    )
    return f"Values: {', '.join(shown)}. "


class Runner:
    """``grant_seconds`` is how long an approval of a procedure holds. ``seconds_per_call`` is how long one
    call may take before it gives control back between two steps; None means until the run stops."""

    def __init__(
        self,
        *,
        executor: Executor,
        stepper: Stepper,
        profile: Profile,
        environment: Callable[[], Environment],
        procedures: Sequence[Procedure],
        grant_seconds: Optional[float] = 900.0,
        seconds_per_call: Optional[float] = None,
    ) -> None:
        names = [procedure.name for procedure in procedures]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"procedures with the same name: {', '.join(repeated)}")
        problems = [
            f"{procedure.name}: {problem}"
            for procedure in procedures
            for problem in procedure.problems_with(profile, stepper.specs)
        ]
        if problems:
            raise ValueError("procedures that cannot run here: " + "; ".join(problems))
        self._executor = executor
        self._stepper = stepper
        self._profile = profile
        self._make = environment
        self.procedures: Dict[str, Procedure] = {procedure.name: procedure for procedure in procedures}
        self._grant_seconds = grant_seconds
        self._seconds = seconds_per_call
        self._noted: Set[str] = set()  # the runs that the conversation's own run already names

    # ── What a chooser can ask for ───────────────────────────────────────────

    async def start(self, key: SessionKey, name: str, params: Mapping[str, Any]) -> RunReport:
        """Start the procedure ``name``. A run of this conversation that had stopped is ended first,
        unless this is the same procedure with the same parameters: then that run goes on."""
        procedure = self.procedures.get(name)
        if procedure is None:
            return RunReport(REFUSED, f"Not done: there is no procedure {name!r}.")
        left = self._close_what_was_left(key)
        if left is not None:
            return left

        note = ""
        earlier = self.waiting(key)
        if earlier is not None:
            if self._is_the_same(earlier, procedure, params):
                return await self.go_on(key)
            # A start that would end before its first step starts nothing, so it ends nothing either.
            why = self._executor.would_not_start(
                procedure, params, environment=self._make, profile=self._profile
            )
            if why is not None:
                status, reason = why
                return self._report(key, name, RunResult(run="", status=status, reason=reason))
            try:
                self._executor.abandon(key, f"{name} was started in its place")
            except RunBusy:
                return _busy()
            stood = f" at step {earlier.at_step}" if earlier.at_step else ""
            note = f"The run of {earlier.procedure} that had stopped{stood} was ended. "

        async def call() -> RunResult:
            return await self._executor.start(
                key,
                environment=self._make,
                profile=self._profile,
                procedure=procedure,
                params=params,
                seconds=self._seconds,
                unsettled=self._stepper.unsettled(key),
            )

        return await self._call(key, name, call, note)

    async def go_on(self, key: SessionKey) -> RunReport:
        """Go on with the run that stopped, from where it stands."""
        left = self._close_what_was_left(key)
        if left is not None:
            return left
        record = self.waiting(key)
        if record is None:
            return RunReport(REFUSED, "Not done: no procedure is waiting to go on.")
        procedure = self.procedures.get(record.procedure)
        if procedure is None:
            return RunReport(
                REFUSED, f"Not done: the procedure {record.procedure} is not offered here any more."
            )
        return await self._call(key, procedure.name, lambda: self._resume(key, procedure))

    async def confirm(self, key: SessionKey, request: str, *, by: str, approved: bool = True) -> RunReport:
        """Pass on a person's answer to the request that the run waits for, and go on.

        Only code that has seen the person's answer may call this.
        """
        left = self._close_what_was_left(key)
        if left is not None:
            return left
        record = self.waiting(key)
        pending = record.pending if record is not None else None
        if record is None or pending is None or pending.get("id") != request:
            return RunReport(REFUSED, f"Not done: no request {request} is waiting for approval.")
        procedure = self.procedures.get(record.procedure)
        if procedure is None:
            return RunReport(
                REFUSED, f"Not done: the procedure {record.procedure} is not offered here any more."
            )
        if approved:
            # A request that told its person first what is not known: agreeing says that they checked. Any
            # other approval goes on to the next change, which asks again and tells it first.
            self._stepper.settle_by_approval(key, pending, by=by)
        answer = Approval(request=request, approved=approved, by=by, valid_for=self._grant_seconds)
        return await self._call(key, procedure.name, lambda: self._resume(key, procedure, answer))

    # ── What the host application can ask ────────────────────────────────────

    def waiting(self, key: SessionKey) -> Optional[RunRecord]:
        """The run of this conversation that has not ended, if there is one."""
        record = self._executor.record(key)
        if record is None or Status(record.status) in FINAL:
            return None
        return record

    def pending(self, key: SessionKey) -> Optional[ApprovalRequest]:
        """The request that the conversation's run waits for, written by code."""
        record = self.waiting(key)
        if record is None or record.pending is None:
            return None
        return ApprovalRequest(**{**record.pending, "effects": tuple(record.pending["effects"])})

    def values(self, key: SessionKey) -> Dict[str, str]:
        """The values that the conversation's newest run read from the screen, by name.

        They belong to that one run. A name means nothing across runs: two runs of one procedure
        read the same names from different records.
        """
        record = self._executor.record(key)
        return dict(record.values) if record is not None else {}

    def settle(self, key: SessionKey, *, by: str, note: str = "") -> bool:
        """A person has checked the application after an unknown outcome. Changes are possible again,
        by a model and by a procedure. False when nothing was waiting for it."""
        self._close_what_was_left(key)
        return self._stepper.settle(key, by=by, note=note)

    # ── Inside ───────────────────────────────────────────────────────────────

    async def _resume(
        self, key: SessionKey, procedure: Procedure, approval: Optional[Approval] = None
    ) -> RunResult:
        return await self._executor.resume(
            key,
            approval=approval,
            environment=self._make,
            profile=self._profile,
            procedure=procedure,
            seconds=self._seconds,
            unsettled=self._stepper.unsettled(key),
        )

    def _is_the_same(self, earlier: RunRecord, procedure: Procedure, params: Mapping[str, Any]) -> bool:
        """True when starting ``procedure`` with ``params`` means the run that is waiting, and it can go on."""
        if earlier.procedure != procedure.name or earlier.procedure_digest != procedure.digest():
            return False
        try:
            _, texts = procedure.bind(params)
        except ParamError:
            return False
        return params_digest(texts) == earlier.params_digest and not lost_for_good(earlier, procedure.steps)

    def _close_what_was_left(self, key: SessionKey) -> Optional[RunReport]:
        """Before anything else: an action of the conversation's run that a dead process never closed."""
        try:
            ended = self._executor.close_what_was_left(key)
        except RunBusy:
            return _busy()
        if ended is None:
            return None
        record = self._executor.record(key)
        return self._report(key, record.procedure if record is not None else "", ended)

    async def _call(
        self, key: SessionKey, name: str, call: Callable[[], Awaitable[RunResult]], note: str = ""
    ) -> RunReport:
        try:
            result = await call()
        except RunBusy:
            return _busy()
        except RunInProgress:
            return RunReport(REFUSED, "Not done: another procedure of this conversation has not ended.")
        except StaleApproval:
            return RunReport(REFUSED, "Not done: that request is not waiting for approval any more.")
        except asyncio.CancelledError:
            # The call was cancelled from outside. When that cut an action that changes something,
            # the run says so in its record, and the conversation has to know before anything else.
            record = self._executor.record(key)
            if record is not None and record.status == Status.OUTCOME_UNKNOWN.value:
                self._stepper.mark_unknown(key, run_not_known(name, record.params, record.at_step))
            self._name_for_the_audit(key, record)  # it may have acted
            raise
        self._name_for_the_audit(key, self._executor.record(key))
        return self._report(key, name, result, note)

    def _name_for_the_audit(self, key: SessionKey, record: Optional[RunRecord]) -> None:
        """The conversation's own run names every run of a procedure in it: that is where an audit finds them."""
        if record is not None and record.run not in self._noted:
            self._noted.add(record.run)
            self._stepper.noted(key, "procedure", procedure=record.procedure, its_run=record.run)

    def _report(self, key: SessionKey, name: str, result: RunResult, note: str = "") -> RunReport:
        status = result.status
        count = f"{result.actions} action{'' if result.actions == 1 else 's'} by code"
        values = _values(result.values)
        where = where_it_stands(result.observation, result.state) if result.observation is not None else ""
        stopped = f"{note}Stopped at step {result.step} of {name}, after {count}"
        text, then = "", NOTHING

        if status is Status.DONE:
            text = f"{note}Done: {name}, {count}. {values}{where}"
        elif status is Status.APPROVAL_NEEDED and result.request is not None:
            asked = result.request
            text = f"{note}Not done: this needs the user's approval. Request {asked.id}: {asked.summary}"
            then = CONFIRM
        elif status is Status.UNEXPECTED_STATE:
            text = f"{stopped}: {result.reason}. {values}{where}"
            then = PUT_RIGHT
        elif status is Status.NOT_STABLE:
            text = f"{stopped}: the application has not settled. {values}{where}"
            then = WAIT
        elif status in (Status.STALE, Status.INTERRUPTED):
            text = f"{stopped}: {result.reason}. {values}{where}"
            then = GO_ON
        elif status is Status.TIME_UP:
            text = f"{note}Paused before step {result.step} of {name}, after {count}: {result.reason}. Nothing is wrong. {values}"
            then = GO_ON
        elif status is Status.SESSION_LOST:
            text, then = self._after_a_lost_session(key, name, result, stopped, values, where)
        elif status is Status.OUTCOME_UNKNOWN:
            record = self._executor.record(key)
            params = record.params if record is not None else {}
            first = run_not_known(name, params, result.step)
            self._stepper.mark_unknown(key, first)
            text = outcome_unknown_text(f"{note}{first[0].upper()}{first[1:]}. It was not repeated.")
        elif status is Status.BLOCKED:
            where_from = (
                f"{stopped}, and not allowed to go on"
                if result.actions
                else f"{note}Not done and not allowed"
            )
            text = f"{where_from}: {result.reason}. Do not try it again."
        elif status is Status.ABANDONED:
            text = f"{note}The run of {name} was ended."
        else:  # denied, invalid
            text = f"{stopped}: {result.reason}." if result.actions else f"{note}Not done: {result.reason}."
        return RunReport(status.value, text.strip(), then, result, note)

    def _after_a_lost_session(
        self, key: SessionKey, name: str, result: RunResult, stopped: str, values: str, where: str
    ) -> tuple[str, str]:
        record = self._executor.record(key)
        procedure = self.procedures.get(name)
        if record is not None and procedure is not None and lost_for_good(record, procedure.steps):
            # No new session can take this step up, so the run can never go on. It is ended here,
            # and the chooser is told to find out what was done before it starts anything again.
            try:
                self._executor.abandon(key, "its session was lost at a step that no new session can take up")
            except RunBusy:
                pass
            text = (
                f"{stopped}: the session with the application was lost, and step {result.step} cannot be "
                f"taken up in a new session. {values}The run was ended. Nothing was sent twice. " + LOOK_AT_IT
            )
            return text, NOTHING
        if result.observation is None:
            if not self._executor.not_tried(key):
                return f"{stopped}: {result.reason}. {values}Nothing was sent twice.", GO_ON
            # No session could be opened, and none is tried for a while. Told to go on, a real model
            # did, until its steps ran out.
            if result.actions:
                return f"{stopped}: {result.reason}. {values}Nothing was sent twice.", LATER
            return f"Not started: {name}: {result.reason}. Nothing was sent.", LATER
        expects = ""
        if record is not None and procedure is not None and record.position < len(procedure.steps):
            expects = f" Step {result.step} goes on from the state {procedure.steps[record.position].expect}."
        text = f"{stopped}: the session with the application was lost, and a new one is open.{expects} {values}{where}"
        return text, PUT_RIGHT


def _busy() -> RunReport:
    return RunReport(BUSY, "Not done: another action of this conversation is still in progress.")

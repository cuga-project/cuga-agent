"""Runs a procedure step by step, by code.

For every step the executor does the same things in the same order: make sure
the application is in the state the step expects, build the action for the
screen as it is now, classify it, ask the gate, write the intent down, act,
write the outcome down, and check the result. When something is not as
expected it stops and says exactly where it stands. It never guesses, and it
never sends an action twice.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Protocol, Sequence, Tuple

from .environment import Environment, InvalidAction, Refused, StaleObservation
from .gate import AT_EVERY_CHANGE, AT_START, Decision, Gate, GateRequest, Grant, Verdict
from .journal import (
    OUTCOMES,
    Journal,
    RunRecord,
    params_digest,
    told,
    unfinished_intent,
    unknown_change,
    where,
)
from .model import ActionSpec, Effect, Observation
from .procedure import ParamError, Procedure, Step, build_action
from .profile import LocatorError, Profile
from .render import what_the_screen_holds
from .sessions import NotTriedAgain, Session, SessionKey, SessionRegistry, as_opened


class RunBusy(Exception):
    """The conversation is taking an action right now."""


class RunInProgress(Exception):
    """The conversation has a run that is not finished. Resume it or abandon it first."""


class StaleApproval(Exception):
    """The approval is not for the request that is waiting. Nothing was changed."""


class Status(str, Enum):
    RUNNING = "running"  # only ever seen in a saved record: the run was in the middle of a call
    DONE = "done"
    APPROVAL_NEEDED = "approval_needed"
    UNEXPECTED_STATE = "unexpected_state"
    NOT_STABLE = "not_stable"
    STALE = "stale"
    INTERRUPTED = "interrupted"
    SESSION_LOST = "session_lost"
    TIME_UP = "time_up"  # the time given for one call was used up, between two steps
    BLOCKED = "blocked"
    DENIED = "denied"
    OUTCOME_UNKNOWN = "outcome_unknown"
    INVALID = "invalid"
    ABANDONED = "abandoned"


# A run with one of these is over. Every other status can go on when resume() is called.
FINAL = frozenset(
    {Status.DONE, Status.BLOCKED, Status.DENIED, Status.OUTCOME_UNKNOWN, Status.INVALID, Status.ABANDONED}
)


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """What a person is asked to agree to. Every field is written by code."""

    id: str
    run: str
    scope: str
    procedure: str
    params: Mapping[str, str]
    environment: str
    effects: Tuple[str, ...]
    summary: str
    step: Optional[str] = None
    action: Optional[Mapping[str, Any]] = None
    target: Optional[str] = None
    state: Optional[str] = None
    observation_digest: Optional[str] = None
    # What was not known when the person was asked. The summary says it first, and agreeing settles it.
    settles: str = ""


@dataclass(frozen=True, slots=True)
class Approval:
    """A person's answer to one request. ``valid_for`` limits a grant for a procedure, in seconds."""

    request: str
    approved: bool
    by: str
    valid_for: Optional[float] = None


@dataclass(frozen=True, slots=True)
class RunResult:
    run: str
    status: Status
    reason: str
    step: Optional[str] = None
    actions: int = 0
    values: Mapping[str, str] = field(default_factory=dict)
    observation: Optional[Observation] = None
    state: Optional[str] = None
    expected: Optional[str] = None
    request: Optional[ApprovalRequest] = None

    @property
    def final(self) -> bool:
        return self.status in FINAL


# The rules by which the gate itself asks. Any other rule that asks is a further check's.
_RULES_OF_THE_GATE = ("no_grant", "acted_on_in_between", "at_every_change", "outcome_unknown")


class Recorder(Protocol):
    """Where the executor reports how long each part of a step took."""

    def span(self, name: str, *, step: Optional[int] = None, **attrs: Any) -> Any: ...


class NoRecorder:
    @contextmanager
    def span(self, name: str, *, step: Optional[int] = None, **attrs: Any) -> Iterator[Dict[str, Any]]:
        yield {}


@dataclass(slots=True)
class _Context:
    """What a run needs besides its record. It lives in memory and is given again after a restart."""

    make: Callable[[], Environment]
    profile: Profile
    procedure: Procedure
    specs: Dict[str, ActionSpec]


def conversation_id(key: SessionKey) -> str:
    return json.dumps(list(key), ensure_ascii=False)


class Executor:
    def __init__(
        self,
        *,
        sessions: SessionRegistry,
        journal: Journal,
        gate: Gate,
        clock: Callable[[], float] = time.time,
        new_id: Optional[Callable[[], str]] = None,
        recorder: Optional[Recorder] = None,
        stale_retries: int = 2,
        settle_timeout: float = 5.0,
    ) -> None:
        self._sessions = sessions
        self._journal = journal
        self._gate = gate
        self._clock = clock
        self._new_id = new_id or (lambda: uuid.uuid4().hex)
        self._rec: Recorder = recorder or NoRecorder()
        self._stale_retries = stale_retries
        self._settle = settle_timeout
        self._contexts: Dict[str, _Context] = {}

    # ── Entry points ─────────────────────────────────────────────────────────

    async def start(
        self,
        key: SessionKey,
        *,
        environment: Callable[[], Environment],
        profile: Profile,
        procedure: Procedure,
        params: Mapping[str, Any],
        grants: Sequence[Grant] = (),
        seconds: Optional[float] = None,
        unsettled: str = "",
    ) -> RunResult:
        """Start a run. Nothing is opened and nothing is sent before every needed grant is there.

        With ``seconds`` the call gives control back after about that long, between two steps, and
        ``resume`` goes on. A step that has started is always finished first. ``unsettled`` says what
        is not known in the conversation, when something is: a change asks then, and says it first.
        """
        with self._exclusive(key):
            earlier = self._journal.load(conversation_id(key))
            if earlier is not None and Status(earlier.status) not in FINAL:
                raise RunInProgress(f"run {earlier.run} of this conversation is {earlier.status}")
            specs = {spec.name: spec for spec in environment().actions()}
            bound, texts, wrong = self._bound(procedure, params, profile, specs)
            if bound is None:
                return RunResult(run="", status=Status.INVALID, reason=wrong)

            record = RunRecord(
                run=self._new_id(),
                conversation=conversation_id(key),
                environment=key.environment,
                procedure=procedure.name,
                procedure_digest=procedure.digest(),
                params=texts,
                params_digest=params_digest(texts),
                started_at=self._clock(),
            )
            for grant in grants:
                record.add_grant(grant)
            ctx = _Context(make=environment, profile=profile, procedure=bound, specs=specs)
            self._contexts[record.run] = ctx
            self._log(record, "started", procedure=procedure.name, params=texts)

            blocked = self._gate.blocked_classes(bound.effects)
            if blocked:
                names = ", ".join(e.value for e in blocked)
                return self._stop(
                    record, Status.BLOCKED, f"the procedure may cause effects that are blocked here: {names}"
                )
            missing = self._classes_without_grant(record, bound)
            if missing and self._gate.rules.procedure_approval == AT_START:
                return self._ask_for_procedure(record, bound, missing, unsettled)
            return await self._advance(key, record, ctx, self._deadline(seconds), unsettled)

    def would_not_start(
        self,
        procedure: Procedure,
        params: Mapping[str, Any],
        *,
        environment: Callable[[], Environment],
        profile: Profile,
    ) -> Optional[Tuple[Status, str]]:
        """Why a run of ``procedure`` with ``params`` would end before its first step, or None. Nothing is
        opened, sent or kept: a caller asks this before it ends anything for the run."""
        specs = {spec.name: spec for spec in environment().actions()}
        bound, _texts, wrong = self._bound(procedure, params, profile, specs)
        if bound is None:
            return Status.INVALID, wrong
        blocked = self._gate.blocked_classes(bound.effects)
        if blocked:
            names = ", ".join(e.value for e in blocked)
            return Status.BLOCKED, f"the procedure may cause effects that are blocked here: {names}"
        return None

    @staticmethod
    def _bound(
        procedure: Procedure, params: Mapping[str, Any], profile: Profile, specs: Mapping[str, ActionSpec]
    ) -> Tuple[Optional[Procedure], Dict[str, str], str]:
        """The procedure with ``params`` filled in, and the values as text. None and why, when they do not fit
        the procedure or the procedure does not fit the application."""
        try:
            bound, texts = procedure.bind(params)
        except ParamError as exc:
            return None, {}, str(exc)
        problems = bound.problems_with(profile, specs)
        if problems:
            return None, {}, "; ".join(problems)
        return bound, texts, ""

    async def resume(
        self,
        key: SessionKey,
        *,
        approval: Optional[Approval] = None,
        environment: Optional[Callable[[], Environment]] = None,
        profile: Optional[Profile] = None,
        procedure: Optional[Procedure] = None,
        seconds: Optional[float] = None,
        unsettled: str = "",
    ) -> RunResult:
        """Go on with the conversation's run. After a restart, give the environment, profile and procedure again.
        ``unsettled`` is as for ``start``."""
        with self._exclusive(key):
            record = self._journal.load(conversation_id(key))
            if record is None:
                raise LookupError("this conversation has no run")
            if Status(record.status) in FINAL:
                if approval is not None:
                    raise StaleApproval(f"run {record.run} is already {record.status}")
                return self._result(record)

            # First of all: an action that was written down and never closed. Whatever else is wrong
            # with this run, the person has to hear that its outcome is not known.
            unknown = self._close_what_a_dead_process_left(record)
            if unknown is not None:
                return unknown

            ctx = self._contexts.get(record.run)
            if ctx is None:
                if environment is None or profile is None or procedure is None:
                    raise LookupError("the run is not in memory: give its environment, profile and procedure")
                if procedure.digest() != record.procedure_digest:
                    return self._stop(record, Status.INVALID, "the procedure changed since this run started")
                bound = procedure.fill(record.params)
                specs = {spec.name: spec for spec in environment().actions()}
                ctx = _Context(make=environment, profile=profile, procedure=bound, specs=specs)
                self._contexts[record.run] = ctx

            self._reconcile(record, ctx)

            if record.pending is not None:
                if approval is None:
                    return self._result(record)
                self._apply_approval(record, approval)
                if Status(record.status) is Status.DENIED:
                    return self._result(record)
            elif approval is not None:
                raise StaleApproval("no request is waiting for an approval")

            missing = self._classes_without_grant(record, ctx.procedure)
            asks_first = self._gate.rules.procedure_approval == AT_START
            if missing and asks_first and record.actions == 0 and self._sessions.get(key) is None:
                return self._ask_for_procedure(record, ctx.procedure, missing, unsettled)
            return await self._advance(key, record, ctx, self._deadline(seconds), unsettled)

    def _deadline(self, seconds: Optional[float]) -> Optional[float]:
        return None if seconds is None else self._clock() + seconds

    def _close_what_a_dead_process_left(self, record: RunRecord) -> Optional[RunResult]:
        """Close an action that was written down and never closed: the process stopped during it.

        An action that changes something ends the run, with its outcome unknown. One that changes
        nothing is settled by the screen when the run goes on.

        A change whose unknown outcome was written down ends the run in the same way, where the
        record that ends it was not saved after the entry: the process stopped between the two, or
        the save failed.
        """
        entries = self._journal.entries(record.run)
        cut_short = unfinished_intent(entries)
        if cut_short is None:
            # The entry closed the intent, and a record that still says "before" would send the
            # action again. No run goes on after such an entry, so one that can still go on missed
            # the save that ends it.
            unknown = unknown_change(entries)
            if unknown is None:
                return None
            return self._stop(
                record, Status.OUTCOME_UNKNOWN, self._unknown_reason(unknown.step), step=unknown.step
            )
        changes = bool(cut_short.data.get("changes"))
        self._log(
            record,
            "unknown",
            step=cut_short.step,
            why="the process stopped during the action",
            changes=changes,
        )
        if changes:
            return self._stop(
                record, Status.OUTCOME_UNKNOWN, self._unknown_reason(cut_short.step), step=cut_short.step
            )
        record.phase, record.before_digest = "unsure", cut_short.data.get("digest")
        self._journal.save(record)
        return None

    def _reconcile(self, record: RunRecord, ctx: _Context) -> None:
        """Bring a record that missed its last save in line with the journal.

        The journal is what happened. A record that still says "before" for a step whose action the
        journal shows as observed would send that action a second time.
        """
        steps = ctx.procedure.steps
        if record.phase != "before" or record.position >= len(steps):
            return
        step = steps[record.position].id
        outcomes = [e for e in self._journal.entries(record.run) if e.step == step and e.kind in OUTCOMES]
        if outcomes and outcomes[-1].kind == "observed":
            record.phase = "after"
            record.actions += 1
            self._journal.save(record)

    def abandon(self, key: SessionKey, reason: str = "abandoned by the caller") -> Optional[RunResult]:
        """End the conversation's unfinished run without acting, so that a new one can start.

        A run that a dead process left in the middle of an action that changes something does not
        end as abandoned: it ends with its outcome unknown, and that is what is returned.
        """
        with self._exclusive(key):
            record = self._journal.load(conversation_id(key))
            if record is None or Status(record.status) in FINAL:
                return None
            unknown = self._close_what_a_dead_process_left(record)
            if unknown is not None:
                return unknown
            return self._stop(record, Status.ABANDONED, reason)

    def close_what_was_left(self, key: SessionKey) -> Optional[RunResult]:
        """Close an action of the conversation's run that a dead process never closed, without going on.

        Returns the result when that ended the run: the action changes something, so its outcome
        is unknown. Returns None when there was nothing to close or the run can still go on.
        """
        with self._exclusive(key):
            record = self._journal.load(conversation_id(key))
            if record is None or Status(record.status) in FINAL:
                return None
            return self._close_what_a_dead_process_left(record)

    def record(self, key: SessionKey) -> Optional[RunRecord]:
        return self._journal.load(conversation_id(key))

    def not_tried(self, key: SessionKey) -> str:
        """Why no session is opened for the conversation now, as the registry says it. Empty when one would be."""
        return self._sessions.not_tried(key)

    # ── The loop ─────────────────────────────────────────────────────────────

    async def _advance(
        self,
        key: SessionKey,
        record: RunRecord,
        ctx: _Context,
        deadline: Optional[float] = None,
        unsettled: str = "",
    ) -> RunResult:
        record.status, record.reason = Status.RUNNING.value, ""
        self._journal.save(record)
        steps = ctx.procedure.steps

        session = self._sessions.get(key)
        if session is None:
            came_back = record.actions > 0 or record.lost
            try:
                with self._rec.span("environment", what="open"):
                    session = await self._sessions.open(key, ctx.make)
            except Exception as exc:  # noqa: BLE001 - whatever stops the session from opening, the run cannot go on
                if not isinstance(exc, NotTriedAgain):  # nothing was tried, so nothing failed
                    said = told(key.environment, "the session could not be opened", exc)
                    self._log(record, "failed", what="open", said=said)
                why = f"the session could not be opened: {type(exc).__name__}"
                not_yet = self._sessions.not_tried(key).rstrip(".")
                at = steps[record.position].id if record.position < len(steps) else None
                return self._stop(
                    record, Status.SESSION_LOST, f"{why}. {not_yet}" if not_yet else why, step=at
                )
            observation = session.observation
            assert observation is not None
            self._log(
                record,
                "opened",
                version=observation.version,
                digest=observation.digest,
                **as_opened(session),
            )
            record.lost = record.lost or came_back
        else:
            try:
                observation = await self._observe(session)
            except Exception:  # noqa: BLE001 - a session that cannot be read is gone for this run
                return self._lose_session(key, record, steps)
            begun = record.actions > 0 or record.position > 0 or record.phase != "before"
            if begun and session.id != record.session:
                # The session the run's steps were taken in was closed, and another one was opened since,
                # by a look of the model for example. It holds none of those steps, whatever it shows.
                record.lost = True
                self._log(record, "another_session", version=observation.version)
            elif begun and not record.touched and session.acted_by not in (None, record.run):
                # Somebody else acted on the application since this run stopped. What it does from
                # here it does on a screen that somebody else arranged, so the next step that
                # changes something is put before a person again, whatever was agreed earlier.
                record.touched = True
                self._log(record, "acted_on_in_between", by=session.acted_by)
                self._journal.save(record)

        record.session = session.id
        if record.lost:
            refusal = self._after_loss(record, ctx, observation)
            if refusal is not None:
                return refusal

        stale_left = self._stale_retries
        acted = 0  # actions taken in this call
        while True:
            if record.position >= len(steps):
                self._log(record, "finished", values=dict(record.values))
                return self._stop(record, Status.DONE, "every step is done", observation=observation, ctx=ctx)
            index, step = record.position, steps[record.position]
            environment = session.environment

            # Control goes back only between two steps, and only after this call has taken one: a
            # step that has started is finished, and a call always makes progress.
            if deadline is not None and acted and record.phase == "before" and self._clock() >= deadline:
                return self._stop(
                    record,
                    Status.TIME_UP,
                    "the time for one call was used up",
                    step=step.id,
                    observation=observation,
                    ctx=ctx,
                )

            if not observation.stable:
                try:
                    with self._rec.span("environment", step=index, what="wait"):
                        observation = await environment.wait(timeout=self._settle)
                except Exception:  # noqa: BLE001 - a session that cannot be waited on is gone for this run
                    return self._lose_session(key, record, steps)
                self._sessions.touch(key, observation)
                if not observation.stable:
                    return self._stop(
                        record,
                        Status.NOT_STABLE,
                        "the application has not settled",
                        step=step.id,
                        observation=observation,
                        ctx=ctx,
                    )

            with self._rec.span("recognise", step=index):
                recognition = ctx.profile.recognise(observation)

            if record.phase == "unsure":
                # A step that changes no data was cut short. The screen settles it: the same content as
                # before the action means it did not happen, and the state the step leads to means it did.
                if observation.digest == record.before_digest:
                    record.phase = "before"
                    self._log(record, "settled", step=step.id, happened=False)
                elif step.then is not None and step.then != step.expect and recognition.state == step.then:
                    record.phase = "after"
                    record.actions += 1
                    self._log(record, "settled", step=step.id, happened=True)
                else:
                    return self._stop(
                        record,
                        Status.UNEXPECTED_STATE,
                        f"step {step.id} was cut short and the screen does not show whether it happened",
                        step=step.id,
                        expected=step.expect,
                        observation=observation,
                        ctx=ctx,
                    )
                record.before_digest = None
                self._journal.save(record)

            if record.phase == "after":
                problem = self._check_after(record, step, observation, recognition.state)
                if problem is not None:
                    return self._stop(
                        record,
                        Status.UNEXPECTED_STATE,
                        problem,
                        step=step.id,
                        expected=step.then,
                        observation=observation,
                        ctx=ctx,
                    )
                record.position, record.phase = record.position + 1, "before"
                self._journal.save(record)
                continue

            if recognition.state != step.expect:
                seen = recognition.state or (
                    "several known states" if recognition.candidates else "no known state"
                )
                return self._stop(
                    record,
                    Status.UNEXPECTED_STATE,
                    f"step {step.id} expects the state {step.expect}; the application shows {seen}",
                    step=step.id,
                    expected=step.expect,
                    observation=observation,
                    ctx=ctx,
                )
            spec = ctx.specs[step.action.name]
            try:
                action = build_action(step.action, spec, observation)
            except LocatorError as exc:
                return self._stop(
                    record,
                    Status.UNEXPECTED_STATE,
                    f"step {step.id} cannot find its target: {exc}",
                    step=step.id,
                    expected=step.expect,
                    observation=observation,
                    ctx=ctx,
                )
            effect = ctx.profile.classify(action, spec, observation, recognition.state)
            if effect not in ctx.procedure.effects:
                return self._stop(
                    record,
                    Status.BLOCKED,
                    f"step {step.id} would cause an effect of class {effect.value}, which the procedure does not declare",
                    step=step.id,
                    observation=observation,
                    ctx=ctx,
                )

            request = GateRequest(
                action=action,
                effect=effect,
                state=recognition.state,
                observation_digest=observation.digest,
                procedure=record.procedure,
                params_digest=record.params_digest,
                environment=record.environment,
                step=step.id,
                grants=tuple(record.grant_objects()),
                now=self._clock(),
                code_alone=not record.touched,
                screen=observation,
                params=dict(record.params),
                unsettled=unsettled,
            )
            with self._rec.span("gate", step=index):
                verdict = self._gate.decide(request)
            if verdict.decision is Decision.BLOCK:
                self._log(record, "blocked", step=step.id, rule=verdict.rule, action=action.masked())
                return self._stop(
                    record, Status.BLOCKED, verdict.reason, step=step.id, observation=observation, ctx=ctx
                )
            if verdict.decision is Decision.ASK:
                asked = (action.masked(), observation, recognition.state, ctx)
                first = unsettled if effect.changes_something else ""
                if self._gate.rules.procedure_approval == AT_EVERY_CHANGE:
                    return self._ask_for_action(record, step, effect, *asked, unsettled=first)
                return self._ask_at_step(record, step, *asked, verdict=verdict, unsettled=first)
            if verdict.rule == "action_grant":
                # An approval of one action is used up by that action.
                record.grants = [
                    g for g in record.grants if not (g["scope"] == "action" and g["step"] == step.id)
                ]

            changes = effect.changes_something
            self._sessions.acted(key, record.run)
            aimed = observation.element(str(action.args.get(spec.target))) if spec.target else None
            with self._rec.span("journal", step=index):
                self._log(
                    record,
                    "intent",
                    step=step.id,
                    durable=changes,
                    action=action.masked(),
                    effect=effect.value,
                    changes=changes,
                    rule=verdict.rule,
                    version=observation.version,
                    digest=observation.digest,
                    # What the action was aimed at and where: somebody who was not there reads it later.
                    target={"arg": spec.target, "role": aimed.role, "name": aimed.name} if aimed else None,
                    **where(observation, recognition.state),
                )
            try:
                with self._rec.span("environment", step=index, what=action.name):
                    after = await environment.act(action, expected_version=observation.version)
            except StaleObservation as exc:
                self._log(record, "refused", step=step.id, why="stale", current=exc.current)
                if stale_left == 0:
                    await self._read_again(key, session)
                    return self._stop(
                        record,
                        Status.STALE,
                        f"the screen kept changing before step {step.id} could act",
                        step=step.id,
                        ctx=ctx,
                    )
                stale_left -= 1
                try:
                    observation = await self._observe(session)
                except Exception:  # noqa: BLE001 - see above
                    return self._lose_session(key, record, steps)
                continue
            except InvalidAction as exc:
                self._log(record, "refused", step=step.id, why="invalid", detail=str(exc))
                return self._stop(
                    record,
                    Status.INVALID,
                    f"step {step.id}: {exc}",
                    step=step.id,
                    observation=observation,
                    ctx=ctx,
                )
            except Refused:
                self._log(record, "refused", step=step.id, why="closed")
                return self._lose_session(key, record, steps)
            except asyncio.CancelledError:
                self._cut_short(
                    record, step, changes, observation, "the call was cancelled during the action"
                )
                raise
            except Exception as exc:  # noqa: BLE001 - any other failure leaves the outcome of the action unknown
                why = f"the action failed with {type(exc).__name__}"
                said = told(key.environment, f"the action of step {step.id} failed", exc)
                stopped = self._cut_short(record, step, changes, observation, why, said=said)
                await self._read_again(key, session)
                return stopped

            with self._rec.span("journal", step=index):
                self._log(
                    record,
                    "observed",
                    step=step.id,
                    durable=changes,
                    version=after.version,
                    digest=after.digest,
                    stable=after.stable,
                    messages=[message[:300] for message in after.messages],
                    **where(after, ctx.profile.recognise(after).state),
                )
            observation = after
            self._sessions.touch(key, observation)
            record.actions += 1
            acted += 1
            record.phase = "after"
            if record.grant_after is not None and record.grant_after.get("step") == step.id:
                self._grant_the_rest(record)
            stale_left = self._stale_retries
            self._journal.save(record)

    def _check_after(
        self, record: RunRecord, step: Step, observation: Observation, state: Optional[str]
    ) -> Optional[str]:
        """Check the result of a step and keep its values. Returns what is wrong, or None."""
        if step.then is not None and state != step.then:
            seen = state or "no known state"
            return f"after step {step.id} the state {step.then} was expected; the application shows {seen}"
        for check in step.checks:
            failure = check.failure(observation)
            if failure is not None:
                return f"after step {step.id}: {failure}"
        for name, capture in step.capture.items():
            value = capture.read(observation)
            if value is None:
                return f"after step {step.id}: the value {name} is not on the screen"
            record.values[name] = value
        return None

    # ── Sessions ─────────────────────────────────────────────────────────────

    async def _observe(self, session: Session) -> Observation:
        with self._rec.span("environment", what="observe"):
            observation = await session.environment.observe()
        self._sessions.touch(session.key, observation)
        return observation

    async def _read_again(self, key: SessionKey, session: Session) -> None:
        """Read the screen once more before the run stops at a point where the screen may have moved on.

        Whoever goes on from here, a person or a model, is shown what the session holds. After an
        action that failed half-way that has to be the screen as it is now, not as it was before.
        A session that cannot be read is dropped.
        """
        try:
            await self._observe(session)
        except Exception:  # noqa: BLE001 - a session that cannot be read is gone
            self._sessions.forget(key)

    def _lose_session(self, key: SessionKey, record: RunRecord, steps: Sequence[Step]) -> RunResult:
        self._sessions.forget(key)
        record.lost = True
        step = steps[record.position].id if record.position < len(steps) else None
        unseen = self._change_never_seen(record, step)
        if unseen is not None:
            return unseen
        return self._stop(record, Status.SESSION_LOST, "the session with the application was lost", step=step)

    def _change_never_seen(self, record: RunRecord, step: Optional[str]) -> Optional[RunResult]:
        """The session is gone while ``step`` had acted and its result was not yet seen. When the step changes
        something, its intent says so, the change may have been made: its outcome is not known."""
        if record.phase != "after" or step is None:
            return None
        intents = [e for e in self._journal.entries(record.run) if e.kind == "intent" and e.step == step]
        if not (intents and intents[-1].data.get("changes")):
            return None
        why = "the session was lost before the screen settled after the action"
        self._log(record, "unknown", step=step, why=why, changes=True)
        return self._stop(record, Status.OUTCOME_UNKNOWN, self._unknown_reason(step), step=step)

    def _after_loss(self, record: RunRecord, ctx: _Context, observation: Observation) -> Optional[RunResult]:
        """A new session does not hold what the lost one did. Go on only where the procedure says it is safe."""
        steps = ctx.procedure.steps
        if not needs_the_lost_session(record, steps):
            record.lost = False
            return None
        step = steps[record.position]
        state = ctx.profile.recognise(observation).state
        if not lost_for_good(record, steps) and state == step.expect:
            record.lost = False
            self._log(record, "resumed_after_loss", step=step.id, state=state)
            return None
        unseen = self._change_never_seen(record, step.id)
        if unseen is not None:
            return unseen
        return self._stop(
            record,
            Status.SESSION_LOST,
            f"the session was lost and step {step.id} cannot be taken up from a new session",
            step=step.id,
            observation=observation,
            ctx=ctx,
        )

    def _cut_short(
        self, record: RunRecord, step: Step, changes: bool, before: Observation, why: str, said: str = ""
    ) -> RunResult:
        """An action started and its outcome is not known. ``said`` is what the environment raised, kept
        for whoever looks into it and told to nobody else."""
        self._log(
            record, "unknown", step=step.id, why=why, changes=changes, **({"said": said} if said else {})
        )
        if changes:
            return self._stop(record, Status.OUTCOME_UNKNOWN, self._unknown_reason(step.id), step=step.id)
        record.phase, record.before_digest = "unsure", before.digest
        return self._stop(record, Status.INTERRUPTED, f"step {step.id} was cut short: {why}", step=step.id)

    @staticmethod
    def _unknown_reason(step: Optional[str]) -> str:
        return (
            f"it is not known whether the action of step {step} took effect. "
            "It was not repeated. Check the application before anything else is done."
        )

    # ── Approvals ────────────────────────────────────────────────────────────

    def _classes_without_grant(self, record: RunRecord, procedure: Procedure) -> Tuple[Effect, ...]:
        now = self._clock()
        covered = set()
        for grant in record.grant_objects():
            alive = grant.expires_at is None or now < grant.expires_at
            same = (grant.procedure, grant.params_digest, grant.environment) == (
                record.procedure,
                record.params_digest,
                record.environment,
            )
            if grant.scope == "procedure" and alive and same:
                covered |= set(grant.effects)
        return tuple(e for e in self._gate.classes_to_ask_for(procedure.effects) if e not in covered)

    def _ask_for_procedure(
        self, record: RunRecord, procedure: Procedure, effects: Sequence[Effect], unsettled: str = ""
    ) -> RunResult:
        names = tuple(e.value for e in effects)
        shown = ", ".join(f"{k}={v}" for k, v in record.params.items()) or "no parameters"
        first = unsettled if any(e.changes_something for e in effects) else ""
        request = ApprovalRequest(
            id=self._new_id(),
            run=record.run,
            scope="procedure",
            procedure=record.procedure,
            params=dict(record.params),
            environment=record.environment,
            effects=names,
            summary=(
                f"{check_first(first) if first else ''}Run {record.procedure} ({shown}) on {record.environment}. "
                f"It may {describe_effects(names)}."
            ),
            settles=first,
        )
        return self._ask(record, request)

    def _ask_at_step(
        self,
        record: RunRecord,
        step: Step,
        action: Mapping[str, Any],
        observation: Observation,
        state: Optional[str],
        ctx: _Context,
        *,
        verdict: Optional[Verdict] = None,
        unsettled: str = "",
    ) -> RunResult:
        """Ask for the procedure at the step that is about to change something, with its screen.

        The approval is for this step on this screen. Once the step is taken, it also covers the
        rest of the procedure.
        """
        names = tuple(e.value for e in self._gate.classes_to_ask_for(ctx.procedure.effects))
        target = step.action.target.describe() if step.action.target is not None else None
        aimed = f" on {target}" if target else ""
        holds = what_the_screen_holds(observation)
        shown = ", ".join(f"{k}={v}" for k, v in record.params.items()) or "no parameters"
        again = (
            "The application was acted on in the middle of this procedure, so it asks again before it "
            "changes anything. "
            if record.touched
            else ""
        )
        if verdict is not None and verdict.rule not in _RULES_OF_THE_GATE:
            # A further check held the step back. The person is told what it found.
            found = verdict.reason[:1].upper() + verdict.reason[1:]
            again += f"{found}, so this step asks before it changes anything. "
        # What the procedure read on its way is what the person is about to agree to: a total, a name.
        read = ", ".join(f"{k}={v}" for k, v in record.values.items())
        read = f"Read so far: {read if len(read) <= 200 else read[:197].rstrip() + '...'}. " if read else ""
        request = ApprovalRequest(
            id=self._new_id(),
            run=record.run,
            scope="procedure",
            procedure=record.procedure,
            params=dict(record.params),
            environment=record.environment,
            effects=names,
            summary=(
                f"{check_first(unsettled) if unsettled else ''}{again}Run {record.procedure} ({shown}) on "
                f"{record.environment}. Its step {step.id} comes next: {action['name']}{aimed}, in state {state}. "
                f"{holds + ' ' if holds else ''}{read}It may {describe_effects(names)}."
            ),
            step=step.id,
            action=action,
            target=target,
            state=state,
            observation_digest=observation.digest,
            settles=unsettled,
        )
        rule = verdict.rule if verdict is not None else None
        return self._ask(record, request, observation=observation, ctx=ctx, rule=rule)

    def _grant_the_rest(self, record: RunRecord) -> None:
        """The step that a person agreed to has been taken. The rest of the procedure is covered now,
        and the run is code's alone again."""
        given = record.grant_after or {}
        record.grant_after = None
        record.touched = False
        grant = Grant(
            id=self._new_id(),
            scope="procedure",
            procedure=record.procedure,
            params_digest=record.params_digest,
            environment=record.environment,
            effects=frozenset(Effect(e) for e in given.get("effects", ())),
            granted_by=str(given.get("by", "")),
            expires_at=given.get("expires_at"),
        )
        record.add_grant(grant)
        self._log(record, "granted_the_rest", step=given.get("step"), by=grant.granted_by, grant=grant.id)

    def _ask_for_action(
        self,
        record: RunRecord,
        step: Step,
        effect: Effect,
        action: Mapping[str, Any],
        observation: Observation,
        state: Optional[str],
        ctx: _Context,
        *,
        unsettled: str = "",
    ) -> RunResult:
        target = step.action.target.describe() if step.action.target is not None else None
        aimed = f" on {target}" if target else ""
        holds = what_the_screen_holds(observation)
        request = ApprovalRequest(
            id=self._new_id(),
            run=record.run,
            scope="action",
            procedure=record.procedure,
            params=dict(record.params),
            environment=record.environment,
            effects=(effect.value,),
            summary=(
                f"{check_first(unsettled) if unsettled else ''}Step {step.id} of {record.procedure}: "
                f"{action['name']}{aimed}, in state {state}. "
                f"{holds + ' ' if holds else ''}It may {describe_effects((effect.value,))}."
            ),
            step=step.id,
            action=action,
            target=target,
            state=state,
            observation_digest=observation.digest,
            settles=unsettled,
        )
        return self._ask(record, request, observation=observation, ctx=ctx)

    def _ask(
        self,
        record: RunRecord,
        request: ApprovalRequest,
        *,
        observation: Optional[Observation] = None,
        ctx: Optional[_Context] = None,
        rule: Optional[str] = None,
    ) -> RunResult:
        record.pending = asdict(request)
        # A new request takes the place of the one before it: what an earlier approval of this step
        # was for, another screen, and what it would have brought with it, are of no use any more.
        record.grant_after = None
        if request.step is not None:
            record.grants = [
                g for g in record.grants if not (g["scope"] == "action" and g["step"] == request.step)
            ]
        why = {"rule": rule} if rule else {}
        self._log(
            record,
            "approval_requested",
            step=request.step,
            request=request.id,
            scope=request.scope,
            summary=request.summary,
            effects=list(request.effects),
            **why,
        )
        return self._stop(
            record,
            Status.APPROVAL_NEEDED,
            request.summary,
            step=request.step,
            observation=observation,
            ctx=ctx,
        )

    def _apply_approval(self, record: RunRecord, approval: Approval) -> None:
        pending = record.pending or {}
        if approval.request != pending.get("id"):
            raise StaleApproval("the approval is not for the request that is waiting")
        record.pending = None
        if not approval.approved:
            self._log(record, "denied", step=pending.get("step"), request=approval.request, by=approval.by)
            self._stop(record, Status.DENIED, f"{approval.by} did not approve")
            return
        now = self._clock()
        procedure_wide = pending["scope"] == "procedure"
        expires_at = now + approval.valid_for if procedure_wide and approval.valid_for is not None else None
        at_a_step = pending.get("step") is not None
        if procedure_wide and at_a_step:
            # Asked at a step, with its screen: the approval is for that step on that screen. The
            # rest of the procedure is covered once the step has been taken.
            record.grant_after = {
                "step": pending["step"],
                "effects": list(pending["effects"]),
                "by": approval.by,
                "expires_at": expires_at,
            }
        grant = Grant(
            id=self._new_id(),
            scope="action" if at_a_step else pending["scope"],
            procedure=record.procedure,
            params_digest=record.params_digest,
            environment=record.environment,
            effects=frozenset(Effect(e) for e in pending["effects"]),
            granted_by=approval.by,
            expires_at=None if at_a_step else expires_at,
            step=pending.get("step"),
            observation_digest=pending.get("observation_digest"),
        )
        record.add_grant(grant)
        self._log(
            record,
            "approved",
            step=pending.get("step"),
            request=approval.request,
            by=approval.by,
            grant=grant.id,
        )
        self._journal.save(record)

    # ── Bookkeeping ──────────────────────────────────────────────────────────

    @contextmanager
    def _exclusive(self, key: SessionKey) -> Iterator[None]:
        """One call at a time per conversation. A second one is refused, not queued."""
        if not self._sessions.enter(key):
            raise RunBusy("this conversation is taking an action")
        try:
            yield
        finally:
            self._sessions.leave(key)

    def _log(
        self, record: RunRecord, kind: str, *, step: Optional[str] = None, durable: bool = False, **data: Any
    ) -> None:
        self._journal.append(record.run, kind, at=self._clock(), step=step, durable=durable, **data)

    def _stop(
        self,
        record: RunRecord,
        status: Status,
        reason: str,
        *,
        step: Optional[str] = None,
        expected: Optional[str] = None,
        observation: Optional[Observation] = None,
        ctx: Optional[_Context] = None,
    ) -> RunResult:
        record.status, record.reason, record.at_step = status.value, reason, step
        self._journal.save(record)
        if status is not Status.DONE:
            self._log(record, "stopped", step=step, status=status.value, reason=reason)
        if status in FINAL:
            self._contexts.pop(record.run, None)
        state = (
            ctx.profile.recognise(observation).state if ctx is not None and observation is not None else None
        )
        return self._result(record, step=step, expected=expected, observation=observation, state=state)

    def _result(
        self,
        record: RunRecord,
        *,
        step: Optional[str] = None,
        expected: Optional[str] = None,
        observation: Optional[Observation] = None,
        state: Optional[str] = None,
    ) -> RunResult:
        pending = record.pending
        request = ApprovalRequest(**{**pending, "effects": tuple(pending["effects"])}) if pending else None
        return RunResult(
            run=record.run,
            status=Status(record.status),
            reason=record.reason,
            step=step if step is not None else record.at_step,
            actions=record.actions,
            values=dict(record.values),
            observation=observation,
            state=state,
            expected=expected,
            request=request,
        )


def needs_the_lost_session(record: RunRecord, steps: Sequence[Step]) -> bool:
    """False when a run can go on in a new session as if nothing was lost: nothing was done yet, or all is done."""
    nothing_done_yet = record.position == 0 and record.phase == "before"
    return record.lost and record.position < len(steps) and not nothing_done_yet


def lost_for_good(record: RunRecord, steps: Sequence[Step]) -> bool:
    """True when the run lost its session at a point that no new session can take up, whatever it shows.

    Only a step that has not acted yet and that the procedure marks as safe to take up again can be
    continued in a new session.
    """
    if not needs_the_lost_session(record, steps):
        return False
    return not (record.phase == "before" and steps[record.position].safe_to_resume)


_PHRASES = {
    "read": "read data",
    "navigate": "move between screens",
    "write": "change data",
    "destructive": "change data in a way that is hard to undo",
    "leave": "act outside the allowed targets",
}


def describe_effects(effects: Sequence[str]) -> str:
    return " and ".join(_PHRASES[e] for e in effects)


def check_first(unsettled: str) -> str:
    """How a request begins while ``unsettled`` says what is not known. The person looks at the application
    before they agree, and agreeing says that they did."""
    return (
        f"{unsettled[:1].upper()}{unsettled[1:]}. Check the application before you approve this: approving "
        "says that you have checked. "
    )

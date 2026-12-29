"""The gate: the one decision before every action.

Whoever chose an action, code or a model, the same function decides whether it
may run: allow it, ask the user, or block it. The decision is made by code from
rules and from grants that a person gave. Nothing a model writes and nothing
that is shown on a screen can turn "ask" or "block" into "allow".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, FrozenSet, Iterable, Literal, Mapping, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict

from .model import Action, Effect, Observation


class Decision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    BLOCK = "block"


_STRICTNESS = {Decision.ALLOW: 0, Decision.ASK: 1, Decision.BLOCK: 2}


@dataclass(frozen=True, slots=True)
class Verdict:
    decision: Decision
    rule: str
    reason: str


def stricter(first: Verdict, second: Optional[Verdict]) -> Verdict:
    """The stricter of two verdicts. On a tie the first one stands."""
    if second is None or _STRICTNESS[second.decision] <= _STRICTNESS[first.decision]:
        return first
    return second


@dataclass(frozen=True, slots=True)
class Grant:
    """What a person agreed to.

    A grant of scope ``procedure`` covers the listed effect classes for one
    procedure with one set of parameters on one environment, until it expires.
    A grant of scope ``action`` covers one step on one screen: it names the
    step and the digest of the observation it was decided on.
    """

    id: str
    scope: str
    procedure: str
    params_digest: str
    environment: str
    effects: FrozenSet[Effect]
    granted_by: str
    expires_at: Optional[float] = None
    step: Optional[str] = None
    observation_digest: Optional[str] = None

    def valid_for(self, request: "GateRequest") -> bool:
        if self.expires_at is not None and request.now >= self.expires_at:
            return False
        if (self.procedure, self.params_digest, self.environment) != (
            request.procedure,
            request.params_digest,
            request.environment,
        ):
            return False
        if request.effect not in self.effects:
            return False
        if self.scope == "action":
            return self.step == request.step and self.observation_digest == request.observation_digest
        return self.scope == "procedure"


@dataclass(frozen=True, slots=True)
class GateRequest:
    """One action about to be taken, with everything the decision may depend on."""

    action: Action
    effect: Effect
    state: Optional[str]
    observation_digest: str
    procedure: str
    params_digest: str
    environment: str
    step: Optional[str]
    grants: Tuple[Grant, ...]
    now: float
    # False once somebody else has acted on the application in the middle of the procedure: what a
    # person agreed to was the procedure as code takes it, not the screen that somebody else left.
    code_alone: bool = True
    # What a further check may look at: the screen the action is about to be taken on, and the values
    # the procedure was started with. The hard rules use neither.
    screen: Optional[Observation] = None
    params: Mapping[str, str] = field(default_factory=dict)
    # What is not known, while it is not known whether an earlier action that changes something took
    # effect. Then nothing agreed to before covers a change: the person who agreed did not know this.
    unsettled: str = ""
    # Every class that the action may have, on a screen that is not recognised. ``effect`` is the most
    # severe of them, and a block holds for each: the most severe may be allowed where another is not.
    may_be: FrozenSet[Effect] = frozenset()


# When a person is asked about a procedure that may change something.
AT_START = "at_start"  # before anything is opened; the approval covers the whole procedure
AT_FIRST_CHANGE = (
    "at_first_change"  # when its first changing step is reached, with the screen; covers the rest
)
AT_EVERY_CHANGE = "at_every_change"  # every changing step asks on its own
NEVER = "never"  # the deployment vouches for its procedures: the steps that code takes need no approval


class GateRules(BaseModel):
    """The hard rules of a deployment.

    ``free`` effect classes never ask. ``forbidden`` ones are always blocked. A
    read-only run blocks every write.

    ``procedure_approval`` says when a person is asked about a procedure that
    may change something: see the four values above. It is about the steps
    that code takes. An action that a model chooses always asks for itself, and
    so does the next changing step of a procedure after a model has acted in
    the middle of it, whatever this setting says.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    read_only: bool = False
    free: FrozenSet[Effect] = frozenset({Effect.READ, Effect.NAVIGATE})
    forbidden: FrozenSet[Effect] = frozenset()
    procedure_approval: Literal["at_start", "at_first_change", "at_every_change", "never"] = AT_FIRST_CHANGE


# A further check sees the request and the verdict so far. It may return a stricter verdict, or None.
Check = Callable[[GateRequest, Verdict], Optional[Verdict]]


def shows_what_it_was_started_for(*names: str) -> Check:
    """A further check for procedures that work on one record.

    Before a step that code takes under a standing approval changes something, the screen has to
    show the values the procedure was started with: all of them, or the ones named. When one is
    missing, the step asks, and the person sees the screen. An approval names a procedure and its
    parameters, not a screen, so this is the question "is this the record that was approved?",
    asked by code at every change.
    """

    def check(request: GateRequest, so_far: Verdict) -> Optional[Verdict]:
        if so_far.decision is not Decision.ALLOW or request.screen is None:
            return None
        if not request.effect.changes_something:
            return None
        screen = request.screen
        held = [screen.title, screen.address, screen.body, *screen.messages]
        held += [text for element in screen.elements for text in (element.name, element.value)]
        shown = " ".join(" ".join(held).lower().split())
        missing = [
            name
            for name in (names or tuple(request.params))
            if str(request.params.get(name) or "").strip()
            and " ".join(str(request.params[name]).lower().split()) not in shown
        ]
        if not missing:
            return None
        what = ", ".join(f"{name}={request.params[name]}" for name in missing)
        return Verdict(Decision.ASK, "screen_shows_other", f"the screen does not show {what}")

    return check


class Gate:
    def __init__(self, rules: Optional[GateRules] = None, checks: Sequence[Check] = ()) -> None:
        self.rules = rules or GateRules()
        self._checks = tuple(checks)

    def decide(self, request: GateRequest) -> Verdict:
        """Allow, ask or block one action. Further checks can only make the verdict stricter."""
        verdict = self._by_rules(request)
        if verdict.rule != "action_grant":
            # A person was shown this very action on this very screen and agreed. No check asks again.
            for check in self._checks:
                verdict = stricter(verdict, check(request, verdict))
        if request.unsettled and request.effect.changes_something:
            verdict = stricter(verdict, Verdict(Decision.ASK, "outcome_unknown", request.unsettled))
        return verdict

    def blocked_classes(self, effects: Iterable[Effect]) -> Tuple[Effect, ...]:
        """The effect classes among ``effects`` that the hard rules block outright."""
        return tuple(sorted((e for e in effects if self._blocked(e) is not None), key=lambda e: e.value))

    def classes_to_ask_for(self, effects: Iterable[Effect]) -> Tuple[Effect, ...]:
        """The effect classes among ``effects`` that a person has to agree to: not free and not blocked."""
        needed = (e for e in effects if e not in self.rules.free and self._blocked(e) is None)
        return tuple(sorted(needed, key=lambda e: e.value))

    def _blocked(self, effect: Effect) -> Optional[Verdict]:
        if effect in self.rules.forbidden:
            return Verdict(Decision.BLOCK, "forbidden", f"actions of class {effect.value} are forbidden here")
        if self.rules.read_only and effect in (Effect.WRITE, Effect.DESTRUCTIVE):
            return Verdict(Decision.BLOCK, "read_only", "this run is read-only")
        return None

    def _by_rules(self, request: GateRequest) -> Verdict:
        others = sorted(request.may_be - {request.effect}, key=lambda effect: effect.value)
        for effect in (request.effect, *others):
            blocked = self._blocked(effect)
            if blocked is not None:
                return blocked
        valid = [grant for grant in request.grants if grant.valid_for(request)]
        # An approval of this action on this screen is looked for first: it says more than a grant for
        # the whole procedure does, and more than a class that is free. No further check asks again after
        # it, also where a check asks about a free class: else it would ask for ever.
        for grant in valid:
            if grant.scope == "action":
                return Verdict(
                    Decision.ALLOW, "action_grant", f"approved by {grant.granted_by} for this screen"
                )
        if request.effect in self.rules.free:
            return Verdict(
                Decision.ALLOW, "free", f"actions of class {request.effect.value} need no approval"
            )
        mode = self.rules.procedure_approval
        # A grant for a procedure, and a deployment's word for its procedures, hold for the steps
        # that code alone has taken. An approval of one action on one screen holds as it is.
        as_agreed = request.code_alone and mode != AT_EVERY_CHANGE
        for grant in valid:
            if as_agreed:
                return Verdict(
                    Decision.ALLOW, "procedure_grant", f"inside the grant given by {grant.granted_by}"
                )
        if request.procedure and as_agreed and mode == NEVER:
            return Verdict(Decision.ALLOW, "trusted_procedure", "procedures need no approval here")
        if mode == AT_EVERY_CHANGE and request.procedure:
            return Verdict(Decision.ASK, "at_every_change", "every changing action needs its own approval")
        if not request.code_alone:
            return Verdict(
                Decision.ASK, "acted_on_in_between", "somebody else acted in the middle of the procedure"
            )
        return Verdict(Decision.ASK, "no_grant", f"no grant covers an action of class {request.effect.value}")

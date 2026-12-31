"""Shared set-up for the computer-use core tests: the order desk, a fake clock, and a ready executor,
stepper and runner over one journal and one set of sessions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import pytest

from cuga.backend.computer_use import (
    Approval,
    Executor,
    Gate,
    GateRules,
    Journal,
    MemoryJournal,
    Profile,
    RunResult,
    SessionKey,
    SessionRegistry,
)
from cuga.backend.computer_use.runner import Runner
from cuga.backend.computer_use.stepper import Stepper
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen

CREDENTIALS = {
    "user": "clerk",
    "password": "open-sesame",  # pragma: allowlist secret
    "note": "a-reason-nobody-may-log",
}


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Ids:
    def __init__(self) -> None:
        self._last = 0

    def __call__(self) -> str:
        self._last += 1
        return f"id-{self._last}"


async def no_sleep(seconds: float) -> None:
    """The environment's waiting, without the waiting: every poll still lets the application tick once."""


class WatchedScreen(InMemoryTextScreen):
    """The in-memory environment, with a hook that runs just before a chosen action arrives."""

    def __init__(self, desk: "Desk", application: Any, **kwargs: Any) -> None:
        super().__init__(application, **kwargs)
        self._desk = desk

    async def act(self, action: Any, *, expected_version: int) -> Any:
        self._desk.acts += 1
        hook = self._desk.before_act.pop(self._desk.acts, None)
        if hook is not None:
            hook(self)
        return await super().act(action, expected_version=expected_version)


@dataclass
class Desk:
    """One conversation at the order desk, with everything a test needs to look inside."""

    app: OrderDesk
    sessions: SessionRegistry
    journal: Journal
    gate: Gate
    executor: Executor
    clock: Clock
    key: SessionKey
    profile: Profile
    stepper: Optional[Stepper] = None
    runner: Optional[Runner] = None
    environments: List[WatchedScreen] = field(default_factory=list)
    before_act: Dict[int, Callable[[WatchedScreen], None]] = field(default_factory=dict)
    acts: int = 0

    def make(self) -> WatchedScreen:
        environment = WatchedScreen(
            self, self.app, credentials=CREDENTIALS.__getitem__, settle_timeout=0.2, poll=0.05, sleep=no_sleep
        )
        self.environments.append(environment)
        return environment

    @property
    def opened(self) -> List[WatchedScreen]:
        """The environments that were opened, oldest first. The others were only asked for their actions."""
        return [e for e in self.environments if e.was_opened]

    @property
    def sent(self) -> List[Any]:
        """Every action that reached the application, over all sessions."""
        return [action for environment in self.environments for action in environment.sent]

    async def start(
        self,
        definition: Dict[str, Any] = desk_data.CANCEL_ORDER,
        params: Optional[Dict[str, Any]] = None,
        **more: Any,
    ) -> RunResult:
        if params is None:
            params = {"order": "1182", "reason": "the customer asked"}
        return await self.executor.start(
            self.key,
            environment=self.make,
            profile=self.profile,
            procedure=desk_data.procedure(definition),
            params=params,
            **more,
        )

    async def resume(self, **more: Any) -> RunResult:
        return await self.executor.resume(self.key, **more)

    async def approve(self, result: RunResult, *, by: str = "dana", **more: Any) -> RunResult:
        assert result.request is not None, f"nothing to approve: {result.status} {result.reason}"
        return await self.resume(approval=Approval(request=result.request.id, approved=True, by=by, **more))

    def kinds(self, run: str) -> List[str]:
        return [entry.kind for entry in self.journal.entries(run)]

    def entries(self, run: str, kind: str) -> List[Any]:
        return [entry for entry in self.journal.entries(run) if entry.kind == kind]


@pytest.fixture
def desk_factory() -> Callable[..., Desk]:
    # One counter for every desk of a test: a second desk on the same journal stands for the process
    # after a restart, and real ids never repeat from one process to the next.
    ids = Ids()

    def build(
        *,
        rules: Optional[GateRules] = None,
        app: Optional[OrderDesk] = None,
        journal: Optional[Journal] = None,
        conversation: str = "conversation-1",
        clock: Optional[Clock] = None,
        profile: Optional[Profile] = None,
        procedures: Optional[List[Dict[str, Any]]] = None,
        runner: Optional[Dict[str, Any]] = None,
        **executor_options: Any,
    ) -> Desk:
        clock = clock or Clock()
        sessions = SessionRegistry(clock=clock)
        journal = journal if journal is not None else MemoryJournal()
        # Most of these tests were written for the approval that is asked before anything is opened,
        # so that is what a desk has unless a test gives its own rules. The other ways of approving a
        # procedure, and the default among them, have tests of their own.
        gate = Gate(rules if rules is not None else GateRules(procedure_approval="at_start"))
        options = {"settle_timeout": 0.1, **executor_options}
        executor = Executor(sessions=sessions, journal=journal, gate=gate, clock=clock, new_id=ids, **options)
        made = Desk(
            app=app if app is not None else OrderDesk(),
            sessions=sessions,
            journal=journal,
            gate=gate,
            executor=executor,
            clock=clock,
            key=SessionKey("tenant", conversation, "order-desk"),
            profile=profile if profile is not None else desk_data.profile(),
        )
        made.stepper = Stepper(
            sessions=sessions,
            journal=journal,
            gate=gate,
            profile=made.profile,
            environment=lambda: made.make(),
            clock=clock,
            new_id=ids,
            settle_timeout=options["settle_timeout"],
        )
        offered = (
            procedures
            if procedures is not None
            else [desk_data.CANCEL_ORDER, desk_data.ORDER_STATUS, desk_data.NEW_ORDER]
        )
        made.runner = Runner(
            executor=executor,
            stepper=made.stepper,
            profile=made.profile,
            environment=lambda: made.make(),
            procedures=[desk_data.procedure(definition) for definition in offered],
            **(runner or {}),
        )
        return made

    return build


@pytest.fixture
def desk(desk_factory: Callable[..., Desk]) -> Desk:
    return desk_factory()

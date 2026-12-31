"""The checks every environment has to pass.

``check_environment`` runs them against any implementation of the contract,
also one that is written outside CUGA. The caller supplies a way to make a
fresh, unopened environment and one action that is known to change what the
start screen shows.

A check that fails raises ``ContractViolation`` with the name of the check.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, List, Optional

from ..environment import Environment, InvalidAction, SessionClosed, StaleObservation
from ..model import Action, Observation


class ContractViolation(AssertionError):
    def __init__(self, check: str, detail: str) -> None:
        super().__init__(f"{check}: {detail}")
        self.check = check


def _require(condition: bool, check: str, detail: str) -> None:
    if not condition:
        raise ContractViolation(check, detail)


async def _within(awaitable: Awaitable[Observation], seconds: float, check: str) -> Observation:
    try:
        return await asyncio.wait_for(awaitable, timeout=seconds)
    except asyncio.TimeoutError:
        raise ContractViolation(check, f"did not return within {seconds} seconds") from None


async def check_environment(
    make: Callable[[], Environment],
    *,
    change: Callable[[Observation], Action],
    longest_wait: float = 10.0,
) -> List[str]:
    """Run every check. Returns the names of the checks, in the order they ran."""
    passed: List[str] = []

    async def opened() -> tuple[Environment, Observation]:
        environment = make()
        return environment, await _within(environment.open(), longest_wait, "open_is_bounded")

    # The actions are known before anything is opened.
    specs = list(make().actions())
    names = [s.name for s in specs]
    _require(bool(specs), "actions_are_described", "the environment offers no action")
    _require(len(set(names)) == len(names), "actions_are_described", "two actions share a name")
    for spec in specs:
        _require(bool(spec.description), "actions_are_described", f"action {spec.name} has no description")
        params = [p.name for p in spec.params]
        _require(
            spec.target is None or spec.target in params,
            "actions_are_described",
            f"action {spec.name} names a target parameter it does not have",
        )
    passed.append("actions_are_described")

    environment, first = await opened()
    try:
        _require(first.version >= 1, "open_returns_a_state", "the first version must be 1 or more")
        _require(bool(first.digest), "open_returns_a_state", "the observation has no digest")
        ids = [e.id for e in first.elements]
        _require(len(set(ids)) == len(ids), "open_returns_a_state", "two elements share an id")
        passed.append("open_returns_a_state")

        again = await environment.observe()
        _require(
            (again.version, again.digest) == (first.version, first.digest),
            "observing_changes_nothing",
            "two observations in a row differ",
        )
        _require(
            [e.id for e in again.elements] == ids,
            "observing_changes_nothing",
            "element ids changed although the version did not",
        )
        passed.append("observing_changes_nothing")

        for wrong in (first.version - 1, first.version + 1):
            try:
                await environment.act(change(first), expected_version=wrong)
            except StaleObservation:
                pass
            else:
                raise ContractViolation(
                    "an_old_version_is_refused", f"an action for version {wrong} was accepted"
                )
        _require(
            (await environment.observe()).digest == first.digest,
            "an_old_version_is_refused",
            "a refused action changed the application",
        )
        passed.append("an_old_version_is_refused")

        try:
            await environment.act(Action("no-such-action"), expected_version=first.version)
        except InvalidAction:
            pass
        else:
            raise ContractViolation("an_invalid_action_is_refused", "an unknown action was accepted")
        targeted = next((s for s in specs if s.target is not None), None)
        if targeted is not None:
            try:
                await environment.act(
                    Action(targeted.name, {targeted.target: "no-such-element"}),
                    expected_version=first.version,
                )
            except InvalidAction:
                pass
            else:
                raise ContractViolation(
                    "an_invalid_action_is_refused", "an action on a missing element was accepted"
                )
        _require(
            (await environment.observe()).digest == first.digest,
            "an_invalid_action_is_refused",
            "a refused action changed the application",
        )
        passed.append("an_invalid_action_is_refused")

        after = await _within(
            environment.act(change(first), expected_version=first.version), longest_wait, "acting_is_bounded"
        )
        _require(
            after.digest != first.digest, "a_change_raises_the_version", "the change action changed nothing"
        )
        _require(
            after.version > first.version,
            "a_change_raises_the_version",
            "the content changed, the version did not",
        )
        seen = await environment.observe()
        _require(
            (seen.version, seen.digest) == (after.version, after.digest),
            "a_change_raises_the_version",
            "the state returned by the action is not the state observed right after it",
        )
        passed.append("a_change_raises_the_version")

        waited = await _within(environment.wait(timeout=0.01), longest_wait, "waiting_is_bounded")
        _require(waited.version >= after.version, "waiting_is_bounded", "the version went backwards")
        passed.append("waiting_is_bounded")
    finally:
        await environment.close()

    await environment.close()  # a second close is allowed
    for name, call in (
        ("observe", lambda: environment.observe()),
        ("act", lambda: environment.act(change(first), expected_version=first.version)),
    ):
        try:
            await call()
        except SessionClosed:
            continue
        except Exception as exc:  # noqa: BLE001 - the check reports which failure it saw
            raise ContractViolation(
                "a_closed_session_refuses", f"{name} raised {type(exc).__name__}"
            ) from exc
        raise ContractViolation("a_closed_session_refuses", f"{name} worked on a closed session")
    passed.append("a_closed_session_refuses")
    return passed


async def check_stall(
    make: Callable[[], Environment],
    *,
    stall: Callable[[Observation], Action],
    longest_wait: float = 10.0,
) -> Optional[Observation]:
    """An action after which the application never settles must still return, and say it is not stable."""
    environment = make()
    first = await environment.open()
    try:
        after = await _within(
            environment.act(stall(first), expected_version=first.version), longest_wait, "a_stall_is_reported"
        )
        _require(not after.stable, "a_stall_is_reported", "the observation claims to be stable")
        return after
    finally:
        await environment.close()

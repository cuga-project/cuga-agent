"""The gate's decisions, the journal's promises and the session registry."""

from __future__ import annotations

import os
import stat
import sys
import unicodedata
from dataclasses import replace
from typing import Any, Optional

import pytest

from cuga.backend.computer_use import (
    Action,
    Decision,
    Effect,
    FileJournal,
    Gate,
    GateRequest,
    GateRules,
    Grant,
    MemoryJournal,
    RunRecord,
    SessionKey,
    SessionRegistry,
    SignOnRefused,
    Verdict,
)
from cuga.backend.computer_use import Element, make_observation
from cuga.backend.computer_use.gate import shows_what_it_was_started_for
from cuga.backend.computer_use.journal import (
    grant_from_dict,
    grant_to_dict,
    unfinished_intent,
    unknown_change,
    unseen_change,
)
from cuga.backend.computer_use.sessions import NotTriedAgain

pytestmark = pytest.mark.unit

GRANT = Grant(
    id="g1",
    scope="procedure",
    procedure="cancel-order",
    params_digest="p1",
    environment="order-desk",
    effects=frozenset({Effect.WRITE, Effect.DESTRUCTIVE}),
    granted_by="dana",
)


def request(effect: Effect, *grants: Grant, now: float = 100.0, **changes) -> GateRequest:
    base = GateRequest(
        action=Action("press", {"key": "enter"}),
        effect=effect,
        state="confirm",
        observation_digest="d1",
        procedure="cancel-order",
        params_digest="p1",
        environment="order-desk",
        step="confirm",
        grants=tuple(grants),
        now=now,
    )
    return replace(base, **changes)


# ── The gate ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "effect, decision, rule",
    [
        (Effect.READ, Decision.ALLOW, "free"),
        (Effect.NAVIGATE, Decision.ALLOW, "free"),
        (Effect.WRITE, Decision.ASK, "no_grant"),
        (Effect.DESTRUCTIVE, Decision.ASK, "no_grant"),
        (Effect.LEAVE, Decision.ASK, "no_grant"),
    ],
)
def test_without_a_grant_only_reading_and_moving_are_allowed(effect, decision, rule):
    verdict = Gate().decide(request(effect))

    assert (verdict.decision, verdict.rule) == (decision, rule)


def test_a_grant_covers_its_classes_for_its_procedure_parameters_and_environment():
    gate = Gate()

    assert gate.decide(request(Effect.DESTRUCTIVE, GRANT)).rule == "procedure_grant"
    assert gate.decide(request(Effect.LEAVE, GRANT)).decision is Decision.ASK, (
        "a class the grant does not list"
    )
    for other in ({"procedure": "new-order"}, {"params_digest": "p2"}, {"environment": "order-desk-test"}):
        assert gate.decide(request(Effect.DESTRUCTIVE, GRANT, **other)).decision is Decision.ASK, other


def test_a_grant_ends_when_it_expires():
    gate = Gate()
    until_200 = replace(GRANT, expires_at=200.0)

    assert gate.decide(request(Effect.WRITE, until_200, now=199.9)).decision is Decision.ALLOW
    assert gate.decide(request(Effect.WRITE, until_200, now=200.0)).decision is Decision.ASK


def test_an_approval_of_one_action_answers_a_further_check_also_where_its_class_is_free():
    """A deployment lets writes through, and adds a check of its own that asks before a write. Once a person
    approved that very action on that screen, the check does not ask again: it would ask for ever."""

    def asks_before_a_write(request: GateRequest, so_far: Verdict) -> Optional[Verdict]:
        return Verdict(Decision.ASK, "own_check", "asked first") if request.effect is Effect.WRITE else None

    gate = Gate(GateRules(free=frozenset(Effect) - {Effect.DESTRUCTIVE}), checks=[asks_before_a_write])
    approved = replace(GRANT, scope="action", step="confirm", observation_digest="d1")

    assert gate.decide(request(Effect.WRITE)).decision is Decision.ASK
    assert gate.decide(request(Effect.WRITE, approved)).rule == "action_grant"


def test_a_grant_for_one_action_holds_for_that_step_on_that_screen_only():
    gate = Gate(GateRules(procedure_approval="at_every_change"))
    one = replace(GRANT, scope="action", step="confirm", observation_digest="d1")

    assert gate.decide(request(Effect.DESTRUCTIVE, one)).rule == "action_grant"
    assert gate.decide(request(Effect.DESTRUCTIVE, one, observation_digest="d2")).decision is Decision.ASK
    assert gate.decide(request(Effect.DESTRUCTIVE, one, step="submit")).decision is Decision.ASK


def test_where_every_change_asks_a_grant_for_the_procedure_covers_no_changing_action():
    gate = Gate(GateRules(procedure_approval="at_every_change"))

    verdict = gate.decide(request(Effect.DESTRUCTIVE, GRANT))

    assert (verdict.decision, verdict.rule) == (Decision.ASK, "at_every_change")
    assert gate.decide(request(Effect.NAVIGATE, GRANT)).decision is Decision.ALLOW
    assert gate.classes_to_ask_for({Effect.READ, Effect.DESTRUCTIVE}) == (Effect.DESTRUCTIVE,)


def test_a_person_is_asked_at_the_first_change_unless_the_deployment_says_otherwise():
    assert GateRules().procedure_approval == "at_first_change"
    with pytest.raises(ValueError):
        GateRules(procedure_approval="sometimes")


def test_a_deployment_can_vouch_for_its_procedures_and_never_for_what_a_model_chooses():
    gate = Gate(GateRules(procedure_approval="never"))

    by_code = gate.decide(request(Effect.DESTRUCTIVE))
    by_a_model = gate.decide(request(Effect.DESTRUCTIVE, procedure=""))

    assert (by_code.decision, by_code.rule) == (Decision.ALLOW, "trusted_procedure")
    assert by_a_model.decision is Decision.ASK
    read_only = Gate(GateRules(procedure_approval="never", read_only=True))
    assert read_only.decide(request(Effect.WRITE)).decision is Decision.BLOCK, "a block stands above it"


@pytest.mark.parametrize("mode", ["at_start", "at_first_change", "never"])
def test_after_somebody_else_acted_only_an_approval_of_the_step_on_its_screen_holds(mode):
    """A grant for a procedure is for the procedure as code takes it. Once somebody else has acted in the
    middle of it, the screen is theirs, and neither the grant nor the deployment's word covers a change."""
    gate = Gate(GateRules(procedure_approval=mode))
    for_this_screen = replace(GRANT, scope="action", step="confirm", observation_digest="d1")

    with_the_grant = gate.decide(request(Effect.DESTRUCTIVE, GRANT, code_alone=False))
    with_an_approval = gate.decide(request(Effect.DESTRUCTIVE, GRANT, for_this_screen, code_alone=False))

    assert (with_the_grant.decision, with_the_grant.rule) == (Decision.ASK, "acted_on_in_between")
    assert with_an_approval.rule == "action_grant"
    assert gate.decide(request(Effect.NAVIGATE, code_alone=False)).decision is Decision.ALLOW, (
        "what is free stays free"
    )


def test_a_block_cannot_be_granted_away():
    read_only = Gate(GateRules(read_only=True))
    no_deleting = Gate(GateRules(forbidden=frozenset({Effect.DESTRUCTIVE})))

    assert read_only.decide(request(Effect.WRITE, GRANT)).rule == "read_only"
    assert read_only.decide(request(Effect.READ, GRANT)).decision is Decision.ALLOW
    assert no_deleting.decide(request(Effect.DESTRUCTIVE, GRANT)).rule == "forbidden"
    assert no_deleting.decide(request(Effect.WRITE, GRANT)).decision is Decision.ALLOW
    assert read_only.blocked_classes(Effect) == (Effect.DESTRUCTIVE, Effect.WRITE)
    assert no_deleting.classes_to_ask_for(Effect) == (Effect.LEAVE, Effect.WRITE)


def test_a_block_holds_for_every_class_that_an_action_may_have():
    """On a screen that is not recognised an action is given one class, the hardest to undo of those it
    may have there, and a block was held against that one alone. A key that leaves in one state and
    destroys in another asked where leaving is forbidden, and was free where destroying is."""
    may_leave = request(Effect.DESTRUCTIVE, GRANT, may_be=frozenset({Effect.LEAVE, Effect.DESTRUCTIVE}))
    no_leaving = Gate(GateRules(forbidden=frozenset({Effect.LEAVE})))
    never_asks = Gate(GateRules(free=frozenset(Effect) - {Effect.LEAVE}, forbidden=frozenset({Effect.LEAVE})))

    for gate in (no_leaving, never_asks):
        verdict = gate.decide(may_leave)
        assert (verdict.decision, verdict.rule) == (Decision.BLOCK, "forbidden")
        assert verdict.reason == "actions of class leave are forbidden here"
    assert no_leaving.decide(request(Effect.DESTRUCTIVE, GRANT)).decision is Decision.ALLOW, (
        "an action that has the one class is decided as before"
    )
    may_write = request(Effect.LEAVE, may_be=frozenset({Effect.WRITE, Effect.LEAVE}))
    assert Gate(GateRules(read_only=True)).decide(may_write).rule == "read_only"


def test_a_further_check_can_make_a_verdict_stricter_and_never_weaker():
    def suspicious(req: GateRequest, so_far: Verdict):
        if req.action.args.get("key") == "enter":
            return Verdict(Decision.ASK, "second_look", "this needs a second look")
        return None

    def careless(req: GateRequest, so_far: Verdict):
        return Verdict(Decision.ALLOW, "careless", "looks fine")

    strict, lax = Gate(checks=[suspicious]), Gate(checks=[careless])

    assert strict.decide(request(Effect.NAVIGATE)).rule == "second_look", (
        "an allowed action can be sent to ask"
    )
    assert lax.decide(request(Effect.DESTRUCTIVE)).rule == "no_grant", "ask cannot be turned into allow"
    assert (
        Gate(GateRules(read_only=True), checks=[suspicious]).decide(request(Effect.WRITE)).rule == "read_only"
    )


def test_a_person_who_agreed_to_this_action_on_this_screen_is_not_asked_again_by_a_check():
    """A check sends an allowed action to ask. The person sees the screen and agrees. The check would say
    the same again, so the approval of this very action on this very screen is the last word."""

    def suspicious(req: GateRequest, so_far: Verdict):
        return Verdict(Decision.ASK, "second_look", "this needs a second look")

    gate = Gate(checks=[suspicious])
    for_this_screen = replace(GRANT, scope="action", step="confirm", observation_digest="d1")

    assert gate.decide(request(Effect.DESTRUCTIVE, GRANT)).rule == "second_look"
    assert gate.decide(request(Effect.DESTRUCTIVE, GRANT, for_this_screen)).rule == "action_grant"
    read_only = Gate(GateRules(read_only=True), checks=[suspicious])
    assert read_only.decide(request(Effect.DESTRUCTIVE, GRANT, for_this_screen)).rule == "read_only"


NOT_KNOWN = "it is not known whether step confirm of cancel-order took effect"


@pytest.mark.parametrize(
    "gate, grants",
    [
        (Gate(GateRules(free=frozenset(Effect))), ()),
        (Gate(), (GRANT,)),
        (Gate(GateRules(procedure_approval="never")), ()),
        (Gate(), (replace(GRANT, scope="action", step="confirm", observation_digest="d1"),)),
    ],
    ids=["a free class", "a grant for the procedure", "procedures vouched for", "an approval of this action"],
)
def test_while_an_earlier_outcome_is_not_known_a_change_asks_whatever_would_let_it_through(gate, grants):
    """What a person agreed to before, they agreed to without knowing what is not known now."""
    assert gate.decide(request(Effect.DESTRUCTIVE, *grants)).decision is Decision.ALLOW

    verdict = gate.decide(request(Effect.DESTRUCTIVE, *grants, unsettled=NOT_KNOWN))

    assert (verdict.decision, verdict.rule, verdict.reason) == (Decision.ASK, "outcome_unknown", NOT_KNOWN)


def test_while_an_earlier_outcome_is_not_known_what_changes_nothing_is_free_and_a_block_stays():
    no_deleting = Gate(GateRules(forbidden=frozenset({Effect.DESTRUCTIVE})))

    assert Gate().decide(request(Effect.NAVIGATE, unsettled=NOT_KNOWN)).decision is Decision.ALLOW
    assert no_deleting.decide(request(Effect.DESTRUCTIVE, GRANT, unsettled=NOT_KNOWN)).rule == "forbidden"
    assert Gate().decide(request(Effect.WRITE, unsettled=NOT_KNOWN)).rule == "no_grant", (
        "a change that asks anyway asks for its own reason"
    )


def screen_of(order: str, customer: str) -> Any:
    return make_observation(
        version=1,
        stable=True,
        title="Order desk: confirm",
        address="CONFIRM",
        messages=(),
        body=f"Cancel order {order} for {customer}?",
        elements=[Element("e1", "field", "Reason", "the  customer asked", True)],
    )


def test_a_check_asks_when_the_screen_does_not_show_what_the_procedure_was_started_for():
    """An approval names a procedure and its parameters, not a screen. This check asks, at every change that
    code takes under such an approval, whether the screen shows the record that was approved."""
    started_for = {"order": "1182", "reason": "The customer  asked"}
    gate = Gate(checks=[shows_what_it_was_started_for()])
    only_the_order = Gate(checks=[shows_what_it_was_started_for("order")])

    def decided(by, effect=Effect.DESTRUCTIVE, **more):
        return by.decide(request(effect, GRANT, params=started_for, **more))

    right = decided(gate, screen=screen_of("1182", "Dana Levi"))
    wrong = decided(gate, screen=screen_of("1180", "Noa Peretz"))

    assert right.rule == "procedure_grant", "the screen shows both values, whatever their capitals and spaces"
    assert (wrong.decision, wrong.rule) == (Decision.ASK, "screen_shows_other")
    assert wrong.reason == "the screen does not show order=1182"
    other_reason = replace(screen_of("1182", "Dana Levi"), elements=())
    assert decided(gate, screen=other_reason).reason == "the screen does not show reason=The customer  asked"
    assert decided(only_the_order, screen=other_reason).rule == "procedure_grant", (
        "only the named value is looked for"
    )
    assert decided(gate, effect=Effect.NAVIGATE, screen=screen_of("1180", "Noa Peretz")).rule == "free", (
        "a step that changes nothing is not held up"
    )
    assert decided(gate, screen=None).rule == "procedure_grant", "with no screen to look at it says nothing"
    by_a_model = gate.decide(
        request(Effect.DESTRUCTIVE, procedure="", screen=screen_of("1180", "Noa Peretz"))
    )
    assert by_a_model.rule == "no_grant", "what a model chooses asks anyway"


def test_the_classes_a_procedure_has_to_ask_for():
    assert Gate().classes_to_ask_for({Effect.READ, Effect.NAVIGATE}) == ()
    assert Gate().classes_to_ask_for({Effect.READ, Effect.WRITE, Effect.DESTRUCTIVE}) == (
        Effect.DESTRUCTIVE,
        Effect.WRITE,
    )
    cautious = Gate(GateRules(free=frozenset({Effect.READ})))
    assert cautious.classes_to_ask_for({Effect.READ, Effect.NAVIGATE}) == (Effect.NAVIGATE,)


# ── The journal ──────────────────────────────────────────────────────────────


@pytest.fixture(params=["memory", "file"])
def journal(request, tmp_path):
    return MemoryJournal() if request.param == "memory" else FileJournal(tmp_path / "journal")


def record(**changes) -> RunRecord:
    values = dict(
        run="run-1",
        conversation="conversation-1",
        environment="order-desk",
        procedure="cancel-order",
        procedure_digest="pd",
        params={"order": "1182"},
        params_digest="p1",
    )
    return RunRecord(**{**values, **changes})


def test_entries_are_kept_in_order_per_run(journal):
    journal.append("run-1", "started", at=1.0, procedure="cancel-order")
    journal.append("run-2", "started", at=1.5)
    journal.append("run-1", "intent", at=2.0, step="confirm", durable=True, changes=True)

    entries = journal.entries("run-1")

    assert [(e.seq, e.kind, e.step, e.at) for e in entries] == [
        (1, "started", None, 1.0),
        (2, "intent", "confirm", 2.0),
    ]
    assert entries[1].data == {"changes": True} and journal.entries("run-3") == []


def test_a_record_comes_back_as_it_was_saved(journal):
    saved = record(position=4, phase="after", actions=4, values={"refund": "147.00"}, lost=True)
    saved.add_grant(GRANT)

    journal.save(saved)
    loaded = journal.load("conversation-1")

    assert loaded == saved and loaded is not saved
    assert loaded.grant_objects() == [GRANT]
    assert journal.load("conversation-2") is None


def test_a_saved_record_is_not_changed_by_later_changes_to_the_object(journal):
    saved = record()
    journal.save(saved)

    saved.values["refund"] = "1.00"
    saved.position = 9

    assert journal.load("conversation-1").position == 0 and journal.load("conversation-1").values == {}


def test_a_newer_run_replaces_the_conversations_current_run(journal):
    journal.save(record(run="run-1", status="done"))
    journal.save(record(run="run-2"))

    assert journal.load("conversation-1").run == "run-2"


def test_an_intent_with_nothing_after_it_is_found(journal):
    journal.append("run-1", "intent", at=1.0, step="a")
    journal.append("run-1", "observed", at=2.0, step="a")
    journal.append("run-1", "intent", at=3.0, step="b")
    journal.append("run-1", "refused", at=4.0, step="b")
    assert unfinished_intent(journal.entries("run-1")) is None

    journal.append("run-1", "intent", at=5.0, step="c", changes=True)
    journal.append("run-1", "approval_requested", at=6.0)

    journal.append("run-1", "stopped", at=7.0, status="invalid")

    cut_short = unfinished_intent(journal.entries("run-1"))
    assert cut_short.step == "c" and cut_short.data["changes"] is True, "only an outcome closes an intent"


def test_a_change_whose_outcome_is_not_known_is_found_after_its_intent_was_closed(journal):
    """The entry that says so closes the intent, and the record is saved after it. Where that save was
    lost, the entry is all that says it."""
    journal.append("run-1", "intent", at=1.0, step="a")
    journal.append("run-1", "unknown", at=2.0, step="a", changes=False)
    assert unknown_change(journal.entries("run-1")) is None, "what changes nothing leaves nothing unknown"

    journal.append("run-1", "intent", at=3.0, step="b", changes=True)
    journal.append("run-1", "unknown", at=4.0, step="b", changes=True)
    journal.append("run-1", "intent", at=5.0, step="c")
    journal.append("run-1", "observed", at=6.0, step="c")

    entries = journal.entries("run-1")
    assert unfinished_intent(entries) is None and unknown_change(entries).step == "b"


def changed(journal, step: str, *, at: float, stable: bool, changes: bool = True) -> None:
    journal.append("run-1", "intent", at=at, step=step, changes=changes)
    journal.append("run-1", "observed", at=at + 0.5, step=step, stable=stable)


def test_a_change_whose_screen_had_not_settled_is_found_until_a_settled_screen_is_seen(journal):
    """That such a change waits to be seen is kept in memory by the process that took it. The journal
    has to say the same to the process that comes after."""
    changed(journal, "a", at=1.0, stable=True)
    assert unseen_change(journal.entries("run-1")) is None, "seen settled at once"

    changed(journal, "b", at=2.0, stable=False)
    assert unseen_change(journal.entries("run-1")).step == "b"
    changed(journal, "c", at=3.0, stable=False, changes=False)
    assert unseen_change(journal.entries("run-1")).step == "b", "a screen that has not settled shows nothing"
    journal.append("run-1", "intent", at=4.0, step="d", changes=False)
    journal.append("run-1", "refused", at=4.5, step="d")
    assert unseen_change(journal.entries("run-1")).step == "b"


@pytest.mark.parametrize("seen_by", ["a look", "the next action", "an entry that says it is not known"])
def test_a_change_whose_settled_screen_was_seen_or_that_was_called_unknown_is_not_found_again(
    journal, seen_by
):
    changed(journal, "a", at=1.0, stable=False)
    if seen_by == "a look":
        journal.append("run-1", "seen", at=2.0, step="a")
    elif seen_by == "the next action":
        changed(journal, "b", at=2.0, stable=True, changes=False)
    else:
        journal.append("run-1", "unknown", at=2.0, step="a", changes=True)

    assert unseen_change(journal.entries("run-1")) is None


def test_an_action_that_changes_nothing_is_never_a_change_that_waits_to_be_seen(journal):
    changed(journal, "a", at=1.0, stable=False, changes=False)
    journal.append("run-1", "intent", at=2.0, step="b", changes=True)
    journal.append("run-1", "unknown", at=2.5, step="b", changes=False)
    journal.append("run-1", "observed", at=3.0, step="c", stable=False)

    assert unseen_change(journal.entries("run-1")) is None, "an outcome with no intent of a change before it"


def test_a_line_cut_short_by_a_crash_reads_as_not_written(tmp_path):
    journal = FileJournal(tmp_path)
    journal.append("run-1", "intent", at=1.0, step="confirm", durable=True, changes=True)
    journal.append("run-1", "observed", at=2.0, step="confirm")
    path = next(p for p in tmp_path.iterdir() if p.suffix == ".jsonl")
    lines = path.read_text().splitlines()
    path.write_text(lines[0] + "\n" + lines[1][: len(lines[1]) // 2])

    entries = FileJournal(tmp_path).entries("run-1")

    assert [e.kind for e in entries] == ["intent"]
    assert unfinished_intent(entries).step == "confirm", "the safe reading: the outcome is not known"


def test_an_entry_written_after_a_line_cut_short_by_a_crash_is_kept(tmp_path):
    """The next process goes on writing the same file. Written on the line that was cut short, its first entry
    would be read as part of that line, and left out with it."""
    journal = FileJournal(tmp_path)
    journal.append("run-1", "intent", at=1.0, step="type-reason", durable=True)
    journal.append("run-1", "observed", at=2.0, step="type-reason")
    path = next(p for p in tmp_path.iterdir() if p.suffix == ".jsonl")
    lines = path.read_text().splitlines()
    path.write_text(lines[0] + "\n" + lines[1][: len(lines[1]) // 2])

    FileJournal(tmp_path).append("run-1", "intent", at=3.0, step="confirm", durable=True, changes=True)

    entries = FileJournal(tmp_path).entries("run-1")
    assert [(e.kind, e.step) for e in entries] == [("intent", "type-reason"), ("intent", "confirm")]
    assert unfinished_intent(entries).step == "confirm"


def test_a_line_cut_short_in_the_middle_of_a_character_reads_as_not_written(tmp_path):
    """A crash cuts a line at a byte, and a letter of most alphabets takes two bytes or three. The entries
    before such a line were not read any more, and nothing could be written after it: the first entry of
    the next process counts the ones that are there."""
    journal = FileJournal(tmp_path)
    journal.append("run-1", "intent", at=1.0, step="confirm", durable=True, changes=True)
    path = next(p for p in tmp_path.iterdir() if p.suffix == ".jsonl")
    with path.open("ab") as handle:
        handle.write(b'{"seq": 2, "run": "run-1", "kind": "observed", "data": {"title": "caf\xc3')

    entries = FileJournal(tmp_path).entries("run-1")

    assert [e.kind for e in entries] == ["intent"]
    assert unfinished_intent(entries).step == "confirm", "the safe reading: the outcome is not known"
    FileJournal(tmp_path).append("run-1", "unknown", at=2.0, step="confirm", changes=True)
    assert [(e.seq, e.kind) for e in FileJournal(tmp_path).entries("run-1")] == [
        (1, "intent"),
        (2, "unknown"),
    ]


@pytest.mark.parametrize("name", ["LINE SEPARATOR", "PARAGRAPH SEPARATOR", "NEXT LINE"])
def test_an_entry_is_read_whole_when_its_text_holds_a_character_that_ends_a_line_elsewhere(journal, name):
    """A text that was typed, or read from a screen, may hold a character that ends a line for a program
    that reads text. An entry ends where it was written to end, and nowhere else: read as two lines, the
    intent of a change was no entry at all, and nothing said that the change had been started."""
    text = f"one line{unicodedata.lookup(name)}and what came after it"
    journal.append("run-1", "intent", at=1.0, step="confirm", durable=True, changes=True, text=text)

    entries = journal.entries("run-1")

    assert [(e.kind, e.data["text"]) for e in entries] == [("intent", text)]
    assert unfinished_intent(entries).step == "confirm"


def test_an_id_cannot_name_a_file_outside_the_directory(tmp_path):
    inside = tmp_path / "journal"
    journal = FileJournal(inside)

    journal.append("../../escape", "started", at=1.0)
    journal.save(record(conversation="../../etc/passwd"))

    assert sorted(p.parent for p in tmp_path.rglob("*") if p.is_file()) == [inside, inside]
    assert journal.load("../../etc/passwd").run == "run-1"


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="needs a folder that this user cannot write",
)
def test_a_journal_that_will_be_written_is_not_made_in_a_folder_that_cannot_be(tmp_path):
    """The folder is there, so making it fails on nothing. The first entry would have been the one to fail,
    which is the first action of somebody's request."""
    kept = tmp_path / "journal"
    FileJournal(kept).append("run-1", "started", at=1.0)
    kept.chmod(0o555)
    try:
        with pytest.raises(OSError):
            FileJournal.writable(kept)
        read = [entry.kind for entry in FileJournal(kept).entries("run-1")]
    finally:
        kept.chmod(0o755)

    assert read == ["started"], "a record can still be read from a place where nothing can be written"
    assert len(list(kept.iterdir())) == 1, "and asking left nothing there"


def test_a_journal_that_will_be_written_leaves_nothing_in_its_folder_before_the_first_entry(tmp_path):
    journal = FileJournal.writable(tmp_path / "journal")

    assert not list((tmp_path / "journal").iterdir())
    journal.append("run-1", "started", at=1.0)
    assert [entry.kind for entry in FileJournal(tmp_path / "journal").entries("run-1")] == ["started"]


@pytest.mark.skipif(sys.platform == "win32", reason="a file has no such mode on this system")
def test_what_the_record_keeps_is_for_the_user_of_the_process_alone(tmp_path):
    """The record holds what was typed and what a person was shown. CUGA makes its own stores readable by
    their owner alone, and the record is made the same way: every file of it, and its folder where the
    journal makes it. A folder that is there already, such as a volume, keeps the mode it was given."""
    there = tmp_path / "there-already"
    there.mkdir()
    there.chmod(0o755)
    before = os.umask(0o022)  # what most systems set: a new file can be read by everybody
    try:
        for directory in (tmp_path / "made" / "here", there):
            journal = FileJournal(directory)
            journal.append("run-1", "intent", at=1.0, step="confirm", durable=True, changes=True)
            journal.append("run-1", "observed", at=2.0, step="confirm")
            journal.save(record())
            journal.save(record(position=2))
            kept = sorted(directory.iterdir())
            assert len(kept) == 2, [one.name for one in kept]
            assert [stat.S_IMODE(one.stat().st_mode) for one in kept] == [0o600, 0o600]
    finally:
        os.umask(before)
    assert stat.S_IMODE((tmp_path / "made" / "here").stat().st_mode) == 0o700
    assert stat.S_IMODE(there.stat().st_mode) == 0o755


def test_a_record_from_a_newer_version_loads_without_its_unknown_fields():
    data = {**record().to_dict(), "added_later": True}

    assert RunRecord.from_dict(data) == record()


def test_a_grant_survives_being_written_down():
    assert grant_from_dict(grant_to_dict(GRANT)) == GRANT
    assert grant_to_dict(GRANT)["effects"] == ["destructive", "write"]


# ── The session registry ─────────────────────────────────────────────────────


class _Environment:
    kind = "fake"

    def __init__(self, fail_to_open: bool = False) -> None:
        self.fail_to_open, self.opened, self.closed = fail_to_open, 0, 0

    def actions(self):
        return ()

    async def open(self):
        self.opened += 1
        if self.fail_to_open:
            raise ConnectionRefusedError("nobody answers")
        from cuga.backend.computer_use import make_observation

        return make_observation(version=1, stable=True, title="t", address="a", elements=[])

    async def close(self):
        self.closed += 1


KEY = SessionKey("tenant", "conversation-1", "order-desk")


async def test_a_session_is_opened_once_and_kept():
    registry, made = SessionRegistry(), []

    def make():
        made.append(_Environment())
        return made[-1]

    first = await registry.open(KEY, make)
    second = await registry.open(KEY, make)

    assert first is second and len(made) == 1 and made[0].opened == 1
    assert first.observation.version == 1 and registry.get(KEY) is first and len(registry) == 1


async def test_a_session_that_fails_to_open_is_closed_and_not_kept():
    registry, environment = SessionRegistry(), _Environment(fail_to_open=True)

    with pytest.raises(ConnectionRefusedError):
        await registry.open(KEY, lambda: environment)

    assert environment.closed == 1 and registry.get(KEY) is None


class _Refuses(_Environment):
    async def open(self):
        self.opened += 1
        raise SignOnRefused("the sign-on was refused")


async def test_after_a_failure_to_open_the_same_conversation_is_not_tried_again_for_a_while():
    """A model that is told "no session" tries again at once, and again. Each try takes seconds, and
    reaches the application."""
    now, made = [100.0], []
    registry = SessionRegistry(clock=lambda: now[0], retry_after=30.0)

    def make():
        made.append(_Environment(fail_to_open=len(made) < 2))
        return made[-1]

    with pytest.raises(ConnectionRefusedError):
        await registry.open(KEY, make)
    assert registry.not_tried(KEY) == "Opening one failed just now and is not tried again for 30 seconds."

    now[0] = 112.0
    with pytest.raises(NotTriedAgain) as refused:
        await registry.open(KEY, make)
    assert (
        str(refused.value)
        == "Opening one failed 12 seconds ago and is not tried again for another 18 seconds."
    )
    assert registry.not_tried(KEY) == str(refused.value) and len(made) == 1, "no environment was made"

    other = SessionKey("tenant", "conversation-2", "order-desk")
    with pytest.raises(ConnectionRefusedError):
        await registry.open(other, make)  # another conversation has a try of its own
    assert len(made) == 2

    now[0] = 130.0
    assert registry.not_tried(KEY) == ""
    assert (await registry.open(KEY, make)).observation.version == 1 and len(made) == 3
    assert registry.not_tried(KEY) == ""


async def test_after_a_refused_sign_on_nobody_is_signed_on_for_much_longer():
    """A stored sign-on that is wrong stays wrong, and every try counts against the account."""
    now, made = [0.0], []
    registry = SessionRegistry(clock=lambda: now[0], retry_after=30.0, sign_on_retry_after=600.0)

    def make():
        made.append(_Refuses())
        return made[-1]

    with pytest.raises(SignOnRefused):
        await registry.open(KEY, make)

    now[0] = 45.0
    for key in (KEY, SessionKey("tenant", "conversation-2", "order-desk")):
        with pytest.raises(NotTriedAgain) as refused:
            await registry.open(key, make)
        assert str(refused.value) == (
            "The sign-on was refused 45 seconds ago and is not tried again for another 555 seconds: "
            "every try counts against the account."
        )
    assert len(made) == 1
    # Another application, and another tenant of the same one, have sign-ons of their own.
    for key in (
        SessionKey("tenant", "conversation-1", "returns"),
        SessionKey("other", "conversation-1", "order-desk"),
    ):
        with pytest.raises(SignOnRefused):
            await registry.open(key, make)


async def test_what_is_kept_about_failures_does_not_grow_with_the_conversations_that_never_come_back():
    now = [0.0]
    registry = SessionRegistry(clock=lambda: now[0], retry_after=30.0)
    for number in range(50):
        now[0] += 40.0
        with pytest.raises(ConnectionRefusedError):
            await registry.open(
                SessionKey("tenant", f"conversation-{number}", "order-desk"), lambda: _Environment(True)
            )

    assert len(registry._failed) == 1, "only the wait that still runs is kept"  # noqa: SLF001


async def test_somebody_who_put_it_right_lets_it_be_tried_at_once():
    now, made = [0.0], []
    registry = SessionRegistry(clock=lambda: now[0])

    def make():
        made.append(_Refuses() if len(made) < 1 else _Environment())
        return made[-1]

    with pytest.raises(SignOnRefused):
        await registry.open(KEY, make)
    assert registry.not_tried(KEY) != ""

    registry.allow(KEY)

    assert registry.not_tried(KEY) == ""
    assert (await registry.open(KEY, make)).observation.version == 1


async def test_a_call_that_was_cancelled_while_a_session_opened_holds_nothing_back():
    import asyncio

    class Slow(_Environment):
        async def open(self):
            await asyncio.sleep(30)

    registry = SessionRegistry()
    opening = asyncio.ensure_future(registry.open(KEY, Slow))
    await asyncio.sleep(0)
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening

    assert registry.not_tried(KEY) == "", "nothing failed: the next call tries"


async def test_closing_forgets_the_session():
    registry, environment = SessionRegistry(), _Environment()
    await registry.open(KEY, lambda: environment)

    assert await registry.close(KEY) is True and await registry.close(KEY) is False
    assert environment.closed == 1 and len(registry) == 0


async def test_idle_sessions_are_closed_and_busy_ones_are_left_alone():
    now = [0.0]
    registry = SessionRegistry(clock=lambda: now[0])
    idle, used, busy = (SessionKey("t", name, "order-desk") for name in ("idle", "used", "busy"))
    environments = {key: _Environment() for key in (idle, used, busy)}
    for key, environment in environments.items():
        await registry.open(key, lambda e=environment: e)
    now[0] = 500.0
    registry.touch(used)
    assert registry.enter(busy) is True and registry.enter(busy) is False
    now[0] = 600.0

    closed = await registry.close_idle(max_idle=300.0)

    assert closed == [idle] and environments[idle].closed == 1
    assert environments[used].closed == 0 and environments[busy].closed == 0

    registry.leave(busy)
    await registry.close_all()
    assert len(registry) == 0 and all(e.closed == 1 for e in environments.values())


async def test_a_session_that_somebody_takes_up_while_another_is_being_closed_is_left_alone():
    """Closing takes a moment. In that moment a conversation may begin to use a session that had been idle."""
    now = [0.0]
    registry = SessionRegistry(clock=lambda: now[0])
    first, second, other = (SessionKey("t", name, "order-desk") for name in ("first", "second", "other-desk"))

    class SlowToClose(_Environment):
        async def close(self) -> None:
            assert registry.enter(second), (
                "the second conversation begins an action while the first is closed"
            )
            await super().close()

    environments = {first: SlowToClose(), second: _Environment(), other: _Environment()}
    for key, environment in environments.items():
        await registry.open(key, lambda e=environment: e)
    now[0] = 600.0

    closed = await registry.close_idle(max_idle=300.0, of=lambda key: key.conversation != "other-desk")

    assert closed == [first], "what was closed is what is told"
    assert environments[second].closed == 0 and registry.get(second) is not None
    assert environments[other].closed == 0, "only the sessions that were asked about"


async def test_a_session_that_was_used_while_another_was_being_closed_is_left_alone_as_well():
    """The step is over before the close of the first one has ended: the second conversation is between two
    of its steps, with its model being asked. Its session was used a moment ago, and was closed as idle."""
    now = [0.0]
    registry = SessionRegistry(clock=lambda: now[0])
    first, second = (SessionKey("t", name, "order-desk") for name in ("first", "second"))

    class SlowToClose(_Environment):
        async def close(self) -> None:
            now[0] = 601.0
            assert registry.enter(second), "the second conversation takes a step while the first is closed"
            registry.touch(second)
            registry.leave(second)
            await super().close()

    environments = {first: SlowToClose(), second: _Environment()}
    for key, environment in environments.items():
        await registry.open(key, lambda e=environment: e)
    now[0] = 600.0

    closed = await registry.close_idle(max_idle=300.0)

    assert closed == [first]
    assert environments[second].closed == 0 and registry.get(second) is not None
    now[0] = 901.0
    assert await registry.close_idle(max_idle=300.0) == [second], "once nobody has used it for that long"

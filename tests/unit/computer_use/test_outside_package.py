"""A kind of environment and an environment that come from a separate package.

The package is written into a temporary folder here, with the two entry
points a real one would have in its own metadata. Nothing in CUGA names it.
It brings a kind of application that CUGA does not ship, a pad of notes, and
the files of one site of that kind. The core runs it unchanged: a procedure by
code, single actions that somebody chose, the gate, and the contract checks.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from cuga.backend.computer_use import Action, SessionKey, kinds
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.files import check, load
from cuga.backend.computer_use.runner import CONFIRM
from cuga.backend.computer_use.stepper import ACTED, APPROVAL_NEEDED
from cuga.backend.computer_use.testing.contract import check_environment

pytestmark = pytest.mark.unit

KIND = '''
"""A pad of notes, as a kind of environment. This is all the code a new kind needs."""
from pathlib import Path

from cuga.backend.computer_use import ActionSpec, Effect, Element, ParamSpec, make_observation
from cuga.backend.computer_use.environment import InvalidAction, SessionClosed, StaleObservation
from cuga.backend.computer_use.kinds import Source
from cuga.backend.computer_use.model import content_digest

PADS = {}  # the notes of every pad, by its name, so that whoever made a pad can look into it

WRITE = ActionSpec("write", "Put text into the line for a new note.", (ParamSpec("element", "The id of the line."), ParamSpec("text", "The text.")), Effect.READ, target="element")
KEEP = ActionSpec("keep", "Keep the line as a note.", (), Effect.WRITE)
CLEAR = ActionSpec("clear", "Throw every note away.", (), Effect.DESTRUCTIVE)


class Pad:
    kind = "notes"

    def __init__(self, notes, title):
        self._notes, self._title, self._line, self._said = notes, title, "", ""
        self._open, self._version, self._digest = False, 0, ""

    def actions(self):
        return (WRITE, KEEP, CLEAR)

    async def open(self):
        self._open = True
        return self._seen()

    async def observe(self):
        self._require()
        return self._seen()

    async def act(self, action, *, expected_version):
        self._require()
        current = self._seen()
        if expected_version != current.version:
            raise StaleObservation(expected_version, current.version)
        if action.name == "write":
            if current.element(str(action.args.get("element"))) is None:
                raise InvalidAction("there is no such line")
            self._line, self._said = str(action.args["text"]), ""
        elif action.name == "keep":
            if not self._line:
                raise InvalidAction("there is nothing in the line")
            self._notes.append(self._line)
            self._said, self._line = f"Kept: {self._line}", ""
        elif action.name == "clear":
            self._notes.clear()
            self._said = "The pad is empty"
        else:
            raise InvalidAction(f"unknown action {action.name!r}")
        return self._seen()

    async def wait(self, *, timeout):
        self._require()
        return self._seen()

    async def close(self):
        self._open = False

    def _require(self):
        if not self._open:
            raise SessionClosed("the pad is not open")

    def _seen(self):
        elements = [Element("e1", "field", "New note", self._line, True)]
        elements += [Element(f"e{n}", "row", str(n - 1), note) for n, note in enumerate(self._notes, start=2)]
        messages = (self._said,) if self._said else ()
        digest = content_digest(self._title, "pad", elements, messages)
        if digest != self._digest:
            self._version, self._digest = self._version + 1, digest
        return make_observation(version=self._version, stable=True, title=self._title, address="pad", elements=elements, messages=messages)


def source(settings, credentials=None):
    notes = PADS.setdefault(settings.get("pad", "pad"), [])
    return Source(make=lambda: Pad(notes, settings.get("title", "Notes")))


def check(settings):
    known = {"pad", "title", "settle_seconds"}
    return [f"the notes kind has no setting {name!r}" for name in settings if name not in known]


source.check = check


def team_notes():
    """Where the files of the environment that this package brings are."""
    return Path(__file__).parent / "team_notes_files"
'''
SITE = "kind: notes\npad: team\ntitle: Team notes\n"
PROFILE = """signatures:
  - state: pad
    title: Team notes
effects:
  - {state: pad, action: keep, effect: write}
"""
ADD_NOTE = """name: add-note
description: Keep one note on the pad.
params:
  text: {description: The note.}
effects: [read, write]
steps:
  - id: write
    expect: pad
    action: {name: write, target: {role: field, name: New note}, args: {text: "${text}"}}
  - id: keep
    expect: pad
    action: {name: keep}
    then: pad
    checks:
      - message: {pattern: "Kept: ${text}"}
"""
ENTRY_POINTS = """[cuga.computer_use.kinds]
notes = outside_notes_kind:source

[cuga.computer_use.environments]
team-notes = outside_notes_kind:team_notes
"""


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A package that was installed next to CUGA: its module, its files, and the metadata that names its entry points."""
    (tmp_path / "outside_notes_kind.py").write_text(KIND)
    files = tmp_path / "team_notes_files"
    (files / "procedures").mkdir(parents=True)
    (files / "site.yaml").write_text(SITE)
    (files / "profile.yaml").write_text(PROFILE)
    (files / "procedures" / "add-note.yaml").write_text(ADD_NOTE)
    metadata = tmp_path / "outside_notes-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: outside-notes\nVersion: 1.0\n")
    (metadata / "entry_points.txt").write_text(ENTRY_POINTS)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    yield tmp_path
    sys.modules.pop("outside_notes_kind", None)


def test_the_core_does_not_name_the_package_or_its_kind():
    core = Path(importlib.import_module("cuga.backend.computer_use").__file__).parent
    named = [
        p.name for p in core.rglob("*.py") if "outside_notes" in p.read_text() or '"notes"' in p.read_text()
    ]

    assert named == []
    assert "notes" not in kinds.known(), "and without the package there is no such kind"


def test_a_package_adds_a_kind_and_an_environment_by_naming_them_in_its_entry_points(package):
    assert "notes" in kinds.known()
    assert check("team-notes") == [], "found by the name the package gave it"

    loaded = load("team-notes")

    assert (loaded.name, loaded.site.kind, loaded.profile.states) == ("team_notes_files", "notes", ("pad",))
    assert [p.name for p in loaded.procedures] == ["add-note"]
    assert loaded.folder == package / "team_notes_files"


def test_the_kind_of_a_package_checks_its_own_settings(package, tmp_path):
    folder = tmp_path / "another-pad"
    folder.mkdir()
    (folder / "site.yaml").write_text("kind: notes\nink: blue\n")

    assert [str(p) for p in check(folder)] == ["site.yaml: the notes kind has no setting 'ink'"]


async def test_the_kind_of_a_package_passes_the_checks_every_environment_has_to_pass(package):
    made = kinds.source("notes", {"pad": "checked"}).make

    passed = await check_environment(
        made, change=lambda seen: Action("write", {"element": seen.elements[0].id, "text": "milk"})
    )

    assert passed == [
        "actions_are_described",
        "open_returns_a_state",
        "observing_changes_nothing",
        "an_old_version_is_refused",
        "an_invalid_action_is_refused",
        "a_change_raises_the_version",
        "waiting_is_bounded",
        "a_closed_session_refuses",
    ]


async def test_the_core_runs_a_procedure_and_single_actions_on_a_kind_it_was_never_told_about(package):
    """No line of the core was changed for this kind: the executor, the stepper, the runner, the gate and the
    adapter are the ones that run the web and the text screens."""
    use = ComputerUse.from_folder("team-notes")
    pad = importlib.import_module("outside_notes_kind").PADS["team"]
    key = SessionKey("", "conversation-1", "team_notes_files")

    asked = await use.runner.start(key, "add-note", {"text": "order more paper"})
    assert asked.next == CONFIRM and pad == [], asked.text
    assert "Its step keep comes next: keep, in state pad." in use.runner.pending(key).summary
    done = await use.runner.confirm(key, use.runner.pending(key).id, by="dana")

    assert done.done and pad == ["order more paper"], done.text
    assert [tool.name for tool in use.tools()] == [
        "notes_look",
        "notes_write",
        "notes_keep",
        "notes_clear",
        "notes_run_add_note",
        "notes_continue",
        "notes_confirm",
    ], "the tools are made from what the kind says it can do"

    # Single actions, as a model takes them: writing changes nothing, clearing the pad asks.
    await use.stepper.look(key)
    line = use.stepper.view(key)[0].elements[0].id
    written = await use.stepper.act(key, "write", {"element": line, "text": "call the printer"})
    use.stepper.view(key)
    cleared = await use.stepper.act(key, "clear", {})
    await use.aclose()

    assert written.outcome == ACTED and cleared.outcome == APPROVAL_NEEDED
    assert "It may change data in a way that is hard to undo." in cleared.request.summary
    assert pad == ["order more paper"], "nothing was thrown away while a person decides"

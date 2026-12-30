"""The journal: what a run did, written down as it happens.

Two things are kept. The record of a run says where it stands: the step, the
grants, the values it captured. The entries say what happened, in order, and
are only ever appended.

Before an action that changes something is sent, an ``intent`` entry is written
and, for a durable journal, forced to disk. After the action, an ``observed``,
``refused`` or ``unknown`` entry follows. An ``intent`` with nothing after it
means the process stopped in between: whether the action took effect is not
known, and it must not be repeated.

The entries are what happened. The record is where the run believes it stands,
and it is saved a moment after the entry it follows. When the two disagree, the
entries are right.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Protocol

from .gate import Grant
from .model import Effect

# Entries that close an ``intent``.
OUTCOMES = ("observed", "refused", "unknown")


@dataclass(frozen=True, slots=True)
class Entry:
    seq: int
    run: str
    kind: str
    at: float
    step: Optional[str] = None
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RunRecord:
    """Where one run stands. JSON values only, so it can be saved anywhere."""

    run: str
    conversation: str
    environment: str
    procedure: str
    procedure_digest: str
    params: Dict[str, str]
    params_digest: str
    status: str = "running"
    reason: str = ""
    position: int = 0
    # "before": the step has not acted. "after": its action is done and its checks are still to be
    # made. "unsure": an action that changes nothing was cut short.
    phase: str = "before"
    actions: int = 0
    values: Dict[str, str] = field(default_factory=dict)
    grants: List[Dict[str, Any]] = field(default_factory=list)
    pending: Optional[Dict[str, Any]] = None
    started_at: float = 0.0
    at_step: Optional[str] = None  # the step the run stopped at, when it is not running
    lost: bool = False  # the session that held the earlier steps is gone
    # The session the run's steps were taken in. Empty in a record of an older version: such a run
    # finds any session it goes on in to be another one.
    session: str = ""
    before_digest: Optional[str] = None  # the screen before a step that was cut short
    # Somebody else acted on the application in the middle of this run. Until a person has agreed
    # to the next step that changes something, with its screen in front of them, no grant for the
    # procedure covers such a step.
    touched: bool = False
    # The grant for the rest of the procedure that an approval given at a step brings with it. It
    # is added once that step has been taken.
    grant_after: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RunRecord":
        """Build a record from saved data. A key this version does not know is ignored."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    def add_grant(self, grant: Grant) -> None:
        self.grants.append(grant_to_dict(grant))

    def grant_objects(self) -> List[Grant]:
        return [grant_from_dict(g) for g in self.grants]


def grant_to_dict(grant: Grant) -> Dict[str, Any]:
    data = asdict(grant)
    data["effects"] = sorted(e.value for e in grant.effects)
    return data


def grant_from_dict(data: Mapping[str, Any]) -> Grant:
    return Grant(**{**data, "effects": frozenset(Effect(e) for e in data["effects"])})


def params_digest(params: Mapping[str, str]) -> str:
    encoded = json.dumps(dict(sorted(params.items())), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def where(observation: Any, state: Optional[str], most: int = 300) -> Dict[str, Any]:
    """Where a screen is, for an entry: the name of its state when it has one, its title and its address."""
    return {"state": state, "title": observation.title[:most], "address": observation.address[:most]}


_LOG = logging.getLogger("cuga.computer_use")


def what_it_said(failure: BaseException, most: int = 200) -> str:
    """What an environment raised, for whoever has to put it right: its kind and the first line of its
    message. Only the first line, and no more than ``most`` characters: a library may list below its
    message what it was doing, and what it was typing with it."""
    first = next((line.strip() for line in str(failure).splitlines() if line.strip()), "")
    said = f"{type(failure).__name__}: {first}" if first else type(failure).__name__
    return said if len(said) <= most else said[: most - 3] + "..."


def told(environment: str, what: str, failure: BaseException) -> str:
    """Write a failure of an environment to the log, and return what it said for the journal. The one who
    chose the action is told the kind of failure only, which says nothing of the deployment."""
    said = what_it_said(failure)
    _LOG.warning("%s: %s: %s", environment, what, said)
    return said


def unfinished_intent(entries: List[Entry]) -> Optional[Entry]:
    """The last ``intent`` that no outcome entry closed, if there is one."""
    open_intent: Optional[Entry] = None
    for entry in entries:
        if entry.kind == "intent":
            open_intent = entry
        elif entry.kind in OUTCOMES:
            open_intent = None
    return open_intent


def unknown_change(entries: List[Entry]) -> Optional[Entry]:
    """The last ``unknown`` entry of an action that changes something, if there is one.

    Such an entry closes its ``intent``, and the record that says the outcome is not known is saved
    after it. Where that save was lost, the entry is all that says it.
    """
    found: Optional[Entry] = None
    for entry in entries:
        if entry.kind == "unknown" and entry.data.get("changes"):
            found = entry
    return found


def unseen_change(entries: List[Entry]) -> Optional[Entry]:
    """The outcome of the last action that changes something whose screen had not settled when it was
    read, where no entry after it says that a settled screen was seen, or that the outcome is not known.

    What such a change did is known once a settled screen is seen, and until then only the process that
    took it remembers that it waits. A process that ends first leaves this entry as all that says it.
    """
    changes, found = False, None
    for entry in entries:
        if entry.kind == "intent":
            changes = bool(entry.data.get("changes"))
            continue
        if entry.kind == "observed" and not entry.data.get("stable"):
            found = entry if changes else found
        elif entry.kind in ("observed", "seen") or (entry.kind == "unknown" and entry.data.get("changes")):
            found = None
        if entry.kind in OUTCOMES:
            changes = False
    return found


class Journal(Protocol):
    def append(
        self,
        run: str,
        kind: str,
        *,
        at: float,
        step: Optional[str] = None,
        durable: bool = False,
        **data: Any,
    ) -> Entry:
        """Add one entry. With ``durable`` it is safely stored before the call returns."""

    def entries(self, run: str) -> List[Entry]:
        """Every entry of one run, oldest first."""

    def save(self, record: RunRecord) -> None:
        """Store where a run stands. It becomes the current run of its conversation."""

    def load(self, conversation: str) -> Optional[RunRecord]:
        """The current run of a conversation, if it has one."""


class MemoryJournal:
    """A journal that lives in memory. For tests and for runs that need not survive the process."""

    def __init__(self) -> None:
        self._entries: Dict[str, List[Entry]] = {}
        self._records: Dict[str, Dict[str, Any]] = {}

    def append(
        self,
        run: str,
        kind: str,
        *,
        at: float,
        step: Optional[str] = None,
        durable: bool = False,
        **data: Any,
    ) -> Entry:
        entries = self._entries.setdefault(run, [])
        entry = Entry(seq=len(entries) + 1, run=run, kind=kind, at=at, step=step, data=dict(data))
        entries.append(entry)
        return entry

    def entries(self, run: str) -> List[Entry]:
        return list(self._entries.get(run, []))

    def save(self, record: RunRecord) -> None:
        self._records[record.conversation] = json.loads(json.dumps(record.to_dict()))

    def load(self, conversation: str) -> Optional[RunRecord]:
        data = self._records.get(conversation)
        return RunRecord.from_dict(json.loads(json.dumps(data))) if data is not None else None


def _ends_unfinished(path: Path) -> bool:
    """True when the file ends in the middle of a line."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    with path.open("rb") as handle:
        handle.seek(-1, os.SEEK_END)
        return handle.read(1) != b"\n"


def _for_its_owner(path: Path, how: int) -> int:
    """``path`` opened for writing, and made for the user of this process alone when it is made here."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | how, 0o600)


class FileJournal:
    """A journal in a directory: one line-per-entry file per run and one record file per conversation.

    File names are derived from digests of the run and conversation ids, so an
    id can never name a path outside the directory.

    The files hold what was typed and what a person was shown, so each is made for
    the user of this process alone, as CUGA makes its own stores, and so is the
    directory where the journal makes it. A directory that is there already, such
    as a volume, keeps the mode it was given.
    """

    def __init__(self, directory: Path) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._count: Dict[str, int] = {}

    @classmethod
    def writable(cls, directory: Path) -> "FileJournal":
        """A journal that is going to be written. Raises ``OSError`` when the directory cannot be made, or
        is there and cannot be written, such as a volume of another user: making the journal fails on
        nothing then, and the first entry would fail instead, which is the first action of somebody's
        request. A journal that is only read is made as usual, also where nothing can be written."""
        journal = cls(directory)
        with tempfile.TemporaryFile(dir=journal._dir):
            pass
        return journal

    @staticmethod
    def _name(identifier: str) -> str:
        return hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:24]

    def _entries_file(self, run: str) -> Path:
        return self._dir / f"run-{self._name(run)}.jsonl"

    def _record_file(self, conversation: str) -> Path:
        return self._dir / f"conversation-{self._name(conversation)}.json"

    def append(
        self,
        run: str,
        kind: str,
        *,
        at: float,
        step: Optional[str] = None,
        durable: bool = False,
        **data: Any,
    ) -> Entry:
        path = self._entries_file(run)
        first_here = run not in self._count
        if first_here:
            self._count[run] = len(self.entries(run))
        self._count[run] += 1
        entry = Entry(seq=self._count[run], run=run, kind=kind, at=at, step=step, data=dict(data))
        # A line that a crash cut short has no end. The first entry this process writes after it starts a
        # line of its own: written on that line, it would be read as part of it, and left out with it.
        cut_short = first_here and _ends_unfinished(path)
        with open(_for_its_owner(path, os.O_APPEND), "a", encoding="utf-8") as handle:
            handle.write(("\n" if cut_short else "") + json.dumps(asdict(entry), ensure_ascii=False) + "\n")
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        return entry

    def entries(self, run: str) -> List[Entry]:
        path = self._entries_file(run)
        if not path.exists():
            return []
        found = []
        # An entry ends at the line end that ``append`` wrote, and nowhere else: a text in it may hold
        # a character that ends a line for a reader of text, and is written as it is.
        for line in path.read_bytes().split(b"\n"):
            if not line.strip():
                continue
            try:
                found.append(Entry(**json.loads(line.decode("utf-8"))))
            except (ValueError, TypeError):
                # A line cut short by a crash was never completely written, and may end in the middle
                # of a character. Leaving it out is the safe reading: an ``intent`` then has no
                # outcome and the run is treated as unknown.
                continue
        return found

    def save(self, record: RunRecord) -> None:
        path = self._record_file(record.conversation)
        temporary = path.with_suffix(".json.tmp")
        with open(_for_its_owner(temporary, os.O_TRUNC), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record.to_dict(), ensure_ascii=False))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)

    def load(self, conversation: str) -> Optional[RunRecord]:
        path = self._record_file(conversation)
        if not path.exists():
            return None
        return RunRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))

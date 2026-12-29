"""Drafts a procedure from the journal of a run that a model took step by step.

A draft is for a person to read. It holds the steps that were taken, in order,
with the values that the person names as parameters put back as references, the
state before and after each step, and a check where the application said
something after a change. For a screen that the profile did not know it drafts
a signature as well: from its address, and for a screen of the environment's
own, such as a question that a page asks, from what it says.

Nothing uses a draft until somebody has read it. The recorder cannot know which
steps were a detour, what has to hold at the end, or what is worth reading from
the last screen. The notes that come with a draft say where to look.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from .journal import OUTCOMES, Entry

_SHORTEST = 3  # a value shorter than this is put back as a reference only where it is the whole text
# An address of this kind is no place in the application. Every screen of the environment's own stands
# there, whatever it says: a question that a page asks in a box of the browser's own is one.
_OWN = "about:"
_CUT = 300  # a message as long as this was cut when it was recorded


@dataclass(frozen=True, slots=True)
class Draft:
    """What a recorded run gives: a procedure, the signatures of states nobody had described, and notes.

    ``procedure`` is what ``Procedure.model_validate`` takes, and each of ``signatures`` is what
    a profile holds for one state.
    """

    procedure: Dict[str, Any]
    signatures: List[Dict[str, Any]]
    notes: List[str]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _drafted_state(title: str, address: str) -> Tuple[str, Dict[str, Any]]:
    """A name and a signature for a screen that the profile does not know, from where the screen is.

    A number in an address stands for one record, so it is left open in the signature.
    """
    if "://" not in address:
        return _slug(address) or _slug(title) or "start", {"address": address}
    path = urlsplit(address).path or "/"
    parts = [part for part in path.split("/") if part]
    words = ["n" if part.isdigit() else _slug(re.sub(r"\.[A-Za-z0-9]+$", "", part)) for part in parts]
    name = "-".join(word for word in words if word) or _slug(title) or "start"
    pattern = "https?://[^/]+" + re.sub(r"[0-9]+", "[0-9]+", re.escape(path)) + r"(\?.*)?"
    return name, {"address": {"pattern": pattern}}


class _References:
    """Puts the values that the person named back as references to parameters."""

    def __init__(self, parameters: Mapping[str, str]) -> None:
        # The longest value first: "1182" is found before "118" is.
        self._values = sorted(
            ((str(v), k) for k, v in parameters.items() if str(v)), key=lambda p: -len(p[0])
        )
        self.used: set = set()

    def text(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        for held, name in self._values:
            if value == held:
                self.used.add(name)
                return "${" + name + "}"
        # The values are looked for in the text as it was recorded, all in one pass. Looked for one after
        # another, a value that is part of a parameter's name was found in the reference that the value of
        # that parameter had left: "ord" in "${order}".
        names: Dict[str, str] = {}
        for held, name in self._values:
            if len(held) >= _SHORTEST:
                names.setdefault(held, name)

        def reference(found: re.Match[str]) -> str:
            self.used.add(names[found.group()])
            return "${" + names[found.group()] + "}"

        return re.sub("|".join(map(re.escape, names)), reference, value) if names else value

    def pattern(self, said: str) -> str:
        """A pattern that this message meets, with the parameters as references and every number left open."""
        marked = self.text(said)
        pieces = re.split(r"(\$\{[A-Za-z_][A-Za-z0-9_]*\})", marked)
        return "".join(
            piece if piece.startswith("${") else re.sub(r"[0-9]+", "[0-9]+", re.escape(piece))
            for piece in pieces
        )


def draft_procedure(
    entries: Sequence[Entry],
    *,
    name: str,
    parameters: Optional[Mapping[str, str]] = None,
    description: str = "",
) -> Draft:
    """Draft a procedure from the journal entries of one run.

    ``parameters`` names the values of this run that change from run to run: where one of them
    was typed, or is part of the name of an element that was acted on, the draft refers to the
    parameter instead.
    """
    refer = _References(parameters or {})
    waiting: Dict[Optional[str], Entry] = {}
    taken: List[Tuple[Entry, Entry]] = []
    failed = 0
    for entry in entries:
        if entry.kind == "intent":
            waiting[entry.step] = entry
        elif entry.kind in OUTCOMES and entry.step in waiting:
            intent = waiting.pop(entry.step)
            if entry.kind == "observed":
                taken.append((intent, entry))
            else:
                failed += 1

    drafted: Dict[str, Dict[str, Any]] = {}
    by_what_it_says: Dict[str, str] = {}  # for a screen of the environment's own: its state, by its message

    def state_of(data: Mapping[str, Any], said: Sequence[str] = ()) -> str:
        if data.get("state"):
            return str(data["state"])
        address = str(data.get("address") or "")
        state, signature = _drafted_state(str(data.get("title") or ""), address)
        if address.startswith(_OWN) and said:
            # Every such screen has this address. It is the last thing it says that tells one from another:
            # a question, after whatever the page said before it asked.
            pattern = refer.pattern(said[-1]) + (".*" if len(said[-1]) >= _CUT else "")
            if pattern not in by_what_it_says:
                name = state if not by_what_it_says else f"{state}-{len(by_what_it_says) + 1}"
                by_what_it_says[pattern] = name
                drafted[name] = {"state": name, **signature, "message": {"pattern": pattern}}
            return by_what_it_says[pattern]
        drafted.setdefault(state, {"state": state, **signature})
        return state

    steps: List[Dict[str, Any]] = []
    effects = {"read", "navigate"}
    led_to: Tuple[Any, str] = (None, "")  # the screen the last action led to: its digest, and its state
    for intent, observed in taken:
        action, aimed = intent.data["action"], intent.data.get("target")
        # The screen an action was taken on is the one the action before it led to, when it is the same
        # screen: what that one said is on record, and what this one said is not.
        shown = intent.data.get("digest")
        before = led_to[1] if shown is not None and shown == led_to[0] else state_of(intent.data)
        after = state_of(observed.data, [m for m in observed.data.get("messages") or [] if m])
        led_to = (observed.data.get("digest"), after)
        template: Dict[str, Any] = {"name": action["name"]}
        if aimed:
            template["target"] = {"role": aimed["role"], "name": refer.text(aimed["name"])}
        args = {k: refer.text(v) for k, v in action["args"].items() if not aimed or k != aimed["arg"]}
        if args:
            template["args"] = args
        last = steps[-1] if steps else None
        if (
            last is not None
            and action["name"] == "type"
            and last["action"]["name"] == "type"
            and (last["expect"], last["action"].get("target")) == (before, template.get("target"))
        ):
            steps.pop()  # the same field was typed into twice in a row: the last text is the one that stayed
        what = _slug(
            f"{action['name']} {aimed['name'] if aimed else ' '.join(str(v) for v in args.values())}"
        )
        step: Dict[str, Any] = {"id": what[:48].rstrip("-"), "expect": before, "action": template}
        if after != before:
            step["then"] = after
        effects.add(str(intent.data.get("effect") or "write"))
        step["_changes"] = bool(intent.data.get("changes"))
        if intent.data.get("changes"):
            said = [m for m in observed.data.get("messages") or [] if m]
            if said:
                step["checks"] = [{"message": {"pattern": refer.pattern(said[0])}}]
            else:
                step["_unchecked"] = True
        steps.append(step)
    for number, step in enumerate(steps, start=1):
        step["id"] = f"{number}-{step['id']}"
    unchecked = [step["id"] for step in steps if step.pop("_unchecked", False)]

    notes = [f"Drafted from {len(taken)} recorded actions. Read every step before the procedure is used."]
    if failed:
        notes.append(f"{failed} actions that failed or were refused are left out.")
    # A way that leaves a state and comes back to it with nothing changed in between went round in a circle.
    left: Dict[str, int] = {}
    for number, step in enumerate(steps, start=1):
        back = step.get("then")
        if back in left and not any(between["_changes"] for between in steps[left[back] - 1 : number]):
            notes.append(
                f"Steps {left[back]} to {number} leave state {back} and come back to it with nothing changed: "
                "they may be a detour."
            )
        if back is not None:
            left.setdefault(step["expect"], number)
    for step in steps:
        del step["_changes"]
    if drafted:
        notes.append(
            f"The profile does not know {len(drafted)} of the states. A signature was drafted for each from its "
            f"address: {', '.join(sorted(drafted))}. Check that each one fits its screen and no other."
        )
    if by_what_it_says:
        notes.append(
            f"{len(by_what_it_says)} of them {'is a screen' if len(by_what_it_says) == 1 else 'are screens'} that "
            "the application showed in a box of its own, such as a question: "
            f"{', '.join(sorted(by_what_it_says.values()))}. Each is known by what it said, with every number "
            "left open. Check that the pattern fits that question and no other."
        )
    for step_id in unchecked:
        notes.append(f"Step {step_id} changes something and nothing is checked after it: say what must hold.")
    missing = sorted(set(parameters or {}) - refer.used)
    if missing:
        notes.append(f"These parameters were not found in the run: {', '.join(missing)}.")
    notes.append("Nothing is read from the last screen. Add a capture for what the task has to report.")
    procedure = {
        "name": name,
        "description": description or "A draft from a recorded run. Not reviewed yet.",
        "params": {parameter: {} for parameter in (parameters or {})},
        "effects": sorted(effects),
        "steps": steps,
    }
    return Draft(procedure=procedure, signatures=list(drafted.values()), notes=notes)

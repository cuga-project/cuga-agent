"""A procedure: a repeatable task written as data.

A procedure is a list of steps. Each step names the state it expects, one
action, and what to check afterwards. Code runs the steps; nothing in a
procedure is advice to a model.

Text in a procedure may refer to a parameter as ``${name}``. A value that lands
in a regular expression is escaped first, so a parameter can never change what
a pattern matches.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, FrozenSet, List, Literal, Mapping, Optional, Tuple

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from .model import Action, ActionSpec, Effect, Observation, Secret
from .profile import Locator, LocatorError, Profile, Text

_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ParamError(ValueError):
    """The parameters given for a run do not fit the procedure."""

    def __init__(self, problems: List[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class Param(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["string", "integer", "number", "boolean"] = "string"
    pattern: Optional[str] = None
    choices: Optional[Tuple[str, ...]] = None
    default: Optional[Any] = None
    required: bool = True
    description: str = ""

    @field_validator("pattern")
    @classmethod
    def _a_regular_expression(cls, pattern: Optional[str]) -> Optional[str]:
        if pattern is not None:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regular expression: {exc}") from exc
        return pattern

    def text_of(self, name: str, value: Any) -> str:
        """Check one value and return it as the text that goes into the procedure."""
        if self.type == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true or false")
            text = "true" if value else "false"
        elif self.type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be a whole number")
            text = str(value)
        elif self.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a number")
            # A tool's schema says number, and 5 arrives as 5.0: the application is given 5.
            text = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        else:
            if not isinstance(value, str):
                raise ValueError(f"{name} must be text")
            text = value
        if self.pattern is not None and re.fullmatch(self.pattern, text) is None:
            raise ValueError(f"{name} does not have the required form")
        if self.choices is not None and text not in self.choices:
            raise ValueError(f"{name} must be one of: {', '.join(self.choices)}")
        return text


class ActionTemplate(BaseModel):
    """The action of a step. ``target`` is resolved to an element of the current observation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    target: Optional[Locator] = None
    args: Mapping[str, Any] = {}


class Check(BaseModel):
    """Something that has to hold after a step: a message on the screen, or an element and its value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message: Optional[Text] = None
    element: Optional[Locator] = None
    value: Optional[Text] = None

    @model_validator(mode="after")
    def _one_subject(self) -> "Check":
        if (self.message is None) == (self.element is None):
            raise ValueError("a check is about a message or about an element, not both and not neither")
        if self.value is not None and self.element is None:
            raise ValueError("a value check needs an element")
        return self

    def failure(self, observation: Observation) -> Optional[str]:
        """None when the check holds, otherwise one sentence that says what is wrong."""
        if self.message is not None:
            if any(self.message.matches(m) for m in observation.messages):
                return None
            return "the expected message is not on the screen"
        assert self.element is not None
        try:
            element = self.element.resolve(observation)
        except LocatorError as exc:
            return str(exc)
        if self.value is not None and not self.value.matches(element.value):
            held = element.value if len(element.value) <= 60 else element.value[:57] + "..."
            return f'{self.element.describe()} holds "{held}", which is not the expected value'
        return None


class Capture(BaseModel):
    """A value to keep from the screen: an element's value, or the one group of a pattern found in a message
    or, failing that, in a line of the screen's text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    element: Optional[Locator] = None
    pattern: Optional[str] = None

    @model_validator(mode="after")
    def _one_source(self) -> "Capture":
        if (self.element is None) == (self.pattern is None):
            raise ValueError("a capture takes an element or a pattern, not both and not neither")
        if self.pattern is not None:
            try:
                groups = re.compile(self.pattern).groups
            except re.error as exc:
                # A ``ValueError`` becomes a problem of the procedure's file, with its place. The
                # error of ``re`` is none: it ended the check of the files.
                raise ValueError(f"pattern is not a valid regular expression: {exc}") from exc
            if groups != 1:
                raise ValueError("a capture pattern needs exactly one group")
        return self

    def read(self, observation: Observation) -> Optional[str]:
        if self.element is not None:
            try:
                return self.element.resolve(observation).value
            except LocatorError:
                return None
        for said in (*observation.messages, *observation.body.splitlines()):
            found = re.search(self.pattern or "", said)
            if found:
                return found.group(1)
        return None


class Step(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    expect: str
    action: ActionTemplate
    then: Optional[str] = None
    checks: Tuple[Check, ...] = ()
    capture: Mapping[str, Capture] = {}
    safe_to_resume: bool = False


def _references(value: Any) -> List[str]:
    if isinstance(value, str):
        return _REFERENCE.findall(value)
    if isinstance(value, Mapping):
        return [name for item in value.values() for name in _references(item)]
    if isinstance(value, (list, tuple)):
        return [name for item in value for name in _references(item)]
    return []


def _substitute(value: Any, texts: Mapping[str, str], *, in_pattern: bool = False) -> Any:
    if isinstance(value, str):
        return _REFERENCE.sub(
            lambda m: re.escape(texts[m.group(1)]) if in_pattern else texts[m.group(1)], value
        )
    if isinstance(value, Mapping):
        return {k: _substitute(v, texts, in_pattern=in_pattern or k == "pattern") for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_substitute(item, texts, in_pattern=in_pattern) for item in value]
    return value


class Procedure(BaseModel):
    """A repeatable task. ``effects`` lists every class of effect its steps may cause."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str = ""
    params: Mapping[str, Param] = {}
    effects: FrozenSet[Effect] = frozenset({Effect.READ, Effect.NAVIGATE})
    steps: Tuple[Step, ...]

    @model_validator(mode="after")
    def _consistent(self) -> "Procedure":
        if not self.steps:
            raise ValueError(f"procedure {self.name!r} has no steps")
        ids = [s.id for s in self.steps]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise ValueError(f"step ids used more than once: {', '.join(repeated)}")
        used = set(_references([s.model_dump(mode="json") for s in self.steps]))
        undeclared = sorted(used - set(self.params))
        if undeclared:
            raise ValueError(f"steps refer to parameters that are not declared: {', '.join(undeclared)}")
        return self

    def problems_with(self, profile: Profile, actions: Mapping[str, ActionSpec]) -> List[str]:
        """What stops this procedure from running against ``profile`` and these actions. Empty when nothing does."""
        problems = []
        states = set(profile.states)
        for step in self.steps:
            for state in (step.expect, step.then):
                if state is not None and state not in states:
                    problems.append(f"step {step.id}: the profile has no state {state!r}")
            spec = actions.get(step.action.name)
            if spec is None:
                problems.append(f"step {step.id}: the environment has no action {step.action.name!r}")
            elif (step.action.target is None) != (spec.target is None):
                needs = "needs" if spec.target else "takes no"
                problems.append(f"step {step.id}: action {spec.name!r} {needs} target")
        return problems

    def bind(self, given: Mapping[str, Any]) -> Tuple["Procedure", Dict[str, str]]:
        """Check the parameters and return the procedure with every reference filled in, and the values as text."""
        problems = [f"unknown parameter {name}" for name in sorted(set(given) - set(self.params))]
        texts: Dict[str, str] = {}
        for name, param in self.params.items():
            value = given.get(name, param.default)
            if value is None:
                if param.required:
                    problems.append(f"{name} is required")
                else:
                    texts[name] = ""  # left out: a pattern, choices or a kind are for a value that was given
                continue
            try:
                texts[name] = param.text_of(name, value)
            except ValueError as exc:
                problems.append(str(exc))
        if problems:
            raise ParamError(problems)
        return self.fill(texts), texts

    def fill(self, texts: Mapping[str, str]) -> "Procedure":
        """The procedure with every reference replaced by a value that ``bind`` already checked."""
        steps = _substitute([s.model_dump(mode="json") for s in self.steps], texts)
        return self.model_copy(update={"steps": tuple(Step.model_validate(s) for s in steps)})

    def digest(self) -> str:
        """Identifies this exact definition, so a run that paused can tell whether the procedure changed.

        The same definition gives the same digest in every process: sets are written in sorted order.
        """
        content = self.model_dump(mode="json")
        content["effects"] = sorted(content["effects"])
        encoded = json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:32]


def build_action(template: ActionTemplate, spec: ActionSpec, observation: Observation) -> Action:
    """The concrete action for this observation. Raises ``LocatorError`` when the target is not there exactly once."""
    args: Dict[str, Any] = {}
    for name, value in template.args.items():
        if isinstance(value, Mapping) and set(value) == {"secret"}:
            args[name] = Secret(str(value["secret"]))
        else:
            args[name] = value
    if template.target is not None and spec.target is not None:
        args[spec.target] = template.target.resolve(observation).id
    return Action(name=template.name, args=args)

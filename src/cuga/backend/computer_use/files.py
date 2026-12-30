"""An environment described in files.

A team that deploys the agent writes no code for an application that one of
the shipped kinds can reach. It writes a folder::

    order-desk/
      site.yaml            the kind, its settings, the rules, the names of credentials
      profile.yaml         the known states and what actions do in them (optional)
      procedures/
        cancel-order.yaml  one repeatable task per file (optional)

``load`` reads such a folder, and ``check`` says everything that is wrong with
one, with the file and the place. A folder is found by its path, by its name
under ``.cuga/environments`` of the agent's folder, or by a name that a
separate package gave it through an entry point in the group
``cuga.computer_use.environments``.

No secret belongs in these files. A site names the credentials it needs, and
the deployment gives their values in code.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import kinds
from .draft import Draft
from .gate import GateRules
from .procedure import Procedure
from .profile import Profile

GROUP = "cuga.computer_use.environments"
SITE, PROFILE, PROCEDURES = "site.yaml", "profile.yaml", "procedures"
_DATA = (".yaml", ".yml", ".json")
# A key that would hold a secret itself. A site gives the name a credential is stored under, and nothing more.
_SECRET_KEYS = re.compile(r"(^|_)(password|passwd|secret|token|api_?key|credential)s?$", re.I)


@dataclass(frozen=True, slots=True)
class Problem:
    """One thing that is wrong in an environment's files: the file, the place in it, and what."""

    file: str
    where: str
    what: str

    def __str__(self) -> str:
        return f"{self.file}: {self.where + ': ' if self.where else ''}{self.what}"


class ConfigError(ValueError):
    """The files of an environment cannot be used as they are. ``of`` is what the environment was asked for
    by, its name or its folder: an agent or a server may be given several, and each has a ``site.yaml``."""

    def __init__(self, problems: List[Problem], *, of: str = "") -> None:
        told = "; ".join(str(problem) for problem in problems)
        # A problem that names the environment itself, such as a folder that is not there, says it already.
        super().__init__(f"{of}: {told}" if of and not told.startswith(f"{of}: ") else told)
        self.problems = problems


class Site(BaseModel):
    """One installation of an application: its kind, what the kind needs to reach it, and the deployment's rules.

    ``settings`` is everything in ``site.yaml`` that is the kind's own: for the web, the address
    to start at, the sites it may go to, and how to sign in. ``secrets`` are the names of stored
    values that a model may ask the environment to type. ``journal`` is the folder in which the
    record of what is done is kept, so that it outlives the process: a path, taken from the
    environment's own folder unless it is a whole one. Without it the record is kept in memory.
    ``prefix`` is what the names of the environment's tools begin with, in place of the kind's own
    word: one agent that is given two environments of one kind needs it for one of them.
    ``picture_model`` says that the agent's model is one made for computer use, which is sent
    pictures of the screen and answers with positions, and names its family: ``fara``. Without it,
    as by default, no picture of the application is given to a model. ``picture_scale`` is how many
    times larger than the screen each picture is sent to such a model, from 1, as by default, to 3.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    name: Optional[str] = None
    prefix: Optional[str] = None
    rules: GateRules = GateRules()
    secrets: Tuple[str, ...] = ()
    # A number to count to: an environment comes back from every action and every wait, and with
    # no end to its limit a session whose application stays busy would not.
    settle_seconds: float = Field(5.0, allow_inf_nan=False)
    screen_limit: int = 6000
    grant_seconds: Optional[float] = 900.0
    plans: Union[bool, str] = False
    remember: int = 1500
    idle_seconds: Optional[float] = 900.0
    open_early: bool = False
    spare_session: bool = False
    most_sessions: Optional[int] = Field(20, ge=1)
    journal: Optional[str] = Field(None, min_length=1)
    picture_model: Optional[str] = None
    picture_scale: float = Field(1.0, ge=1, le=3)
    settings: Mapping[str, Any] = {}

    @field_validator("prefix")
    @classmethod
    def _begins_the_name_of_a_tool(cls, prefix: Optional[str]) -> Optional[str]:
        # A model's provider takes letters, digits and underscores in a tool's name, and not many of them.
        if prefix is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,19}", prefix):
            raise ValueError(
                "a prefix begins with a small letter and holds small letters, digits and underscores, "
                "20 at most: billing, for example"
            )
        return prefix

    @field_validator("plans", mode="before")
    @classmethod
    def _for_which_screens(cls, plans: Any) -> Any:
        # One problem in words of its own: as a choice of two types it was two, in the words of a library.
        if plans not in (True, False, "screen"):
            raise ValueError(
                "plans is true, false or screen: screen for steps on the screen that is shown only, true "
                "for steps on later screens as well"
            )
        return plans

    @field_validator("picture_model", mode="before")
    @classmethod
    def _names_a_family_of_models(cls, name: Any) -> Any:
        if name is None or name is False:
            return None  # off, as it is when nothing is said
        from . import dialect

        if not isinstance(name, str) or name not in dialect.known():
            raise ValueError(
                f"picture_model names the family of a model that reads pictures. Known: "
                f"{', '.join(dialect.known())}. Leave it out for a model that calls tools"
            )
        return name


@dataclass(frozen=True, slots=True)
class Loaded:
    """An environment as its files describe it."""

    name: str
    folder: Path
    site: Site
    profile: Profile
    procedures: List[Procedure]


def from_environment_variables(prefix: str = "") -> Callable[[str], str]:
    """A way to get a stored credential by its name: the environment variable of that name, read when it is
    needed and not before."""

    def value(name: str) -> str:
        found = os.environ.get(prefix + name)
        if found is None:
            raise LookupError(f"no credential is stored under the name {prefix + name}")
        return found

    return value


def folder_of(where: Union[str, Path], *, root: Optional[Path] = None) -> Optional[Path]:
    """The folder that ``where`` names: a path, a name under the agent's folder, or a name that a package gave."""
    path = Path(where)
    if path.is_dir():
        return path
    local = (root or Path.cwd()) / ".cuga" / "environments" / str(where)
    if local.is_dir():
        return local
    for point in importlib.metadata.entry_points(group=GROUP):
        if point.name == str(where):
            given = point.load()
            found = Path(given() if callable(given) else given)
            return found if found.is_dir() else None
    return None


def _read(path: Path, shown: str) -> Tuple[Any, List[Problem]]:
    try:
        text = path.read_text(encoding="utf-8")
        return (json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)), []
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}" if mark is not None else ""
        return None, [Problem(shown, where, f"not valid YAML: {getattr(exc, 'problem', None) or exc}")]
    except json.JSONDecodeError as exc:
        return None, [Problem(shown, f"line {exc.lineno}", f"not valid JSON: {exc.msg}")]
    except UnicodeDecodeError as exc:
        # A file that is no text is a problem of that file, as one that is no YAML is: the check goes on.
        return None, [Problem(shown, "", f"not text in UTF-8, at byte {exc.start}")]
    except OSError as exc:
        return None, [Problem(shown, "", f"cannot be read: {exc.strerror or exc}")]


def _place(location: Tuple[Any, ...]) -> str:
    place = ""
    for part in location:
        place += f"[{part}]" if isinstance(part, int) else f"{'.' if place else ''}{part}"
    return place


def _validated(model: Any, data: Any, shown: str) -> Tuple[Any, List[Problem]]:
    if not isinstance(data, dict):
        return None, [Problem(shown, "", "the file has to hold named settings, and it holds something else")]
    try:
        return model.model_validate(data), []
    except ValidationError as exc:
        return None, [
            Problem(shown, _place(error["loc"]), error["msg"].removeprefix("Value error, "))
            for error in exc.errors()
        ]


def _secrets_in(data: Any, shown: str, place: str = "") -> List[Problem]:
    """Keys that would hold a secret itself, anywhere but in the sign-in, where they hold a name."""
    found: List[Problem] = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{place}.{key}" if place else str(key)
            if here == "sign_in":
                continue
            if isinstance(value, str) and _SECRET_KEYS.search(str(key)):
                found.append(
                    Problem(
                        shown,
                        here,
                        "a secret does not belong in a file: name it under secrets and give its value in code",
                    )
                )
            found += _secrets_in(value, shown, here)
    return found


def _examine(where: Union[str, Path], root: Optional[Path]) -> Tuple[Optional[Loaded], List[Problem]]:
    folder = folder_of(where, root=root)
    if folder is None:
        return None, [Problem(str(where), "", "there is no such folder, and no environment of that name")]
    problems: List[Problem] = []

    site: Optional[Site] = None
    kind_named: Optional[str] = None  # the kind as the file names it, also when the rest of the file is wrong
    if not (folder / SITE).is_file():
        problems.append(
            Problem(SITE, "", "the file is missing: it names the kind of environment and its settings")
        )
    else:
        data, wrong = _read(folder / SITE, SITE)
        problems += wrong
        if isinstance(data, dict):
            kind_named = data.get("kind") if isinstance(data.get("kind"), str) else None
            problems += _secrets_in(data, SITE)
            own = {key: data[key] for key in data if key in Site.model_fields and key != "settings"}
            rest = {key: data[key] for key in data if key not in Site.model_fields}
            if "settings" in data:
                problems.append(Problem(SITE, "settings", "write the kind's settings at the top of the file"))
            settings = {**rest, "settle_seconds": own.get("settle_seconds", 5.0)}
            site, wrong = _validated(Site, {**own, "settings": settings}, SITE)
            problems += wrong
            if site is not None and site.picture_scale != 1 and not site.picture_model:
                problems.append(
                    Problem(
                        SITE,
                        "picture_scale",
                        "it is for a model that reads pictures: name the family of the model with "
                        "picture_model, or leave picture_scale out",
                    )
                )
        elif not wrong:
            problems.append(
                Problem(SITE, "", "the file has to hold named settings, and it holds something else")
            )
    name = (site.name if site is not None and site.name else None) or folder.name

    source = None
    if site is not None:
        try:
            problems += [Problem(SITE, "", what) for what in kinds.problems(site.kind, site.settings)]
        except kinds.UnknownKind as exc:
            problems.append(Problem(SITE, "kind", str(exc)))
            site = None
    if site is not None and not problems:
        try:
            source = kinds.source(site.kind, site.settings, None)
        except Exception as exc:  # noqa: BLE001 - whatever a kind says about its settings is a problem of the file
            problems.append(Problem(SITE, "", str(exc)))

    profile: Optional[Profile] = None
    if (folder / PROFILE).is_file():
        data, wrong = _read(folder / PROFILE, PROFILE)
        problems += wrong
        if isinstance(data, dict):
            given = {"name": name, "kind": kind_named or "unknown", **data}
            given.setdefault("signatures", [])
            profile, wrong = _validated(Profile, given, PROFILE)
            problems += wrong
            if profile is not None and site is not None and profile.kind != site.kind:
                problems.append(
                    Problem(
                        PROFILE, "kind", f"the profile is for {profile.kind}, and the site is {site.kind}"
                    )
                )
        elif not wrong:
            problems.append(
                Problem(PROFILE, "", "the file has to hold named settings, and it holds something else")
            )
    elif site is not None:
        profile = Profile(name=name, kind=site.kind, signatures=())  # nothing is known: every screen is new

    procedures: List[Procedure] = []
    files = (
        sorted(p for p in (folder / PROCEDURES).glob("*") if p.suffix in _DATA)
        if (folder / PROCEDURES).is_dir()
        else []
    )
    actions: Dict[str, Any] = {}
    if source is not None:
        made = source.make()
        actions = {spec.name: spec for spec in made.actions()}
        if site is not None and site.picture_model and not callable(getattr(made, "picture", None)):
            problems.append(
                Problem(
                    SITE,
                    "picture_model",
                    f"the {site.kind} kind gives no pictures of its screen, so no model that reads "
                    "pictures can operate it",
                )
            )
    seen: Dict[str, str] = {}
    for path in files:
        shown = f"{PROCEDURES}/{path.name}"
        data, wrong = _read(path, shown)
        problems += wrong
        if wrong:
            continue
        procedure, wrong = _validated(Procedure, data, shown)
        problems += wrong
        if procedure is None:
            continue
        tool = re.sub(r"[^a-z0-9]+", "_", procedure.name.lower()).strip("_")
        if tool in seen:
            problems.append(
                Problem(
                    shown,
                    "name",
                    f"{procedure.name!r} gives the same tool name as the procedure in {seen[tool]}",
                )
            )
            continue
        seen[tool] = shown
        if profile is not None and actions:
            problems += [Problem(shown, "", what) for what in procedure.problems_with(profile, actions)]
        unused = sorted(set(procedure.params) - set(_references(procedure)))
        if unused:
            problems.append(Problem(shown, "params", f"no step uses {', '.join(unused)}"))
        procedures.append(procedure)

    if problems or site is None or profile is None:
        return None, problems
    return Loaded(name=name, folder=folder, site=site, profile=profile, procedures=procedures), []


def _references(procedure: Procedure) -> List[str]:
    steps = json.dumps([step.model_dump(mode="json") for step in procedure.steps])
    return re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", steps)


def check(where: Union[str, Path], *, root: Optional[Path] = None) -> List[Problem]:
    """Everything that is wrong with an environment's files. Empty when they can be used."""
    return _examine(where, root)[1]


def load(where: Union[str, Path], *, root: Optional[Path] = None) -> Loaded:
    """Read an environment from its files. Raises ``ConfigError`` with every problem when they cannot be used."""
    loaded, problems = _examine(where, root)
    if loaded is None:
        raise ConfigError(problems, of=os.fspath(where))
    return loaded


def _yaml(data: Any) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100, default_flow_style=False)


def write_draft(draft: Draft, folder: Union[str, Path]) -> Path:
    """Write a drafted procedure into an environment's folder, for a person to read.

    The notes of the draft stand at the top of the file as comments. Signatures that were drafted
    for states the profile does not know follow them, as comments too: they are for the profile,
    and nothing takes them from here.

    Raises ``ValueError``, with nothing written, when the name of the draft is not the name of a file.
    """
    name = str(draft.procedure["name"])
    if Path(name).name != name:
        # The file is called as the draft is. A name that holds a folder would be written somewhere
        # else: "../profile" over the profile of the environment, a whole path wherever it leads.
        raise ValueError(
            f"a draft is written to {PROCEDURES}/NAME.yaml, and {name!r} is not the name of a file: "
            "give it a name with no folder in it"
        )
    lines = ["# A draft from a recorded run. Read it before it is used."]
    lines += [f"# - {note}" for note in draft.notes]
    if draft.signatures:
        lines.append("#")
        lines.append("# Signatures for profile.yaml, drafted from the addresses of the screens:")
        lines += [f"#   {line}" for line in _yaml(draft.signatures).rstrip().splitlines()]
    target = Path(folder) / PROCEDURES / f"{name}.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n" + _yaml(draft.procedure), encoding="utf-8")
    return target

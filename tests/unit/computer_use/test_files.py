"""An environment described in files: what is read from a folder, and what the checker says about one."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
import yaml

from cuga.backend.computer_use import SessionKey, kinds
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.check import main as check_command
from cuga.backend.computer_use.draft import draft_procedure
from cuga.backend.computer_use.files import (
    ConfigError,
    Problem,
    check,
    folder_of,
    from_environment_variables,
    load,
    write_draft,
)
from cuga.backend.computer_use.runner import CONFIRM
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing import web_desk_profile as web_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen

pytestmark = pytest.mark.unit

SIGN_ON = {"DESK_USER": "clerk", "DESK_PASSWORD": "open-sesame"}  # pragma: allowlist secret
DESK = {"kind": "desk-in-memory", "rules": {"procedure_approval": "at_start"}, "settle_seconds": 0.3}
WEB = {"kind": "web", "start": "https://desk.example/"}


class Desks:
    """The in-memory order desk as a kind, so that a folder can name it. Every site gets one application."""

    def __init__(self) -> None:
        self.apps: list = []
        self.closed = 0

    def source(self, settings, credentials=None):
        app = OrderDesk()
        self.apps.append(app)
        named = {"user": "DESK_USER", "password": "DESK_PASSWORD"}  # pragma: allowlist secret

        def make():
            given = (lambda name: credentials(named[name])) if credentials else None
            return InMemoryTextScreen(
                app, credentials=given, settle_timeout=float(settings["settle_seconds"])
            )

        async def aclose() -> None:
            self.closed += 1

        return kinds.Source(make=make, aclose=aclose)


@pytest.fixture
def desks():
    made = Desks()
    kinds.register("desk-in-memory", made.source)
    yield made
    kinds._registered.pop("desk-in-memory", None)  # noqa: SLF001 - what this test registered


def write(
    folder: Path, site: Any = None, profile: Any = None, procedures: Optional[Dict[str, Any]] = None
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in (("site.yaml", site), ("profile.yaml", profile)):
        if isinstance(data, str):
            (folder / name).write_text(data)
        elif data is not None:
            (folder / name).write_text(yaml.safe_dump(data, sort_keys=False))
    for name, data in (procedures or {}).items():
        (folder / "procedures").mkdir(exist_ok=True)
        text = data if isinstance(data, str) else yaml.safe_dump(data, sort_keys=False)
        (folder / "procedures" / name).write_text(text)
    return folder


def states_and_effects(profile: Dict[str, Any]) -> Dict[str, Any]:
    """A profile as a team writes it into its file: the name and the kind come from the folder and the site."""
    return {"signatures": profile["signatures"], "effects": profile["effects"]}


def the_desk(folder: Path, **site: Any) -> Path:
    return write(
        folder,
        {**DESK, **site},
        states_and_effects(desk_data.PROFILE),
        {
            "cancel-order.yaml": desk_data.CANCEL_ORDER,
            "order-status.yaml": desk_data.ORDER_STATUS,
            "new-order.json": json.dumps(desk_data.NEW_ORDER),
        },
    )


def said(problems) -> list:
    return [str(problem) for problem in problems]


# ── Reading ──────────────────────────────────────────────────────────────────


def test_an_environment_is_read_from_its_folder(tmp_path, desks):
    folder = the_desk(tmp_path / "order-desk", secrets=["NOTE"], screen_limit=4000)

    loaded = load(folder)

    assert check(folder) == []
    assert (loaded.name, loaded.folder, loaded.site.kind) == ("order-desk", folder, "desk-in-memory")
    assert loaded.profile == desk_data.profile().model_copy(update={"kind": "desk-in-memory"})
    assert [p.name for p in loaded.procedures] == ["cancel-order", "new-order", "order-status"], (
        "in the order of the files"
    )
    assert loaded.procedures[0] == desk_data.procedure(desk_data.CANCEL_ORDER)
    assert loaded.site.rules.procedure_approval == "at_start" and loaded.site.secrets == ("NOTE",)
    assert loaded.site.screen_limit == 4000 and loaded.site.grant_seconds == 900.0
    assert loaded.site.settings == {"settle_seconds": 0.3}, "what is the kind's own, and how long to wait"


def test_a_site_alone_is_an_environment_in_which_nothing_is_known_yet(tmp_path, desks):
    folder = write(tmp_path / "new-desk", {"kind": "desk-in-memory", "name": "The new desk"})

    loaded = load(folder)

    assert loaded.name == "The new desk" and loaded.profile.states == () and loaded.procedures == []
    assert (
        loaded.profile.kind == "desk-in-memory" and loaded.site.rules.procedure_approval == "at_first_change"
    )


def test_a_folder_is_found_by_its_path_by_its_name_under_the_agents_folder_or_not_at_all(tmp_path, desks):
    kept = the_desk(tmp_path / ".cuga" / "environments" / "order-desk")

    assert folder_of(kept) == kept
    assert folder_of("order-desk", root=tmp_path) == kept
    assert load("order-desk", root=tmp_path).name == "order-desk"
    assert folder_of("order-desk", root=tmp_path / "elsewhere") is None
    assert said(check("no-such-desk", root=tmp_path)) == [
        "no-such-desk: there is no such folder, and no environment of that name"
    ]
    with pytest.raises(ConfigError, match="no environment of that name"):
        load("no-such-desk", root=tmp_path)


def test_a_credential_is_read_from_the_environment_when_it_is_needed_and_not_before(monkeypatch):
    get = from_environment_variables("ORDERS_")
    monkeypatch.setenv("ORDERS_DESK_USER", "clerk")

    assert get("DESK_USER") == "clerk"
    with pytest.raises(LookupError, match="no credential is stored under the name ORDERS_DESK_PASSWORD"):
        get("DESK_PASSWORD")


# ── From a folder to an agent's tools ────────────────────────────────────────


async def test_the_adapter_is_made_from_a_folder_and_runs_its_procedures(tmp_path, desks):
    folder = the_desk(tmp_path / "order-desk", secrets=["NOTE"])
    use = ComputerUse.from_folder(folder, credentials=SIGN_ON.__getitem__)
    key = SessionKey("", "conversation-1", "order-desk")

    asked = await use.runner.start(key, "cancel-order", {"order": "1182", "reason": "the customer asked"})
    assert asked.next == CONFIRM, asked.text
    done = await use.runner.confirm(key, use.runner.pending(key).id, by="dana")
    await use.aclose()

    (app,) = desks.apps[-1:]
    assert done.done and app.cancellations == [("1182", "the customer asked")]
    assert use.name == "order-desk" and [t.name for t in use.tools()][-5:-1] == [
        "memory_run_cancel_order",  # the tools are named after the kind: desk-in-memory
        "memory_run_new_order",
        "memory_run_order_status",
        "memory_continue",
    ]
    assert "Known names: NOTE." in use.instructions()
    assert desks.closed == 1, "closing gives back what the sessions shared"


async def test_a_site_can_have_its_sessions_opened_early(tmp_path, desks):
    folder = the_desk(tmp_path / "order-desk", open_early=True)
    use = ComputerUse.from_folder(folder, credentials=SIGN_ON.__getitem__)
    key = SessionKey("", "conversation-1", "order-desk")

    assert "memory_look" not in [tool.name for tool in use.tools()], (
        "the loop opens the session, not the model"
    )
    await use.ready("conversation-1")

    assert use.sessions.get(key) is not None
    shown = use.hooks().before_llm_call("conversation-1").ephemeral_user_message
    assert shown.startswith("## The application now (order-desk)")
    await use.aclose()


async def test_a_site_can_keep_a_spare_session(tmp_path, desks):
    """One session is open before any conversation asks: the conversation that comes is given it at once."""
    asked = ComputerUse.from_folder(
        the_desk(tmp_path / "asked" / "order-desk", spare_session=True), credentials=SIGN_ON.__getitem__
    )
    as_usual = ComputerUse.from_folder(
        the_desk(tmp_path / "usual" / "order-desk"), credentials=SIGN_ON.__getitem__
    )
    agent = SimpleNamespace(hooks=SimpleNamespace(thread_id="conversation-1"), policies=None)
    for use in (asked, as_usual):
        await use.attach(agent)

    assert await asked.sessions.spare_ready(("", "order-desk")) is True
    assert await as_usual.sessions.spare_ready(("", "order-desk")) is False
    signed_on = [app.screen().code for app in desks.apps].count("MENU")
    assert signed_on == 1, "the application of the site that asked for it is open, and no other"
    for use in (asked, as_usual):
        await use.aclose()


def test_a_spare_session_is_asked_for_with_yes_or_no(tmp_path, desks):
    problems = check(the_desk(tmp_path / "order-desk", spare_session="two of them"))

    assert [(problem.file, problem.where) for problem in problems] == [("site.yaml", "spare_session")]


async def test_a_site_can_keep_the_record_of_what_is_done_in_a_folder_where_it_outlives_the_process(
    tmp_path, desks
):
    """In memory the record went with the process. After a restart nobody could say what had been done, and
    a change whose outcome nobody knew was forgotten: the next change did not ask first."""
    folder = the_desk(tmp_path / "order-desk", journal="record")
    agent = SimpleNamespace(hooks=SimpleNamespace(thread_id="conversation-1"), policies=None)
    first = ComputerUse.from_folder(folder, credentials=SIGN_ON.__getitem__)
    await first.attach(agent)
    look = {tool.name: tool for tool in first.tools()}["memory_look"]
    assert (await look.coroutine()).startswith("Shown.")
    await first.aclose()
    assert first.keeps_its_record is True and any((folder / "record").iterdir())

    again = ComputerUse.from_folder(
        folder, credentials=SIGN_ON.__getitem__
    )  # another process, the same files

    assert [entry["kind"] for entry in again.audit("conversation-1")][:1] == ["opened"]
    await again.aclose()


def test_the_folder_of_the_record_is_looked_for_in_the_environments_own_folder_unless_it_is_a_whole_path(
    tmp_path, desks
):
    ComputerUse.from_folder(the_desk(tmp_path / "near" / "order-desk", journal="record"))
    ComputerUse.from_folder(the_desk(tmp_path / "far" / "order-desk", journal=str(tmp_path / "elsewhere")))

    assert (tmp_path / "near" / "order-desk" / "record").is_dir() and (tmp_path / "elsewhere").is_dir()
    assert not (tmp_path / "far" / "order-desk" / "record").exists()


def test_without_a_folder_for_it_the_record_is_kept_in_memory_and_nothing_is_written(tmp_path, desks):
    folder = the_desk(tmp_path / "order-desk")

    use = ComputerUse.from_folder(folder)

    assert use.keeps_its_record is False
    assert sorted(path.name for path in folder.iterdir()) == ["procedures", "profile.yaml", "site.yaml"]


def test_the_callers_own_record_stands_above_the_folder_that_the_site_names(tmp_path, desks):
    from cuga.backend.computer_use import MemoryJournal

    own, folder = MemoryJournal(), the_desk(tmp_path / "order-desk", journal="record")

    use = ComputerUse.from_folder(folder, journal=own)

    assert use._journal is own and not (folder / "record").exists()  # noqa: SLF001 - the record it keeps


def test_a_folder_for_the_record_that_cannot_be_made_is_a_problem_of_the_site_file(tmp_path, desks):
    """In a container an environment's own folder is mounted read-only, as a rule. A record that is named
    by a path that is not whole is then looked for where nothing can be written. The server ended its start
    with a bare "Read-only file system", and no word of the setting that it was about."""
    folder = the_desk(tmp_path / ".cuga" / "environments" / "order-desk", journal="site.yaml/record")

    with pytest.raises(ConfigError) as refused:  # under a file no folder can be made, on any system
        ComputerUse.from_folder("order-desk", root=tmp_path)

    assert [(p.file, p.where) for p in refused.value.problems] == [("site.yaml", "journal")]
    told = str(refused.value)
    assert told.startswith("order-desk: site.yaml: journal: the record cannot be kept in ")
    assert str(folder / "site.yaml" / "record") in told, (
        "the folder as it was looked for, not as it was named"
    )
    assert told.endswith(
        "Name a folder that can be written: a whole path, when the environment's own folder is read-only."
    )


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="needs a folder that this user cannot write",
)
def test_a_folder_for_the_record_that_is_there_and_cannot_be_written_is_a_problem_as_well(tmp_path, desks):
    """A volume that belongs to another user: the folder is there. Nothing said so until the first action of
    the first user failed on it, in the middle of a request."""
    volume = tmp_path / "volume"
    volume.mkdir()
    volume.chmod(0o555)
    try:
        with pytest.raises(ConfigError) as refused:
            ComputerUse.from_folder(the_desk(tmp_path / "order-desk", journal=str(volume)))
    finally:
        volume.chmod(0o755)

    assert [(p.file, p.where) for p in refused.value.problems] == [("site.yaml", "journal")]
    assert f"the record cannot be kept in {volume}" in str(refused.value)


def test_a_folder_for_the_record_that_can_be_written_is_left_empty_until_something_is_done(tmp_path, desks):
    folder = the_desk(tmp_path / "order-desk", journal="record")

    ComputerUse.from_folder(folder)

    assert (folder / "record").is_dir() and not list((folder / "record").iterdir())


def test_the_problems_of_an_environments_files_are_told_with_the_name_it_was_asked_for_by(tmp_path, desks):
    """A server is given several environments. "site.yaml: start is missing" did not say whose file it was."""
    environments = tmp_path / ".cuga" / "environments"
    the_desk(environments / "order-desk")
    broken = write(environments / "billing", {"kind": "desk-in-memory", "rules": {"read_only": "sometimes"}})

    with pytest.raises(ConfigError) as by_name:
        load("billing", root=tmp_path)
    with pytest.raises(ConfigError) as by_path:
        load(broken)
    with pytest.raises(ConfigError) as missing:
        load("no-such-desk", root=tmp_path)

    assert str(by_name.value).startswith("billing: site.yaml: rules.read_only: ")
    assert str(by_path.value).startswith(f"{broken}: site.yaml: rules.read_only: ")
    assert str(missing.value) == "no-such-desk: there is no such folder, and no environment of that name", (
        "a problem that names the environment itself is not told with the name twice"
    )
    assert load("order-desk", root=tmp_path).name == "order-desk"


async def test_a_site_says_how_many_of_its_sessions_may_be_open_at_once(tmp_path, desks):
    from cuga.backend.computer_use.sessions import NotTriedAgain

    use = ComputerUse.from_folder(
        the_desk(tmp_path / "order-desk", most_sessions=1), credentials=SIGN_ON.__getitem__
    )
    await use.open("conversation-1")

    with pytest.raises(NotTriedAgain, match="1 session with order-desk is open"):
        await use.open("conversation-2")
    await use.aclose()
    assert load(the_desk(tmp_path / "as-usual" / "order-desk")).site.most_sessions == 20, (
        "a site that names no number does not open sessions without end"
    )


@pytest.mark.parametrize(
    "key, wrong", [("journal", 5), ("journal", ""), ("most_sessions", 0), ("most_sessions", "many")]
)
def test_a_folder_for_the_record_and_a_number_of_sessions_that_cannot_be_used_are_problems_of_the_file(
    tmp_path, desks, key, wrong
):
    problems = check(the_desk(tmp_path / "order-desk", **{key: wrong}))

    assert [(problem.file, problem.where) for problem in problems] == [("site.yaml", key)]


def test_a_file_that_is_no_text_is_a_problem_of_that_file(tmp_path, desks):
    """A file that is not UTF-8 raised where it was read: the checker ended on it, and named neither the
    file nor the folders that came after it."""
    folder = the_desk(tmp_path / "order-desk")
    (folder / "profile.yaml").write_bytes(b"signatures: []\n#\xff\n")

    assert said(check(folder)) == ["profile.yaml: not text in UTF-8, at byte 16"]


@pytest.mark.parametrize("wrong", [float("nan"), float("inf"), float("-inf")])
def test_a_time_to_wait_for_a_screen_that_is_no_number_to_count_to_is_a_problem_of_the_file(
    tmp_path, desks, wrong
):
    """An environment comes back from every action and every wait, settled or not. With `.inf` or `.nan`
    as its limit, a session whose application stayed busy did not come back until it was cancelled."""
    problems = check(the_desk(tmp_path / "order-desk", settle_seconds=wrong))

    assert said(problems) == ["site.yaml: settle_seconds: Input should be a finite number"]


def test_one_agent_is_given_two_environments_of_one_kind_when_a_site_names_another_prefix(
    tmp_path, desks, monkeypatch
):
    """A server names its environments by their folders, and by nothing else. Two of one kind gave their
    tools the same names: the server did not start, and it was told to give one of them another prefix,
    for which the files had no setting."""
    from cuga.backend.computer_use.adapter import for_an_agent

    environments = tmp_path / ".cuga" / "environments"
    the_desk(environments / "order-desk")
    the_desk(environments / "billing")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError, match="prefix in its site.yaml"):
        for_an_agent(["order-desk", "billing"])

    the_desk(environments / "billing", prefix="billing")
    adapters, given = for_an_agent(["order-desk", "billing"])

    names = [tool.name for tool in given["tools"]]
    assert [use.look_tool for use in adapters] == ["memory_look", "billing_look"]
    assert {"memory_look", "billing_look", "memory_confirm", "billing_confirm"} <= set(names)
    assert len(names) == len(set(names)), "no two tools of the agent have one name"


def test_the_callers_own_prefix_stands_above_the_one_that_the_site_names(tmp_path, desks):
    named = the_desk(tmp_path / "named" / "order-desk", prefix="billing")
    plain = the_desk(tmp_path / "plain" / "order-desk")

    assert ComputerUse.from_folder(named).look_tool == "billing_look"
    assert ComputerUse.from_folder(named, prefix="desk").look_tool == "desk_look"
    assert ComputerUse.from_folder(plain).look_tool == "memory_look", "the kind's own word, as before"


@pytest.mark.parametrize("wrong", ["Billing", "2nd", "two words", "", "a-b", "x" * 21, 5])
def test_a_prefix_that_cannot_begin_the_name_of_a_tool_is_a_problem_of_the_file(tmp_path, desks, wrong):
    problems = check(the_desk(tmp_path / "order-desk", prefix=wrong))

    assert [(problem.file, problem.where) for problem in problems] == [("site.yaml", "prefix")]


def test_a_prefix_of_small_letters_digits_and_underscores_is_taken(tmp_path, desks):
    for number, right in enumerate(["b", "billing", "crm_2", "x" * 20]):
        assert load(the_desk(tmp_path / str(number) / "order-desk", prefix=right)).site.prefix == right


def test_a_site_says_whether_several_steps_are_taken_in_one_call_and_for_which_screens(tmp_path, desks):
    def step(site: Path) -> set:
        (tool,) = [t for t in ComputerUse.from_folder(site).tools() if t.name == "memory_steps"]
        return set(tool.args_schema.model_json_schema()["$defs"]["memory_step"]["properties"])

    shown_only = step(the_desk(tmp_path / "shown" / "order-desk", plans="screen"))
    later_too = step(the_desk(tmp_path / "later" / "order-desk", plans=True))

    assert shown_only == {"action", "element", "text", "key"}, "an element is named by its id on the screen"
    assert later_too == shown_only | {"role", "name", "expect"}
    with pytest.raises(ConfigError) as refused:
        load(the_desk(tmp_path / "other" / "order-desk", plans="every screen"))
    assert [(p.file, p.where) for p in refused.value.problems] == [("site.yaml", "plans")]


def test_a_site_says_that_its_model_reads_pictures_and_of_which_family_it_is(tmp_path, desks):
    """Off unless the file says so. The web kind gives pictures of its pages, and the desk in memory
    gives none: a site of that kind cannot be set for such a model."""
    from cuga.backend.computer_use.dialect_fara import Fara

    web = write(tmp_path / "set" / "web-desk", {**WEB, "picture_model": "fara"})
    plain = write(tmp_path / "plain" / "web-desk", WEB)

    assert load(plain).site.picture_model is None and ComputerUse.from_folder(plain).picture_model is None
    assert load(web).site.picture_model == "fara"
    assert isinstance(ComputerUse.from_folder(web).picture_model, Fara)
    assert ComputerUse.from_folder(web, picture_model=None).picture_model is None, "the caller stands above"
    assert (
        load(write(tmp_path / "off" / "web-desk", {**WEB, "picture_model": False})).site.picture_model is None
    )

    with pytest.raises(ConfigError) as unknown:
        load(write(tmp_path / "other" / "web-desk", {**WEB, "picture_model": "clippy"}))
    assert said(unknown.value.problems) == [
        "site.yaml: picture_model: picture_model names the family of a model that reads pictures. Known: fara. "
        "Leave it out for a model that calls tools"
    ]
    with pytest.raises(ConfigError) as no_pictures:
        load(the_desk(tmp_path / "memory" / "order-desk", picture_model="fara"))
    assert said(no_pictures.value.problems) == [
        "site.yaml: picture_model: the desk-in-memory kind gives no pictures of its screen, so no model that "
        "reads pictures can operate it"
    ]


def test_a_site_says_how_many_times_larger_than_the_screen_its_pictures_are_sent(tmp_path, desks):
    """As large as the screen unless the file says so, and only for a model that reads pictures."""
    larger = write(tmp_path / "larger" / "web-desk", {**WEB, "picture_model": "fara", "picture_scale": 1.5})
    as_it_is = write(tmp_path / "as-it-is" / "web-desk", {**WEB, "picture_model": "fara"})

    assert load(as_it_is).site.picture_scale == 1 == ComputerUse.from_folder(as_it_is).picture_scale
    assert ComputerUse.from_folder(as_it_is).translator(object()).scale == 1
    assert load(larger).site.picture_scale == 1.5 == ComputerUse.from_folder(larger).picture_scale
    assert ComputerUse.from_folder(larger).translator(object()).scale == 1.5
    assert ComputerUse.from_folder(larger, picture_scale=2).picture_scale == 2, "the caller stands above"
    assert ComputerUse.from_folder(larger, picture_model=None).picture_model is None, (
        "a caller that gives the folder to a model that calls tools need not say anything of the size"
    )

    with pytest.raises(ConfigError) as alone:
        load(write(tmp_path / "alone" / "web-desk", {**WEB, "picture_scale": 1.5}))
    assert said(alone.value.problems) == [
        "site.yaml: picture_scale: it is for a model that reads pictures: name the family of the model "
        "with picture_model, or leave picture_scale out"
    ]
    for number, wrong in enumerate([0.5, 3.5, "large"]):
        folder = write(
            tmp_path / f"wrong-{number}" / "web-desk",
            {**WEB, "picture_model": "fara", "picture_scale": wrong},
        )
        assert [(problem.file, problem.where) for problem in check(folder)] == [
            ("site.yaml", "picture_scale")
        ]


def test_what_the_caller_says_stands_above_what_the_files_say(tmp_path, desks):
    folder = the_desk(tmp_path / "order-desk")

    as_written = ComputerUse.from_folder(folder)
    changed = ComputerUse.from_folder(folder, plans=True, name="The desk", prefix="desk")

    assert "memory_steps" not in [t.name for t in as_written.tools()]
    assert "desk_steps" in [t.name for t in changed.tools()] and changed.name == "The desk"


async def test_the_caller_can_set_the_kind_for_one_run_and_see_every_environment_that_is_made(
    tmp_path, desks
):
    """A browser with a window for a person who watches, a record of every session: the files stay as they are."""
    folder = the_desk(tmp_path / "order-desk")
    made = []

    def noted(environment):
        made.append(environment)
        return environment

    use = ComputerUse.from_folder(
        folder, credentials=SIGN_ON.__getitem__, settings={"settle_seconds": 0.7}, wrap=noted
    )
    await use.stepper.look(SessionKey("", "conversation-1", "order-desk"))
    await use.aclose()

    assert [type(e).__name__ for e in made] == ["InMemoryTextScreen"] * len(made) and made[-1].was_opened
    assert made[-1]._settle_timeout == 0.7, "what the caller set, not the 0.3 of the file"  # noqa: SLF001


def test_files_that_cannot_be_used_make_no_adapter(tmp_path, desks):
    folder = write(tmp_path / "broken", {"kind": "desk-in-memory", "rules": {"read_only": "sometimes"}})

    with pytest.raises(ConfigError) as refused:
        ComputerUse.from_folder(folder)

    assert [(p.file, p.where) for p in refused.value.problems] == [("site.yaml", "rules.read_only")]


# ── What the checker says ────────────────────────────────────────────────────


def cancel(**changes: Any) -> Dict[str, Any]:
    return {**desk_data.CANCEL_ORDER, **changes}


def step(number: int, **changes: Any) -> list:
    steps = [dict(s) for s in desk_data.CANCEL_ORDER["steps"]]
    steps[number] = {**steps[number], **changes}
    return steps


@pytest.mark.parametrize(
    "site, profile, procedures, expected",
    [
        (
            None,
            None,
            None,
            ["site.yaml: the file is missing: it names the kind of environment and its settings"],
        ),
        (
            "kind: [web\n",
            None,
            None,
            ["site.yaml: line 2: not valid YAML: expected ',' or ']', but got '<stream end>'"],
        ),
        (
            "- web\n",
            None,
            None,
            ["site.yaml: the file has to hold named settings, and it holds something else"],
        ),
        ({"name": "desk"}, None, None, ["site.yaml: kind: Field required"]),
        (
            {"kind": "teletype"},
            None,
            None,
            [
                "site.yaml: kind: there is no kind of environment named 'teletype'. Known: desk-in-memory, terminal, web"
            ],
        ),
        (
            {**DESK, "rules": {"procedure_approval": "sometimes"}},
            None,
            None,
            [
                "site.yaml: rules.procedure_approval: Input should be 'at_start', 'at_first_change', 'at_every_change' or 'never'"
            ],
        ),
        (
            {**DESK, "api_key": "abc123", "login": {"password": "open-sesame"}},  # pragma: allowlist secret
            None,
            None,
            [
                "site.yaml: api_key: a secret does not belong in a file: name it under secrets and give its value in code",
                "site.yaml: login.password: a secret does not belong in a file: name it under secrets and give its value in code",
            ],
        ),
        (
            DESK,
            {"signatures": [{"state": "menu"}]},
            None,
            ["profile.yaml: signatures[0]: signature of state 'menu' has no condition"],
        ),
        (
            DESK,
            {"signatures": [{"state": "menu", "title": {"pattern": "("}}]},
            None,
            [
                "profile.yaml: signatures[0].title: pattern is not a valid regular expression: missing ), unterminated subpattern at position 0"
            ],
        ),
        (
            DESK,
            {
                **states_and_effects(desk_data.PROFILE),
                "effects": [{"state": "nowhere", "action": "press", "effect": "read"}],
            },
            None,
            ["profile.yaml: effect rules name states that have no signature: nowhere"],
        ),
        (
            DESK,
            {**states_and_effects(desk_data.PROFILE), "kind": "web"},
            None,
            ["profile.yaml: kind: the profile is for web, and the site is desk-in-memory"],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"cancel-order.yaml": cancel(steps=step(0, expect="lobby"))},
            ["procedures/cancel-order.yaml: step choose-find: the profile has no state 'lobby'"],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"cancel-order.yaml": cancel(steps=step(1, action={"name": "swipe"}))},
            ["procedures/cancel-order.yaml: step open-find: the environment has no action 'swipe'"],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"cancel-order.yaml": cancel(params={**desk_data.CANCEL_ORDER["params"], "priority": {}})},
            ["procedures/cancel-order.yaml: params: no step uses priority"],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"a.yaml": cancel(), "b.yaml": cancel(name="Cancel order")},
            [
                "procedures/b.yaml: name: 'Cancel order' gives the same tool name as the procedure in procedures/a.yaml"
            ],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"cancel-order.yaml": "name: cancel-order\nsteps:\n  - id: one\n   expect: menu\n"},
            [
                "procedures/cancel-order.yaml: line 4: not valid YAML: expected <block end>, but found '<block mapping start>'"
            ],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"cancel-order.yaml": cancel(steps=[])},
            ["procedures/cancel-order.yaml: procedure 'cancel-order' has no steps"],
        ),
        (
            DESK,
            states_and_effects(desk_data.PROFILE),
            {"cancel-order.yaml": cancel(steps=step(8, capture={"refund": {"pattern": "Refund ([0-9.]+"}}))},
            [
                "procedures/cancel-order.yaml: steps[8].capture.refund: pattern is not a valid regular expression: missing ), unterminated subpattern at position 7"
            ],
        ),
    ],
)
def test_the_checker_says_what_is_wrong_with_the_file_and_the_place(
    tmp_path, desks, site, profile, procedures, expected
):
    folder = write(tmp_path / "desk", site, profile, procedures)

    assert said(check(folder)) == expected
    with pytest.raises(ConfigError):
        load(folder)


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({}, ["site.yaml: start is missing: the address the session begins at"]),
        ({"start": "desk.example"}, ["site.yaml: start is not a web address: 'desk.example'"]),
        ({**WEB, "colour": "blue"}, ["site.yaml: the web kind has no setting 'colour'"]),
        ({**WEB, "headless": "no"}, ["site.yaml: headless has the wrong kind of value"]),
        (
            {**WEB, "minimized": True},
            ["site.yaml: minimized is for a browser with a window: set headless to false as well"],
        ),
        (
            {**WEB, "headless": False, "minimized": "yes"},
            ["site.yaml: minimized has the wrong kind of value"],
        ),
        ({**WEB, "headless": False, "minimized": True}, []),
        (
            {**WEB, "allowed": ["https://sso.example", "https://desk.example/login"]},
            [
                "site.yaml: allowed holds something that is not a site, such as https://desk.example: 'https://desk.example/login'"
            ],
        ),
        (
            {**WEB, "sign_in": {"user": "DESK_USER", "pin": "DESK_PIN", "sign_out": 7}},
            ["site.yaml: sign_in has no setting 'pin'", "site.yaml: sign_in.sign_out has to be text"],
        ),
    ],
)
def test_the_web_kind_checks_its_own_settings(tmp_path, settings, expected):
    folder = write(tmp_path / "web-desk", {"kind": "web", **settings})

    assert said(check(folder)) == expected


def test_a_web_site_with_its_profile_and_procedures_passes_the_check_with_no_browser(tmp_path):
    sign_in = {
        "user": "DESK_USER",
        "password": "DESK_PASSWORD",  # pragma: allowlist secret
        "sign_out": "Sign off",
    }
    folder = write(
        tmp_path / "web-order-desk",
        {**WEB, "allowed": ["https://sso.example"], "sign_in": sign_in},
        states_and_effects(web_data.PROFILE),
        {"cancel-order.yaml": web_data.CANCEL_ORDER},
    )

    loaded = load(folder)

    assert loaded.profile == web_data.profile().model_copy(update={"name": "web-order-desk"})
    assert loaded.site.settings["sign_in"]["password"] == "DESK_PASSWORD", (
        "the name it is stored under"
    )  # pragma: allowlist secret


def test_every_problem_is_told_at_once(tmp_path, desks):
    folder = write(
        tmp_path / "desk",
        {**DESK, "rules": {"read_only": "sometimes"}, "token": "t-123"},  # pragma: allowlist secret
        {"signatures": [{"state": "menu"}]},
        {"cancel-order.yaml": cancel(steps=[]), "other.yaml": "- not\n- a procedure\n"},
    )

    problems = check(folder)

    assert [(p.file, p.where) for p in problems] == [
        ("site.yaml", "token"),
        ("site.yaml", "rules.read_only"),
        ("profile.yaml", "signatures[0]"),
        ("procedures/cancel-order.yaml", ""),
        ("procedures/other.yaml", ""),
    ]
    assert isinstance(problems[0], Problem)


def test_the_command_prints_every_problem_and_ends_with_one_when_there_is_any(tmp_path, desks, capsys):
    good = the_desk(tmp_path / "order-desk")
    bad = write(tmp_path / "broken", {"kind": "teletype"})

    ok = check_command([str(good)])
    first = capsys.readouterr().out
    failed = check_command([str(good), str(bad)])
    second = capsys.readouterr().out

    assert ok == 0 and first == f"{good}: ok. order-desk, kind desk-in-memory, 7 states, 3 procedures\n"
    assert failed == 1 and second.splitlines()[1].startswith(
        f"{bad}: site.yaml: kind: there is no kind of environment"
    )
    assert check_command([]) == 2


# ── A draft goes into the folder, and a person reads it there ────────────────


async def test_a_drafted_procedure_is_written_into_the_folder_with_its_notes(tmp_path, desks, desk):
    from .test_draft import PARAMETERS, walk

    folder = the_desk(tmp_path / "order-desk")
    draft = draft_procedure(await walk(desk), name="cancel-an-order", parameters=PARAMETERS)

    written = write_draft(draft, folder)

    text = written.read_text()
    assert written == folder / "procedures" / "cancel-an-order.yaml"
    assert text.splitlines()[:3] == [
        "# A draft from a recorded run. Read it before it is used.",
        "# - Drafted from 9 recorded actions. Read every step before the procedure is used.",
        "# - Nothing is read from the last screen. Add a capture for what the task has to report.",
    ]
    assert check(folder) == [], "the draft fits the profile it was recorded on"
    assert "cancel-an-order" in [p.name for p in load(folder).procedures]


def test_drafted_signatures_stand_in_the_file_as_comments_for_the_profile(tmp_path):
    from cuga.backend.computer_use.draft import Draft

    draft = Draft(
        procedure={
            "name": "open",
            "steps": [{"id": "1-click", "expect": "orders", "action": {"name": "click"}}],
        },
        signatures=[{"state": "orders", "address": {"pattern": r"https?://[^/]+/orders(\?.*)?"}}],
        notes=["Check it."],
    )

    text = write_draft(draft, tmp_path).read_text()

    assert "# Signatures for profile.yaml, drafted from the addresses of the screens:" in text
    assert "#   - state: orders" in text and yaml.safe_load(text)["name"] == "open"


@pytest.mark.parametrize("name", ["../profile", "orders/cancel", "a whole path"])
def test_a_draft_whose_name_is_a_path_is_refused_and_nothing_is_written(tmp_path, name):
    """A draft is written under its name. One named ../profile was written over the profile of the
    environment, and one named with a folder went where no procedure is read from."""
    from cuga.backend.computer_use.draft import Draft

    folder = write(tmp_path / "order-desk", profile="signatures: []  # as a team wrote it\n")
    elsewhere = tmp_path / "elsewhere"
    steps = [{"id": "1-click", "expect": "orders", "action": {"name": "click"}}]
    named = str(elsewhere / "open") if name == "a whole path" else name
    draft = Draft(procedure={"name": named, "steps": steps}, signatures=[], notes=[])

    with pytest.raises(ValueError, match="is not the name of a file"):
        write_draft(draft, folder)

    assert sorted(path.name for path in folder.iterdir()) == ["profile.yaml"], "no folder was made for it"
    assert (folder / "profile.yaml").read_text() == "signatures: []  # as a team wrote it\n"
    assert not elsewhere.exists()

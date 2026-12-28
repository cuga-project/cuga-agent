"""Files: a page that takes one, and a page that gives one.

A session has a folder that it may take files from and a folder that it keeps files in, each named in the
settings of its site. With neither, a file field cannot be used and a file that a page gives is not kept,
and the reading says so. The pages are the test desk's, on a local port: nothing here needs a model or
CUGA's server.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from cuga.backend.computer_use import Action, EnvironmentFailure, InvalidAction, StaleObservation
from cuga.backend.computer_use.web import FILE_ADDRESS, FILE_TITLE, SignIn

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

CONTRACT = b"The contract, signed.\n"


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


def choosing(observation, name, option) -> Action:
    return Action("choose", {"element": element(observation, "choice", name), "option": option})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


@pytest.fixture
def folders(tmp_path):
    """A folder to take files from, with two files in it, and an empty one to keep files in. Beside them
    stands a file that no session may take."""
    give, keep = tmp_path / "to-send", tmp_path / "kept"
    give.mkdir()
    keep.mkdir()
    (give / "contract.txt").write_bytes(CONTRACT)
    (give / "photo.png").write_bytes(b"a picture")
    (give / ".hidden").write_text("not a file to send")
    (give / "more").mkdir()
    (tmp_path / "private.txt").write_text("nobody named this folder")
    os.symlink(tmp_path / "private.txt", give / "a-way-out.txt")
    return give, keep


def files(web: Web, folders=None, **options):
    app = web.app()
    if folders is not None:
        options = {"uploads": str(folders[0]), "downloads": str(folders[1]), **options}
    return app, web.environment(app, path="/files", sign_in=None, **options)


def choice(observation, name):
    return next(e for e in observation.elements if e.role == "choice" and e.name == name)


# ── A page that takes a file ─────────────────────────────────────────────────


async def test_a_file_field_is_a_choice_among_the_files_of_the_folder_that_the_session_takes_files_from(
    web: Web, folders
):
    """Its options are the files that stand in that folder: no folder in it, no file that is kept out of
    sight, and no name that leads out of it."""
    app, environment = files(web, folders)
    page = await environment.open()

    chosen = await do(environment, page, choosing(page, "Attachment", "contract.txt"))
    sent = await do(environment, chosen, click(chosen, "button", "Send the file"))

    field = choice(page, "Attachment")
    assert (field.value, field.editable, field.options) == ("", True, ("contract.txt", "photo.png"))
    assert choice(page, "File").options == field.options, "a file field that nothing names is called File"
    assert choice(chosen, "Attachment").value == "contract.txt"
    assert sent.messages == (f"Received contract.txt, {len(CONTRACT)} bytes",)
    assert app.received == [("form", "contract.txt", CONTRACT)]


@pytest.mark.parametrize("named", ["private.txt", "../private.txt", "a-way-out.txt", ".hidden", "more", ""])
async def test_a_file_that_does_not_stand_in_the_folder_cannot_be_chosen(web: Web, folders, named):
    app, environment = files(web, folders)
    page = await environment.open()

    with pytest.raises(InvalidAction, match="has no file"):
        await do(environment, page, choosing(page, "Attachment", named))

    assert environment.sent == [] and choice(await environment.observe(), "Attachment").value == ""


async def test_a_page_that_asks_for_a_file_through_a_button_of_its_own_is_a_screen_with_the_same_choice(
    web: Web, folders
):
    """The field is one that nobody sees, and the page's button stands for it. What the browser would open
    is a box of its own to pick a file in. It is a screen, as a question of the page is: the choice among
    the files, and the answer that gives none. This page sends the file the moment it is chosen."""
    app, environment = files(web, folders)
    page = await environment.open()

    asked = await do(environment, page, click(page, "button", "Add a picture"))
    read_again, waited = await environment.observe(), await environment.wait(timeout=0.2)
    given = await do(environment, asked, choosing(asked, "File", "photo.png"))

    assert (asked.title, asked.address, asked.stable) == (FILE_TITLE, FILE_ADDRESS, True)
    assert read_again == asked and waited == asked, "it is the screen for as long as the page asks"
    assert [(e.role, e.name, e.options) for e in asked.elements] == [
        ("choice", "File", ("contract.txt", "photo.png")),
        ("answer", "Cancel", ()),
    ]
    assert asked.body == "The page asks for a file. It takes: .png,.jpg."
    assert asked.messages == ('The page "Order desk: files" asks for a file.',)
    assert given.title == "Order desk: files" and given.body.splitlines()[0] == (
        "Received at once: photo.png, 9 bytes"
    )
    assert given.messages == ('The page asked for a file. It was given "photo.png".',)
    assert app.received == [("at once", "photo.png", b"a picture")]


async def test_a_field_that_a_page_makes_for_the_moment_is_asked_about_in_the_same_way(web: Web, folders):
    """No reading holds such a field: it stands nowhere in the page."""
    app, environment = files(web, folders)
    page = await environment.open()

    asked = await do(environment, page, click(page, "button", "Import a list"))
    given = await do(environment, asked, choosing(asked, "File", "contract.txt"))

    assert asked.body == "The page asks for a file."
    assert f"Received at once: contract.txt, {len(CONTRACT)} bytes" in given.body
    assert app.received == [("at once", "contract.txt", CONTRACT)]


async def test_a_page_that_asks_for_a_file_can_be_given_none_and_nothing_else_is_done_meanwhile(
    web: Web, folders
):
    app, environment = files(web, folders)
    page = await environment.open()
    asked = await do(environment, page, click(page, "button", "Add a picture"))

    with pytest.raises(InvalidAction, match="the page asks for a file"):
        await do(environment, asked, Action("press", {"key": "enter"}))
    with pytest.raises(InvalidAction, match="has no file"):
        await do(environment, asked, choosing(asked, "File", "private.txt"))
    none = await do(environment, asked, click(asked, "answer", "Cancel"))

    assert none.title == "Order desk: files" and none.messages == (
        "The page asked for a file. None was given.",
    )
    assert app.received == [] and len(environment.sent) == 2


async def test_an_answer_that_was_chosen_on_another_screen_is_refused_and_the_page_goes_on_asking(
    web: Web, folders
):
    app, environment = files(web, folders)
    page = await environment.open()
    asked = await do(environment, page, click(page, "button", "Add a picture"))

    with pytest.raises(StaleObservation):
        await environment.act(choosing(asked, "File", "photo.png"), expected_version=page.version)

    assert await environment.observe() == asked and app.received == []


async def test_of_very_many_files_the_first_are_named_and_any_one_is_chosen_by_its_name(web: Web, tmp_path):
    """A reading names so many files and no more, and says how many the folder holds. One that it does
    not name is chosen by its name all the same, as an option of a long list is."""
    give = tmp_path / "many"
    give.mkdir()
    for number in range(1, 64):
        (give / f"scan-{number:03}.txt").write_text(f"scan {number}")
    app, environment = files(web, uploads=str(give))
    page = await environment.open()

    asked = await do(environment, page, click(page, "button", "Import a list"))
    given = await do(environment, asked, choosing(asked, "File", "scan-063.txt"))

    more = "The folder of files to give holds 63 files. The first 60 are listed, and any one of them all is chosen by its name."
    assert choice(page, "Attachment").options == tuple(f"scan-{number:03}.txt" for number in range(1, 61))
    assert page.messages == (more,)
    assert choice(asked, "File").options == choice(page, "Attachment").options
    assert asked.messages == ('The page "Order desk: files" asks for a file.', more)
    assert app.received == [("at once", "scan-063.txt", b"scan 63")] and "scan-063.txt" in given.body


async def test_a_folder_of_files_that_is_gone_gives_none_and_the_page_is_read_all_the_same(
    web: Web, tmp_path
):
    give = tmp_path / "there-for-a-while"
    give.mkdir()
    (give / "one.txt").write_text("one")
    _, environment = files(web, uploads=str(give))
    page = await environment.open()
    (give / "one.txt").unlink()
    give.rmdir()

    without = await environment.observe()

    assert choice(page, "Attachment").options == ("one.txt",)
    assert choice(without, "Attachment").options == () and without.stable


async def test_a_file_that_could_not_be_given_is_a_failure_and_the_page_asks_no_more(web: Web, folders):
    """Whether the page got the file is not known then. The box that asked is gone either way."""
    from playwright.async_api import FileChooser

    app, environment = files(web, folders)
    page = await environment.open()
    asked = await do(environment, page, click(page, "button", "Add a picture"))
    set_files = FileChooser.set_files

    async def fails(self, *given, **more):
        raise RuntimeError("the browser went away")

    FileChooser.set_files = fails
    try:
        with pytest.raises(EnvironmentFailure, match="could not be given in the browser: RuntimeError"):
            await do(environment, asked, choosing(asked, "File", "photo.png"))
    finally:
        FileChooser.set_files = set_files

    after = await environment.observe()
    assert after.title == "Order desk: files" and app.received == []


async def test_what_the_screen_that_asks_said_is_not_said_again_by_the_page_after_it(web: Web, folders):
    """A file that was on its way arrives while the page asks for another. The screen that asks says so,
    and is another screen for it. The page after the answer says what became of the answer, and no more."""
    app, environment = files(web, folders, hung=0.3)
    page = await environment.open()
    slow = await do(environment, page, click(page, "link", "A file that arrives slowly"))
    asked = await do(environment, slow, click(slow, "button", "Add a picture"))
    await asyncio.sleep(app.slow_file_seconds + 0.6)

    arrived = await environment.observe()
    none = await do(environment, arrived, click(arrived, "answer", "Cancel"))

    kept = f'The page gave a file. It is kept as "slow.bin": {app.large_bytes} bytes.'
    assert asked.messages == ('The page "Order desk: files" asks for a file.',)
    assert arrived.messages == (kept, 'The page "Order desk: files" asks for a file.')
    assert arrived.version == asked.version + 1 and arrived.title == FILE_TITLE
    assert none.messages == ("The page asked for a file. None was given.",)


async def test_a_session_that_is_closed_while_a_page_asks_for_a_file_signs_off_all_the_same(
    web: Web, folders
):
    """The box to pick a file in holds nothing up. It is let go, and the page is the screen again: the one
    on which the session finds its way out."""
    app = web.app()
    environment = web.environment(
        app, path="/files", sign_in=SignIn(sign_out="Sign off"), uploads=str(folders[0])
    )
    page = await environment.open()
    asked = await do(environment, page, click(page, "button", "Add a picture"))

    await environment.close()

    assert asked.title == FILE_TITLE and app.left_the_files == 1 and app.received == []


async def test_with_no_folder_to_take_files_from_a_file_field_cannot_be_used_and_the_reading_says_so(
    web: Web,
):
    app, environment = files(web)
    page = await environment.open()

    asked = await do(environment, page, click(page, "button", "Add a picture"))

    field = next(e for e in page.elements if e.name == "Attachment")
    assert (field.role, field.editable, field.options) == ("field", False, ())
    assert asked.title == "Order desk: files" and asked.messages == (
        "The page asked for a file. This session has no folder of files to give: none was given.",
    )
    assert app.received == []


# ── A page that gives a file ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("how", "link", "name", "held"),
    [
        (
            "its server says that it is to be kept",
            ("link", "The report"),
            "report.csv",
            b"number,status\n1182,open\n",
        ),
        ("the link says so", ("link", "The statement"), "statement.txt", b"A statement.\n"),
        ("the page's script made it", ("button", "Write a note"), "note.txt", b"A note that the page wrote."),
    ],
)
async def test_a_file_that_a_page_gives_is_kept_and_the_reading_says_under_which_name(
    web: Web, folders, how, link, name, held
):
    _, environment = files(web, folders)
    page = await environment.open()

    after = await do(environment, page, click(page, *link))

    assert after.stable and after.address == page.address, "the page stays where it is"
    assert after.messages == (f'The page gave a file. It is kept as "{name}": {len(held)} bytes.',)
    assert (folders[1] / name).read_bytes() == held and os.listdir(folders[1]) == [name]


async def test_a_file_is_not_kept_over_one_that_is_there_and_not_outside_the_folder(web: Web, folders):
    _, environment = files(web, folders)
    page = await environment.open()

    first = await do(environment, page, click(page, "link", "The report"))
    second = await do(environment, first, click(first, "link", "The report"))
    leaves = await do(environment, second, click(second, "link", "A file whose name leaves"))

    assert second.messages == ('The page gave a file. It is kept as "report (2).csv": 24 bytes.',)
    kept = set(os.listdir(folders[1]))
    assert {"report.csv", "report (2).csv"} < kept and len(kept) == 3
    (left,) = kept - {"report.csv", "report (2).csv"}
    assert leaves.messages == (f'The page gave a file. It is kept as "{left}": 34 bytes.',)
    assert left.endswith("leaves.txt") and not set(left) & {"/", "\\"}
    assert sorted(os.listdir(folders[1].parent)) == ["kept", "private.txt", "to-send"], "nothing beside it"


async def test_a_file_that_is_larger_than_a_session_keeps_is_not_kept(web: Web, folders):
    app, environment = files(web, folders, largest_file=100_000)
    page = await environment.open()

    after = await do(environment, page, click(page, "link", "A large file"))

    assert after.messages == (
        'The page gave a file, "large.bin". It is larger than this session keeps, and was not kept.',
    )
    assert os.listdir(folders[1]) == [] and app.large_bytes > 100_000


async def test_a_file_that_grows_larger_than_a_session_keeps_is_given_up_on_while_it_arrives(
    web: Web, folders
):
    """The size of a file is known for certain at its end only, and a file with no end, or one of very many
    bytes, had filled the disk by then. It is measured while it arrives, and its server is not asked for
    the rest."""
    app, environment = files(web, folders, largest_file=1_000, hung=0.3)
    page = await environment.open()
    started = time.monotonic()

    await do(environment, page, click(page, "link", "A file that arrives slowly"))
    after = await environment.wait(timeout=1.0)
    took = time.monotonic() - started
    await asyncio.sleep(app.slow_file_seconds + 0.6)

    assert 'The page gave a file, "slow.bin". It is larger than this session keeps, and was not kept.' in (
        after.messages
    ), after.messages
    assert took < app.slow_file_seconds, f"it was measured at its end only: {took:.2f} s"
    assert app.broken_off == ["/files/slow.bin"], "the rest of it was fetched all the same"
    assert os.listdir(folders[1]) == []


async def test_a_file_that_is_too_large_at_its_end_is_taken_off_the_disk(web: Web, folders):
    """One that arrives in a moment is measured when it is there. The browser holds it until the session
    ends: what is not kept is not left with it meanwhile."""
    from playwright.async_api import Download

    app, environment = files(web, folders, largest_file=100_000)
    page = await environment.open()
    held, delete = [], Download.delete

    async def noted(self):
        held.append(await self.path())
        return await delete(self)

    Download.delete = noted
    try:
        await do(environment, page, click(page, "link", "A large file"))
    finally:
        Download.delete = delete

    assert len(held) == 1 and not os.path.exists(held[0]), "the browser still holds what was not kept"


async def test_a_file_that_is_not_kept_for_want_of_a_folder_is_not_fetched_to_its_end(web: Web):
    app, environment = files(web, hung=0.3)
    page = await environment.open()

    after = await do(environment, page, click(page, "link", "A file that arrives slowly"))
    await asyncio.sleep(app.slow_file_seconds + 0.6)

    assert after.messages == (
        'The page gave a file, "slow.bin". This session keeps no files: it was not kept.',
    )
    assert app.broken_off == ["/files/slow.bin"], "the rest of it was fetched all the same"


async def test_the_folder_to_keep_files_in_is_made_when_the_first_file_comes(web: Web, folders, tmp_path):
    _, environment = files(web, folders, downloads=str(tmp_path / "not" / "there" / "yet"))
    page = await environment.open()

    after = await do(environment, page, click(page, "link", "The report"))

    assert after.messages == ('The page gave a file. It is kept as "report.csv": 24 bytes.',)
    assert os.listdir(tmp_path / "not" / "there" / "yet") == ["report.csv"]


async def test_a_file_that_takes_its_time_is_not_waited_for_and_is_kept_when_it_is_there(web: Web, folders):
    """A large file arrives for longer than a screen is given. The page is read without it, and says that
    the file is on its way. When it is there it is kept, and the reading after that says so."""
    app, environment = files(web, folders, hung=0.4)
    page = await environment.open()
    started = time.monotonic()

    on_its_way = await do(environment, page, click(page, "link", "A file that arrives slowly"))
    took = time.monotonic() - started
    still = await environment.observe()
    await asyncio.sleep(app.slow_file_seconds + 0.5)
    there = await environment.observe()
    began = time.monotonic()
    after = await do(environment, there, click(there, "link", "The report"))

    assert on_its_way.stable and took < app.slow_file_seconds, f"the click waited for the file: {took:.2f} s"
    assert on_its_way.messages == ('The page is giving a file, "slow.bin". It has not all arrived yet.',)
    assert still.messages == on_its_way.messages and still.version == on_its_way.version, (
        "it is given up on once: a reading while it arrives says the same, and no second time"
    )
    assert os.listdir(folders[1]) == ["slow.bin"] or sorted(os.listdir(folders[1])) == [
        "report.csv",
        "slow.bin",
    ]
    assert there.messages == (
        'The page is giving a file, "slow.bin". It has not all arrived yet.',
        f'The page gave a file. It is kept as "slow.bin": {app.large_bytes} bytes.',
    )
    assert there.version == on_its_way.version + 1, "the page says something new: it is another screen"
    assert after.messages == ('The page gave a file. It is kept as "report.csv": 24 bytes.',)
    assert time.monotonic() - began < 0.8, (
        "a file that has arrived is not waited for again, and a page that gave a file is not waited for "
        "as one that is leaving"
    )


async def test_a_page_with_a_clock_is_another_screen_after_it_was_given_a_file(web: Web, folders):
    """A page whose clock goes on is the same screen from one reading to the next. The screen that asks
    for a file is another one, and so is the page after it, also when it shows what it showed before."""
    app = web.app(clock_ms=40)
    environment = web.environment(
        app, path="/files", sign_in=None, uploads=str(folders[0]), downloads=str(folders[1])
    )
    page = await environment.open()
    for _ in range(50):
        if page.changing:
            break
        await asyncio.sleep(0.1)
        page = await environment.observe()
    assert page.changing, "the clock is known as a part that changes by itself"

    asked = await do(environment, page, click(page, "button", "Add a picture"))
    none = await do(environment, asked, click(asked, "answer", "Cancel"))
    again = await do(environment, none, click(none, "button", "Add a picture"))
    after = await do(environment, again, click(again, "answer", "Cancel"))

    assert after.messages == none.messages and after.changing, "the page shows what it showed before"
    assert after.version > again.version and after.digest != again.digest
    assert after.title == "Order desk: files" and app.received == []


async def test_a_file_that_cannot_be_kept_is_told_as_one_that_was_not(web: Web, folders, tmp_path):
    """The folder for the files of a page is made when the first one comes. Where it cannot be made, the
    page gave its file all the same, and the reading says what became of it."""
    (tmp_path / "taken").write_text("a file stands where the folder was to be")
    _, environment = files(web, folders, downloads=str(tmp_path / "taken" / "kept"))
    page = await environment.open()

    after = await do(environment, page, click(page, "link", "The report"))

    assert after.stable and len(after.messages) == 1
    assert after.messages[0].startswith('The page gave a file, "report.csv", and it could not be kept: ')


async def test_with_no_folder_to_keep_files_in_a_file_is_not_kept_and_the_reading_says_so(web: Web):
    _, environment = files(web)
    page = await environment.open()

    after = await do(environment, page, click(page, "link", "The report"))

    assert after.stable and after.messages == (
        'The page gave a file, "report.csv". This session keeps no files: it was not kept.',
    )

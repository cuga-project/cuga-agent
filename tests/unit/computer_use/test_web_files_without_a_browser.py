"""Files on the web, without a browser: the class of choosing one, a name that is safe to keep one under,
and the two folders as settings of a site."""

from __future__ import annotations

import pytest

from cuga.backend.computer_use import Action, Effect, Element
from cuga.backend.computer_use.web import CHOOSE, CLICK, check, safe_name, source, written_at

pytestmark = pytest.mark.unit


def test_choosing_a_file_is_a_change_and_giving_none_is_not():
    """Some pages send a file the moment it is chosen. Giving none changes nothing, as the answer that
    declines a question changes nothing."""
    file = Element("e1", "choice", "File", "", True, ("contract.txt",))
    none = Element("e2", "answer", "Cancel")

    assert (
        CHOOSE.effect_of(Action("choose", {"element": "e1", "option": "contract.txt"}), file) is Effect.WRITE
    )
    assert CLICK.effect_of(Action("click", {"element": "e2"}), none) is Effect.READ


def test_a_name_for_a_file_that_a_page_gives_leads_nowhere_but_into_the_folder():
    """The browser makes such a name harmless before it tells it. A name is made harmless here all the
    same: it is the name of a file that this process writes."""
    assert safe_name("report.csv") == "report.csv"
    assert safe_name("../../etc/passwd") == "passwd" and safe_name("C:\\Users\\x\\list.txt") == "list.txt"
    assert safe_name(".bashrc") == "bashrc" and safe_name("..") == "file" and safe_name("") == "file"
    assert safe_name("a\x00b\nc.txt") == "abc.txt" and len(safe_name("x" * 400 + ".txt")) == 150


def test_the_two_folders_are_settings_of_the_web_kind_and_each_is_a_whole_path_to_a_folder(tmp_path):
    site = {"start": "http://desk.example/"}
    there = str(tmp_path)

    assert check({**site, "uploads": there, "downloads": there}) == []
    assert check({**site, "uploads": "files", "downloads": 7}) == [
        "uploads has to be the whole path of a folder, from the root on",
        "downloads has to be the whole path of a folder, from the root on",
    ]
    assert check({**site, "uploads": str(tmp_path / "not-there")}) == [
        f"uploads: there is no folder {tmp_path / 'not-there'}"
    ]
    assert check({**site, "downloads": str(tmp_path / "made-when-needed")}) == []


def test_the_two_folders_of_a_site_are_the_folders_of_its_sessions(tmp_path):
    site = {"start": "http://desk.example/", "uploads": str(tmp_path), "downloads": str(tmp_path / "kept")}

    session = source(site).make()

    assert (session._uploads, session._downloads) == (tmp_path, tmp_path / "kept")  # noqa: SLF001


def test_where_a_file_is_written_while_it_arrives_is_told_only_where_the_driver_holds_it():
    """The browser writes a file that is arriving beside the place it has at its end. Its driver holds that
    place, though it does not offer it. One that does not hold it tells nothing: the file is then measured
    at its end, as before."""

    class Held:
        absolute_path = "/held/by/the/browser/0f3a"

    class Inner:
        _artifact = Held()

    class File:
        _impl_obj = Inner()

    assert written_at(File()) == "/held/by/the/browser/0f3a.crdownload"
    assert written_at(object()) is None and written_at(None) is None


async def test_two_files_of_one_name_that_arrive_together_are_both_kept(tmp_path):
    """A page may give two files of the same name at once. Each is kept under a name of its own: the name
    is taken before anything is waited for, so the second to come does not write over the first."""
    import asyncio
    import os
    import shutil

    from cuga.backend.computer_use.web import WebEnvironment

    class Given:
        suggested_filename = "report.csv"

        def __init__(self, held: bytes) -> None:
            self.source = tmp_path / f"arrived-{len(held)}"
            self.source.write_bytes(held)

        async def path(self):
            return self.source

        async def save_as(self, to: str) -> None:
            await asyncio.sleep(0.01)  # the browser hands the file over: other things go on meanwhile
            os.makedirs(os.path.dirname(to), exist_ok=True)  # as the browser's driver does
            shutil.copyfile(self.source, to)

    kept = tmp_path / "kept"
    session = WebEnvironment(None, "http://desk.example/", downloads=str(kept))

    await asyncio.gather(session._keep(Given(b"first")), session._keep(Given(b"the second")))  # noqa: SLF001

    assert sorted(one.name for one in kept.iterdir()) == ["report (2).csv", "report.csv"]
    assert sorted(one.read_bytes() for one in kept.iterdir()) == [b"first", b"the second"]
    assert sorted(session._said) == [  # noqa: SLF001
        'The page gave a file. It is kept as "report (2).csv": 10 bytes.',
        'The page gave a file. It is kept as "report.csv": 5 bytes.',
    ]


async def test_a_name_that_was_taken_for_a_file_that_could_not_be_kept_is_given_back(tmp_path):
    from cuga.backend.computer_use.web import WebEnvironment

    class Lost:
        suggested_filename = "report.csv"

        async def path(self):
            source = tmp_path / "arrived"
            source.write_bytes(b"some")
            return source

        async def save_as(self, to: str) -> None:
            raise OSError("the disk is full")

    kept = tmp_path / "kept"
    session = WebEnvironment(None, "http://desk.example/", downloads=str(kept))

    await session._keep(Lost())  # noqa: SLF001

    assert not kept.exists() or list(kept.iterdir()) == [], "an empty file stands where the file was to be"
    assert session._said == ['The page gave a file, "report.csv", and it could not be kept: OSError.']  # noqa: SLF001


def test_the_key_that_goes_to_the_end_changes_nothing_and_is_told_with_the_others():
    from cuga.backend.computer_use.web import PRESS

    assert PRESS.effect_of(Action("press", {"key": "end"})) is Effect.READ
    assert "end" in PRESS.description and "loads" in PRESS.description

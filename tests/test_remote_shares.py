# SPDX-License-Identifier: GPL-3.0-or-later
"""Which folders are the worker's, and the paths each side uses for them."""

import os

import pytest
from mods_worker import app_env, serving
from test_api_game_mods import _add, _install
from test_api_game_mods import env as _local_env

from core import archive_install
from core.remote import shares
from core.remote.protocol import MARKER_PREFIX, WorkerError
from worker.common import JobError, WorkerConfig
from worker.jobs import JobManager


class _Finder:
    """A worker whose folders are `there` -> a folder of this machine."""

    def __init__(self, folders, base="http://nas"):
        self.base = base
        self.folders = {there: str(here) for there, here in folders.items()}
        self.asked = 0

    def locate(self, marker):
        self.asked += 1
        for there, here in self.folders.items():
            if os.path.exists(os.path.join(here, marker)):
                return there
        return ""


@pytest.fixture(autouse=True)
def _nothing_known():
    shares._found.clear()


def _games(path):
    (path / "Game").mkdir(parents=True)
    return path


def test_a_folder_with_another_path_is_found_and_the_marker_is_gone(tmp_path):
    here = _games(tmp_path / "Games")
    finder = _Finder({"/volume1/games": here})
    view = shares.look(finder, served=["/volume1/games"], away=[], library=[str(here)])
    assert view.served == [str(here)] and view.other == []
    assert view.pairs == ((str(here), "/volume1/games"),)
    assert os.listdir(here) == ["Game"]
    # Asked once per mount, not at every contact.
    _ = shares.look(finder, served=["/volume1/games"], away=[], library=[str(here)])
    assert finder.asked == 1


def test_a_local_folder_at_the_workers_path_is_not_the_workers(tmp_path):
    local, nas = _games(tmp_path / "games"), _games(tmp_path / "nas")
    finder = _Finder({str(local): nas})
    view = shares.look(finder, served=[str(local)], away=[], library=[str(local)])
    assert view.served == [] and view.other == [str(local)] and view.pairs == ()
    # With the share at another path, both are told apart.
    view = shares.look(
        finder, served=[str(local)], away=[], library=[str(local), str(nas)]
    )
    assert view.served == [str(nas)] and view.other == [str(local)]


def test_a_share_that_cannot_be_written_is_recognised_by_its_filesystem(
    tmp_path, monkeypatch
):
    here = _games(tmp_path / "games")
    monkeypatch.setattr(shares, "MARKER_PREFIX", "missing-folder/")
    finder = _Finder({str(here): here})
    for network in (True, False):
        monkeypatch.setattr(
            archive_install, "is_network_filesystem", lambda _p, n=network: n
        )
        view = shares.look(finder, served=[str(here)], away=[], library=[])
        assert (view.served == [str(here)]) is network
    assert finder.asked == 0


def test_a_share_that_is_not_mounted_now_stays_known(tmp_path):
    empty = tmp_path / "Games"
    empty.mkdir()
    before = ((str(empty), "/volume1/games"),)
    finder = _Finder({"/volume1/games": tmp_path / "elsewhere"})
    view = shares.look(
        finder,
        served=["/volume1/games"],
        away=[],
        library=[str(empty)],
        before=before,
    )
    assert view.served == [str(empty)] and view.pairs == before
    locked = shares.look(
        finder, served=[], away=["/volume1/games"], library=[], before=before
    )
    assert locked.served == [] and locked.away == [str(empty)]


def test_a_library_deep_inside_a_share_is_found_by_the_share(tmp_path, monkeypatch):
    share = tmp_path / "nas"
    deep = _games(share / "a" / "b" / "Games")
    monkeypatch.setattr(archive_install, "is_network_filesystem", lambda _p: True)
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == str(share))

    class TopOnly(_Finder):
        def locate(self, marker):
            return "/volume1" if (share / marker).exists() else ""

    view = shares.look(TopOnly({}), served=["/volume1"], away=[], library=[str(deep)])
    assert view.served == [str(share)]
    assert view.pairs == ((str(share), "/volume1"),)


def test_paths_are_translated_both_ways():
    pairs = (("/home/me/nas", "/volume1"), ("/home/me/nas/Old", "/volume2/old"))
    sent = shares.to_worker(
        {
            "root": "/home/me/nas/Game",
            "list": ["/home/me/nas", "/home/me/nas2/x", "game/a.rpy", 3, None],
            "deep": {"exe_path": "/home/me/nas/Old/G/g.sh"},
        },
        pairs,
        "/",
    )
    assert sent == {
        "root": "/volume1/Game",
        "list": ["/volume1", "/home/me/nas2/x", "game/a.rpy", 3, None],
        "deep": {"exe_path": "/volume2/old/G/g.sh"},
    }
    back = shares.from_worker(sent, pairs, "/")
    assert back["deep"] == {"exe_path": "/home/me/nas/Old/G/g.sh"}
    assert back["root"] == "/home/me/nas/Game"
    windows = (("Z:\\Games", "/volume1/games"),)
    assert shares.to_worker("Z:\\Games\\A\\a.exe", windows, "\\") == (
        "/volume1/games/A/a.exe"
    )
    assert shares.from_worker("/volume1/games/A/a.exe", windows, "\\") == (
        "Z:\\Games\\A\\a.exe"
    )
    # Windows names one folder in any case; the worker's side keeps its case.
    assert shares.to_worker("z:\\games\\A\\a.exe", windows, "\\") == (
        "/volume1/games/A/a.exe"
    )
    assert shares.to_worker("z:\\GAMES", windows, "\\") == "/volume1/games"
    assert shares.from_worker("/volume1/Games/A", windows, "\\") == "/volume1/Games/A"
    whole_drive = (("Z:\\", "/volume1/games"),)
    assert shares.to_worker("Z:\\A\\a.exe", whole_drive, "\\") == (
        "/volume1/games/A/a.exe"
    )
    assert shares.from_worker("/volume1/games/A", whole_drive, "\\") == "Z:\\A"
    unc = (("\\\\nas\\games", "/volume1/games"),)
    assert shares.to_worker("\\\\NAS\\Games\\A", unc, "\\") == "/volume1/games/A"


def test_the_worker_finds_only_markers_in_its_folders(tmp_path):
    served = _games(tmp_path / "served")
    jobs = JobManager(WorkerConfig(folders=[str(served)]))
    name = MARKER_PREFIX + "a" * 32
    assert jobs.locate({"name": name}) == {"folder": ""}
    (tmp_path / name).touch()
    assert jobs.locate({"name": name}) == {"folder": ""}
    (served / "Game" / name).touch()
    assert jobs.locate({"name": name}) == {"folder": str(served / "Game")}
    (served / name).touch()
    assert jobs.locate({"name": name}) == {"folder": str(served)}
    for bad in ("../" + name, "state.json", MARKER_PREFIX + "../x", ""):
        with pytest.raises(JobError):
            _ = jobs.locate({"name": bad})


def test_mods_of_a_local_game_at_the_workers_path_stay_here(tmp_path, monkeypatch):
    """The worker has a folder of the same name with other files in it."""
    api, library, _running = app_env(_local_env, tmp_path, monkeypatch)
    game_id, root = _install(library)
    with serving([library]) as jobs:
        real = jobs.locate
        # As on another machine: the marker is not in the folder there.
        jobs.locate = lambda body: (
            real({"name": MARKER_PREFIX + "0" * 32}) | {"folder": ""}
        )
        _ = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"}, enable=True)
        assert jobs.ops == []
        assert api.get_game_mods(game_id)["on_nas"] is False
        assert api.get_nas_downloads(game_id)["mods"] is False
    with open(os.path.join(root, "game", "script.rpy"), encoding="utf-8") as handle:
        assert handle.read() == "mod"


def test_an_unanswered_question_changes_nothing(tmp_path):
    here = _games(tmp_path / "games")

    class Broken(_Finder):
        def locate(self, marker):
            raise WorkerError("gone", "unreachable")

    with_network = shares.look(
        Broken({}), served=[str(here)], away=[], library=[str(here)]
    )
    assert with_network.other == [str(here)]
    assert shares._found == {}
    assert os.listdir(here) == ["Game"]


def test_a_full_disk_keeps_what_was_found_before(tmp_path, monkeypatch):
    here = _games(tmp_path / "Games")
    monkeypatch.setattr(shares, "MARKER_PREFIX", "no/such/folder/")
    view = shares.look(
        _Finder({"/library": here}),
        served=["/library"],
        away=[],
        library=[str(here)],
        before=((str(here), "/library"),),
    )
    assert view.served == [str(here)] and view.pairs == ((str(here), "/library"),)


def test_a_folder_that_could_not_be_written_is_tried_again(tmp_path, monkeypatch):
    here = _games(tmp_path / "Games")
    finder = _Finder({"/library": here})

    def look():
        return shares.look(finder, served=["/library"], away=[], library=[str(here)])

    monkeypatch.setattr(shares, "MARKER_PREFIX", "no/such/folder/")
    assert look().pairs == ()
    monkeypatch.undo()
    assert look().served == [str(here)]
    # After a change in Settings, or a new test, every folder is asked again.
    shares.forget()
    _ = look()
    assert finder.asked == 2


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_path_through_a_link_is_named_as_the_worker_does(tmp_path):
    share = tmp_path / "mnt" / "games"
    (share / "Game").mkdir(parents=True)
    (tmp_path / "nas").symlink_to(tmp_path / "mnt")
    linked = tmp_path / "nas" / "games"
    pairs = ((str(share), "/volume1"),)
    assert (
        shares.to_worker(str(linked / "Game" / "g.sh"), pairs) == "/volume1/Game/g.sh"
    )
    # The library folder itself set up through the link, the game's resolved.
    pairs = ((str(linked), "/volume1"),)
    assert shares.to_worker(str(share / "Game"), pairs) == "/volume1/Game"
    assert shares.to_worker(str(tmp_path / "other"), pairs) == str(tmp_path / "other")
    # Also when both name the folder alike.
    pairs = ((str(share), str(share)),)
    assert shares.to_worker(str(linked / "Game"), pairs) == str(share / "Game")


def test_a_request_without_paths_resolves_nothing(monkeypatch):
    """A cancel must not touch a share whose server is away."""
    resolved = []
    real = os.path.realpath

    def realpath(path, **kwargs):
        resolved.append(path)
        return real(path, **kwargs)

    pairs = (("/mnt/games", "/library"),)
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", realpath)
        assert shares.to_worker({}, pairs) == {}
        sent = shares.to_worker({"path": "/mnt/games/A", "title": "A"}, pairs)
    if os.sep == "/":
        assert sent == {"path": "/library/A", "title": "A"}
        assert resolved == []


@pytest.mark.skipif(os.sep != "/", reason="the paths of a device with /")
def test_a_home_path_is_this_devices_home(monkeypatch):
    monkeypatch.setenv("HOME", "/home/me")
    pairs = (("/home/me/games", "/library"),)
    sent = shares.to_worker(
        {"path": "~/games/A", "other": "~/b", "title": "~A~", "password": "~/games"},
        pairs,
    )
    assert sent == {
        "path": "/library/A",
        "other": "/home/me/b",
        "title": "~A~",
        "password": "~/games",
    }


def test_a_path_inside_a_message_is_this_devices():
    pairs = (("/mnt/games", "/library"), ("/mnt/two", "/library2"))
    answer = {
        "reason": "Previous contents kept at /library/A.wlib-old-1.",
        "error": "In '/library2/B': is in use by /library/C; not a/library/D, /library3/E",
        "folder": "Patch [EN]/library/maps",
    }
    assert shares.from_worker(answer, pairs) == {
        "reason": "Previous contents kept at /mnt/games/A.wlib-old-1.",
        "error": "In '/mnt/two/B': is in use by /mnt/games/C; not a/library/D, /library3/E",
        "folder": "Patch [EN]/library/maps",
    }


@pytest.mark.parametrize("kept", ["", "Sub", None])
def test_a_share_mounted_at_a_new_path_is_named_by_it(tmp_path, kept):
    old, new = tmp_path / "a", _games(tmp_path / "b")
    old.mkdir()
    view = shares.look(
        _Finder({"/library": new}),
        served=["/library"],
        away=[],
        library=[str(new)] if kept is None else [str(old / kept), str(new)],
        before=((str(old), "/library"),),
    )
    assert shares.from_worker("/library/Game", view.pairs) == str(new / "Game")
    # A folder still in the library is the worker's also while it is away.
    assert (str(old) in view.served) is (kept is not None)


def test_a_home_path_is_sent_in_full(tmp_path, monkeypatch):
    """On Windows too: the worker has another home, or none."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    pairs = ((str(tmp_path / "lib"), "/library"),)
    sent = shares.to_worker(["~/lib/A/Game.exe", "~/other/B.exe"], pairs)
    assert sent == ["/library/A/Game.exe", str(tmp_path / "other" / "B.exe")]

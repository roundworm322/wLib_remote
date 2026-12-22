# SPDX-License-Identifier: GPL-3.0-or-later
"""Games one device installs on the NAS are found by the others."""

import threading

import pytest

import core.database as database
from core.remote import settings as remote_settings
from core.remote.connection import WorkerClient
from core.remote.installed import game_key, sync_installed
from core.remote.protocol import WorkerError
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "t" * 40
THREAD = "https://f95zone.to/threads/some-game.12345/"


@pytest.fixture
def lib(tmp_path):
    database.init_db()
    folder = tmp_path / "lib"
    folder.mkdir()
    return folder


@pytest.fixture
def client(lib):
    server = WorkerServer(
        ("127.0.0.1", 0), token=TOKEN, jobs=JobManager(WorkerConfig([str(lib)]))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}"
    database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: url,
            remote_settings.SETTING_TOKEN: TOKEN,
        }
    )
    yield WorkerClient(url, TOKEN, timeout=5)
    server.shutdown()
    server.server_close()


def _install(lib, version):
    exe = lib / f"Some Game {version}" / "game.sh"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    return str(exe)


def _game(exe="", version="", f95_url=THREAD):
    game_id = database.add_game("Some Game", exe, f95_url, version)
    assert isinstance(game_id, int)
    return game_id


def test_a_game_from_another_device_gets_its_launch_file(lib, client):
    exe = _install(lib, "1.0")
    entry = {"key": "f95:12345", "exe_path": exe, "version": "1.0"}
    assert client.add_installed([entry], replace=True) == {"added": 1}
    game_id = _game()
    assert sync_installed() == [game_id]
    game = database.get_game(game_id)
    assert (game["exe_path"], game["version"]) == (exe, "1.0")
    assert sync_installed() == []


def test_an_update_elsewhere_replaces_a_version_that_is_gone(lib, client):
    old = _install(lib, "1.0")
    game_id = _game(old, "1.0")
    assert sync_installed() == []  # Adds what this device has.
    assert client.installed()["games"][0]["exe_path"] == old
    new = _install(lib, "2.0")
    entry = {"key": "f95:12345", "exe_path": new, "version": "2.0"}
    _ = client.add_installed([entry], replace=True)
    assert sync_installed() == []  # The old version still launches here.
    (lib / "Some Game 1.0" / "game.sh").unlink()
    assert sync_installed() == [game_id]
    assert database.get_game(game_id)["version"] == "2.0"


def test_an_older_copy_never_replaces_the_listed_one(lib, client):
    new, old = _install(lib, "2.0"), _install(lib, "1.0")
    key = "f95:12345"
    _ = client.add_installed([{"key": key, "exe_path": new}], replace=True)
    _ = client.add_installed([{"key": key, "exe_path": old}], replace=False)
    assert client.installed()["games"][0]["exe_path"] == new


def test_a_game_on_an_absent_local_drive_is_left_alone(lib, client):
    exe = _install(lib, "1.0")
    _ = client.add_installed([{"key": "f95:12345", "exe_path": exe}], replace=True)
    game_id = _game("/media/usb/Some Game/game.sh", "0.9")
    assert sync_installed() == []
    assert database.get_game(game_id)["exe_path"] == "/media/usb/Some Game/game.sh"


def test_only_files_inside_the_library_are_listed(lib, client, tmp_path):
    outside = tmp_path / "other.sh"
    outside.write_text("x")
    for exe in (str(outside), str(lib / ".." / "other.sh"), str(lib / "gone.sh")):
        entry = {"key": "f95:1", "exe_path": exe}
        assert client.add_installed([entry], replace=True) == {"added": 0}
    (lib / ".wlib-installed.json").write_text('{"f95:1": {"exe": "../other.sh"}}')
    assert client.installed() == {"games": []}
    with pytest.raises(WorkerError):
        _ = client._call("POST", "/v1/installed", {"games": "x"})


def test_game_key_uses_the_thread():
    assert game_key({"f95_url": THREAD}) == "f95:12345"
    assert game_key({"f95_url": "", "lc_url": ""}) == ""

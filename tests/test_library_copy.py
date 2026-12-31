# SPDX-License-Identifier: GPL-3.0-or-later
"""What an install on the remote worker takes from the library and gives back."""

import json
import os
import shlex
import stat
import sqlite3
import threading
from contextlib import closing

import pytest

import core.database as database
from core.launcher import launch_env_overrides
from core.remote import library_copy
from core.remote.library_copy import NEW_IDS, LibraryChanged


@pytest.fixture(autouse=True)
def db():
    database.init_db()


def _copy(tmp_path, game_id=None, name="copy.db"):
    library = json.loads(json.dumps(library_copy.export(game_id)))
    path = str(tmp_path / name)
    library_copy.create(path, library, library["library_folders"])
    return path


def _changes(path, change):
    before = library_copy.read(path)
    with library_copy.opened(path):
        change()
    return json.loads(json.dumps(library_copy.diff(before, library_copy.read(path))))


def _row(table, row_id):
    with closing(database.get_connection()) as conn:
        conn.row_factory = sqlite3.Row
        query = f"SELECT * FROM {table} WHERE id = ?"
        return dict(conn.execute(query, (row_id,)).fetchone() or {})


def test_only_what_an_install_reads_leaves_the_device():
    game_id = database.add_game(
        "Mine", "/lib/Mine/a.sh", command_line_args="--key=hunter2"
    )
    database.update_game(game_id, {"progress": "my notes"})
    _ = database.add_game("Other title", "/lib/Other/b.sh")
    for key in ("remote_worker_token", "lc_password", "discover_hidden", "steam_id"):
        database.update_setting(key, f"private-{key}")
    database.update_setting("new_game_collection", "Inbox")
    library = library_copy.export(game_id)
    sent = json.dumps(library)
    for private in ("hunter2", "my notes", "Other title", "private-"):
        assert private not in sent
    # Of other games only the folders they use.
    assert library["other_paths"] == ["/lib/Other/b.sh"]
    assert library["settings"]["new_game_collection"] == "Inbox"
    assert library_copy.exe_paths(library) == [os.path.abspath("/lib/Mine/a.sh")]


@pytest.mark.skipif(os.name == "nt", reason="the worker runs on Linux only")
def test_the_copy_is_private_and_names_the_prefix(tmp_path):
    args = "WINEPREFIX='/lib/my pfx' SECRET=1 %command% -x"
    game_id = database.add_game("G", "/lib/G/a.exe", command_line_args=args)
    path = _copy(tmp_path, game_id)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with library_copy.opened(path):
        game = database.get_game(game_id)
    text = game["command_line_args"]
    assert launch_env_overrides(text, "auto")["WINEPREFIX"] == "/lib/my pfx"
    assert "SECRET" not in text and len(shlex.split(text)) == 2
    # Its own text comes back unchanged, because the install did not change it.
    assert _changes(path, lambda: None) == {}


def test_the_copy_is_used_in_its_own_thread_only(tmp_path):
    path = _copy(tmp_path)
    seen = []
    with library_copy.opened(path):
        _ = database.add_game("There", "/lib/T/a.sh")
        thread = threading.Thread(target=lambda: seen.append(database.get_all_games()))
        thread.start()
        thread.join()
        assert len(database.get_all_games()) == 1
    assert seen == [[]] and database.get_all_games() == []


def test_new_rows_get_this_librarys_ids(tmp_path):
    first = database.add_game("First", "/lib/F/a.sh")
    path = _copy(tmp_path)
    made = {}

    def install():
        made["game"] = game = database.add_game("New", "/lib/N/a.sh", version="1")
        made["target"] = database.add_game_launch_target(game, "Old", "/lib/N/b.sh")[
            "id"
        ]
        _ = database.record_version_event(game, "1", "installed")

    changes = _changes(path, install)
    assert made["game"] > NEW_IDS and made["target"] > NEW_IDS
    ids = library_copy.apply("job", None, changes)
    result = library_copy.renumbered(
        {"game_id": made["game"], "kept": [{"id": made["target"]}], "ok": True}, ids
    )
    game_id = result["game_id"]
    assert first < game_id < NEW_IDS and result["ok"] is True
    [target] = database.list_game_launch_targets(game_id)
    assert target["id"] == result["kept"][0]["id"]
    assert [e["version"] for e in database.get_version_events(game_id)] == ["1"]
    # The library's own triggers ran.
    assert _row("games", game_id)["sync_uid"]


def test_an_install_is_written_once(tmp_path):
    path = _copy(tmp_path)
    changes = _changes(path, lambda: database.add_game("New", "/lib/N/a.sh"))
    ids = library_copy.apply("job", None, changes)
    assert library_copy.apply("job", None, changes) == ids
    assert len(database.get_all_games()) == 1
    _ = library_copy.apply("another", None, changes)
    assert len(database.get_all_games()) == 2


def test_only_the_changed_columns_are_written(tmp_path):
    game_id = database.add_game("G", "/lib/G/a.sh", version="1")
    path = _copy(tmp_path, game_id)
    changes = _changes(path, lambda: database.update_game(game_id, {"version": "2"}))
    # Meanwhile the user renames the game and writes notes.
    database.update_game(game_id, {"title": "Renamed", "progress": "notes"})
    # A newer worker may have columns that this library does not.
    changes["games"]["update"][0]["set"]["from_the_future"] = 1
    _ = library_copy.apply("job", game_id, changes)
    game = _row("games", game_id)
    assert (game["title"], game["version"]) == ("Renamed", "2")
    assert game["progress"] == "notes"


def test_a_collection_deleted_meanwhile_is_left_out(tmp_path):
    for name in ("Backlog", "Best of"):
        database.create_collection(name)
    path = _copy(tmp_path)
    changes = _changes(
        path,
        lambda: database.add_game(
            "New", "/lib/N/a.sh", collections=["Backlog", "Best of"]
        ),
    )
    database.delete_collection("Backlog")
    [game_id] = library_copy.apply("job", None, changes).values()
    assert json.loads(_row("games", game_id)["collections"]) == ["Best of"]


def test_nothing_is_written_when_the_install_does_not_fit_any_more(tmp_path):
    lc_url = "https://lewdcorner.com/threads/game.123/"
    path = _copy(tmp_path)
    new = _changes(path, lambda: database.add_game("New", "/lib/N/a", lc_url=lc_url))
    assert not library_copy.in_library(lc_url)
    existing = database.add_game("Here", "/lib/H/a.sh", lc_url=lc_url)
    assert library_copy.in_library(lc_url)
    with pytest.raises(LibraryChanged, match="already"):
        _ = library_copy.apply("a", None, new)
    path = _copy(tmp_path, existing, "b.db")
    update = _changes(path, lambda: database.update_game(existing, {"version": "2"}))
    # Another game than the one that was asked for.
    other = database.add_game("Other", "/lib/O/a.sh")
    _ = library_copy.apply("b", other, update)
    assert _row("games", existing)["version"] != "2"
    database.delete_game(existing)
    with pytest.raises(LibraryChanged, match="not in the library"):
        _ = library_copy.apply("c", existing, update)
    # A refused install can be written once it fits: it is not noted as done.
    assert len(library_copy.apply("a", None, new)) >= 1

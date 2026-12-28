# SPDX-License-Identifier: GPL-3.0-or-later
"""install_archive() in its parts: place_files, record_install, finish_install."""

import json
import zipfile

import pytest

import core.archive_install as ai
import core.database as database
from core.archive_install import (
    ArchiveInstallError,
    InstallContext,
    PlacedInstall,
    RecordedInstall,
    finish_install,
    gather_install_context,
    install_archive,
    place_files,
    record_install,
    undo_placement,
)

# No {version}: an update replaces the same folder through .wlib-old-*.
SAME_FOLDER = "{title}"


@pytest.fixture(autouse=True)
def db():
    database.init_db()


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return str(path)


def _tree(root):
    found = {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }
    # The list of installed files has their times too, which differ.
    listed = json.loads(found.pop(".wlib-files.json", b'{"files": {}}'))["files"]
    return found, {name: size for name, (size, *_rest) in listed.items()}


def _no_database(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the file side opened the library database")

    monkeypatch.setattr(database, "get_connection", refuse)


def _installed_game(tmp_path, lib):
    first = _zip(tmp_path / "Game-1.0.zip", {"Game/Game.exe": "v1", "Game/a.dat": "1"})
    result = install_archive(
        first, library_folder=str(lib), pattern=SAME_FOLDER, title="Game", version="1.0"
    )
    game_id = result["game_id"]
    assert isinstance(game_id, int)
    return game_id, result


def test_parts_give_the_same_result_as_install_archive(tmp_path):
    entries = {"Game/Game.exe": "exe", "Game/data/x.bin": "x"}
    lib_a = tmp_path / "a"
    lib_b = tmp_path / "b"
    lib_a.mkdir()
    lib_b.mkdir()
    whole = install_archive(
        _zip(tmp_path / "one.zip", entries),
        library_folder=str(lib_a),
        pattern="{title}",
        title="Same",
        version="1",
    )
    context = gather_install_context(None, None)
    placed = place_files(
        _zip(tmp_path / "two.zip", entries),
        context=context,
        library_folder=str(lib_b),
        pattern="{title}",
        title="Same 2",
        version="1",
    )
    recorded = record_install(placed)
    finished = finish_install(placed, recorded)

    assert _tree(lib_a / "Same") == _tree(lib_b / "Same 2")
    assert recorded.exe_path == str(lib_b / "Same 2" / "Game.exe")
    assert whole["exe_path"] == str(lib_a / "Same" / "Game.exe")
    assert finished == {
        "kept_mods_restore_error": whole["kept_mods_restore_error"],
        "kept_old_folder_reason": whole["kept_old_folder_reason"],
        "removed_old": whole["removed_old"],
        "mods_moved": whole["mods_moved"],
        "mods_turned_off": whole["mods_turned_off"],
        "added_files_kept": whole["added_files_kept"],
        "added_files_mod": whole["added_files_mod"],
        "added_files_error": whole["added_files_error"],
        "prefix_settings": {},
    }
    row = database.get_game(int(str(recorded.game_id))) or {}
    assert row["exe_path"] == recorded.exe_path


def test_place_files_never_opens_the_database(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    lib.mkdir()
    game_id, _ = _installed_game(tmp_path, lib)
    context = gather_install_context(game_id, None)
    _no_database(monkeypatch)

    placed = place_files(
        _zip(tmp_path / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
        context=InstallContext.from_json(json.loads(json.dumps(context.to_json()))),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=game_id,
    )

    assert placed.old_backup.startswith(str(lib / "Game") + ".wlib-old-")
    assert (lib / "Game" / "Game.exe").read_text() == "v2"
    assert placed.exe_path == str(lib / "Game" / "Game.exe")


def test_update_through_the_parts_removes_the_old_version(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    game_id, _ = _installed_game(tmp_path, lib)

    placed = place_files(
        _zip(tmp_path / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
        context=gather_install_context(game_id, None),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=game_id,
    )
    recorded = record_install(placed)
    finished = finish_install(placed, recorded)

    assert finished["removed_old"] is True
    assert not ai.os.path.exists(placed.old_backup)
    row = database.get_game(game_id) or {}
    assert row["version"] == "2.0"


def test_placed_install_survives_json(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    placed = place_files(
        _zip(tmp_path / "g.zip", {"Game/Game.exe": "exe"}),
        context=gather_install_context(None, None),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
    )
    data = json.loads(json.dumps(placed.to_json()))
    assert "mod_carry" not in data
    assert PlacedInstall.from_json(data) == placed

    recorded = RecordedInstall(
        game_id=3,
        exe_path="/x",
        unmoved_targets=[{"id": 1, "label": "A", "exe_path": "/y"}],
        guard={"removable": False, "reason": "r"},
        new_default_error="",
    )
    assert RecordedInstall.from_json(json.loads(json.dumps(recorded.to_json()))) == (
        recorded
    )


def test_placed_install_from_json_drops_wrong_types():
    placed = PlacedInstall.from_json(
        {"game_id": "x", "needs_executable": "yes", "archive_parts": "a", "bogus": 1}
    )
    assert placed.game_id is None
    assert placed.needs_executable is False
    assert placed.archive_parts == []


def test_context_reports_a_missing_game():
    with pytest.raises(ArchiveInstallError, match="game to update was not found"):
        _ = gather_install_context(999, None)
    with pytest.raises(ArchiveInstallError, match="game is required"):
        _ = gather_install_context(None, 4)


def test_failed_record_calls_undo_and_restores_the_previous_version(
    tmp_path, monkeypatch
):
    lib = tmp_path / "lib"
    lib.mkdir()
    game_id, _ = _installed_game(tmp_path, lib)
    before = _tree(lib / "Game")
    placed = place_files(
        _zip(tmp_path / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
        context=gather_install_context(game_id, None),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=game_id,
    )

    def fail(*_args, **_kwargs):
        raise OSError("disk I/O error")

    monkeypatch.setattr(database, "update_game", fail)
    calls = []

    def undo(updated, exe, error):
        calls.append((updated, exe, error))
        return undo_placement(
            placed,
            library_updated=updated,
            new_default_exe=exe,
            new_default_error=error,
        )

    with pytest.raises(ArchiveInstallError, match="previous version was restored"):
        _ = record_install(placed, undo=undo)

    assert calls == [(False, "", None)]
    assert _tree(lib / "Game") == before
    kept = [p for p in lib.iterdir() if ".wlib-new-" in p.name]
    assert len(kept) == 1
    assert (kept[0] / "Game.exe").read_text() == "v2"


def test_undo_of_a_new_game_keeps_the_extracted_folder(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    placed = place_files(
        _zip(tmp_path / "g.zip", {"Game/Game.exe": "exe"}),
        context=gather_install_context(None, None),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
    )
    assert undo_placement(placed) == ""
    assert (lib / "Game" / "Game.exe").is_file()


def test_finish_deletes_every_archive_part_only_when_asked(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    archive = _zip(tmp_path / "g.zip", {"Game/Game.exe": "exe"})
    placed = place_files(
        archive,
        context=gather_install_context(None, None),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
    )
    recorded = record_install(placed)
    _ = finish_install(placed, recorded)
    assert ai.os.path.isfile(archive)
    _ = finish_install(placed, recorded, delete_archive=True)
    assert not ai.os.path.exists(archive)

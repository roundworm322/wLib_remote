# SPDX-License-Identifier: GPL-3.0-or-later
"""Archives in the remote worker's inbox folders."""

import os
import threading
import time
import zipfile

import pytest

import core.database as database
from core.remote import installs as remote_installs
from core.remote import settings as remote_settings
from core.remote.connection import WorkerClient
from core.remote.protocol import WorkerError
from core.remote.installs import inspect_on_worker, nas_archives
from worker import inbox as worker_inbox
from worker.downloads import Downloads
from worker.common import JobError, WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "i" * 40
ENTRIES = {"Game/game.sh": "#!/bin/sh\n", "Game/data.bin": "x" * 100}


@pytest.fixture(autouse=True)
def db():
    database.init_db()


@pytest.fixture
def lib(tmp_path):
    folder = tmp_path / "lib"
    folder.mkdir()
    return folder


@pytest.fixture
def inbox_dir(tmp_path):
    folder = tmp_path / "inbox_dir-temp"
    folder.mkdir()
    return folder


@pytest.fixture
def config(lib, inbox_dir):
    return WorkerConfig(folders=[str(lib)], inbox=[str(inbox_dir)])


@pytest.fixture
def worker(config):
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=JobManager(config))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _client(server):
    host, port = server.server_address[:2]
    return WorkerClient(f"http://{host}:{port}", TOKEN, timeout=5)


def _zip(path, entries=ENTRIES):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def _names(listing):
    return sorted(str(entry["name"]) for entry in listing["archives"])


def test_listing_shows_each_archive_once(config, inbox_dir, tmp_path):
    _zip(inbox_dir / "Alpha-1.0.zip")
    _zip(inbox_dir / "pkg" / "Beta-2.0.zip")
    _zip(inbox_dir / "pkg" / "deeper" / "too-deep.zip")
    for n in (1, 2):
        (inbox_dir / f"Gamma.part{n}.rar").write_bytes(b"Rar!\x1a\x07\x00")
    (inbox_dir / "Delta.part2.rar").write_bytes(b"Rar!\x1a\x07\x00")  # part 1 missing
    (inbox_dir / "notes.txt").write_text("not an archive")
    (inbox_dir / ".hidden.zip").write_bytes(b"PK")
    _zip(inbox_dir / "wlib-installed" / "Old-0.9.zip")
    outside = _zip(tmp_path / "elsewhere" / "Linked.zip")
    (inbox_dir / "Linked.zip").symlink_to(outside)

    listing = worker_inbox.list_archives(config)

    assert listing["folders"] == [str(inbox_dir)]
    assert _names(listing) == [
        "Alpha-1.0.zip",
        "Delta.part2.rar",
        "Gamma.part1.rar",
        os.path.join("pkg", "Beta-2.0.zip"),
    ]
    by_name = {entry["name"]: entry for entry in listing["archives"]}
    assert by_name["Gamma.part1.rar"]["parts"] == 2
    assert by_name["Gamma.part1.rar"]["complete"] is True
    assert by_name["Delta.part2.rar"]["complete"] is False
    assert by_name["Alpha-1.0.zip"]["path"] == str(inbox_dir / "Alpha-1.0.zip")


def test_inspect_reads_the_archive_on_the_worker(config, inbox_dir, lib, tmp_path):
    archive = _zip(inbox_dir / "Alpha-1.0.zip")
    assert worker_inbox.inspect(config, Downloads(config), {"path": str(archive)}) == {
        "success": True,
        "source_kind": "archive",
        "entry_path": str(archive),
        "tool_error": "",
        "downloaded": False,
        "torrent_source": False,
        "torrent_seeding": False,
    }
    (inbox_dir / "Gamma.part2.rar").write_bytes(b"Rar!")
    missing = worker_inbox.inspect(
        config, Downloads(config), {"path": str(inbox_dir / "Gamma.part2.rar")}
    )
    assert missing["success"] is False
    assert missing["error_code"] == "parts_missing"
    (inbox_dir / "readme.txt").write_text("x")
    assert (
        worker_inbox.inspect(
            config, Downloads(config), {"path": str(inbox_dir / "readme.txt")}
        )["success"]
        is False
    )
    assert worker_inbox.inspect(
        config, Downloads(config), {"path": str(inbox_dir / "gone.zip")}
    ) == {
        "success": False,
        "error": "Archive file was not found.",
    }
    outside = _zip(tmp_path / "elsewhere" / "Other.zip")
    for path in (str(outside), str(inbox_dir / ".." / "elsewhere" / "Other.zip")):
        with pytest.raises(JobError) as caught:
            _ = worker_inbox.inspect(config, Downloads(config), {"path": path})
        assert caught.value.code == "path_refused"
    with pytest.raises(JobError):
        _ = worker_inbox.inspect(config, Downloads(config), {"path": "relative.zip"})


def test_a_single_game_file_is_listed_and_read(worker, config, inbox_dir):
    _ = (inbox_dir / "Story.swf").write_bytes(b"FWS")
    # A program in a folder below is part of an unpacked game.
    (inbox_dir / "Unpacked").mkdir()
    _ = (inbox_dir / "Unpacked" / "Game.exe").write_bytes(b"MZ")
    assert _names(worker_inbox.list_archives(config)) == ["Story.swf"]

    info = _client(worker).inspect_archive(str(inbox_dir / "Story.swf"), "")
    assert (info["success"], info["source_kind"]) == (True, "file")
    assert info["source_hints"] == []


def test_the_devices_system_decides_which_single_files_run(config, inbox_dir):
    path = inbox_dir / "Game.AppImage"
    _ = path.write_bytes(b"x")
    downloads = Downloads(config)
    for platform, kind in (("linux", "file"), ("win32", None)):
        info = worker_inbox.inspect(
            config, downloads, {"path": str(path), "platform": platform}
        )
        assert info.get("source_kind") == kind


def test_inbox_over_http_and_through_the_client(worker, inbox_dir, monkeypatch):
    archive = _zip(inbox_dir / "Alpha-1.0.zip")
    _use_worker(worker, inbox_dir.parent)
    listing = nas_archives()
    assert listing["success"] is True
    assert _names(listing) == ["Alpha-1.0.zip"]
    facts = inspect_on_worker(str(archive), "")
    assert facts is not None and facts["entry_path"] == str(archive)
    # A path the worker does not serve is not its business.
    assert inspect_on_worker("/somewhere/else.zip", "") is None
    # No worker set up on this device.
    database.update_settings({remote_settings.SETTING_ENABLED: "false"})
    assert nas_archives()["success"] is False
    assert inspect_on_worker(str(archive), "") is None


def test_a_mounted_nas_download_is_known_as_one(config, inbox_dir, request):
    """This device sees the file too; only the worker knows where it is from."""
    from core.remote.api import RemoteApi as Api

    archive = _zip(inbox_dir / "wLib downloads" / "Alpha-1.0.zip")
    plain = _zip(inbox_dir / "Beta-1.0.zip")
    config.downloads = str(inbox_dir)
    worker = request.getfixturevalue("worker")  # It reads the folder at start.
    _use_worker(worker, inbox_dir.parent)
    client = remote_settings.configured_client()
    assert client is not None
    _ = remote_settings.hello(client)
    api = Api()
    try:
        facts = api.inspect_archive(str(archive))
        assert facts["success"] is True and facts["on_nas"] is False
        assert facts["downloaded_by_wlib"] is True
        assert api.inspect_archive(str(plain))["downloaded_by_wlib"] is False
    finally:
        database.update_settings({remote_settings.SETTING_ENABLED: "false"})


def test_the_workers_tools_extract_what_it_installs(
    worker, lib, inbox_dir, tmp_path, monkeypatch
):
    """This device needs no 7-Zip for an install on the NAS."""
    import core.archive_install as ai
    from core.remote.api import RemoteApi as Api

    archive = tmp_path / "Alpha-1.0.7z"
    archive.write_bytes(b"7z\xbc\xaf\x27\x1c")
    monkeypatch.setattr(
        ai, "detect_archive_tool", lambda *_a, **_k: (None, "Install 7-Zip")
    )
    local = tmp_path / "local"
    local.mkdir()
    _use_worker(worker, inbox_dir.parent)
    client = remote_settings.configured_client()
    assert client is not None
    _ = remote_settings.hello(client)
    api = Api()

    def tool_error(folder):
        facts = api.inspect_archive(str(archive), None, None, str(folder))
        assert facts["success"] is True, facts
        return facts["tool_error"]

    try:
        assert tool_error(lib) == ""
        assert tool_error(local) == "Install 7-Zip"
    finally:
        database.update_settings({remote_settings.SETTING_ENABLED: "false"})
    assert tool_error(lib) == "Install 7-Zip"


def _use_worker(server, lib):
    from core.api_mixins.base import (
        SOURCE_TAGS_MERGED_ONCE_SETTING,
        SOURCES_RESOLVED_ONCE_SETTING,
    )

    host, port = server.server_address[:2]
    database.update_settings(
        {
            SOURCES_RESOLVED_ONCE_SETTING: "1",
            SOURCE_TAGS_MERGED_ONCE_SETTING: "1",
            "library_folder": str(lib),
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: f"http://{host}:{port}",
            remote_settings.SETTING_TOKEN: TOKEN,
        }
    )


def test_dialog_reads_an_archive_this_device_cannot_see(
    worker, inbox_dir, lib, monkeypatch
):
    from core.remote.api import RemoteApi as Api
    from core.api_mixins import downloads as downloads_mixin

    _use_worker(worker, lib)
    archive = _zip(inbox_dir / "Alpha-1.0.zip")
    real_lexists = os.path.lexists

    def device_view(path):
        # This device does not mount the inbox folder.
        if str(path).startswith(str(inbox_dir)):
            return False
        return real_lexists(path)

    monkeypatch.setattr(downloads_mixin.os.path, "lexists", device_view)
    api = Api()
    assert api.list_nas_archives()["success"] is True
    info = api.inspect_archive(str(archive))
    assert info["success"] is True, info
    assert (info["title"], info["version"]) == ("Alpha", "1.0")
    assert info["destination"] == str(lib / "Alpha" / "1.0")
    assert info["tool_error"] == ""
    # The install dialog shows "On the NAS" rather than checking this device.
    assert info["on_nas"] is True
    missing = api.inspect_archive(str(inbox_dir / "Beta.part2.rar"))
    assert missing["success"] is False


def test_installed_inbox_archive_leaves_the_list(worker, inbox_dir, lib, monkeypatch):
    from core.remote.api import RemoteApi as Api

    monkeypatch.setattr(Api, "_fetch_added_game_metadata", lambda *_args: None)
    monkeypatch.setattr(remote_installs, "POLL_SECONDS", 0.01)
    _use_worker(worker, lib)
    archive = _zip(inbox_dir / "pkg" / "Alpha-1.0.zip")
    api = Api()
    result = api.install_archive(
        {"archive_path": str(archive), "title": "Alpha", "version": "1.0"}
    )
    assert result["success"] is True, result
    assert (lib / "Alpha" / "1.0" / "game.sh").is_file()
    moved = inbox_dir / "wlib-installed" / "Alpha-1.0.zip"
    deadline = time.monotonic() + 5
    while not moved.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert moved.is_file() and not archive.exists()
    assert api.list_nas_archives()["archives"] == []


def test_a_clean_up_the_nas_missed_is_done_when_it_answers(
    worker, inbox_dir, lib, monkeypatch
):
    from core.remote.api import RemoteApi as Api
    from core.remote import pending, resume

    monkeypatch.setattr(Api, "_fetch_added_game_metadata", lambda *_args: None)
    monkeypatch.setattr(remote_installs, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(resume, "ACTIVE_SECONDS", 0.01)
    real, calls = WorkerClient.start_finish, []

    def lost_once(self, *args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise WorkerError("away", "unreachable")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(WorkerClient, "start_finish", lost_once)
    _use_worker(worker, lib)
    archive = _zip(inbox_dir / "Alpha-1.0.zip")
    result = Api().install_archive(
        {"archive_path": str(archive), "title": "Alpha", "version": "1.0"}
    )
    assert result["success"] is True, result
    deadline = time.monotonic() + 10
    while pending.entries() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pending.entries() == [] and len(calls) == 2


def test_move_keeps_a_multi_part_set_together(config, inbox_dir):
    from core.archive_install import PlacedInstall

    def placed(parts):
        return PlacedInstall(
            archive_path=str(parts[0]), archive_parts=[str(p) for p in parts]
        )

    def rar_set():
        parts = [inbox_dir / f"Gamma.part{n}.rar" for n in (1, 2)]
        for part in parts:
            part.write_bytes(b"Rar!")
        return parts

    first = worker_inbox.move_installed(config, placed(rar_set()))
    assert first == str(inbox_dir / "wlib-installed" / "Gamma.part1.rar")
    # The same names again: the second set goes to its own folder, unrenamed.
    second = worker_inbox.move_installed(config, placed(rar_set()))
    assert second.endswith(os.path.join("", "Gamma.part1.rar"))
    assert os.path.dirname(second) != os.path.dirname(first)
    assert os.path.isfile(os.path.join(os.path.dirname(second), "Gamma.part2.rar"))
    assert not list(inbox_dir.glob("Gamma*"))


def test_a_part_that_cannot_move_brings_the_set_back(config, inbox_dir, monkeypatch):
    from core.archive_install import PlacedInstall

    parts = [inbox_dir / f"Delta.part{n}.rar" for n in (1, 2, 3)]
    for part in parts:
        part.write_bytes(b"Rar!")
    real_rename = os.rename

    def refuse_part_two(src, dst):
        if os.path.basename(src) == "Delta.part2.rar" and "wlib-installed" in dst:
            raise OSError(16, "Device or resource busy")
        return real_rename(src, dst)

    monkeypatch.setattr(worker_inbox.os, "rename", refuse_part_two)
    placed = PlacedInstall(
        archive_path=str(parts[0]), archive_parts=[str(p) for p in parts]
    )
    assert worker_inbox.move_installed(config, placed) == ""
    assert all(part.is_file() for part in parts)
    assert list((inbox_dir / "wlib-installed").iterdir()) == []


def test_move_leaves_library_and_read_only_inboxes_alone(
    config, inbox_dir, lib, monkeypatch
):
    from core.archive_install import PlacedInstall

    in_lib = _zip(lib / "Lib.zip")
    assert (
        worker_inbox.move_installed(config, PlacedInstall(archive_path=str(in_lib)))
        == ""
    )
    assert in_lib.exists()

    archive = _zip(inbox_dir / "Alpha.zip")

    def read_only(*_args):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(worker_inbox.os, "rename", read_only)
    assert (
        worker_inbox.move_installed(config, PlacedInstall(archive_path=str(archive)))
        == ""
    )
    assert archive.exists()


def test_what_the_worker_downloaded_is_listed_at_any_depth(lib, inbox_dir):
    _zip(inbox_dir / "wLib downloads" / "Done.zip")
    _zip(inbox_dir / "other" / "Nested.zip")
    config = WorkerConfig(
        folders=[str(lib)],
        inbox=[str(inbox_dir)],
        inbox_depth=1,
        downloads=str(inbox_dir),
    )
    listed = _names(worker_inbox.list_archives(config))
    assert listed == [os.path.join("wLib downloads", "Done.zip")]


def test_inbox_depth_and_installed_folder_are_configured(lib, inbox_dir):
    from core.archive_install import PlacedInstall

    _zip(inbox_dir / "Top.zip")
    _zip(inbox_dir / "pkg" / "Nested.zip")
    _zip(inbox_dir / "a" / "b" / "Deep.zip")
    _zip(inbox_dir / "done" / "Installed.zip")

    def config(**extra):
        return WorkerConfig(folders=[str(lib)], inbox=[str(inbox_dir)], **extra)

    flat = worker_inbox.list_archives(config(inbox_depth=1))
    assert _names(flat) == ["Top.zip"]
    deep = worker_inbox.list_archives(config(inbox_depth=3, installed_folder="done"))
    assert _names(deep) == sorted(
        [
            os.path.join("a", "b", "Deep.zip"),
            os.path.join("pkg", "Nested.zip"),
            "Top.zip",
        ]
    )
    moved = worker_inbox.move_installed(
        config(installed_folder="done"),
        PlacedInstall(archive_path=str(inbox_dir / "Top.zip")),
    )
    assert moved == str(inbox_dir / "done" / "Top.zip")
    kept = _zip(inbox_dir / "Kept.zip")
    assert (
        worker_inbox.move_installed(
            config(installed_folder=""), PlacedInstall(archive_path=str(kept))
        )
        == ""
    )
    assert kept.exists()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "wlib-installed"),
        ("done", "done"),
        (" Installed ", "Installed"),
        ("keep", ""),
        ("KEEP", ""),
        ("", None),
        ("a/b", None),
        ("..", None),
        (".hidden", None),
        ("a\\b", None),
    ],
)
def test_installed_folder_setting(raw, expected):
    from worker.main import installed_folder

    assert installed_folder(raw) == expected


def test_installed_folder_that_is_a_link_is_not_followed(config, inbox_dir, tmp_path):
    from core.archive_install import PlacedInstall

    outside = tmp_path / "outside"
    outside.mkdir()
    (inbox_dir / "wlib-installed").symlink_to(outside)
    archive = _zip(inbox_dir / "Alpha.zip")
    assert (
        worker_inbox.move_installed(config, PlacedInstall(archive_path=str(archive)))
        == ""
    )
    assert archive.exists() and not list(outside.iterdir())


def test_parts_outside_the_served_folders_are_refused(config, inbox_dir, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "Gamma.part1.rar").write_bytes(b"Rar!")
    (inbox_dir / "Gamma.part1.rar").symlink_to(elsewhere / "Gamma.part1.rar")
    (inbox_dir / "Gamma.part2.rar").write_bytes(b"Rar!")
    with pytest.raises(JobError) as caught:
        _ = worker_inbox.inspect(
            config, Downloads(config), {"path": str(inbox_dir / "Gamma.part2.rar")}
        )
    assert caught.value.code == "path_refused"


def test_an_archive_in_nested_inbox_folders_is_listed_once(tmp_path):
    inner = tmp_path / "wlib"
    inner.mkdir()
    with zipfile.ZipFile(inner / "a.zip", "w") as bundle:
        bundle.writestr("x", "x")
    config = WorkerConfig(folders=[], inbox=[str(tmp_path), str(inner)])
    listed = worker_inbox.list_archives(config)["archives"]
    assert [item["path"] for item in listed] == [str(inner / "a.zip")]


def test_a_long_list_keeps_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_inbox, "LIST_LIMIT", 2)
    for age, name in enumerate(("a.zip", "b.zip", "c.zip")):
        with zipfile.ZipFile(tmp_path / name, "w") as bundle:
            bundle.writestr("x", "x")
        os.utime(tmp_path / name, (1000 + age, 1000 + age))
    config = WorkerConfig(folders=[], inbox=[str(tmp_path)])
    listed = worker_inbox.list_archives(config)["archives"]
    assert [item["name"] for item in listed] == ["c.zip", "b.zip"]

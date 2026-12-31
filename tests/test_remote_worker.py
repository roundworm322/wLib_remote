# SPDX-License-Identifier: GPL-3.0-or-later
"""Installs through a remote worker running on this machine."""

import hashlib
import json
import os
import sqlite3
import stat
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest
from api_patching import use_remote_worker

from core import staging_alive
import core.archive_install as ai
import core.database as database
from core.archive_install import (
    ArchiveInstallError,
    ArchivePasswordRequired,
    ArchivePasswordWrong,
    InstallCancelled,
    NoLauncherChosenError,
    install_archive,
)
from core.remote import installs as remote_installs
from core.remote import settings as remote_settings
from core.remote import library_copy, pending, protocol, resume
from core.remote.connection import WorkerClient
from core.remote.installs import install_archive_remote
from core.remote.protocol import WorkerError
from worker import jobs as worker_jobs
from worker import pairing
from worker.common import JobError, WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "t" * 40
SAME_FOLDER = "{title}"


@pytest.fixture(autouse=True)
def db():
    database.init_db()


@pytest.fixture
def lib(tmp_path):
    folder = tmp_path / "lib"
    folder.mkdir()
    return folder


@pytest.fixture
def inbox(tmp_path):
    folder = tmp_path / "inbox"
    folder.mkdir()
    return folder


@pytest.fixture
def worker(lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _client(server, token=TOKEN):
    host, port = server.server_address[:2]
    return WorkerClient(f"http://{host}:{port}", token, timeout=5)


def _zip(path, entries, modes=None):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            mode = (modes or {}).get(name)
            if mode is not None:
                info.external_attr = (stat.S_IFREG | mode) << 16
            zf.writestr(info, data)
    return str(path)


def _hash_walk(root):
    """Relative path -> (kind, mode, sha256) for everything below `root`."""
    out = {}
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(current, name)
            st = os.lstat(path)
            rel = os.path.relpath(path, root)
            if stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", stat.S_IMODE(st.st_mode), "")
            else:
                with open(path, "rb") as handle:
                    data = handle.read()
                if name == ".wlib-files.json":
                    # The list of installed files has their times too.
                    listed = json.loads(data)["files"]
                    data = repr(sorted((k, v[0]) for k, v in listed.items())).encode()
                digest = hashlib.sha256(data).hexdigest()
                out[rel] = ("file", stat.S_IMODE(st.st_mode), digest)
    return out


def _row(game_id):
    row = dict(database.get_game(game_id) or {})
    for volatile in ("id", "sync_uid", "date_added", "last_installed_at", "updated_at"):
        row.pop(volatile, None)
    return row


def _names(folder):
    """What is in a library folder, without the worker's job records."""
    return sorted(p.name for p in folder.iterdir() if p.name != worker_jobs.STATE_DIR)


def _no_sleep(_seconds):
    time.sleep(0.01)


ENTRIES = {
    "Game/Game.exe": "exe",
    "Game/game.sh": "#!/bin/sh\necho hi\n",
    "Game/data/a.bin": "a" * 1000,
    "Game/readme.txt": "hello",
}
MODES = {"Game/game.sh": 0o755, "Game/readme.txt": 0o644}
# The launch file picked from ENTRIES: the native script on Linux, the .exe
# elsewhere. The app and the worker run on one machine in these tests.
LAUNCHER = "Game.exe" if sys.platform == "win32" else "game.sh"


def test_remote_install_matches_a_local_install(tmp_path, lib, inbox, worker):
    local_lib = tmp_path / "local"
    local_lib.mkdir()
    local = install_archive(
        _zip(tmp_path / "local.zip", ENTRIES, MODES),
        library_folder=str(local_lib),
        pattern="{title}",
        title="Local",
        version="1.0",
        creator="Dev",
    )
    remote = install_archive_remote(
        _client(worker),
        _zip(inbox / "remote.zip", ENTRIES, MODES),
        library_folder=str(lib),
        pattern="{title}",
        title="Remote",
        version="1.0",
        creator="Dev",
        sleep=_no_sleep,
    )

    assert _hash_walk(local_lib / "Local") == _hash_walk(lib / "Remote")
    local_row = _row(local["game_id"])
    remote_row = _row(remote["game_id"])
    assert local_row.pop("title") == "Local"
    assert remote_row.pop("title") == "Remote"
    assert local_row.pop("exe_path") == str(local_lib / "Local" / LAUNCHER)
    assert remote_row.pop("exe_path") == str(lib / "Remote" / LAUNCHER)
    assert local_row == remote_row
    assert set(local) == set(remote)
    assert remote["exe_path"] == str(lib / "Remote" / LAUNCHER)


def test_remote_update_replaces_the_folder_and_removes_the_old_one(
    tmp_path, lib, inbox, worker
):
    first = install_archive(
        _zip(inbox / "Game-1.0.zip", {"Game/Game.exe": "v1", "Game/old.dat": "1"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="1.0",
    )
    (lib / "Game" / "slot1.sav").write_text("save")
    stages = []
    result = install_archive_remote(
        _client(worker),
        _zip(inbox / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=first["game_id"],
        delete_archive=True,
        progress_cb=stages.append,
        sleep=_no_sleep,
    )

    assert result["removed_old"] is True
    assert (lib / "Game" / "Game.exe").read_text() == "v2"
    assert (lib / "Game" / "slot1.sav").read_text() == "save"
    assert not (lib / "Game" / "old.dat").exists()
    assert _wait_gone_all_but(lib, {"Game"})
    assert not (inbox / "Game-2.0.zip").exists()
    assert (database.get_game(first["game_id"]) or {})["version"] == "2.0"
    # Polling reports the stages it sees; short ones can pass unseen.
    assert stages


def test_a_kept_or_added_version_matches_a_local_install(tmp_path, lib, inbox, worker):
    """The old-version choice and "another version", and the limit on kept ones."""
    local_lib = tmp_path / "local-lib"
    local_lib.mkdir()
    database.update_setting("previous_versions_keep", "1")

    def run(install, archives, library):
        def step(version, **options):
            return install(
                _zip(archives / f"g-{version}.zip", {"Game/Game.exe": version}),
                library_folder=str(library),
                pattern="{title}/{version}",
                title="Game",
                version=version,
                **options,
            )

        game_id = step("1.0")["game_id"]
        results = [
            step("2.0", game_id=game_id, old_version="keep"),
            step("2.5", game_id=game_id, mode="version", version_name="Beta"),
            step("3.0", game_id=game_id, old_version="keep"),
        ]
        root = str(library)
        targets = [
            {
                key: str(target[key]).replace(root, "LIB")
                for key in ("label", "version", "version_kind", "exe_path")
            }
            for target in database.list_game_launch_targets(game_id)
        ]
        events = [
            (e["version"], e["kind"]) for e in database.get_version_events(game_id)
        ]
        answers = [
            (
                result["exe_path"].replace(root, "LIB"),
                result["removed_old"],
                len(result["pruned_versions"]),
                bool(result["kept_version_target"]),
                bool(result["installed_target"]),
            )
            for result in results
        ]
        return answers, targets, events, str(_row(game_id)["exe_path"])[len(root) :]

    archives = tmp_path / "archives"
    archives.mkdir()

    def remote(archive, **options):
        return install_archive_remote(
            _client(worker), archive, sleep=_no_sleep, **options
        )

    here = run(ai.install_archive, archives, local_lib)
    there = run(remote, inbox, lib)
    assert there == here
    kinds = [(t["version"], t["version_kind"]) for t in there[1]]
    assert sorted(kinds) == [("2.0", "kept"), ("2.5", "installed")]
    assert not (lib / "Game" / "1.0").exists()  # beyond the limit of one


def test_a_part_goes_beside_the_installed_one(lib, inbox, worker):
    first = install_archive(
        _zip(inbox / "s1.zip", {"Game/Game.exe": "s1"}),
        library_folder=str(lib),
        pattern="{title}/{version}",
        title="Game",
        version="S1",
    )
    result = install_archive_remote(
        _client(worker),
        _zip(inbox / "s2.zip", {"Game/Game.exe": "s2"}),
        library_folder=str(lib),
        pattern="{title}/{version}",
        title="Game",
        version="",
        game_id=first["game_id"],
        mode="part",
        part="Season 2",
        installed_part="Season 1",
        make_default=True,
        sleep=_no_sleep,
    )
    game = database.get_game(first["game_id"]) or {}
    assert result["exe_path"] == str(lib / "Game" / "Season 2" / "Game.exe")
    assert game["default_target_label"] == "Season 2"
    assert game["exe_path"] == result["exe_path"]
    (target,) = database.list_game_launch_targets(first["game_id"])
    assert (target["label"], target["version_kind"]) == ("Season 1", "part")
    assert (lib / "Game" / "S1" / "Game.exe").read_text() == "s1"


def test_an_update_carries_the_prefix_and_added_files(lib, inbox, worker, monkeypatch):
    first = install_archive(
        _zip(inbox / "g1.zip", {"Game/Game.exe": "v1"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="1.0",
    )
    folder = lib / "Game"
    prefix = folder / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    (prefix / "drive_c" / "save.dat").write_text("save")
    (folder / "patch.dat").write_text("mine")
    database.update_game(first["game_id"], {"custom_prefix": str(prefix)})
    connect = database.get_connection

    def guarded(*args, **kwargs):
        name = threading.current_thread().name
        assert not name.startswith("place-"), "the worker read the library"
        return connect(*args, **kwargs)

    monkeypatch.setattr(database, "get_connection", guarded)
    result = install_archive_remote(
        _client(worker),
        _zip(inbox / "g2.zip", {"Game/Game.exe": "v2"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=first["game_id"],
        sleep=_no_sleep,
    )
    assert (prefix / "drive_c" / "save.dat").read_text() == "save"
    assert (folder / "Game.exe").read_text() == "v2"
    assert not (folder / "patch.dat").exists()  # kept as a mod that is off
    assert (result["added_files_kept"], result["added_files_error"]) == (1, "")
    assert result["removed_old"] is True
    assert (database.get_game(first["game_id"]) or {})["custom_prefix"] == str(prefix)


def test_a_prefix_that_cannot_move_back_is_followed(lib, inbox, worker):
    first = install_archive(
        _zip(inbox / "g1.zip", {"Game/Game.exe": "v1"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="1.0",
    )
    prefix = lib / "Game" / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    database.update_game(first["game_id"], {"custom_prefix": str(prefix)})
    result = install_archive_remote(
        _client(worker),
        _zip(inbox / "g2.zip", {"Game/Game.exe": "v2", "Game/pfx/x.txt": "x"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=first["game_id"],
        sleep=_no_sleep,
    )
    assert result["removed_old"] is False
    assert "Wine prefix" in result["kept_old_folder_reason"]
    kept = str((database.get_game(first["game_id"]) or {})["custom_prefix"])
    assert kept != str(prefix) and os.path.isdir(os.path.join(kept, "drive_c"))


@pytest.mark.parametrize("on_nas", [True, False])
def test_a_single_game_file_installs_on_the_worker(
    tmp_path, lib, inbox, worker, monkeypatch, on_nas
):
    monkeypatch.setattr(remote_installs, "_install_here", None)
    from core.downloads import roots

    device = tmp_path / "device"
    device.mkdir()
    monkeypatch.setattr(roots, "fixed_roots", lambda: [device])
    source = (inbox if on_nas else device) / f"Story-{'a' * 32}.swf"
    source.write_bytes(b"FWS story")
    result = install_archive_remote(
        _client(worker),
        str(source),
        library_folder=str(lib),
        pattern="{title}",
        title="Story",
        source_kind="file",
        sleep=_no_sleep,
    )
    # Only a file in wLib's own downloads loses the job id wLib added.
    name = source.name if on_nas else "Story.swf"
    assert result["exe_path"] == str(lib / "Story" / name)
    assert (lib / "Story" / name).read_bytes() == b"FWS story"


def test_cancel_during_extraction_leaves_nothing(
    tmp_path, lib, inbox, worker, monkeypatch
):
    cancel = threading.Event()
    real_extract = ai.extract_zip

    def slow_extract(*args, **kwargs):
        cancel.set()
        deadline = time.monotonic() + 5
        while not kwargs["cancel"].is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ai, "extract_zip", slow_extract)
    with pytest.raises(InstallCancelled):
        _ = install_archive_remote(
            _client(worker),
            _zip(inbox / "g.zip", ENTRIES),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            cancel=cancel,
            sleep=_no_sleep,
        )
    assert _names(lib) == []
    assert database.get_all_games() == []


def _update(worker, lib, inbox, first, **options):
    return install_archive_remote(
        _client(worker),
        _zip(inbox / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="2.0",
        game_id=first["game_id"],
        sleep=_no_sleep,
        **options,
    )


def _first(lib, inbox):
    return install_archive(
        _zip(inbox / "Game-1.0.zip", {"Game/Game.exe": "v1"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="1.0",
    )


def test_a_library_that_is_locked_gets_the_install_later(
    lib, inbox, worker, monkeypatch
):
    first = _first(lib, inbox)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(library_copy, "apply", locked)
        with pytest.raises(remote_installs.InstallContinues, match="is locked"):
            _ = _update(worker, lib, inbox, first)
        [entry] = pending.entries()
        assert resume.step(_client(worker), entry) is False
    # The old version waits for the library, too.
    assert (database.get_game(first["game_id"]) or {})["version"] == "1.0"
    assert (_old_folder(lib) / "Game.exe").read_text() == "v1"
    [entry] = pending.entries()
    _ = resume.step(_client(worker), entry)
    assert pending.entries() == []
    assert (database.get_game(first["game_id"]) or {})["version"] == "2.0"
    assert _wait_gone_all_but(lib, {"Game"})


def test_a_game_removed_meanwhile_keeps_both_versions(lib, inbox, worker, monkeypatch):
    first = _first(lib, inbox)
    see = remote_installs._see_folders

    def removed(*args):
        _ = database.delete_game(first["game_id"])
        return see(*args)

    monkeypatch.setattr(remote_installs, "_see_folders", removed)
    with pytest.raises(ArchiveInstallError, match="not in the library any more"):
        _ = _update(worker, lib, inbox, first)
    assert database.get_all_games() == [] and pending.entries() == []
    assert (_old_folder(lib) / "Game.exe").read_text() == "v1"
    assert (lib / "Game" / "Game.exe").read_text() == "v2"
    # The worker freed the folder: the next install can start.
    assert worker.jobs.claims._held == {}


def test_a_failure_on_the_worker_leaves_the_game_as_it_was(
    lib, inbox, worker, monkeypatch
):
    first = _first(lib, inbox)
    before = _hash_walk(lib / "Game")

    def fail(*_args, **_kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(database, "update_game", fail)
    with pytest.raises(ArchiveInstallError, match="previous version was restored"):
        _ = _update(worker, lib, inbox, first)
    assert _hash_walk(lib / "Game") == before
    assert (database.get_game(first["game_id"]) or {})["version"] == "1.0"


@pytest.mark.skipif(os.sep != "/", reason="the worker runs on Linux only")
def test_an_update_keeps_a_game_stored_with_a_home_path(
    tmp_path, lib, inbox, worker, monkeypatch
):
    """The library keeps `~` as typed; the worker has another home."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    first = install_archive(
        _zip(inbox / "Game-1.0.zip", {"Game/Game.exe": "v1"}),
        library_folder=str(lib),
        pattern="{title}-{version}",
        title="Game",
        version="1.0",
    )
    other = lib / "Game-1.0" / "two" / "Other.exe"
    other.parent.mkdir()
    other.write_text("other")
    typed = "~/" + other.relative_to(tmp_path).as_posix()
    _ = database.add_game("Other", typed)
    real = worker.jobs.start_place

    def elsewhere(body):
        monkeypatch.setenv("HOME", str(tmp_path / "worker"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "worker"))
        return real(body)

    monkeypatch.setattr(worker.jobs, "start_place", elsewhere)
    result = install_archive_remote(
        _client(worker),
        _zip(inbox / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
        library_folder=str(lib),
        pattern="{title}-{version}",
        title="Game",
        version="2.0",
        game_id=first["game_id"],
        sleep=_no_sleep,
    )
    assert result["removed_old"] is False
    assert other.read_text() == "other"


def test_archive_on_this_device_is_copied_to_the_worker(tmp_path, lib, worker):
    elsewhere = tmp_path / "Downloads"
    elsewhere.mkdir()
    archive = _zip(elsewhere / "g.zip", ENTRIES)
    stages = []
    on_nas = []

    def progress(stage):
        stages.append(stage)
        on_nas.append(remote_installs.active())

    result = install_archive_remote(
        _client(worker),
        archive,
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
        progress_cb=progress,
        sleep=_no_sleep,
    )
    assert result["exe_path"] == str(lib / "Game" / LAUNCHER)
    assert stages[0] == "copying to the NAS"
    # Closing wLib ends the copy, but not what the worker does after it.
    assert on_nas[0] is False and on_nas[-1] is True
    # The worker installed it...
    [job] = worker.jobs._jobs.values()
    assert job.state == protocol.STATE_DONE and job.upload
    # ...and its copy is gone; the archive here stays (not asked to delete).
    assert _wait_gone_all_but(lib, {"Game"})
    assert os.path.isfile(archive)


def test_wrong_token_is_refused(worker, tmp_path, inbox, lib):
    with pytest.raises(WorkerError) as info:
        _ = _client(worker, token="x" * 40).hello()
    assert info.value.code == protocol.CODE_UNAUTHORIZED
    with pytest.raises(ArchiveInstallError, match="valid worker token"):
        _ = install_archive_remote(
            _client(worker, token="nope"),
            _zip(inbox / "g.zip", ENTRIES),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
        )


def _worker_speaks_another_protocol(monkeypatch):
    theirs = {**protocol.identity(), "protocol": protocol.PROTOCOL_VERSION + 1}
    monkeypatch.setattr(protocol, "identity", lambda: theirs)


def test_another_protocol_is_refused(worker, monkeypatch):
    assert _client(worker).hello()["version"] == protocol.identity()["version"]
    _worker_speaks_another_protocol(monkeypatch)
    with pytest.raises(WorkerError, match="protocol") as info:
        _ = _client(worker).hello()
    assert info.value.code == "version_mismatch"


def test_only_the_protocol_must_match():
    ours = protocol.identity()
    assert protocol.version_mismatch(ours) == ""
    assert "protocol" in protocol.version_mismatch({**ours, "protocol": 99})
    # Another wLib version works, and is only noted.
    assert protocol.version_mismatch({**ours, "version": "0.1"}) == ""
    assert protocol.build_note(ours) == ""
    assert "wLib 0.1" in protocol.build_note({**ours, "version": "0.1"})


@pytest.mark.parametrize(
    "exc",
    [
        InstallCancelled(),
        NoLauncherChosenError(["a/Game.exe", "b.sh"]),
        ArchivePasswordRequired(),
        ArchivePasswordWrong(),
        ArchiveInstallError("Archive file was not found."),
    ],
)
def test_errors_cross_the_wire_as_the_same_exceptions(exc):
    with pytest.raises(type(exc)) as info:
        protocol.raise_job_error(protocol.error_payload(exc))
    assert type(info.value) is type(exc)
    assert str(info.value) == str(exc)
    if isinstance(exc, NoLauncherChosenError):
        assert info.value.candidates == exc.candidates


# -- the worker's own checks ------------------------------------------------


def _wait(jobs, job_id, states):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = jobs.status(job_id)
        if status["state"] in states:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job stayed {status['state']}: {status}")


def _library(folder, *exe_paths, game_id=1, **values):
    """library_copy.export() of a library with one game, or none."""
    rows = [
        {"id": game_id, "title": "Game", "exe_path": str(path), **values}
        for path in exe_paths
    ]
    return {"tables": {"games": rows}, "library_folders": [str(folder)]}


def _place_body(archive, library_folder, *, library=None, upload="", **args):
    return {
        "archive_path": str(archive),
        "platform": args.pop("platform", ""),
        "upload": str(upload),
        "args": {
            "library_folder": str(library_folder),
            "pattern": "{title}",
            "title": "Game",
            **args,
        },
        "library": library or _library(library_folder),
    }


def test_worker_refuses_paths_outside_its_folders(tmp_path, lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    outside = tmp_path / "outside"
    outside.mkdir()
    archive = _zip(inbox / "g.zip", ENTRIES)
    secret = _zip(outside / "s.zip", ENTRIES)
    # A link inside a served folder that points out of it.
    os.symlink(outside, lib / "link")
    cases = [
        _place_body(secret, lib),
        _place_body(str(inbox / ".." / "outside" / "s.zip"), lib),
        _place_body(archive, outside),
        _place_body(archive, lib / "link"),
        _place_body(
            archive,
            lib,
            game_id=1,
            library=_library(lib, outside / "Game.exe"),
        ),
        _place_body(
            archive,
            lib,
            game_id=1,
            library=_library(lib, lib / "link" / "Game.exe"),
        ),
    ]
    for body in cases:
        with pytest.raises(JobError) as info:
            _ = jobs.start_place(body)
        assert info.value.code == protocol.CODE_PATH_REFUSED, body
    with pytest.raises(JobError) as info:
        _ = jobs.start_place(_place_body(archive, lib, source_kind="folder"))
    assert info.value.code == protocol.CODE_PATH_REFUSED
    with pytest.raises(JobError) as info:
        _ = jobs.start_place(_place_body(archive, lib, delete_archive=True))
    assert info.value.code == protocol.CODE_BAD_REQUEST
    assert _names(lib) == ["link"]


@pytest.mark.parametrize(
    ("platform", "launcher"), [("win32", "Game.exe"), ("linux", "game.sh")]
)
def test_the_launch_file_is_picked_for_the_device(lib, inbox, platform, launcher):
    # A Windows device installing through a Linux worker needs the .exe, not
    # the script the worker would pick for itself.
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    archive = _zip(inbox / "g.zip", ENTRIES, MODES)
    job = jobs.start_place(_place_body(archive, lib, platform=platform))
    status = _wait(jobs, job.id, {protocol.STATE_PLACED, protocol.STATE_FAILED})
    assert status["state"] == protocol.STATE_PLACED, status
    assert status["result"]["install"]["exe_path"] == str(lib / "Game" / launcher)


def test_the_app_sends_its_platform(lib, inbox, worker, monkeypatch):
    sent: list[dict[str, object]] = []
    real_send = WorkerClient._send

    def spy(self, method, path, body=None):
        if path == "/v1/jobs/place" and isinstance(body, dict):
            sent.append(body)
        return real_send(self, method, path, body)

    monkeypatch.setattr(WorkerClient, "_send", spy)
    _ = install_archive_remote(
        _client(worker),
        _zip(inbox / "g.zip", ENTRIES, MODES),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
        sleep=_no_sleep,
    )
    assert [body.get("platform") for body in sent] == [sys.platform]


def test_worker_runs_without_the_library(lib, inbox, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the worker opened a library that is not its copy")

    monkeypatch.setattr(database, "get_connection", refuse)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job = jobs.start_place(_place_body(_zip(inbox / "g.zip", ENTRIES), lib))
    status = _wait(jobs, job.id, {protocol.STATE_PLACED, protocol.STATE_FAILED})
    assert status["state"] == protocol.STATE_PLACED, status
    result = status["result"]
    assert result["install"]["exe_path"] == str(lib / "Game" / LAUNCHER)
    [row] = result["changes"]["games"]["insert"]
    assert row["title"] == "Game" and row["id"] > library_copy.NEW_IDS
    # Only the record stays until the app confirms.
    assert [p.suffix for p in _record_dir(lib).iterdir()] == [".json"]
    status = jobs.confirm(job.id, {"applied": True})
    assert status["state"] == protocol.STATE_DONE, status


def test_installs_of_one_game_wait_for_each_other(lib, inbox, monkeypatch):
    gate = threading.Event()
    real_extract = ai.extract_zip

    def held(*args, **kwargs):
        _ = gate.wait(5)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ai, "extract_zip", held)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    first = jobs.start_place(_place_body(_zip(inbox / "a.zip", ENTRIES), lib))
    # The same game (its title in this library folder) waits...
    with pytest.raises(JobError) as info:
        _ = jobs.start_place(
            _place_body(_zip(inbox / "b.zip", ENTRIES), lib, title="game ")
        )
    assert info.value.code == protocol.CODE_BUSY
    # ...another game in the same library folder does not.
    other = jobs.start_place(
        _place_body(_zip(inbox / "c.zip", ENTRIES), lib, title="Other")
    )
    gate.set()
    assert _wait(jobs, first.id, {protocol.STATE_PLACED})["state"] == "placed"
    assert _wait(jobs, other.id, {protocol.STATE_PLACED})["state"] == "placed"
    assert (lib / "Game" / "Game.exe").is_file()
    assert (lib / "Other" / "Game.exe").is_file()
    _ = jobs.confirm(first.id, {"applied": False})
    # A refused new game keeps its files; the claim on the title is gone.
    ai.cleanup_staging_dir(str(lib / "Game"))
    again = jobs.start_place(_place_body(_zip(inbox / "b.zip", ENTRIES), lib))
    assert _wait(jobs, again.id, {protocol.STATE_PLACED})["state"] == "placed"


def test_an_update_claims_the_game_folder_across_titles(lib, inbox, monkeypatch):
    gate = threading.Event()
    real_extract = ai.extract_zip

    def held(*args, **kwargs):
        _ = gate.wait(5)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ai, "extract_zip", held)
    old = lib / "Game"
    old.mkdir()
    (old / "game.sh").write_text("old")
    library = _library(lib, old / "game.sh")
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    first = jobs.start_place(
        _place_body(_zip(inbox / "a.zip", ENTRIES), lib, game_id=1, library=library)
    )
    # Another device's row for the same game, under another title.
    with pytest.raises(JobError) as info:
        _ = jobs.start_place(
            _place_body(
                _zip(inbox / "b.zip", ENTRIES),
                lib,
                title="Renamed",
                game_id=7,
                library=_library(lib, old / "game.sh", game_id=7),
            )
        )
    assert info.value.code == protocol.CODE_BUSY
    gate.set()
    _ = _wait(jobs, first.id, {protocol.STATE_PLACED, protocol.STATE_FAILED})


def test_unpolled_place_job_keeps_going(lib, inbox):
    now = [1000.0]
    jobs = JobManager(
        WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]), clock=lambda: now[0]
    )
    job = jobs.start_place(_place_body(_zip(inbox / "g.zip", ENTRIES), lib))
    # The app that started it sleeps: nobody asks for hours.
    now[0] += 6 * 3600
    jobs.expire()
    deadline = time.monotonic() + 10
    while job.state == protocol.STATE_PLACING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.state == protocol.STATE_PLACED
    now[0] += 6 * 3600
    jobs.expire()
    # Still waiting for its app, files in place.
    assert jobs.status(job.id)["state"] == protocol.STATE_PLACED
    assert (lib / "Game" / "Game.exe").is_file()


def test_settings_choose_the_worker(monkeypatch):
    assert remote_settings.configured_client() is None
    calls = []

    def local(*args, **kwargs):
        calls.append((args, kwargs))
        return {"success": True}

    # Without a worker, the local install runs and never sees `after`.
    assert remote_installs.installer(local)("a.zip", title="G", after={"x": 1}) == {
        "success": True
    }
    assert calls == [(("a.zip",), {"title": "G"})]
    database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: "http://192.0.2.1:7841",
            remote_settings.SETTING_TOKEN: TOKEN,
        }
    )
    client = remote_settings.configured_client()
    assert client is not None and client.base == "http://192.0.2.1:7841"
    chosen = remote_installs.installer(install_archive)
    assert chosen is not install_archive


def test_app_install_goes_through_the_worker(lib, inbox, worker, monkeypatch):
    from core.remote.api import RemoteApi as Api
    from core.api_mixins.base import (
        SOURCE_TAGS_MERGED_ONCE_SETTING,
        SOURCES_RESOLVED_ONCE_SETTING,
    )

    monkeypatch.setattr(Api, "_fetch_added_game_metadata", lambda *_args: None)
    monkeypatch.setattr(remote_installs, "POLL_SECONDS", 0.01)
    host, port = worker.server_address[:2]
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
    placed_by_worker = []
    real_start = worker.jobs.start_place

    def spy(body):
        job = real_start(body)
        placed_by_worker.append(job.id)
        return job

    monkeypatch.setattr(worker.jobs, "start_place", spy)
    api = Api()
    result = api.install_archive(
        {"archive_path": _zip(inbox / "Game.zip", ENTRIES), "title": "Game"}
    )

    assert result["success"] is True, result
    assert len(placed_by_worker) == 1
    assert api.get_archive_install_status()["stage"] == "done"
    game = database.get_game(result["game_id"]) or {}
    assert game["exe_path"] == str(lib / "Game" / LAUNCHER)

    # An update whose launch file cannot be picked keeps the dialog's choice flow.
    result = api.install_archive(
        {
            "archive_path": _zip(
                inbox / "Game-2.zip", {"x/a.exe": "a", "y/b.exe": "b"}
            ),
            "title": "Game",
            "version": "2",
            "game_id": result["game_id"],
        }
    )
    assert result["success"] is False
    assert result["error_code"] == "no_launcher_chosen", result
    assert sorted(result["launch_candidates"]) == ["x/a.exe", "y/b.exe"]


def _update_job(jobs, lib, inbox, **args):
    """A placed in-place update of an installed game (old version 1.0)."""
    old = lib / "Game"
    old.mkdir()
    (old / "game.sh").write_text("old")
    body = _place_body(
        _zip(inbox / "g2.zip", {"Game/game.sh": "new"}),
        lib,
        version="2.0",
        game_id=1,
        library=_library(lib, old / "game.sh", version="1.0"),
        **args,
    )
    job = jobs.start_place(body)
    status = _wait(jobs, job.id, {protocol.STATE_PLACED, protocol.STATE_FAILED})
    assert status["state"] == protocol.STATE_PLACED, status
    return job, status, old


def _old_folder(lib):
    """The replaced version of an in-place update, set aside."""
    [folder] = lib.glob("Game.wlib-old-*")
    return folder


def test_the_old_version_stays_until_the_app_confirms(lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job, status, _old = _update_job(jobs, lib, inbox)
    assert status["result"]["install"]["removed_old"] is True
    assert (_old_folder(lib) / "game.sh").read_text() == "old"
    # Nothing that tidies up takes it meanwhile.
    jobs.expire()
    _ = ai.cleanup_stale_staging(str(lib))
    assert _old_folder(lib).is_dir()
    ended = jobs.confirm(job.id, {"applied": True, "delete_archive": True})
    assert ended["result"] == {"kept": [], "note": ""}
    assert _wait_gone_all_but(lib, {"Game"})
    assert (lib / "Game" / "game.sh").read_text() == "new"
    assert not (inbox / "g2.zip").exists()
    # The answer was lost: asking again changes nothing.
    assert jobs.confirm(job.id, {"applied": True}) == ended
    # The folder is free again.
    jobs.claims.claim("x", [os.path.realpath(lib / "Game")])


def test_an_old_version_that_cannot_go_is_reported(lib, inbox, monkeypatch):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job, _status, _old = _update_job(jobs, lib, inbox)
    monkeypatch.setattr(ai, "defer_remove_tree", lambda *_: False)
    ended = jobs.confirm(job.id, {"applied": True})
    assert ended["result"]["kept"] == [str(_old_folder(lib))]


def test_an_install_the_library_refused_removes_nothing(lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job, _status, _old = _update_job(jobs, lib, inbox)
    ended = jobs.confirm(job.id, {"applied": False, "delete_archive": True})
    assert ended["state"] == protocol.STATE_FAILED
    assert ended["error_code"] == protocol.CODE_NOT_APPLIED
    assert (_old_folder(lib) / "game.sh").read_text() == "old"
    assert (inbox / "g2.zip").exists()
    with pytest.raises(JobError) as info:
        _ = jobs.confirm(job.id, {"applied": True})
    assert info.value.code == protocol.CODE_WRONG_STATE


def test_a_pruned_version_gets_its_name_back(tmp_path, lib):
    """Its folder has a name that wLib hides until it is deleted."""
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    hidden = lib / f"{worker_jobs.UNINSTALL_PREFIX}{time.time_ns()}"
    hidden.mkdir()
    job = worker_jobs.Job("a" * 32, str(lib), str(tmp_path / "records"))
    job.state = protocol.STATE_PLACED
    job.replaced = [[str(hidden), str(lib / "Game-0.9")]]
    jobs._jobs[job.id] = job
    _ = jobs.confirm(job.id, {"applied": False})
    assert _names(lib) == ["Game-0.9"]


def test_abandoned_placed_install_is_given_up(lib, inbox):
    now = [1000.0]
    jobs = JobManager(
        WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]), clock=lambda: now[0]
    )
    job, _status, _old = _update_job(jobs, lib, inbox)
    now[0] += worker_jobs.PLACED_WAIT_SECONDS + 1
    jobs.expire()
    end = _wait_ended(jobs, job)
    assert end["state"] == protocol.STATE_FAILED
    assert end["error_code"] == protocol.CODE_ABANDONED
    assert str(lib / "Game") in str(end["error"])
    # Both versions are still there.
    assert (_old_folder(lib) / "game.sh").read_text() == "old"
    assert (lib / "Game" / "game.sh").read_text() == "new"
    jobs.claims.claim("x", [os.path.realpath(lib / "Game")])


def _wait_ended(jobs, job):
    deadline = time.monotonic() + 10
    while not job.ended and time.monotonic() < deadline:
        time.sleep(0.01)
    return jobs.status(job.id)


def test_an_install_in_a_locked_folder_waits_and_writes_nothing(
    lib, inbox, monkeypatch
):
    now = [1000.0]
    config = WorkerConfig(folders=[str(lib)], inbox=[str(inbox)])
    jobs = JobManager(config, clock=lambda: now[0])
    job, _status, _old = _update_job(jobs, lib, inbox)
    config.mounts.append(str(lib))  # Locked: not a mount point any more.
    record = _record_dir(lib) / f"{job.id}.json"
    record.unlink()
    now[0] += worker_jobs.PLACED_WAIT_SECONDS + 1
    jobs.expire()
    jobs._save_locked(job)
    assert job.state == protocol.STATE_PLACED and not record.exists()
    config.mounts.clear()
    jobs.expire()
    assert "new files are still in" in str(_wait_ended(jobs, job)["error"])


# -- deletes on the worker (stage 5) --------------------------------------


def _wait_gone(path, seconds=5):
    deadline = time.monotonic() + seconds
    while os.path.lexists(path) and time.monotonic() < deadline:
        time.sleep(0.01)
    return not os.path.lexists(path)


def test_worker_deletes_only_wlib_trash_in_served_folders(tmp_path, lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    good = lib / f"{ai.TRASH_PREFIX}{time.time_ns()}"
    (good / "Game").mkdir(parents=True)
    (good / "Game" / "a.bin").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    elsewhere = outside / f"{ai.TRASH_PREFIX}{time.time_ns()}"
    elsewhere.mkdir()
    linked = lib / f"{ai.TRASH_PREFIX}{time.time_ns() + 1}"
    os.symlink(elsewhere, linked)
    game = lib / "Game"
    game.mkdir()
    refused = [
        str(game),
        str(lib),
        str(elsewhere),
        str(linked),
        str(inbox / f"{ai.TRASH_PREFIX}{time.time_ns()}"),
        str(lib / f"{ai.TRASH_PREFIX}123"),
        str(good / ".." / "Game"),
    ]
    for path in refused:
        with pytest.raises(JobError) as info:
            _ = jobs.delete_trash({"path": path})
        assert info.value.code == protocol.CODE_PATH_REFUSED, path
    assert jobs.delete_trash({"path": str(good)}) == {"accepted": True}
    assert _wait_gone(good)
    assert game.is_dir() and elsewhere.is_dir()


@pytest.fixture
def worker_process(tmp_path, lib, inbox):
    """`python -m worker` in its own process, as on the NAS."""
    import socket
    import subprocess
    import sys

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    state = tmp_path / "state"
    state.mkdir()
    (state / "token").write_text(TOKEN)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "WLIB_WORKER_STATE": str(state),
        "WLIB_WORKER_FOLDERS": str(lib),
        "WLIB_WORKER_INBOX": str(inbox),
        "WLIB_WORKER_PORT": str(port),
        "WLIB_DATA_DIR": str(tmp_path / "worker-data"),
        "PYTHONPATH": root,
    }
    # Windows sockets need SYSTEMROOT, and temporary files TEMP.
    for name in ("SYSTEMROOT", "TEMP", "TMP"):
        if name in os.environ:
            env[name] = os.environ[name]
    proc = subprocess.Popen(
        [sys.executable, "-m", "worker"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"https://127.0.0.1:{port}"
    cert = ""
    deadline = time.monotonic() + 15
    while True:
        try:
            if not cert and (state / "tls.pem").exists():
                cert = pairing.pin(str(state / "tls.pem"))
            _ = WorkerClient(url, TOKEN, timeout=2, cert_sha256=cert).hello()
            break
        except WorkerError:
            if proc.poll() is not None or time.monotonic() > deadline:
                proc.kill()
                out = proc.communicate()[0]
                raise AssertionError(f"the worker did not start:\n{out}") from None
            time.sleep(0.05)
    yield url, cert
    proc.terminate()
    _ = proc.communicate(timeout=10)


def test_old_versions_are_deleted_on_the_worker(lib, worker_process, monkeypatch):
    database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: worker_process[0],
            remote_settings.SETTING_CERT: worker_process[1],
            remote_settings.SETTING_TOKEN: TOKEN,
        }
    )
    offered = []
    real_offer = remote_installs.delete_trash_on_worker

    def offer(trash):
        taken = real_offer(trash)
        offered.append((trash, taken))
        return taken

    use_remote_worker(monkeypatch, delete_trash=offer)

    old = lib / "Game-1.0"
    (old / "data").mkdir(parents=True)
    (old / "data" / "x.bin").write_text("x")
    assert ai.defer_remove_tree(str(old), str(lib))
    trash = list(lib.glob(f"{ai.TRASH_PREFIX}*"))
    assert len(trash) == 1
    assert _wait_gone(trash[0])
    deadline = time.monotonic() + 5
    while not offered and time.monotonic() < deadline:
        time.sleep(0.01)  # The worker can delete it before the offer returns.
    assert offered == [(str(trash[0]), True)]


def test_worker_resumes_trash_left_from_before(lib, tmp_path, inbox):
    left = lib / f"{ai.TRASH_PREFIX}{time.time_ns()}"
    (left / "x").mkdir(parents=True)
    # A device's library folder can be one inside the served folder.
    nested = lib / "games" / f"{ai.TRASH_PREFIX}{time.time_ns()}"
    nested.mkdir(parents=True)
    keep = lib / f"{ai.TRASH_PREFIX}backup"
    keep.mkdir()
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    assert jobs.sweep_trash() == 2
    assert _wait_gone(left) and _wait_gone(nested)
    assert keep.is_dir()


def test_trash_of_another_folder_never_waits_for_the_worker(lib, monkeypatch):
    asked = []
    monkeypatch.setattr(remote_installs, "configured_client", object)
    monkeypatch.setattr(remote_installs, "known_folders", lambda: (["/nas"], []))
    monkeypatch.setattr(remote_installs, "hello", asked.append)
    assert not remote_installs.delete_trash_on_worker(str(lib / ".wlib-trash-1"))
    assert asked == []


def test_a_token_no_request_can_carry_is_a_worker_error():
    client = WorkerClient("http://127.0.0.1:9", "a\u2026b")
    with pytest.raises(WorkerError):
        _ = client.hello()


def test_trash_is_deleted_here_when_the_worker_is_away(lib, monkeypatch):
    database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: "http://127.0.0.1:9",
            remote_settings.SETTING_TOKEN: TOKEN,
        }
    )
    use_remote_worker(monkeypatch)
    old = lib / "Game-1.0"
    old.mkdir()
    assert ai.defer_remove_tree(str(old), str(lib))
    assert not (lib / "Game-1.0").exists()
    assert _wait_gone_all(lib)


def _wait_gone_all(folder, seconds=10):
    deadline = time.monotonic() + seconds
    while _names(folder) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not _names(folder)


@pytest.mark.parametrize("path", ["relative/x", " /etc", "/etc ", ""])
def test_paths_must_be_absolute_and_unpadded(path, lib):
    assert not protocol.within(path, [str(lib)])
    assert protocol.within(str(lib / "x"), [str(lib)])


def test_unauthorized_request_closes_the_connection(worker):
    import socket

    host, port = worker.server_address[:2]
    with socket.create_connection((host, port), timeout=5) as conn:
        body = b'{"a": 1}'
        smuggled = b"GET /v1/hello HTTP/1.1\r\nHost: x\r\n\r\n"
        conn.sendall(
            b"POST /v1/trash HTTP/1.1\r\nHost: x\r\nContent-Length: "
            + str(len(body + smuggled)).encode()
            + b"\r\n\r\n"
            + body
            + smuggled
        )
        data = b""
        while chunk := conn.recv(4096):
            data += chunk
    assert data.count(b"HTTP/1.1 ") == 1
    assert b"401" in data.split(b"\r\n", 1)[0]


@pytest.mark.skipif(sys.platform == "win32", reason="the worker runs on Linux only")
def test_connections_beyond_the_cap_are_closed(lib, inbox, monkeypatch):
    import socket

    from worker import server as server_module

    monkeypatch.setattr(server_module, "MAX_CONNECTIONS", 2)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    idle = [socket.create_connection((host, port), timeout=5) for _ in range(2)]
    try:
        time.sleep(0.2)
        with socket.create_connection((host, port), timeout=5) as extra:
            extra.sendall(b"GET /v1/hello HTTP/1.1\r\nHost: x\r\n\r\n")
            assert extra.recv(100) == b""
        for conn in idle:
            conn.close()
        time.sleep(0.2)
        assert _client(server).hello()["served_folders"] == [str(lib)]
    finally:
        server.shutdown()
        server.server_close()


def test_worker_away_blocks_only_its_own_folders(tmp_path, lib, inbox):
    dead = WorkerClient("http://127.0.0.1:9", TOKEN, timeout=1)
    laptop_lib = tmp_path / "laptop-lib"
    laptop_lib.mkdir()
    archive = _zip(tmp_path / "g.zip", ENTRIES)
    # Never reached: nothing is known, so the install waits for the worker.
    with pytest.raises(ArchiveInstallError):
        install_archive_remote(
            dead,
            archive,
            library_folder=str(laptop_lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    remote_settings.remember_folders(
        {"served_folders": [str(lib)], "inbox": [str(inbox)]}
    )
    # A library the worker never served installs here.
    result = install_archive_remote(
        dead,
        archive,
        library_folder=str(laptop_lib),
        pattern="{title}",
        title="Game",
        sleep=_no_sleep,
    )
    assert result["exe_path"] == str(laptop_lib / "Game" / LAUNCHER)
    # Its own library, from its own inbox, still needs it.
    nas_archive = _zip(inbox / "g.zip", ENTRIES)
    with pytest.raises(ArchiveInstallError):
        install_archive_remote(
            dead,
            nas_archive,
            library_folder=str(lib),
            pattern="{title}",
            title="Other",
            sleep=_no_sleep,
        )
    assert not (lib / "Other").exists()


def test_a_successful_contact_remembers_the_folders(lib, inbox, worker):
    _ = remote_settings.hello(_client(worker))
    assert remote_settings.known_folders() == ([str(lib)], [str(lib), str(inbox)])


@pytest.mark.parametrize("refusal", ["token", "protocol"])
def test_a_refusing_worker_is_needed_only_for_its_folders(
    tmp_path, lib, inbox, worker, monkeypatch, refusal
):
    remote_settings.remember_folders(
        {"served_folders": [str(lib)], "inbox": [str(inbox)]}
    )
    token = TOKEN
    if refusal == "token":
        token = "w" * 40
    else:
        _worker_speaks_another_protocol(monkeypatch)
    laptop_lib = tmp_path / "laptop-lib"
    laptop_lib.mkdir()
    # Its folders: the reason is reported, nothing is written.
    with pytest.raises(ArchiveInstallError, match=refusal):
        install_archive_remote(
            _client(worker, token=token),
            _zip(inbox / "g.zip", ENTRIES),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    assert not (lib / "Game").exists()
    # Any other folder installs here as if there were no worker.
    result = install_archive_remote(
        _client(worker, token=token),
        _zip(tmp_path / "g.zip", ENTRIES),
        library_folder=str(laptop_lib),
        pattern="{title}",
        title="Game",
        sleep=_no_sleep,
    )
    assert result["exe_path"] == str(laptop_lib / "Game" / LAUNCHER)


def test_remembered_folders_match_as_written(tmp_path, lib):
    def served(path):
        return remote_settings.lexically_within(path, [str(lib)])

    link = tmp_path / "games-link"
    link.symlink_to(lib)
    assert served(str(lib) + "/")
    assert served(str(lib / "Game"))
    assert served(str(link / "Game"))
    assert not served(str(tmp_path / "libx"))


def test_a_request_line_cannot_write_to_the_terminal(worker, caplog):
    import socket

    with (
        caplog.at_level("INFO", "wlib.worker"),
        socket.create_connection(worker.server_address[:2], timeout=5) as sock,
    ):
        sock.sendall(b"POST /\x1b[2J HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
        assert b"401" in sock.recv(100)
    assert "\\x1b[2J" in caplog.text and "\x1b" not in caplog.text


def test_a_large_body_gets_more_time(lib, monkeypatch):
    import socket

    from worker import server as worker_server

    monkeypatch.setattr(worker_server, "REQUEST_READ_SECONDS", 0.3)
    monkeypatch.setattr(worker_server, "SLOWEST_BODY_BYTES", 10)
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(server.server_address[:2], timeout=5) as sock:
            head = f"Authorization: Bearer {TOKEN}\r\nContent-Length: 50\r\n"
            sock.sendall(f"POST /v1/locate HTTP/1.1\r\n{head}\r\n".encode())
            for _ in range(5):
                time.sleep(0.15)
                sock.sendall(b" " * 10)
            assert sock.recv(100).startswith(b"HTTP/1.1 4")  # Read, not JSON.
    finally:
        server.shutdown()
        server.server_close()


def test_unreadable_saved_installs_are_asked_for_again(lib, monkeypatch):
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    _record_dir(lib).mkdir(parents=True)
    real = os.listdir

    def refuse(path="."):
        if str(path).endswith("installs"):
            raise OSError(5, "Input/output error", str(path))
        return real(path)

    monkeypatch.setattr(worker_jobs.os, "listdir", refuse)
    assert jobs._load_folder(str(lib)) is False


def test_slow_request_is_dropped(lib, inbox, monkeypatch):
    import socket

    from worker import server as worker_server

    monkeypatch.setattr(worker_server, "REQUEST_READ_SECONDS", 0.5)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(server.server_address[:2], timeout=5)
        started = time.monotonic()
        closed = False
        for char in b"GET /v1/hello HTTP/1.1\r\nHost: x\r\n":
            try:
                sock.sendall(bytes([char]))
                time.sleep(0.1)
            except OSError:
                closed = True
                break
            if time.monotonic() - started > 3:
                break
        if not closed:
            sock.settimeout(2)
            try:
                closed = sock.recv(1) == b""
            except OSError:
                closed = True
        assert closed
        assert time.monotonic() - started < 3
        sock.close()
        # Well-behaved clients are still served.
        assert _client(server).hello()["protocol"] == protocol.PROTOCOL_VERSION
    finally:
        server.shutdown()
        server.server_close()


def test_locked_library_is_served_once_it_is_there(tmp_path, monkeypatch):
    warm = tmp_path / "warm"
    play = tmp_path / "play" / "share"
    warm.mkdir()
    jobs = JobManager(WorkerConfig(folders=[str(warm), str(play)]))
    info = jobs.hello()
    assert info["served_folders"] == [str(warm)]
    assert info["unavailable_folders"] == [str(play)]
    with pytest.raises(JobError) as caught:
        _ = jobs.start_place(
            {
                "archive_path": str(play / "g.zip"),
                "args": {"library_folder": str(play), "title": "Game"},
            }
        )
    assert caught.value.code == protocol.CODE_PATH_REFUSED
    play.mkdir(parents=True)  # unlocked
    assert jobs.hello()["served_folders"] == [str(warm), str(play)]


def test_folder_below_an_unmounted_mount_point_is_not_used(tmp_path, monkeypatch):
    mount = tmp_path / "fast" / "play"
    share = mount / "share"
    share.mkdir(parents=True)  # the bare mount point's leftover folder
    config = WorkerConfig(folders=[str(share)], mounts=[str(mount)])
    mounted: set[str] = set()
    monkeypatch.setattr(os.path, "ismount", lambda p: os.path.normpath(p) in mounted)
    assert config.served() == [] and config.unavailable() == [str(share)]
    mounted.add(str(mount))
    assert config.served() == [str(share)]


def test_an_unmounted_folder_inside_a_library_is_not_written(tmp_path, monkeypatch):
    lib, locked = tmp_path / "lib", tmp_path / "lib" / "enc"
    locked.mkdir(parents=True)
    config = WorkerConfig(folders=[str(lib)], mounts=[str(locked)])
    mounted: set[str] = set()
    monkeypatch.setattr(os.path, "ismount", lambda p: os.path.normpath(p) in mounted)
    assert config.serves(str(lib)) and config.serves(str(lib / "Game"), strictly=True)
    assert not config.serves(str(locked)) and not config.serves(str(locked / "Game"))
    jobs = JobManager(config)
    # An install into it waits when the worker starts.
    assert jobs._waits(
        {"body": {"args": {"library_folder": str(locked)}, "archive_path": ""}}
    )
    with pytest.raises(JobError) as caught:
        _ = jobs.start_place(_place_body(lib / "g.zip", locked))
    assert caught.value.code == protocol.CODE_PATH_REFUSED
    mounted.add(str(locked))
    assert config.serves(str(locked))


def test_trash_is_swept_when_a_library_appears(tmp_path, monkeypatch):
    late = tmp_path / "late"
    swept: list[str] = []
    monkeypatch.setattr(ai, "sweep_trash", lambda folder: swept.append(folder) or 0)
    jobs = JobManager(WorkerConfig(folders=[str(late)]))
    _ = jobs.sweep_trash()
    assert swept == []
    late.mkdir()
    jobs.expire()
    jobs.expire()
    assert swept == [str(late)]


# -- installs that outlive the app and the worker ---------------------------


def _record_dir(lib):
    return lib / worker_jobs.STATE_DIR / worker_jobs.INSTALLS_DIR


def _write_record(lib, record):
    folder = _record_dir(lib)
    folder.mkdir(parents=True, exist_ok=True)
    import json

    record = {"format": worker_jobs._RECORD_FORMAT, **record}
    (folder / f"{record['id']}.json").write_text(json.dumps(record))


def test_placed_install_survives_a_worker_restart(lib, inbox):
    config = WorkerConfig(folders=[str(lib)], inbox=[str(inbox)])
    jobs = JobManager(config)
    job, status, old = _update_job(jobs, lib, inbox)
    assert status["state"] == "placed"
    record = _record_dir(lib) / f"{job.id}.json"
    if os.name != "nt":  # Windows has no POSIX file modes
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert "password" not in record.read_text()

    restarted = JobManager(config)
    restarted.load()
    assert restarted.status(job.id)["state"] == protocol.STATE_PLACED
    # It still knows the old version, and what the app needs.
    assert restarted.status(job.id)["result"] == status["result"]
    _ = restarted.confirm(job.id, {"applied": True})
    assert (lib / "Game" / "game.sh").read_text() == "new"
    assert _wait_gone_all_but(lib, {"Game"})


def _wait_gone_all_but(folder, keep, seconds=10):
    deadline = time.monotonic() + seconds
    while set(_names(folder)) != keep and time.monotonic() < deadline:
        time.sleep(0.02)
    return set(_names(folder)) == keep


def test_install_starts_again_after_a_restart_while_placing(lib, inbox):
    body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib, password="")
    _write_record(
        lib,
        {
            "id": "a" * 32,
            "folder": os.path.realpath(lib),
            "state": "placing",
            "stage": "extracting",
            "body": body,
        },
    )
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    jobs.load()
    status = _wait(jobs, "a" * 32, {protocol.STATE_PLACED})
    assert (lib / "Game" / "Game.exe").is_file()
    assert status["result"]["install"]["destination"] == str(lib / "Game")


def test_install_stopped_while_moving_into_place_is_reported(lib, inbox):
    body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib)
    _write_record(
        lib,
        {
            "id": "b" * 32,
            "folder": os.path.realpath(lib),
            "state": "placing",
            "stage": "moving into place",
            "moving": True,
            "body": body,
        },
    )
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    jobs.load()
    status = jobs.status("b" * 32)
    assert status["state"] == protocol.STATE_FAILED
    assert status["error_code"] == protocol.CODE_INTERRUPTED
    # Nothing was started again.
    assert _names(lib) == []


def _stopped_after(lib, inbox, monkeypatch, stage):
    """An update whose worker was stopped once it had begun `stage`: the record
    and the library copy it left. Returns a restarted JobManager and the job."""
    config = WorkerConfig(folders=[str(lib)], inbox=[str(inbox)])
    jobs = JobManager(config)
    real = JobManager._stage
    left = {}

    def stop(self, job, now):
        real(self, job, now)
        if now == stage and not left:
            left.update((p.name, p.read_bytes()) for p in _record_dir(lib).iterdir())
            raise SystemExit  # Nothing after this ran.

    monkeypatch.setattr(JobManager, "_stage", stop)
    old = lib / "Game"
    old.mkdir()
    (old / "game.sh").write_text("old")
    job = jobs.start_place(
        _place_body(
            _zip(inbox / "g2.zip", {"Game/game.sh": "new"}),
            lib,
            version="2.0",
            game_id=1,
            library=_library(lib, old / "game.sh", version="1.0"),
        )
    )
    for thread in threading.enumerate():
        if thread.name == f"place-{job.id[:8]}":
            thread.join(10)  # It removes the copy last.
    monkeypatch.undo()
    for name, data in left.items():
        (_record_dir(lib) / name).write_bytes(data)
    restarted = JobManager(config)
    restarted.load()
    return restarted, job


def test_an_install_stopped_during_its_clean_up_still_reaches_the_app(
    lib, inbox, monkeypatch
):
    restarted, job = _stopped_after(lib, inbox, monkeypatch, "cleaning up")
    status = restarted.status(job.id)
    assert status["state"] == protocol.STATE_PLACED, status
    install = status["result"]["install"]
    assert install["exe_path"] == str(lib / "Game" / "game.sh")
    assert install["game_id"] == 1 and install["removed_old"] is False
    assert "restarted before the clean-up" in install["kept_old_folder_reason"]
    [change] = status["result"]["changes"]["games"]["update"]
    assert change["set"]["version"] == "2.0"
    _ = restarted.confirm(job.id, {"applied": True})
    assert (_old_folder(lib) / "game.sh").read_text() == "old"
    assert not list(_record_dir(lib).glob("*.db"))


def test_a_record_of_an_older_worker_is_reported(lib, inbox):
    body = {"archive_path": _zip(inbox / "g.zip", ENTRIES), "title": "Game"}
    record = {"id": "a" * 32, "folder": os.path.realpath(lib), "state": "placed"}
    _write_record(lib, {**record, "body": body, "format": None})
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    jobs.load()
    status = jobs.status("a" * 32)
    assert status["error_code"] == protocol.CODE_INTERRUPTED


def test_ended_jobs_are_kept_then_forgotten(lib, inbox):
    now = [1000.0]
    config = WorkerConfig(folders=[str(lib)], inbox=[str(inbox)])
    jobs = JobManager(config, clock=lambda: now[0])
    job = jobs.start_place(_place_body(inbox / "missing.zip", lib))
    status = _wait(jobs, job.id, {protocol.STATE_FAILED})
    # An app that was away reads the end after a worker restart.
    restarted = JobManager(config, clock=lambda: now[0])
    restarted.load()
    assert restarted.status(job.id)["error"] == status["error"]
    now[0] += worker_jobs.KEEP_ENDED_SECONDS + 1
    restarted.expire()
    with pytest.raises(JobError):
        _ = restarted.status(job.id)
    assert not (_record_dir(lib) / f"{job.id}.json").exists()


def test_a_saved_install_waits_for_its_library_folder(lib, inbox):
    """The app retries an "unreachable" and forgets an install it is told is
    not there, so a library mounted after the worker is the former."""
    config = WorkerConfig(folders=[str(lib)], inbox=[str(inbox)])
    jobs = JobManager(config)
    job, _status, _old = _update_job(jobs, lib, inbox)
    away = lib.with_name("away")
    lib.rename(away)
    restarted = JobManager(config)
    restarted.load()
    with pytest.raises(JobError) as caught:
        _ = restarted.status(job.id)
    assert caught.value.code == protocol.CODE_UNREACHABLE
    away.rename(lib)
    restarted.expire()
    assert restarted.status(job.id)["state"] == protocol.STATE_PLACED
    # It holds the game again, as before the restart.
    with pytest.raises(JobError) as caught:
        restarted.claims.claim("other", [os.path.realpath(lib / "Game")])
    assert caught.value.code == protocol.CODE_BUSY


@pytest.mark.parametrize("answer", [b"HTTP/1.1 502 Bad Gateway", b"not http"])
def test_a_proxy_without_its_worker_counts_as_unreachable(answer):
    import socket

    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve():
            conn, _addr = listener.accept()
            with conn:
                _ = conn.recv(4096)
                conn.sendall(answer + b"\r\nContent-Length: 0\r\n\r\n")

        threading.Thread(target=serve, daemon=True).start()
        client = WorkerClient(f"http://127.0.0.1:{listener.getsockname()[1]}", TOKEN)
        with pytest.raises(WorkerError) as caught:
            _ = client.hello()
    assert caught.value.code == protocol.CODE_UNREACHABLE


# -- saved installs and the folders they need ---------------------------------


def test_an_install_below_a_served_folder_survives_a_restart(tmp_path):
    """The worker may serve a share whose library is a folder inside it."""
    share = tmp_path / "share"
    library, inbox = share / "games", tmp_path / "inbox"
    library.mkdir(parents=True)
    inbox.mkdir()
    config = WorkerConfig(folders=[str(share)], inbox=[str(inbox)])
    jobs = JobManager(config)
    job = jobs.start_place(_place_body(_zip(inbox / "g.zip", ENTRIES), library))
    _ = _wait(jobs, job.id, {protocol.STATE_PLACED})
    restarted = JobManager(config)
    restarted.load()
    assert restarted.status(job.id)["state"] == protocol.STATE_PLACED
    assert restarted._jobs[job.id].folder == os.path.realpath(library)


def test_a_saved_install_waits_for_the_folder_of_its_archive(lib, inbox):
    body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib, password="")
    record = {"id": "c" * 32, "folder": os.path.realpath(lib), "state": "placing"}
    game = os.path.realpath(lib / "Game")
    _write_record(
        lib,
        {**record, "stage": "extracting", "body": body, "claims": [[game], []]},
    )
    away = inbox.with_name("away")
    inbox.rename(away)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    jobs.load()
    with pytest.raises(JobError) as caught:
        _ = jobs.status("c" * 32)
    assert caught.value.code == protocol.CODE_UNREACHABLE
    # Nothing else takes its game meanwhile, however often the worker looks.
    jobs.expire()
    with pytest.raises(JobError) as caught:
        jobs.claims.claim("other", [game])
    assert caught.value.code == protocol.CODE_BUSY
    away.rename(inbox)
    jobs.expire()
    _ = _wait(jobs, "c" * 32, {protocol.STATE_PLACED})


def test_torrents_are_loaded_before_saved_installs(lib, inbox, monkeypatch):
    body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib, password="")
    record = {"id": "d" * 32, "folder": os.path.realpath(lib), "state": "placing"}
    _write_record(lib, {**record, "stage": "extracting", "body": body})
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    order = []
    started = jobs.downloads.install_started
    monkeypatch.setattr(jobs.downloads, "tick", lambda: order.append("tick"))
    monkeypatch.setattr(
        jobs.downloads,
        "install_started",
        lambda path, parts: (order.append("install"), started(path, parts)),
    )
    jobs.load()
    assert order[:2] == ["tick", "install"]
    _ = _wait(jobs, "d" * 32, {protocol.STATE_PLACED})


def test_a_failed_handshake_leaves_no_timer(lib, tmp_path):
    import socket

    from worker.main import tls_context

    found = pairing.from_environment({"WLIB_WORKER_STATE": str(tmp_path / "state")})
    context, _pin = tls_context(found.cert, found.key)
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs, tls=context)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        before = threading.active_count()
        for _ in range(5):
            with socket.create_connection(server.server_address[:2], 5) as conn:
                conn.sendall(b"GET / HTTP/1.1\r\n\r\n")
                while conn.recv(100):
                    pass
        deadline = time.monotonic() + 5
        while threading.active_count() > before and time.monotonic() < deadline:
            time.sleep(0.02)
        assert threading.active_count() <= before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_the_worker_listens_on_ipv6(lib):
    import socket

    if not socket.has_ipv6:
        pytest.skip("no IPv6")
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    try:
        server = WorkerServer(("::1", 0), token=TOKEN, jobs=jobs)
    except OSError as exc:
        pytest.skip(f"no IPv6 loopback: {exc}")
    server.server_close()
    assert server.address_family == socket.AF_INET6


def test_the_copied_archive_of_a_waiting_install_is_kept(tmp_path):
    """An update that waits for the locked folder of the old version."""
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    upload = one / (ai.UPLOAD_PREFIX + "a" * 12)
    upload.mkdir()
    body = {
        **_place_body(_zip(upload / "g.zip", ENTRIES), one, password=""),
        "upload": str(upload),
    }
    body["library"] = _library(one, two / "G/g.sh")
    alive = str(upload) + staging_alive.STAGING_ALIVE_SUFFIX
    Path(alive).touch()
    os.utime(alive, (1, 1))
    _write_record(
        one,
        {
            "id": "e" * 32,
            "folder": os.path.realpath(one),
            "state": "placing",
            "stage": "extracting",
            "upload": str(upload),
            "body": body,
        },
    )
    jobs = JobManager(WorkerConfig(folders=[str(one), str(two)], inbox=[]))
    jobs.load()
    jobs.expire()
    assert (upload / "g.zip").is_file()


def test_a_restarted_install_removes_what_it_unpacked_before(lib, inbox, monkeypatch):
    job_id = "f" * 32
    own, other = (
        Path(staging_alive.make_marked_folder(str(lib), ai.STAGING_PREFIX + name))
        for name in (job_id, "")
    )
    (own / "half.bin").write_bytes(b"x")
    body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib, password="")
    record = {"id": job_id, "folder": os.path.realpath(lib), "state": "placing"}
    _write_record(lib, {**record, "stage": "extracting", "body": body})
    room = []
    monkeypatch.setattr(
        ai, "ensure_free_space", lambda *_a: room.append((own.exists(), other.exists()))
    )
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    jobs.load()
    _ = _wait(jobs, job_id, {protocol.STATE_PLACED})
    assert room[0] == (False, True)  # Another live install's folder stays.


def test_a_protected_install_stopped_while_moving_says_to_look(lib, inbox):
    body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib, password="")
    record = {"id": "a" * 32, "folder": os.path.realpath(lib), "state": "placing"}
    record.update(moving=True, protected=True, body=body)
    _write_record(lib, record)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    jobs.load()
    assert "Check" in str(jobs.status("a" * 32)["error"])


def test_nothing_is_expired_before_the_worker_serves(lib, monkeypatch):
    """main() takes up the saved installs between the two."""
    monkeypatch.setattr("worker.server.EXPIRE_EVERY_SECONDS", 0.01)
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    ran = threading.Event()
    monkeypatch.setattr(jobs, "expire", ran.set)
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    try:
        assert not ran.wait(0.1)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        assert ran.wait(5)
        server.shutdown()
    finally:
        server.server_close()


def test_a_library_of_thousands_of_games_fits_in_a_request(lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    try:
        host, port = server.server_address[:2]
        body = _place_body(_zip(inbox / "g.zip", ENTRIES), lib)
        body["id"] = "b" * 32
        body["library"]["other_paths"] = [
            "/x/" + "\u3042" * 200 + str(n) for n in range(2000)
        ]
        _ = WorkerClient(f"http://{host}:{port}", TOKEN).start_place(body)
        _ = _wait(jobs, "b" * 32, {protocol.STATE_PLACED})
    finally:
        server.shutdown()
        server.server_close()

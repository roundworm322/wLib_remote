# SPDX-License-Identifier: GPL-3.0-or-later
"""Installs through an install worker running on this machine."""

import hashlib
import os
import stat
import threading
import time
import zipfile

import pytest

import core.archive_install as ai
import core.database as database
from core.archive_install import (
    ArchiveInstallError,
    ArchivePasswordRequired,
    ArchivePasswordWrong,
    InstallCancelled,
    NoLauncherChosenError,
    RecordedInstall,
    gather_install_context,
    install_archive,
)
from core.remote import client as remote_client
from core.remote import protocol
from core.remote.client import WorkerClient, install_archive_remote
from core.remote.protocol import WorkerError
from worker import jobs as worker_jobs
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
                    digest = hashlib.sha256(handle.read()).hexdigest()
                out[rel] = ("file", stat.S_IMODE(st.st_mode), digest)
    return out


def _row(game_id):
    row = dict(database.get_game(game_id) or {})
    for volatile in ("id", "sync_uid", "date_added", "last_installed_at", "updated_at"):
        row.pop(volatile, None)
    return row


def _no_sleep(_seconds):
    time.sleep(0.01)


ENTRIES = {
    "Game/Game.exe": "exe",
    "Game/game.sh": "#!/bin/sh\necho hi\n",
    "Game/data/a.bin": "a" * 1000,
    "Game/readme.txt": "hello",
}
MODES = {"Game/game.sh": 0o755, "Game/readme.txt": 0o644}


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
    assert local_row.pop("exe_path") == str(local_lib / "Local" / "game.sh")
    assert remote_row.pop("exe_path") == str(lib / "Remote" / "game.sh")
    assert local_row == remote_row
    assert set(local) == set(remote)
    assert remote["exe_path"] == str(lib / "Remote" / "game.sh")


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
    assert [p.name for p in lib.iterdir()] == ["Game"]
    assert not (inbox / "Game-2.0.zip").exists()
    assert (database.get_game(first["game_id"]) or {})["version"] == "2.0"
    # Polling reports the stages it sees; short ones can pass unseen.
    assert stages and stages[-1] == "cleaning up"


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
    assert list(lib.iterdir()) == []
    assert database.get_all_games() == []


def test_failed_database_write_undoes_the_update_on_the_worker(
    tmp_path, lib, inbox, worker, monkeypatch
):
    first = install_archive(
        _zip(inbox / "Game-1.0.zip", {"Game/Game.exe": "v1"}),
        library_folder=str(lib),
        pattern=SAME_FOLDER,
        title="Game",
        version="1.0",
    )
    before = _hash_walk(lib / "Game")

    def fail(*_args, **_kwargs):
        raise OSError("database is locked")

    monkeypatch.setattr(database, "update_game", fail)
    with pytest.raises(ArchiveInstallError, match="previous version was restored"):
        _ = install_archive_remote(
            _client(worker),
            _zip(inbox / "Game-2.0.zip", {"Game/Game.exe": "v2"}),
            library_folder=str(lib),
            pattern=SAME_FOLDER,
            title="Game",
            version="2.0",
            game_id=first["game_id"],
            sleep=_no_sleep,
        )
    assert _hash_walk(lib / "Game") == before
    assert (database.get_game(first["game_id"]) or {})["version"] == "1.0"
    # The worker freed the folder: the next install can start.
    monkeypatch.undo()
    assert worker.jobs.hello()["served_folders"] == [str(lib)]


def test_archive_outside_the_worker_installs_here(tmp_path, lib, worker):
    elsewhere = tmp_path / "Downloads"
    elsewhere.mkdir()
    result = install_archive_remote(
        _client(worker),
        _zip(elsewhere / "g.zip", ENTRIES),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
        sleep=_no_sleep,
    )
    assert result["exe_path"] == str(lib / "Game" / "game.sh")
    assert worker.jobs._jobs == {}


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


def test_another_build_is_refused(worker, monkeypatch):
    assert _client(worker).hello()["version"] == protocol.identity()["version"]
    monkeypatch.setattr(
        protocol, "version_mismatch", lambda theirs: "wLib 0.0.1, this app is 1.2.0"
    )
    with pytest.raises(WorkerError, match="same build") as info:
        _ = _client(worker).hello()
    assert info.value.code == "version_mismatch"


def test_version_mismatch_reasons(monkeypatch):
    ours = protocol.identity()
    assert protocol.version_mismatch(ours) == ""
    assert "protocol" in protocol.version_mismatch({**ours, "protocol": 99})
    assert "wLib" in protocol.version_mismatch({**ours, "version": "0.1"})
    monkeypatch.setattr(protocol, "build_commit", lambda: "a" * 40)
    ours = protocol.identity()
    assert protocol.version_mismatch({**ours, "commit": ""}) == ""
    assert "build" in protocol.version_mismatch({**ours, "commit": "b" * 40})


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
    raise AssertionError(f"job stayed {status['state']}")


def _place_body(archive, library_folder, **extra):
    return {
        "archive_path": str(archive),
        "library_folder": str(library_folder),
        "pattern": "{title}",
        "title": "Game",
        "context": {"library_folders": [str(library_folder)]},
        **extra,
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
            context={"game": {"id": 1, "exe_path": str(outside / "Game.exe")}},
        ),
        _place_body(
            archive,
            lib,
            game_id=1,
            context={"game": {"id": 1, "exe_path": str(lib / "link" / "Game.exe")}},
        ),
    ]
    for body in cases:
        with pytest.raises(JobError) as info:
            _ = jobs.start_place(body)
        assert info.value.code == protocol.CODE_PATH_REFUSED, body
    with pytest.raises(JobError) as info:
        _ = jobs.start_place(_place_body(archive, lib, source_kind="folder"))
    assert info.value.code == protocol.CODE_BAD_REQUEST
    assert sorted(p.name for p in lib.iterdir()) == ["link"]


def test_worker_runs_without_the_database(lib, inbox, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the worker opened the library database")

    monkeypatch.setattr(database, "get_connection", refuse)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job = jobs.start_place(_place_body(_zip(inbox / "g.zip", ENTRIES), lib))
    status = _wait(jobs, job.id, {protocol.STATE_PLACED, protocol.STATE_FAILED})
    assert status["state"] == protocol.STATE_PLACED, status
    result = status["result"]
    assert result["exe_path"] == str(lib / "Game" / "game.sh")

    recorded = RecordedInstall(game_id=5, exe_path=result["exe_path"])
    _ = jobs.start_finish(job.id, {"recorded": recorded.to_json()})
    status = _wait(jobs, job.id, {protocol.STATE_DONE, protocol.STATE_FAILED})
    assert status["state"] == protocol.STATE_DONE, status


def test_one_install_at_a_time_per_folder(lib, inbox, monkeypatch):
    gate = threading.Event()
    real_extract = ai.extract_zip

    def held(*args, **kwargs):
        _ = gate.wait(5)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ai, "extract_zip", held)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    first = jobs.start_place(_place_body(_zip(inbox / "a.zip", ENTRIES), lib))
    with pytest.raises(JobError) as info:
        _ = jobs.start_place(
            _place_body(_zip(inbox / "b.zip", ENTRIES), lib, title="Other")
        )
    assert info.value.code == protocol.CODE_BUSY
    gate.set()
    _ = _wait(jobs, first.id, {protocol.STATE_PLACED})
    _ = jobs.undo(first.id, {})
    second = jobs.start_place(
        _place_body(_zip(inbox / "b.zip", ENTRIES), lib, title="Other")
    )
    assert _wait(jobs, second.id, {protocol.STATE_PLACED})["state"] == "placed"


def test_unpolled_place_job_is_cancelled(lib, inbox, monkeypatch):
    now = [1000.0]
    started = threading.Event()
    real_extract = ai.extract_zip

    def wait_for_cancel(*args, **kwargs):
        started.set()
        deadline = time.monotonic() + 5
        while not kwargs["cancel"].is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ai, "extract_zip", wait_for_cancel)
    jobs = JobManager(
        WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]), clock=lambda: now[0]
    )
    job = jobs.start_place(_place_body(_zip(inbox / "g.zip", ENTRIES), lib))
    assert started.wait(5)
    now[0] += worker_jobs.ABANDON_SECONDS + 1
    jobs.expire()
    deadline = time.monotonic() + 5
    while job.state == protocol.STATE_PLACING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.state == protocol.STATE_FAILED
    # Said as what it is: the worker stopped it, not the user.
    assert job.error and job.error["error_code"] == protocol.CODE_ABANDONED
    assert list(lib.iterdir()) == []


def test_settings_choose_the_worker(monkeypatch):
    assert remote_client.configured_client() is None
    assert remote_client.installer(install_archive) is install_archive
    database.update_settings(
        {
            remote_client.SETTING_ENABLED: "true",
            remote_client.SETTING_URL: "http://192.0.2.1:7841",
            remote_client.SETTING_TOKEN: TOKEN,
        }
    )
    client = remote_client.configured_client()
    assert client is not None and client.base == "http://192.0.2.1:7841"
    chosen = remote_client.installer(install_archive)
    assert chosen is not install_archive


def test_context_for_update_is_plain_json(lib, inbox):
    first = install_archive(
        _zip(inbox / "g.zip", ENTRIES),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
    )
    context = gather_install_context(first["game_id"], None)
    assert context.game and context.game["exe_path"] == first["exe_path"]


def test_app_install_goes_through_the_worker(lib, inbox, worker, monkeypatch):
    from core.api import Api
    from core.api_mixins.base import (
        SOURCE_TAGS_MERGED_ONCE_SETTING,
        SOURCES_RESOLVED_ONCE_SETTING,
    )

    monkeypatch.setattr(Api, "_fetch_added_game_metadata", lambda *_args: None)
    monkeypatch.setattr(remote_client, "POLL_SECONDS", 0.01)
    host, port = worker.server_address[:2]
    database.update_settings(
        {
            SOURCES_RESOLVED_ONCE_SETTING: "1",
            SOURCE_TAGS_MERGED_ONCE_SETTING: "1",
            "library_folder": str(lib),
            remote_client.SETTING_ENABLED: "true",
            remote_client.SETTING_URL: f"http://{host}:{port}",
            remote_client.SETTING_TOKEN: TOKEN,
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
    assert game["exe_path"] == str(lib / "Game" / "game.sh")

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


def test_finish_does_what_it_may_and_keeps_the_rest(tmp_path, lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job = jobs.start_place(_place_body(_zip(inbox / "g.zip", ENTRIES), lib))
    _ = _wait(jobs, job.id, {protocol.STATE_PLACED})
    # A launch file outside the served folders: the mods stay where they are
    # and the finish still runs, so the folder is free again.
    recorded = RecordedInstall(game_id=1, new_default_exe=str(tmp_path / "x.exe"))
    _ = jobs.start_finish(job.id, {"recorded": recorded.to_json()})
    assert _wait(jobs, job.id, {protocol.STATE_DONE})["state"] == "done"
    second = jobs.start_place(
        _place_body(_zip(inbox / "h.zip", ENTRIES), lib, title="Other")
    )
    assert _wait(jobs, second.id, {protocol.STATE_PLACED})["state"] == "placed"


def _update_job(jobs, lib, inbox, now):
    """A placed in-place update of an installed game (old version 1.0)."""
    old = lib / "Game"
    old.mkdir()
    (old / "game.sh").write_text("old")
    context = gather_install_context(None, None)
    context.game = {"exe_path": str(old / "game.sh"), "title": "Game", "version": "1.0"}
    context.library_folders = [str(lib)]
    body = _place_body(
        _zip(inbox / "g2.zip", {"Game/game.sh": "new"}),
        lib,
        title="Game",
        version="2.0",
        game_id=1,
        context=context.to_json(),
    )
    job = jobs.start_place(body)
    status = _wait(jobs, job.id, {protocol.STATE_PLACED})
    return job, status, old


@pytest.mark.parametrize("recording", [False, True])
def test_abandoned_placed_install_is_closed_by_the_worker(lib, inbox, recording):
    now = [1000.0]
    jobs = JobManager(
        WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]), clock=lambda: now[0]
    )
    job, status, old = _update_job(jobs, lib, inbox, now)
    assert status["state"] == "placed", status
    if recording:
        _ = jobs.recording(job.id)
    now[0] += worker_jobs.PLACED_ABANDON_SECONDS + 1
    jobs.expire()
    end = _wait(jobs, job.id, {protocol.STATE_UNDONE, protocol.STATE_DONE})
    if recording:
        # The app may already name the new version: it stays, and so does
        # every earlier file.
        assert end["state"] == protocol.STATE_DONE
        assert "nothing was removed" in str(end["result"]["kept_old_folder_reason"])
    else:
        assert end["state"] == protocol.STATE_UNDONE
        assert end["error_code"] == protocol.CODE_ABANDONED
        assert (old / "game.sh").read_text() == "old"
    # The folder is free again.
    again = jobs.start_place(
        _place_body(_zip(inbox / "h.zip", ENTRIES), lib, title="Other")
    )
    assert _wait(jobs, again.id, {protocol.STATE_PLACED})["state"] == "placed"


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
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "WLIB_WORKER_TOKEN_FILE": str(token_file),
        "WLIB_WORKER_FOLDERS": str(lib),
        "WLIB_WORKER_INBOX": str(inbox),
        "WLIB_WORKER_PORT": str(port),
        "WLIB_DATA_DIR": str(tmp_path / "worker-data"),
        "PYTHONPATH": root,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "worker"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    client = WorkerClient(url, TOKEN, timeout=2)
    deadline = time.monotonic() + 15
    while True:
        try:
            _ = client.hello()
            break
        except WorkerError:
            if proc.poll() is not None or time.monotonic() > deadline:
                proc.kill()
                out = proc.communicate()[0]
                raise AssertionError(f"the worker did not start:\n{out}") from None
            time.sleep(0.05)
    yield url
    proc.terminate()
    _ = proc.communicate(timeout=10)


def test_old_versions_are_deleted_on_the_worker(lib, worker_process, monkeypatch):
    database.update_settings(
        {
            remote_client.SETTING_ENABLED: "true",
            remote_client.SETTING_URL: worker_process,
            remote_client.SETTING_TOKEN: TOKEN,
        }
    )
    offered = []
    real_offer = remote_client.delete_trash_on_worker

    def offer(trash):
        taken = real_offer(trash)
        offered.append((trash, taken))
        return taken

    monkeypatch.setattr(ai, "remote_trash_delete", offer)

    old = lib / "Game-1.0"
    (old / "data").mkdir(parents=True)
    (old / "data" / "x.bin").write_text("x")
    assert ai.defer_remove_tree(str(old), str(lib))
    trash = [p for p in lib.iterdir() if ai.is_trash_name(p.name)]
    assert len(trash) == 1
    assert _wait_gone(trash[0])
    deadline = time.monotonic() + 5
    while not offered and time.monotonic() < deadline:
        time.sleep(0.01)  # The worker can delete it before the offer returns.
    assert offered == [(str(trash[0]), True)]


def test_worker_resumes_trash_left_from_before(lib, tmp_path, inbox):
    left = lib / f"{ai.TRASH_PREFIX}{time.time_ns()}"
    (left / "x").mkdir(parents=True)
    keep = lib / f"{ai.TRASH_PREFIX}backup"
    keep.mkdir()
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    assert jobs.sweep_trash() == 1
    assert _wait_gone(left)
    assert keep.is_dir()


def test_trash_is_deleted_here_when_the_worker_is_away(lib, monkeypatch):
    database.update_settings(
        {
            remote_client.SETTING_ENABLED: "true",
            remote_client.SETTING_URL: "http://127.0.0.1:9",
            remote_client.SETTING_TOKEN: TOKEN,
        }
    )
    monkeypatch.setattr(ai, "remote_trash_delete", None)
    remote_client.install_trash_hook()
    old = lib / "Game-1.0"
    old.mkdir()
    assert ai.defer_remove_tree(str(old), str(lib))
    assert not (lib / "Game-1.0").exists()
    assert _wait_gone_all(lib)


def _wait_gone_all(folder, seconds=10):
    deadline = time.monotonic() + seconds
    while any(folder.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not any(folder.iterdir())


@pytest.mark.parametrize("path", ["relative/x", " /etc", "/etc ", ""])
def test_paths_must_be_absolute_and_unpadded(path, lib):
    assert not protocol.within(path, [str(lib)])
    assert protocol.within(str(lib / "x"), [str(lib)])


def test_launch_file_for_mods_is_strictly_inside(lib):
    ok = worker_jobs._launch_file_ok
    assert ok(str(lib / "Game" / "game.sh"), [str(lib)])
    assert ok(str(lib / "game.sh"), [str(lib)])
    assert not ok(str(lib), [str(lib)])
    assert not ok(str(lib) + "/.", [str(lib)])
    assert not ok(str(lib.parent / "x" / "game.sh"), [str(lib)])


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
    remote_client.remember_folders(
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
    assert result["exe_path"] == str(laptop_lib / "Game" / "game.sh")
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
    _ = remote_client.hello(_client(worker))
    assert remote_client.known_folders() == ([str(lib)], [str(lib), str(inbox)])


def test_only_an_unreachable_worker_is_worked_around(tmp_path, lib, inbox, worker):
    remote_client.remember_folders(
        {"served_folders": [str(lib)], "inbox": [str(inbox)]}
    )
    laptop_lib = tmp_path / "laptop-lib"
    laptop_lib.mkdir()
    # A wrong token is reported, even for paths the worker never served.
    with pytest.raises(ArchiveInstallError, match="token"):
        install_archive_remote(
            _client(worker, token="w" * 40),
            _zip(tmp_path / "g.zip", ENTRIES),
            library_folder=str(laptop_lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    assert not (laptop_lib / "Game").exists()


def test_remembered_folders_match_as_written(tmp_path, lib):
    remote_client.remember_folders({"served_folders": [str(lib)], "inbox": []})
    link = tmp_path / "games-link"
    link.symlink_to(lib)
    assert remote_client.worker_serves(str(lib) + "/")
    assert remote_client.worker_serves(str(lib / "Game"))
    assert remote_client.worker_serves(str(link / "Game"))
    assert not remote_client.worker_serves(str(tmp_path / "libx"))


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


def test_build_commit_comes_from_the_checkout(tmp_path):
    sha = "a" * 40
    branch = tmp_path / "plain"
    (branch / ".git" / "refs" / "heads").mkdir(parents=True)
    (branch / ".git" / "HEAD").write_text("ref: refs/heads/remote-worker\n")
    (branch / ".git" / "refs" / "heads" / "remote-worker").write_text(sha + "\n")
    assert protocol.checkout_commit(str(branch)) == sha
    packed = tmp_path / "packed"
    (packed / ".git").mkdir(parents=True)
    (packed / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (packed / ".git" / "packed-refs").write_text(
        "# pack-refs with: peeled\n" + "b" * 40 + " refs/heads/main\n"
    )
    assert protocol.checkout_commit(str(packed)) == "b" * 40
    detached = tmp_path / "worktree"
    gitdir = tmp_path / "main-repo" / ".git" / "worktrees" / "w"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("c" * 40 + "\n")
    detached.mkdir()
    (detached / ".git").write_text(f"gitdir: {gitdir}\n")
    assert protocol.checkout_commit(str(detached)) == "c" * 40
    assert protocol.checkout_commit(str(tmp_path / "no-repo")) == ""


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
                "library_folder": str(play),
                "pattern": "{title}",
                "title": "Game",
                "context": {},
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

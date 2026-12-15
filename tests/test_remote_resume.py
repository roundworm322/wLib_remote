# SPDX-License-Identifier: GPL-3.0-or-later
"""NAS installs that outlive the install dialog, and archives copied to the NAS."""

import os
import threading
import time
import zipfile

import pytest

import core.archive_install as ai
import core.database as database
from core.archive_install import ArchiveInstallError, InstallCancelled
from core.remote import client as remote_client
from core.remote import pending, protocol, resume, upload
from core.remote.client import InstallContinues, WorkerClient, install_archive_remote
from core.remote.protocol import WorkerError
from worker import jobs as worker_jobs
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "t" * 40
ENTRIES = {"Game/game.sh": "#!/bin/sh\n", "Game/data.bin": "x" * 5000}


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


def _client(server):
    host, port = server.server_address[:2]
    return WorkerClient(f"http://{host}:{port}", TOKEN, timeout=5)


def _zip(path, entries=ENTRIES):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return str(path)


def _no_sleep(_seconds):
    time.sleep(0.01)


def _names(folder):
    return sorted(p.name for p in folder.iterdir() if p.name != worker_jobs.STATE_DIR)


def _wait_names(folder, wanted, seconds=10):
    deadline = time.monotonic() + seconds
    while _names(folder) != wanted and time.monotonic() < deadline:
        time.sleep(0.02)
    return _names(folder)


def _wait_state(jobs, job_id, states):
    deadline = time.monotonic() + 10
    status = {}
    while time.monotonic() < deadline:
        status = jobs.status(job_id)
        if status["state"] in states:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job stayed {status}")


class _Flaky(WorkerClient):
    """A client whose status calls fail as if the NAS were away."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.away = threading.Event()

    def status(self, job_id):
        if self.away.is_set():
            raise WorkerError("away", protocol.CODE_UNREACHABLE)
        return super().status(job_id)


def _step_until_done(client, seconds=10):
    deadline = time.monotonic() + seconds
    while pending.entries() and time.monotonic() < deadline:
        for entry in pending.entries():
            _ = resume.step(client, entry)
        time.sleep(0.02)
    assert pending.entries() == []


def _games_at(path):
    return [
        g
        for g in database.get_all_games()
        if ai.absolute_game_path(g.get("exe_path")) == str(path)
    ]


# -- the dialog stops waiting; the app finishes later ------------------------


def test_install_goes_on_when_the_nas_stops_answering(lib, inbox, worker, monkeypatch):
    monkeypatch.setattr(remote_client, "LOST_WORKER_SECONDS", 0.0)
    host, port = worker.server_address[:2]
    flaky = _Flaky(f"http://{host}:{port}", TOKEN, timeout=5)
    flaky.away.set()
    with pytest.raises(InstallContinues) as info:
        _ = install_archive_remote(
            flaky,
            _zip(inbox / "g.zip"),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            after={"note": "mine"},
            sleep=_no_sleep,
        )
    assert "Game" in str(info.value)
    [entry] = pending.entries()
    assert entry.phase == pending.PHASE_PLACING
    assert entry.after == {"note": "mine"}
    # Nothing in the library yet; the worker goes on with the install.
    assert database.get_all_games() == []

    seen = []
    monkeypatch.setattr(resume, "on_installed", lambda e, r: seen.append((e, r)))
    _step_until_done(_client(worker))
    [(done_entry, result)] = seen
    assert done_entry.after == {"note": "mine"}
    assert result["exe_path"] == str(lib / "Game" / "game.sh")
    assert len(_games_at(lib / "Game" / "game.sh")) == 1


def test_app_restart_after_the_files_are_placed(lib, inbox, worker, monkeypatch):
    jobs = worker.jobs
    job = jobs.start_place(
        {
            "archive_path": _zip(inbox / "g.zip"),
            "library_folder": str(lib),
            "pattern": "{title}",
            "title": "Game",
            "context": {"library_folders": [str(lib)]},
        }
    )
    _ = _wait_state(jobs, job.id, {protocol.STATE_PLACED})
    # The app that started it stopped right after handing it over.
    pending.save(
        pending.PendingInstall(
            job=job.id, title="Game", record={"tags": ["a", "b"]}, finish={}
        )
    )
    seen = []
    monkeypatch.setattr(resume, "on_installed", lambda e, r: seen.append(r))
    _step_until_done(_client(worker))
    [game] = _games_at(lib / "Game" / "game.sh")
    assert "a" in str(game.get("tags"))
    assert seen and jobs.status(job.id)["state"] == protocol.STATE_DONE


def test_a_new_game_is_not_added_twice_after_a_crash_while_recording(
    lib, inbox, worker
):
    jobs = worker.jobs
    job = jobs.start_place(
        {
            "archive_path": _zip(inbox / "g.zip"),
            "library_folder": str(lib),
            "pattern": "{title}",
            "title": "Game",
            "context": {"library_folders": [str(lib)]},
        }
    )
    status = _wait_state(jobs, job.id, {protocol.STATE_PLACED})
    _ = jobs.recording(job.id)
    # The database write went through, then the app stopped.
    exe = str(lib / "Game" / "game.sh")
    existing = database.add_game("Game", exe)
    pending.save(
        pending.PendingInstall(
            job=job.id,
            title="Game",
            phase=pending.PHASE_RECORDING,
            placed=status["result"],
        )
    )
    _step_until_done(_client(worker))
    games = _games_at(exe)
    assert [g["id"] for g in games] == [existing]


def test_recorded_install_gets_its_finish_after_a_restart(lib, inbox, worker):
    jobs = worker.jobs
    old = lib / "Game"
    old.mkdir()
    (old / "game.sh").write_text("old")
    game_id = database.add_game("Game", str(old / "game.sh"), version="1.0")
    context = ai.gather_install_context(game_id, None)
    job = jobs.start_place(
        {
            "archive_path": _zip(inbox / "g.zip", {"Game/game.sh": "new"}),
            "library_folder": str(lib),
            "pattern": "{title}",
            "title": "Game",
            "version": "2.0",
            "game_id": game_id,
            "context": context.to_json(),
        }
    )
    status = _wait_state(jobs, job.id, {protocol.STATE_PLACED})
    placed = ai.PlacedInstall.from_json(status["result"])
    _ = jobs.recording(job.id)
    recorded = ai.record_install(placed)
    # Written, then the app stopped before it asked for the finish.
    pending.save(
        pending.PendingInstall(
            job=job.id,
            title="Game",
            game_id=game_id,
            phase=pending.PHASE_RECORDED,
            placed=status["result"],
            recorded=recorded.to_json(),
            finish={"remove_old": True},
        )
    )
    _step_until_done(_client(worker))
    assert jobs.status(job.id)["result"]["removed_old"] is True
    assert (lib / "Game" / "game.sh").read_text() == "new"
    assert database.get_game(game_id)["version"] == "2.0"


def test_a_failed_install_is_reported_and_forgotten(lib, inbox, worker, monkeypatch):
    jobs = worker.jobs
    job = jobs.start_place(
        {
            "archive_path": str(inbox / "missing.zip"),
            "library_folder": str(lib),
            "pattern": "{title}",
            "title": "Game",
            "context": {"library_folders": [str(lib)]},
        }
    )
    _ = _wait_state(jobs, job.id, {protocol.STATE_FAILED})
    pending.save(pending.PendingInstall(job=job.id, title="Game"))
    failed = []
    monkeypatch.setattr(resume, "on_failed", lambda e, m: failed.append(m))
    _step_until_done(_client(worker))
    assert failed and "not found" in failed[0].lower()


def test_an_install_the_nas_lost_is_reported(worker, monkeypatch):
    pending.save(pending.PendingInstall(job="f" * 32, title="Game"))
    failed = []
    monkeypatch.setattr(resume, "on_failed", lambda e, m: failed.append(m))
    _step_until_done(_client(worker))
    assert failed and "no longer has" in failed[0]


def test_an_unreachable_nas_keeps_the_install_for_later(worker):
    host, port = worker.server_address[:2]
    flaky = _Flaky(f"http://{host}:{port}", TOKEN, timeout=5)
    flaky.away.set()
    pending.save(pending.PendingInstall(job="e" * 32, title="Game"))
    assert resume.step(flaky, pending.entries()[0]) is False
    assert [e.job for e in pending.entries()] == ["e" * 32]


def test_journal_is_private_and_survives_bad_data(tmp_path):
    pending.save(pending.PendingInstall(job="j1", record={"cover_image": "x"}))
    path = os.path.join(os.environ["WLIB_DATA_DIR"], pending.FILE)
    assert oct(os.stat(path).st_mode & 0o777) == oct(0o600)
    assert [e.job for e in pending.entries()] == ["j1"]
    pending.remove("j1")
    assert not os.path.exists(path)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("not json")
    assert pending.entries() == []


# -- archives on this device go to the NAS by copy ---------------------------


def test_copy_cancelled_or_failed_leaves_nothing(tmp_path, lib, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    archive = _zip(here / "g.zip")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InstallCancelled):
        _ = upload.copy_archive([archive], str(lib), cancel=cancel)
    assert _names(lib) == []

    real_open = open

    def broken_open(path, mode="r", *args, **kwargs):
        if "x" in mode:
            raise OSError("share went away")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", broken_open)
    with pytest.raises(ArchiveInstallError, match="share went away"):
        _ = upload.copy_archive([archive], str(lib))
    monkeypatch.undo()
    assert _names(lib) == []
    assert os.path.isfile(archive)


def test_failed_install_from_a_copy_leaves_nothing(tmp_path, lib, worker):
    here = tmp_path / "here"
    here.mkdir()
    bad = here / "g.zip"
    bad.write_bytes(b"PK\x03\x04 not really a zip")
    with pytest.raises(ArchiveInstallError):
        _ = install_archive_remote(
            _client(worker),
            str(bad),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            delete_archive=True,
            sleep=_no_sleep,
        )
    assert _wait_names(lib, []) == []
    # Asked to delete, but the install failed: the archive here stays.
    assert bad.is_file()
    assert pending.entries() == []


def test_refused_copy_is_removed_here(tmp_path, lib, worker, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()

    def refuse(self, request):
        raise WorkerError("refused", protocol.CODE_PATH_REFUSED)

    monkeypatch.setattr(WorkerClient, "start_place", refuse)
    with pytest.raises(ArchiveInstallError, match="refused"):
        _ = install_archive_remote(
            _client(worker),
            _zip(here / "g.zip"),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    assert _names(lib) == []


def test_multi_part_archive_is_copied_whole_and_deleted_when_asked(
    tmp_path, lib, worker
):
    here = tmp_path / "here"
    here.mkdir()
    whole = _zip(tmp_path / "whole.zip", {"Game/game.sh": "#!/bin/sh\n" + "y" * 50000})
    data = open(whole, "rb").read()
    half = len(data) // 2
    # zip split volumes: .z01, then the .zip with the end of the archive.
    (here / "g.z01").write_bytes(data[:half])
    (here / "g.zip").write_bytes(data[half:])
    parts = upload.parts_to_copy(
        {"served_folders": [str(lib)]},
        archive_path=str(here / "g.zip"),
        library_folder=str(lib),
        context=ai.InstallContext(),
        source_kind="archive",
    )
    assert sorted(os.path.basename(p) for p in parts) == ["g.z01", "g.zip"]
    copied = upload.copy_archive(parts, str(lib))
    assert sorted(os.listdir(copied.folder)) == ["g.z01", "g.zip"]
    assert open(os.path.join(copied.folder, "g.z01"), "rb").read() == data[:half]
    copied.discard()
    assert _names(lib) == []


def test_delete_archive_removes_the_original_after_success(tmp_path, lib, worker):
    here = tmp_path / "here"
    here.mkdir()
    archive = _zip(here / "g.zip")
    result = install_archive_remote(
        _client(worker),
        archive,
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
        delete_archive=True,
        sleep=_no_sleep,
    )
    assert result["success"] is True
    assert not os.path.exists(archive)
    assert _wait_names(lib, ["Game"]) == ["Game"]


def test_crashed_copy_is_swept_once_it_is_not_live(tmp_path, lib, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    copied = upload.copy_archive([_zip(here / "g.zip")], str(lib))
    # The device stopped: its heartbeat stops, the folder stays live a while.
    copied.heartbeat._stop.set()
    assert ai.cleanup_stale_staging(str(lib)) == 0
    marker = copied.folder + ai.STAGING_ALIVE_SUFFIX
    old = time.time() - ai.STAGING_LIVE_SECONDS - 60
    os.utime(marker, (old, old))
    assert ai.cleanup_stale_staging(str(lib)) == 1
    assert _names(lib) == []


def test_worker_refuses_a_copy_folder_that_is_not_one(tmp_path, lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    sneaky = lib / "Some Game"
    sneaky.mkdir()
    archive = _zip(sneaky / "g.zip")
    from worker.common import JobError

    with pytest.raises(JobError) as info:
        _ = jobs.start_place(
            {
                "archive_path": archive,
                "library_folder": str(lib),
                "title": "Game",
                "upload": str(sneaky),
            }
        )
    assert info.value.code == protocol.CODE_PATH_REFUSED
    # The folder it named is not touched.
    assert os.path.isfile(archive)

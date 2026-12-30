# SPDX-License-Identifier: GPL-3.0-or-later
"""NAS installs that outlive the install dialog, and archives copied to the NAS."""

import json
import os
import threading
import time
import zipfile

from pathlib import Path

import pytest

from core import staging_alive
import core.archive_install as ai
import core.database as database
from core.archive_install import ArchiveInstallError, InstallCancelled
from core.remote import settings as remote_settings
from core.remote import installs as remote_installs
from core.remote import pending, protocol, resume, upload
from core.remote.connection import WorkerClient
from core.remote.installs import InstallContinues, install_archive_remote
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
    monkeypatch.setattr(remote_installs, "LOST_WORKER_SECONDS", 0.0)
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
    assert failed and "does not have this install" in failed[0]


def test_an_unreachable_nas_keeps_the_install_for_later(worker):
    host, port = worker.server_address[:2]
    flaky = _Flaky(f"http://{host}:{port}", TOKEN, timeout=5)
    flaky.away.set()
    pending.save(pending.PendingInstall(job="e" * 32, title="Game"))
    assert resume.step(flaky, pending.entries()[0]) is False
    assert [e.job for e in pending.entries()] == ["e" * 32]
    # The app lists it as waiting for the NAS.
    assert resume.progress("e" * 32)["waiting"] is True


def test_journal_is_private_and_survives_bad_data(tmp_path):
    pending.save(pending.PendingInstall(job="j1", record={"cover_image": "x"}))
    path = os.path.join(os.environ["WLIB_DATA_DIR"], pending.FILE)
    if os.name != "nt":  # Windows has no POSIX file modes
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


def test_a_worker_keeps_every_saved_installs_copy(tmp_path, lib, monkeypatch):
    """The first install that starts again sweeps the old copies in its folder."""
    here = tmp_path / "here"
    here.mkdir()
    jobs = JobManager(WorkerConfig(folders=[str(lib)]))
    records = Path(jobs._records(str(lib)))
    records.mkdir(parents=True)
    copies = []
    old = time.time() - staging_alive.STAGING_LIVE_SECONDS - 60
    for name in ("a", "b", "c"):
        copied = upload.copy_archive([_zip(here / f"{name}.zip")], str(lib))
        copied.heartbeat._stop.set()
        os.utime(copied.folder + staging_alive.STAGING_ALIVE_SUFFIX, (old, old))
        copies.append(copied.folder)
        record = {"id": name * 32, "folder": str(lib), "upload": copied.folder}
        (records / f"{name * 32}.json").write_text(json.dumps(record))
    seen = []

    def resume_one(record, _root):
        _ = ai.cleanup_stale_staging(str(lib))
        seen.append([os.path.isdir(copy) for copy in copies])

    monkeypatch.setattr(jobs, "_resume", resume_one)
    jobs.load()
    assert seen == [[True, True, True]] * 3


def test_a_crashed_copy_in_a_library_inside_the_served_folder_is_swept(tmp_path, lib):
    inner = lib / "pc"
    inner.mkdir()
    copied = upload.copy_archive([_zip(tmp_path / "g.zip")], str(inner))
    copied.heartbeat._stop.set()
    old = time.time() - staging_alive.STAGING_LIVE_SECONDS - 60
    os.utime(copied.folder + staging_alive.STAGING_ALIVE_SUFFIX, (old, old))
    JobManager(WorkerConfig(folders=[str(lib)])).expire()
    assert _names(inner) == []


def test_crashed_copy_is_swept_once_it_is_not_live(tmp_path, lib, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    copied = upload.copy_archive([_zip(here / "g.zip")], str(lib))
    # The device stopped: its heartbeat stops, the folder stays live a while.
    copied.heartbeat._stop.set()
    assert ai.cleanup_stale_staging(str(lib)) == 0
    marker = copied.folder + staging_alive.STAGING_ALIVE_SUFFIX
    old = time.time() - staging_alive.STAGING_LIVE_SECONDS - 60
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


# -- what the worker keeps on disk -------------------------------------------


def _record_of(lib, job_id):
    path = lib / worker_jobs.STATE_DIR / worker_jobs.INSTALLS_DIR / f"{job_id}.json"
    return path.read_text(encoding="utf-8")


def test_the_password_is_never_written_to_the_nas(lib, inbox, monkeypatch):
    release = threading.Event()
    real_place = worker_jobs.place_files

    def held(*args, **kwargs):
        _ = release.wait(10)
        return real_place(*args, **kwargs)

    monkeypatch.setattr(worker_jobs, "place_files", held)
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    job = jobs.start_place(
        {
            "archive_path": _zip(inbox / "g.zip"),
            "library_folder": str(lib),
            "pattern": "{title}",
            "title": "Game",
            "password": "hunter2-secret",
            "context": {"library_folders": [str(lib)]},
        }
    )
    try:
        saved = _record_of(lib, job.id)
        assert "hunter2-secret" not in saved
        assert '"protected": true' in saved
        # A restart in the middle cannot go on without it: the app is told.
        again = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
        again.load()
        status = again.status(job.id)
        assert status["state"] == protocol.STATE_FAILED
        assert "password" in str(status["error"])
    finally:
        release.set()
        _ = _wait_state(jobs, job.id, {protocol.STATE_PLACED})
    assert "hunter2-secret" not in _record_of(lib, job.id)


def test_a_restart_keeps_the_time_the_app_was_last_seen(lib, inbox):
    now = [1000.0]
    jobs = JobManager(
        WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]), clock=lambda: now[0]
    )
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
    now[0] += worker_jobs.PLACED_WAIT_SECONDS * 2
    again = JobManager(
        WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]), clock=lambda: now[0]
    )
    again.load()
    # Its app, which could not reach a worker that was off, gets an hour.
    again.expire()
    assert again._jobs[job.id].state == protocol.STATE_PLACED
    now[0] += 3601
    again.expire()
    deadline = time.monotonic() + 10
    while again.status(job.id)["state"] not in protocol.ENDED_STATES:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert again.status(job.id)["error_code"] == protocol.CODE_ABANDONED


def test_the_app_names_the_job_and_journals_it_first(lib, inbox, worker, monkeypatch):
    client = _client(worker)
    seen_entries = []
    real_start = WorkerClient.start_place

    def start(self, request):
        # The journal already holds the install when the worker is asked.
        seen_entries.append([e.job for e in pending.entries()])
        return real_start(self, request)

    monkeypatch.setattr(WorkerClient, "start_place", start)
    result = install_archive_remote(
        client,
        _zip(inbox / "g.zip"),
        library_folder=str(lib),
        pattern="{title}",
        title="Game",
        sleep=_no_sleep,
    )
    assert result["success"] is True
    assert len(seen_entries) == 1 and len(seen_entries[0]) == 1
    job_id = seen_entries[0][0]
    assert worker.jobs.status(job_id)["state"] == protocol.STATE_DONE
    assert pending.entries() == []


def test_a_lost_start_answer_is_followed_later(lib, inbox, worker, monkeypatch):
    client = _client(worker)
    real_start = WorkerClient.start_place

    def lost(self, request):
        _ = real_start(self, request)
        raise WorkerError("timed out", protocol.CODE_UNREACHABLE)

    monkeypatch.setattr(WorkerClient, "start_place", lost)
    with pytest.raises(InstallContinues):
        install_archive_remote(
            client,
            _zip(inbox / "g.zip"),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    installed = []
    monkeypatch.setattr(resume, "on_installed", lambda e, r: installed.append(r))
    _step_until_done(client)
    assert installed and installed[0]["success"] is True
    assert _games_at(lib / "Game" / "game.sh")


def test_nothing_is_sent_while_the_share_is_not_mounted_here(
    tmp_path, lib, inbox, worker, monkeypatch
):
    here = tmp_path / "mnt"  # The empty mount point of the library's share.
    here.mkdir()
    database.update_setting("library_folder", str(here))
    client = _client(worker)
    client.shares = ((str(here), str(lib)),)
    monkeypatch.setattr(
        WorkerClient, "start_place", lambda *_: pytest.fail("asked the worker")
    )
    for archive in (_zip(tmp_path / "local.zip"), _zip(inbox / "g.zip")):
        with pytest.raises(ArchiveInstallError, match="is not mounted on this device"):
            _ = install_archive_remote(
                client,
                archive,
                library_folder=str(here),
                pattern="{title}",
                title="Game",
                sleep=_no_sleep,
            )
    assert _names(here) == [] and pending.entries() == []


def test_nothing_is_installed_here_while_the_nas_has_the_folder_locked(
    tmp_path, lib, worker
):
    """Neither side has the library then: only the empty mount points."""
    here = tmp_path / "mnt"
    here.symlink_to(lib)
    host, port = worker.server_address[:2]
    database.update_settings(
        {
            "library_folder": str(here),
            "remote_worker_enabled": "true",
            "remote_worker_url": f"http://{host}:{port}",
            "remote_worker_token": TOKEN,
        }
    )

    def install(match):
        client = remote_settings.configured_client()
        assert client is not None
        with pytest.raises(ArchiveInstallError, match=match):
            _ = install_archive_remote(
                client,
                _zip(tmp_path / "g.zip"),
                library_folder=str(here),
                pattern="{title}",
                title="Game",
                sleep=_no_sleep,
            )

    try:
        client = remote_settings.configured_client()
        assert client is not None
        _ = remote_settings.hello(client)
        here.unlink()
        here.mkdir()
        lib.rename(tmp_path / "locked")
        install("not available on the NAS")
        # Also once the worker is off: that is still what it said last.
        database.update_setting("remote_worker_url", "http://127.0.0.1:9")
        install("could not be reached|not answer|unreachable")
        assert _names(here) == []
    finally:
        database.update_setting("remote_worker_enabled", "false")


def test_the_worker_refuses_a_bad_or_reused_job_id(lib, inbox):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[str(inbox)]))
    body = {
        "archive_path": _zip(inbox / "g.zip"),
        "library_folder": str(lib),
        "pattern": "{title}",
        "title": "Game",
        "context": {"library_folders": [str(lib)]},
    }
    with pytest.raises(worker_jobs.JobError):
        _ = jobs.start_place({**body, "id": "../x"})
    job = jobs.start_place({**body, "id": "a" * 32})
    assert job.id == "a" * 32
    with pytest.raises(worker_jobs.JobError):
        _ = jobs.start_place({**body, "id": "a" * 32, "title": "Other"})


def _pending(**change):
    entry = pending.PendingInstall(**{"job": "a" * 32, "title": "Game", **change})
    pending.save(entry)
    return entry


def test_an_install_the_dialog_just_finished_is_not_done_again(monkeypatch):
    stale = [_pending()]
    pending.remove("a" * 32)
    lists = iter([stale, [], []])
    monkeypatch.setattr(pending, "entries", lambda: next(lists))
    monkeypatch.setattr(resume.remote_settings, "configured_client", object)
    monkeypatch.setattr(resume, "ACTIVE_SECONDS", 0)
    monkeypatch.setattr(resume, "RETRY_SECONDS", 0)
    monkeypatch.setattr(resume, "step", lambda *_: pytest.fail("done again"))
    resume._loop()


def test_a_cancel_the_worker_did_not_hear_is_sent_later():
    _ = _pending(cancelled=True)
    (entry,) = pending.entries()
    cancelled = []

    class Client:
        shares = ()

        def status(self, _job):
            return {"state": protocol.STATE_PLACING, "stage": "extracting"}

        def cancel(self, job):
            cancelled.append(job)
            return {}

    assert resume.step(Client(), entry) is True
    assert cancelled == [entry.job]


def test_the_original_is_deleted_when_only_the_cleanup_was_followed(tmp_path):
    original = tmp_path / "g.zip"
    original.write_bytes(b"x")
    entry = _pending(
        phase=pending.PHASE_RECORDED,
        reported=True,
        originals=[str(original)],
        placed={},
        recorded={"game_id": 1, "exe_path": str(tmp_path / "Game.sh")},
    )

    class Client:
        shares = ()

        def status(self, _job):
            return {
                "state": protocol.STATE_DONE,
                "result": {"kept_old_folder_reason": "", "removed_old": True},
            }

    assert resume.step(Client(), entry) is False
    assert not original.exists() and pending.entries() == []


def test_a_game_is_free_when_the_worker_is_turned_off(monkeypatch):
    from core.remote import settings

    from core.api_mixins.remote_work import RemoteWorkMixin

    _ = _pending(game_id=7)
    monkeypatch.setattr(settings, "set_up", lambda: True)
    assert RemoteWorkMixin._nas_install_running(
        7
    ) and not RemoteWorkMixin._nas_install_running(8)
    monkeypatch.setattr(settings, "set_up", lambda: False)
    assert not RemoteWorkMixin._nas_install_running(7)


@pytest.mark.parametrize("own", [True, False])
def test_only_the_workers_own_torrent_folders_install_there(tmp_path, lib, own):
    torrent = tmp_path / "inbox" / "downloads" / "torrents" / "x" / "Game"
    torrent.mkdir(parents=True)
    downloads = tmp_path / "inbox" / "downloads" if own else tmp_path / "elsewhere"
    parts = upload.parts_to_copy(
        {
            "served_folders": [str(lib)],
            "inbox": [str(tmp_path / "inbox")],
            "downloads": {"folder": str(downloads)},
        },
        archive_path=str(torrent),
        library_folder=str(lib),
        context=ai.InstallContext(),
        source_kind="folder",
    )
    assert parts == ([] if own else None)


# -- edges of the background resume --------------------------------------------


class _Answers:
    """A worker that answers each status with `status` (or raises it)."""

    def __init__(self, status):
        self._status = status
        self.shares = ()
        self.undone = []

    def status(self, _job):
        if isinstance(self._status, WorkerError):
            raise self._status
        return self._status

    def undo(self, job, *_args, discard=False):
        assert discard
        self.undone.append(job)
        return ""


@pytest.mark.parametrize(
    "status",
    [WorkerError("gone", protocol.CODE_NOT_FOUND), {"state": protocol.STATE_FAILED}],
)
def test_a_recorded_install_is_reported_however_the_cleanup_ended(monkeypatch, status):
    done, failed = [], []
    monkeypatch.setattr(resume, "on_installed", lambda e, r: done.append(r["game_id"]))
    monkeypatch.setattr(resume, "on_failed", lambda e, m: failed.append(m))
    entry = _pending(
        phase=pending.PHASE_RECORDED,
        placed={},
        recorded={"game_id": 4, "exe_path": "/lib/Game/game.sh"},
    )
    assert resume.step(_Answers(status), entry) is False
    assert (done, failed, pending.entries()) == ([4], [], [])


def test_a_cancelled_install_the_worker_never_got_is_no_failure(monkeypatch):
    monkeypatch.setattr(resume, "on_failed", lambda *_: pytest.fail("reported"))
    entry = _pending(cancelled=True)
    gone = WorkerError("gone", protocol.CODE_NOT_FOUND)
    assert resume.step(_Answers(gone), entry) is False
    assert pending.entries() == []


def test_a_local_library_waits_only_briefly_for_the_worker(tmp_path, lib):
    remote_settings.remember_folders({"served_folders": [str(lib)]})
    local = tmp_path / "local"
    local.mkdir()
    waits = []

    class Silent(WorkerClient):
        def hello(self):
            waits.append(self.timeout)
            raise WorkerError("away", protocol.CODE_UNREACHABLE)

    client = Silent("http://nas:1", TOKEN, timeout=30)
    args = {"pattern": "{title}", "title": "Game", "sleep": _no_sleep}
    archive = _zip(tmp_path / "g.zip")
    with pytest.raises(ArchiveInstallError, match="away"):
        _ = install_archive_remote(client, archive, library_folder=str(lib), **args)
    _ = install_archive_remote(client, archive, library_folder=str(local), **args)
    assert waits == [30, 5] and client.timeout == 30
    assert _names(local) == ["Game"]


def test_a_cancel_the_resume_delivered_is_no_failure(monkeypatch):
    monkeypatch.setattr(resume, "on_failed", lambda *_: pytest.fail("reported"))
    entry = _pending(cancelled=True)
    ended = {"state": protocol.STATE_FAILED, "error_code": protocol.CODE_CANCELLED}
    assert resume.step(_Answers(ended), entry) is False
    assert pending.entries() == []


def test_a_cancel_that_came_too_late_undoes_the_placed_install(monkeypatch):
    monkeypatch.setattr(
        resume.remote_installs,
        "complete_install",
        lambda *_a, **_k: pytest.fail("installed a cancelled game"),
    )
    entry = _pending(cancelled=True)
    client = _Answers({"state": protocol.STATE_PLACED})
    assert resume.step(client, entry) is True
    assert client.undone == [entry.job]
    client = _Answers({"state": protocol.STATE_UNDONE, "result": {"kept_new": ""}})
    assert resume.step(client, entry) is False
    assert pending.entries() == []


def test_a_followed_install_keeps_the_folders_it_started_with():
    """The remembered pairs are gone after the worker's address changed."""
    _ = _pending(shares=[["/mnt/games", "/library"]])
    (entry,) = pending.entries()
    client = _Answers({"state": protocol.STATE_PLACING})
    assert resume.step(client, entry) is True
    assert client.shares == (("/mnt/games", "/library"),)


def test_a_refused_status_leaves_the_install_to_the_resume(
    lib, inbox, worker, monkeypatch
):
    def refused(self, _job):
        raise WorkerError("wrong token", "worker_unauthorized")

    client = _client(worker)
    real = WorkerClient.status
    monkeypatch.setattr(WorkerClient, "status", refused)
    with pytest.raises(InstallContinues):
        _ = install_archive_remote(
            client,
            _zip(inbox / "g.zip"),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    assert len(pending.entries()) == 1
    monkeypatch.setattr(WorkerClient, "status", real)
    _step_until_done(client)
    assert len(_games_at(lib / "Game" / "game.sh")) == 1


def test_an_archive_on_this_disk_is_not_the_workers(tmp_path, lib, monkeypatch):
    """Without Docker the worker's inbox can have the path of a folder here."""
    archive = _zip(tmp_path / "g.zip")
    info = {"served_folders": [str(lib)], "inbox": [str(tmp_path)]}

    def parts():
        return upload.parts_to_copy(
            info,
            archive_path=archive,
            library_folder=str(lib),
            context=ai.InstallContext(),
            source_kind="archive",
        )

    assert parts() == []  # The worker runs on this very device.
    monkeypatch.setattr(upload, "is_network_filesystem", lambda path: path == str(lib))
    assert parts() == [archive]


def test_nothing_is_recorded_while_this_device_does_not_see_the_game(
    lib, inbox, worker, monkeypatch
):
    """An unmounted share: the extra launch targets could not be checked, and
    the worker would delete the old version they point to."""
    seen = remote_installs.wait_until_seen
    monkeypatch.setattr(remote_installs, "wait_until_seen", lambda _paths: False)
    with pytest.raises(InstallContinues):
        _ = install_archive_remote(
            _client(worker),
            _zip(inbox / "g.zip"),
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            sleep=_no_sleep,
        )
    (entry,) = pending.entries()
    assert resume.step(_client(worker), entry) is False
    assert resume.progress(entry.job)["waiting"] is True
    assert pending.entries()[0].phase == pending.PHASE_PLACING
    assert database.get_all_games() == []
    monkeypatch.setattr(remote_installs, "wait_until_seen", seen)
    _step_until_done(_client(worker))
    assert len(_games_at(lib / "Game" / "game.sh")) == 1


def test_an_install_the_worker_undid_meanwhile_ends_the_dialog():
    client = _Answers({"state": protocol.STATE_UNDONE, "error": "away too long"})
    with pytest.raises(ArchiveInstallError, match="away too long"):
        _ = remote_installs._poll(
            client,
            "a" * 32,
            until=(protocol.STATE_PLACED,),
            progress_cb=None,
            bytes_cb=None,
            cancel=None,
            sleep=_no_sleep,
        )


def test_an_older_list_keeps_the_originals_it_did_not_delete():
    old = {"job": "a" * 32, "originals": ["/x/g.zip"], "delete_originals": False}
    kept = pending.PendingInstall.from_json(old)
    deleted = pending.PendingInstall.from_json({**old, "delete_originals": True})
    assert kept.originals == [] and deleted.originals == ["/x/g.zip"]


@pytest.fixture
def placed(lib, inbox, worker, monkeypatch):
    """Start an install, lose the worker, cancel, and let it place the files:
    the entry the resume finds."""

    def start(**options):
        client = _Flaky(f"http://127.0.0.1:{worker.server_address[1]}", TOKEN)
        client.away.set()
        monkeypatch.setattr(remote_installs, "LOST_WORKER_SECONDS", 0.0)
        cancel = threading.Event()
        real = client.start_place

        def start_place(body):
            real(body)
            cancel.set()

        client.start_place = start_place
        client.cancel = lambda _job: (_ for _ in ()).throw(
            WorkerError("away", protocol.CODE_UNREACHABLE)
        )
        with pytest.raises(InstallContinues):
            _ = install_archive_remote(
                client,
                _zip(inbox / "g.zip"),
                library_folder=str(lib),
                pattern="{title}",
                title="Game",
                cancel=cancel,
                sleep=_no_sleep,
                **options,
            )
        (entry,) = pending.entries()
        assert entry.cancelled
        _ = _wait_state(worker.jobs, entry.job, {protocol.STATE_PLACED})
        assert _names(lib) == ["Game"]
        return entry

    return start


@pytest.mark.parametrize("answered", [True, False])
def test_a_late_cancel_leaves_no_new_version_behind(
    lib, worker, monkeypatch, placed, answered
):
    monkeypatch.setattr(resume, "on_failed", lambda *_: pytest.fail("reported"))
    entry, client = placed(), _client(worker)
    undo = client.undo

    def lost(*args, **kwargs):
        _ = undo(*args, **kwargs)
        raise WorkerError("timed out", protocol.CODE_UNREACHABLE)

    if not answered:
        client.undo = lost
    assert resume.step(client, entry) is answered
    assert resume.step(client, entry) is False
    assert _wait_names(lib, []) == [] and pending.entries() == []
    assert database.get_all_games() == []


def test_a_late_cancel_says_when_the_files_stay(lib, worker, monkeypatch, placed):
    said = []
    monkeypatch.setattr(resume, "on_failed", lambda _e, message: said.append(message))
    entry = placed()
    monkeypatch.setattr(ai, "defer_remove_tree", lambda *_: False)
    assert resume.step(_client(worker), entry) is True
    assert resume.step(_client(worker), entry) is False
    assert len(said) == 1 and str(lib / "Game") in said[0]
    assert _names(lib) == ["Game"] and pending.entries() == []


def test_a_waiting_install_says_why_only_while_it_is_so():
    entry = _pending()
    _ = resume.step(_Answers(WorkerError("wrong token", "worker_unauthorized")), entry)
    assert resume.progress(entry.job)["reason"] == "wrong token"
    away = WorkerError("timed out", protocol.CODE_UNREACHABLE)
    _ = resume.step(_Answers(away), entry)
    assert resume.progress(entry.job)["reason"] == ""
    assert resume.progress(entry.job)["waiting"] is True


def test_an_archive_that_cannot_install_is_not_copied(
    tmp_path, lib, worker, monkeypatch
):
    monkeypatch.setattr(upload, "copy_archive", lambda *_a, **_k: pytest.fail("copied"))
    archive = _zip(tmp_path / "g.zip")

    def install(**options):
        return install_archive_remote(
            _client(worker),
            archive,
            library_folder=str(lib),
            pattern="{title}",
            title="Game",
            **options,
        )

    (lib / "Game").mkdir()
    with pytest.raises(ArchiveInstallError, match="already exists"):
        _ = install()
    (lib / "Game").rmdir()
    data = bytearray(Path(archive).read_bytes())
    data[data.index(b"PK\x01\x02") + 8] |= 1  # marked as encrypted
    Path(archive).write_bytes(data)
    with pytest.raises(ai.ArchivePasswordRequired):
        _ = install()

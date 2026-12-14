# SPDX-License-Identifier: GPL-3.0-or-later
"""File-host downloads that the install worker fetches."""

import io
import logging
import threading
import time
import zipfile
from functools import partial

import pytest

import core.database as database
from core.downloads import credentials
from core.downloads import manager as manager_module
from core.downloads.manager import DONE, FAILED, STOPPED, DownloadManager
from core.downloads.pacing import SpeedLimiter
from core.downloads.transfer import DownloadError, FileInfo
from core.remote import client as remote_client
from core.remote.client import WorkerClient, transfer_on_worker
from worker import downloads as worker_downloads
from worker.downloads import DownloadJobs
from worker.common import JobError, WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "t" * 40
URL = "https://pixeldrain.com/u/abcDEF12"


@pytest.fixture(autouse=True)
def db():
    database.init_db()


def _payload(size=300_000):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("Game/data.bin", bytes(range(256)) * (size // 256))
    return buffer.getvalue()


class _Host:
    """A fake file host: hands out the payload from any offset.

    With `hold_at` set, a read past that byte waits for `release`."""

    def __init__(self, payload):
        self.payload = payload
        self.hold_at = None
        self.release = threading.Event()
        self.requests = []
        self.offsets = []

    def _stream(self, offset):
        host = self

        class Stream(io.RawIOBase):
            def __init__(self):
                self.pos = offset

            def read(self, size=-1):
                if host.hold_at is not None and self.pos >= host.hold_at:
                    host.release.wait(5)
                chunk = host.payload[self.pos : self.pos + min(size, 16384)]
                self.pos += len(chunk)
                return chunk

        return Stream()

    def probe(self, request, cancel):
        del cancel
        self.requests.append(request)

        def resume(offset):
            self.offsets.append(offset)
            return self._stream(offset)

        return FileInfo(
            name="Game.zip",
            size=len(self.payload),
            stream_factory=lambda: self._stream(0),
            resume_factory=resume,
            resume_key="pixeldrain:abcDEF12",
        )


@pytest.fixture
def downloads_dir(tmp_path):
    folder = tmp_path / "nas-downloads"
    folder.mkdir()
    return folder


@pytest.fixture
def host():
    return _Host(_payload())


@pytest.fixture
def worker(tmp_path, downloads_dir, host):
    lib = tmp_path / "lib"
    lib.mkdir()
    config = WorkerConfig(folders=[str(lib)], inbox=[str(downloads_dir)])
    server = WorkerServer(
        ("127.0.0.1", 0),
        token=TOKEN,
        jobs=JobManager(config),
        downloads=DownloadJobs(config, probe=host.probe),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _client(server):
    address, port = server.server_address[:2]
    return WorkerClient(f"http://{address}:{port}", TOKEN, timeout=5)


@pytest.fixture
def mgr(worker, monkeypatch):
    monkeypatch.setattr(remote_client, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(
        manager_module,
        "remote_transfer",
        partial(transfer_on_worker, client=_client(worker)),
    )
    return DownloadManager(limiter=SpeedLimiter())


def _start(mgr, directory, job_id="job1"):
    mgr.add(job_id, 1, "pixeldrain", directory=directory)
    assert mgr.restore_address(job_id, URL)
    mgr.run(job_id)


def _wait(mgr, job_id, check, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        snap = mgr.snapshot(job_id) or {}
        if check(snap):
            return snap
        time.sleep(0.02)
    raise AssertionError(f"timed out: {mgr.snapshot(job_id)}")


def _ended(snap):
    return snap.get("outcome") in (DONE, FAILED, STOPPED)


def test_worker_downloads_into_the_served_folder(mgr, host, downloads_dir):
    credentials.put({credentials.PIXELDRAIN_API_KEY: "key-123"})
    _start(mgr, downloads_dir)
    snap = _wait(mgr, "job1", _ended)
    assert snap["outcome"] == DONE, snap
    path = downloads_dir / "Game.zip"
    assert snap["archive_path"] == str(path)
    assert path.read_bytes() == host.payload
    assert snap["bytes"] == len(host.payload)
    # The device's settings travel with the request; the worker has none.
    assert host.requests[0].pixeldrain_api_key == "key-123"
    assert host.requests[0].url == URL
    assert not list(downloads_dir.glob("*.part"))


def test_snapshot_says_the_worker_runs_it(mgr, host, downloads_dir):
    host.hold_at = 0
    _start(mgr, downloads_dir)
    snap = _wait(mgr, "job1", lambda s: s.get("on_worker"))
    assert snap["outcome"] == "running"
    host.release.set()
    snap = _wait(mgr, "job1", _ended)
    assert snap["outcome"] == DONE
    assert snap["on_worker"] is False


def _worker_job_stops(worker, host):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = worker.downloads._jobs.get("job1")
        if job and (job.signals.pause.is_set() or job.signals.cancel.is_set()):
            break
        time.sleep(0.01)
    host.release.set()


def test_pause_keeps_the_partial_file_and_resume_continues(
    mgr, worker, host, downloads_dir
):
    host.hold_at = 3 * 16384
    _start(mgr, downloads_dir)
    _wait(mgr, "job1", lambda s: (s.get("bytes") or 0) >= 3 * 16384)
    assert mgr.pause("job1")
    _worker_job_stops(worker, host)
    snap = _wait(mgr, "job1", _ended)
    assert (snap["outcome"], snap["stage"]) == (STOPPED, "paused")
    assert snap["part_name"].startswith("resume-")
    part = downloads_dir / snap["part_name"]
    kept = part.stat().st_size
    assert kept > 0
    host.hold_at = None
    mgr.run("job1")
    snap = _wait(mgr, "job1", lambda s: s.get("outcome") == DONE)
    assert (downloads_dir / "Game.zip").read_bytes() == host.payload
    assert host.offsets and host.offsets[-1] >= kept
    assert not part.exists()


def test_cancel_deletes_the_partial_file(mgr, worker, host, downloads_dir):
    host.hold_at = 2 * 16384
    _start(mgr, downloads_dir)
    _wait(mgr, "job1", lambda s: (s.get("bytes") or 0) >= 2 * 16384)
    assert mgr.cancel("job1")
    _worker_job_stops(worker, host)
    snap = _wait(mgr, "job1", _ended)
    assert (snap["outcome"], snap["stage"]) == (STOPPED, "cancelled")
    deadline = time.monotonic() + 5
    while list(downloads_dir.glob("*.part")) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not list(downloads_dir.iterdir())


def test_folder_the_worker_does_not_serve_downloads_here(worker, tmp_path):
    elsewhere = tmp_path / "laptop-downloads"
    elsewhere.mkdir()
    request = manager_module.RemoteDownload(
        job_id="job1",
        host="pixeldrain",
        url=URL,
        share_url="",
        user_agent="",
        directory=elsewhere,
        cancel=threading.Event(),
        pause=threading.Event(),
        interrupt=threading.Event(),
        rate=lambda: 0.0,
        progress=lambda _a, _b: None,
        stage=lambda _s: None,
        part=lambda _p: None,
    )
    assert transfer_on_worker(request, client=_client(worker)) is None
    assert transfer_on_worker(request, client=None) is None  # none set up


def test_unreachable_worker_fails_the_download(downloads_dir, monkeypatch):
    dead = WorkerClient("http://127.0.0.1:9", TOKEN, timeout=1)
    monkeypatch.setattr(
        manager_module, "remote_transfer", partial(transfer_on_worker, client=dead)
    )
    mgr = DownloadManager(limiter=SpeedLimiter())
    _start(mgr, downloads_dir)
    snap = _wait(mgr, "job1", _ended)
    assert snap["outcome"] == FAILED
    assert "could not be reached" in snap["error"]
    assert not list(downloads_dir.iterdir())


def _jobs(tmp_path, probe=None, clock=time.monotonic):
    served = tmp_path / "served"
    served.mkdir(exist_ok=True)
    jobs = DownloadJobs(
        WorkerConfig(folders=[str(served)]),
        probe=probe or _Host(_payload()).probe,
        clock=clock,
    )
    return jobs, served


def _body(folder, **extra):
    body = {"id": "job1", "host": "pixeldrain", "url": URL, "directory": str(folder)}
    return {**body, **extra}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"id": "../x"}, "bad_request"),
        ({"host": "rpdl"}, "bad_request"),
        ({"url": "https://example.com/u/abcDEF12"}, "bad_request"),
        ({"host": "mega"}, "bad_request"),  # the address is not MEGA's
        (
            {"host": "buzzheavier", "url": "https://buzzheavier.com/f/abc"},
            "bad_request",
        ),
        ({"directory": "relative/dir"}, "bad_request"),
        ({"rate": -1}, "bad_request"),
    ],
)
def test_worker_refuses_bad_download_requests(tmp_path, change, code):
    jobs, served = _jobs(tmp_path)
    with pytest.raises(JobError) as caught:
        _ = jobs.start(_body(served, **change))
    assert caught.value.code == code


def test_worker_downloads_only_into_served_folders(tmp_path):
    jobs, served = _jobs(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (served / "link").symlink_to(outside)
    for directory in (outside, served / "link", served / ".." / "outside"):
        with pytest.raises(JobError) as caught:
            _ = jobs.start(_body(directory))
        assert caught.value.code == "path_refused"
    with pytest.raises(JobError) as caught:
        _ = jobs.start(_body(served / "missing"))
    assert caught.value.code == "not_found"


def test_unpolled_download_pauses_and_keeps_its_file(tmp_path):
    now = [1000.0]
    host = _Host(_payload())
    host.hold_at = 2 * 16384
    jobs, served = _jobs(tmp_path, probe=host.probe, clock=lambda: now[0])
    job = jobs.start(_body(served))
    deadline = time.monotonic() + 5
    while job.bytes < 2 * 16384 and time.monotonic() < deadline:
        time.sleep(0.01)
    now[0] += worker_downloads.ABANDON_SECONDS + 1
    jobs.expire()
    host.release.set()
    assert job.thread is not None
    job.thread.join(5)
    assert jobs.status("job1")["state"] == "paused"
    assert (served / job.part_name).stat().st_size > 0
    # The app comes back and starts the same download again.
    host.hold_at = None
    again = jobs.start(_body(served))
    assert again.thread is not None
    again.thread.join(5)
    assert jobs.status("job1")["state"] == "done"
    assert (served / "Game.zip").read_bytes() == host.payload


def test_restart_of_a_running_download_replaces_the_old_run(tmp_path):
    host = _Host(_payload())
    host.hold_at = 2 * 16384
    jobs, served = _jobs(tmp_path, probe=host.probe)
    first = jobs.start(_body(served))
    deadline = time.monotonic() + 5
    while first.bytes < 2 * 16384 and time.monotonic() < deadline:
        time.sleep(0.01)
    release = threading.Timer(0.2, host.release.set)
    release.start()
    second = jobs.start(_body(served))
    assert first.thread is not None and not first.thread.is_alive()
    assert second.thread is not None
    second.thread.join(5)
    assert jobs.status("job1")["state"] == "done"
    assert (served / "Game.zip").read_bytes() == host.payload
    assert not list(served.glob("*.part"))


def test_worker_log_never_holds_the_address_or_key(mgr, host, downloads_dir, caplog):
    credentials.put({credentials.PIXELDRAIN_API_KEY: "secret-key-999"})
    with caplog.at_level(logging.DEBUG):
        _start(mgr, downloads_dir)
        _wait(mgr, "job1", _ended)
    text = caplog.text
    assert "abcDEF12" not in text
    assert "secret-key-999" not in text


def test_hello_lists_the_download_hosts(worker):
    assert _client(worker).hello()["downloads"] == ["pixeldrain", "mega", "buzzheavier"]


def test_worker_failure_text_reaches_the_app(tmp_path, monkeypatch):
    served = tmp_path / "served"
    served.mkdir()

    def broken(request, cancel):
        raise DownloadError("Pixeldrain rejected your API key; update it in Settings")

    config = WorkerConfig(folders=[str(served)])
    server = WorkerServer(
        ("127.0.0.1", 0),
        token=TOKEN,
        jobs=JobManager(config),
        downloads=DownloadJobs(config, probe=broken),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(
            manager_module,
            "remote_transfer",
            partial(transfer_on_worker, client=_client(server)),
        )
        mgr = DownloadManager(limiter=SpeedLimiter())
        _start(mgr, served)
        snap = _wait(mgr, "job1", _ended)
        assert snap["outcome"] == FAILED
        assert (
            snap["error"] == "Pixeldrain rejected your API key; update it in Settings"
        )
    finally:
        server.shutdown()
        server.server_close()


def test_cleanup_keeps_fresh_partial_files_when_a_worker_is_used(tmp_path, monkeypatch):
    import os

    from core.downloads import roots

    folder = tmp_path / "shared"
    folder.mkdir()
    monkeypatch.setattr(roots, "known_roots", lambda: [folder])
    fresh = folder / "resume-other-device.part"
    stale = folder / "resume-stale.part"
    fresh.write_bytes(b"x")
    stale.write_bytes(b"x")
    os.utime(stale, (1, 1))
    mgr = DownloadManager(limiter=SpeedLimiter())
    monkeypatch.setattr(manager_module, "uses_worker", lambda: True)
    monkeypatch.setattr(manager_module, "worker_serves", lambda _folder: False)
    mgr.cleanup()
    # Another device's download may write the fresh one through the worker.
    assert fresh.exists() and not stale.exists()
    monkeypatch.setattr(manager_module, "uses_worker", lambda: False)
    mgr.cleanup()
    assert not fresh.exists()


def test_cleanup_keeps_partial_files_in_a_served_folder(tmp_path, monkeypatch):
    import os

    from core.downloads import roots

    served = tmp_path / "nas"
    local = tmp_path / "local"
    served.mkdir()
    local.mkdir()
    monkeypatch.setattr(roots, "known_roots", lambda: [served, local])
    paused_elsewhere = served / "resume-paused-on-another-device.part"
    forgotten = served / "resume-forgotten.part"
    old_archive = served / "Old.zip"
    stale_here = local / "resume-stale.part"
    now = time.time()
    week_ago = now - 7 * 86400
    long_ago = now - manager_module.SERVED_PART_KEEP_SECONDS - 86400
    for path, when in (
        (paused_elsewhere, week_ago),
        (forgotten, long_ago),
        (old_archive, long_ago),
        (stale_here, week_ago),
    ):
        path.write_bytes(b"x")
        os.utime(path, (when, when))
    monkeypatch.setattr(manager_module, "uses_worker", lambda: True)
    monkeypatch.setattr(
        manager_module, "worker_serves", lambda folder: folder == str(served)
    )
    DownloadManager(limiter=SpeedLimiter()).cleanup(now=now)
    # Any device's paused download may own a partial file in a served folder.
    assert paused_elsewhere.exists()
    assert not forgotten.exists()
    assert not old_archive.exists()
    assert not stale_here.exists()


def test_worker_serves_uses_the_folders_remembered_at_the_last_contact(
    tmp_path, monkeypatch
):
    settings: dict[str, str] = {}
    monkeypatch.setattr(database, "get_setting", lambda key: settings.get(key))
    monkeypatch.setattr(
        database, "update_setting", lambda key, value: settings.__setitem__(key, value)
    )
    served = str(tmp_path / "nas")
    # Never reached: nothing is known to be safe.
    assert remote_client.worker_serves(str(tmp_path / "local"))
    remote_client.remember_folders({"served_folders": [served], "inbox": []})
    assert remote_client.worker_serves(served)
    assert not remote_client.worker_serves(str(tmp_path / "local"))


def test_unreachable_worker_does_not_hold_up_other_folders(tmp_path, downloads_dir):
    dead = WorkerClient("http://127.0.0.1:9", TOKEN, timeout=1)
    elsewhere = tmp_path / "laptop-downloads"
    elsewhere.mkdir()

    def request(directory):
        return manager_module.RemoteDownload(
            job_id="job1",
            host="pixeldrain",
            url=URL,
            share_url="",
            user_agent="",
            directory=directory,
            cancel=threading.Event(),
            pause=threading.Event(),
            interrupt=threading.Event(),
            rate=lambda: 0.0,
            progress=lambda _a, _b: None,
            stage=lambda _s: None,
            part=lambda _p: None,
        )

    remote_client.remember_folders(
        {"served_folders": [], "inbox": [str(downloads_dir)]}
    )
    assert transfer_on_worker(request(elsewhere), client=dead) is None
    with pytest.raises(DownloadError, match="could not be reached"):
        _ = transfer_on_worker(request(downloads_dir), client=dead)


def test_a_start_while_the_same_download_starts_is_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_downloads, "REPLACE_WAIT_SECONDS", 1.0)
    host = _Host(_payload())
    host.hold_at = 2 * 16384
    jobs, served = _jobs(tmp_path, probe=host.probe)
    first = jobs.start(_body(served))
    deadline = time.monotonic() + 5
    while first.bytes < 2 * 16384 and time.monotonic() < deadline:
        time.sleep(0.01)
    outcomes: list[str] = []

    def replace():
        try:
            _ = jobs.start(_body(served))
            outcomes.append("started")
        except JobError as exc:
            outcomes.append(exc.code)

    second = threading.Thread(target=replace)
    second.start()
    deadline = time.monotonic() + 5
    while "job1" not in jobs._starting and time.monotonic() < deadline:
        time.sleep(0.01)
    with pytest.raises(JobError) as caught:
        _ = jobs.start(_body(served))
    assert caught.value.code == "busy"
    second.join(5)
    host.release.set()
    assert first.thread is not None
    first.thread.join(5)
    # The held run could not stop in time: the replacement says busy too,
    # and only one run ever wrote the file.
    assert outcomes == ["busy"]
    assert "job1" not in jobs._starting


def test_download_reports_the_folder_as_the_app_named_it(tmp_path):
    jobs, served = _jobs(tmp_path)
    (served / "real").mkdir()
    (served / "named").symlink_to(served / "real")
    job = jobs.start(_body(served / "named"))
    assert job.thread is not None
    job.thread.join(5)
    status = jobs.status("job1")
    assert status["state"] == "done"
    assert status["archive_path"] == str(served / "named" / "Game.zip")
    assert (served / "real" / "Game.zip").is_file()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Downloads the remote worker owns, from the app's queue to the install."""

import io
import json
import logging
import os
import stat
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import core.database as database
from core import source_choices
from core.archive_install import ArchiveInstallError
from core.downloads import roots, torrents
from core.downloads.manager import DownloadManager
from core.downloads import credentials
from core.downloads.nas import NasWorker
from core.downloads.workers import HostContext, TorrentContext
from core.downloads.queue import (
    ATTENTION,
    NAS_KIND,
    PAUSED,
    READY,
    RUNNING,
    DownloadQueue,
    QueueError,
)
from core.downloads.transfer import DownloadError, FileInfo
from core.remote import settings as remote_settings
from core.remote.connection import WorkerClient
from core.remote.installs import install_archive_remote
from core.remote.protocol import WorkerError
from worker.common import JobError, WorkerConfig
from core.downloads.roots import WORKER_RECORDS as RECORDS
from worker.downloads import Download, Downloads
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "t" * 40
URL = "https://pixeldrain.com/u/abcDEF12"
THREAD = "https://f95zone.to/threads/some-game.12345/"


def _zip(size=400_000, name="Some Game/game.sh"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(name, "#!/bin/sh\n")
        zf.writestr("Some Game/data.bin", bytes(range(256)) * (size // 256))
    return buffer.getvalue()


class FakeHost:
    """A file host that serves from any offset and can stall at `hold_at`."""

    def __init__(self):
        self.payload = _zip()
        self.hold_at = None
        self.release = threading.Event()
        self.offsets = []
        self.jobs = []
        self.accounts = []
        self.error = None

    def probe(self, job, cancel):
        del cancel
        self.jobs.append(job)
        self.accounts.append(job.pixeldrain_api_key)
        if self.error is not None:
            raise self.error
        host = self

        def stream(offset):
            host.offsets.append(offset)

            class Stream(io.RawIOBase):
                pos = offset

                def read(self, size=-1):
                    if host.hold_at is not None and self.pos >= host.hold_at:
                        host.release.wait(5)
                    chunk = host.payload[self.pos : self.pos + min(size, 16384)]
                    self.pos += len(chunk)
                    return chunk

            return Stream()

        return FileInfo(
            name="Some Game v1.zip",
            size=len(self.payload),
            stream_factory=lambda: stream(0),
            resume_factory=stream,
            resume_key="pixeldrain:abcDEF12",
        )


class Nas:
    """A worker that can be stopped and started again on the same folders."""

    def __init__(self, tmp_path, monkeypatch):
        self.lib, self.temp = tmp_path / "lib", tmp_path / "temp"
        self.lib.mkdir()
        self.temp.mkdir()
        self.host = FakeHost()
        self.engine = None
        self.server = None
        self._patch = monkeypatch
        self.address = ("127.0.0.1", 0)

    @property
    def folder(self):
        return self.temp / "wLib downloads"

    def start(self, *, engine=None, **options):
        config = WorkerConfig(
            folders=[str(self.lib)], inbox=[str(self.temp)], downloads=str(self.temp)
        )
        self.engine = engine
        self.downloads = Downloads(
            config, torrents=engine, probe=self.host.probe, **options
        )
        self.server = WorkerServer(
            self.address, token=TOKEN, jobs=JobManager(config, downloads=self.downloads)
        )
        self.address = self.server.server_address[:2]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.downloads.shutdown()
            self.server = None

    def client(self):
        host, port = self.address
        return WorkerClient(f"http://{host}:{port}", TOKEN, timeout=5)

    def all(self):
        return self.client().downloads()["downloads"]


@pytest.fixture
def nas(tmp_path, monkeypatch):
    database.init_db()
    nas = Nas(tmp_path, monkeypatch).start()
    yield nas
    nas.host.release.set()
    nas.stop()


class Device:
    """The app's queue on one device, ticked by hand."""

    def __init__(self, nas, game_id=1):
        self.nas = NasWorker(
            DownloadManager(),
            nas.client,
            links_for=lambda _id: {"f95_url": THREAD, "lc_url": ""},
            game_for=lambda game: game_id if game.get("f95_url") == THREAD else None,
            run_thread=False,
        )
        self.queue = DownloadQueue([self.nas], run_thread=False)
        self.queue.load()

    def add(self, replaces=None, allow_network_once=False, **source):
        return self.queue.add(
            NAS_KIND,
            1,
            "Some Game",
            "1.0",
            {"engine": "host", "host": "pixeldrain", **source},
            HostContext(resolve=lambda *_: {"ok": True, "url": URL}),
            replaces=replaces,
            allow_network_once=allow_network_once,
        )

    def sync(self):
        self.nas.read_list()
        self.queue.refresh()
        self.queue.tick()

    def until(self, check, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.sync()
            if check():
                return True
            time.sleep(0.03)
        raise AssertionError([(j.state, j.error_text, j.details) for j in self.rows()])

    def rows(self):
        return self.queue.jobs()


def test_the_worker_downloads_and_the_row_follows(nas):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    archive = nas.folder / "Some Game v1.zip"
    assert archive.read_bytes() == nas.host.payload
    assert job.details["archive_path"] == str(archive)
    payload = device.queue.status()["jobs"][0]
    assert payload["on_nas"] is True and payload["kind"] == "host"


def test_a_closed_app_does_not_stop_the_download(nas):
    nas.host.hold_at = 100_000
    first = Device(nas)
    job = first.add()
    first.until(lambda: job.state == RUNNING and job.bytes_done >= 100_000)
    del first  # The laptop sleeps; nobody asks the worker any more.
    nas.host.release.set()
    end = time.monotonic() + 10
    while not (nas.folder / "Some Game v1.zip").exists():
        assert time.monotonic() < end
        time.sleep(0.05)
    again = Device(nas)
    again.until(lambda: again.rows() and again.rows()[0].state == READY)
    assert again.rows()[0].id == job.id


def test_a_worker_restart_continues_the_partial_file(nas):
    nas.host.hold_at = 150_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.bytes_done >= 150_000)
    threading.Timer(2, nas.host.release.set).start()
    nas.stop()
    nas.host.hold_at = None
    assert list(nas.folder.glob("*.part"))
    nas.start()
    device.until(lambda: job.state == READY)
    assert nas.host.offsets[-1] >= 150_000
    assert (nas.folder / "Some Game v1.zip").read_bytes() == nas.host.payload


def test_pause_and_resume(nas):
    nas.host.hold_at = 100_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.bytes_done >= 100_000)
    assert device.queue.pause(job.id)
    assert job.state == PAUSED
    device.until(lambda: nas.all()[0]["state"] == "paused")
    nas.host.release.set()
    nas.host.hold_at = None
    assert device.queue.resume(job.id)
    device.until(lambda: job.state == READY)
    assert nas.host.offsets[-1] >= 100_000


def test_a_second_device_sees_and_removes_it(nas, tmp_path, monkeypatch):
    laptop = Device(nas)
    job = laptop.add(label="Win/Linux")
    laptop.until(lambda: job.state == READY)
    monkeypatch.setattr(database, "list_download_jobs", lambda: [])
    other = Device(nas, game_id=77)
    other.until(lambda: len(other.rows()) == 1 and other.rows()[0].state == READY)
    row = other.rows()[0]
    assert (row.game_id, row.title, row.source["label"]) == (
        77,
        "Some Game",
        "Win/Linux",
    )
    # Only the device that started it opens its install dialog.
    assert other.queue.status()["jobs"][0]["source"]["adopted"] is True
    assert "adopted" not in laptop.queue.status()["jobs"][0]["source"]
    assert other.queue.remove(row.id)
    other.until(lambda: not nas.all())
    assert not list(nas.folder.glob("*.zip"))
    laptop.until(lambda: not laptop.rows())
    assert not other.rows()  # It does not come back from an older list.


def test_a_game_removed_here_keeps_the_other_devices_download(nas):
    laptop, other = Device(nas), Device(nas, game_id=77)
    job = laptop.add()
    laptop.until(lambda: job.state == READY)
    other.until(lambda: len(other.rows()) == 1)
    other.queue.forget_game(77)
    assert other.rows() == [] and len(nas.all()) == 1
    laptop.queue.forget_game(1)  # Its own goes with the game.
    laptop.until(lambda: not nas.all())


def test_a_failed_row_stays_failed_while_the_nas_is_away(nas):
    nas.host.error = DownloadError("the file is invalid")
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == ATTENTION)
    text = job.error_text
    nas.stop()
    device.nas._items.clear()  # As after a start of wLib.
    device.nas._listed_at = 0.0
    device.sync()
    assert (job.state, job.error_text) == (ATTENTION, text)


def test_a_torrent_that_never_started_is_kept_as_failed(tmp_path):
    engine = SimpleNamespace(
        load=lambda: None,
        cleanup=lambda: None,
        set_download_limit=lambda _kib: None,
        status=lambda: [],
        status_for=lambda _id: None,
        shutdown=lambda: None,
    )
    folder = tmp_path / "wLib downloads"
    (folder / RECORDS).mkdir(parents=True)
    record = {"id": "t1", "engine": "torrent", "game": {"title": "Some Game"}}
    (folder / RECORDS / "t1.json").write_text(json.dumps(record))
    downloads = Downloads(WorkerConfig([], downloads=str(tmp_path)), torrents=engine)
    downloads.tick()
    downloads.tick()
    (row,) = downloads.listing()["downloads"]
    assert (row["state"], row["can_continue"]) == ("failed", False)
    assert "Try again" in row["error"]


def test_a_game_this_device_does_not_have_is_not_shown(nas):
    laptop = Device(nas)
    job = laptop.add()
    laptop.until(lambda: job.state == READY)
    stranger = Device(nas, game_id=None)
    for row in stranger.rows():
        stranger.queue._jobs.pop(row.id)
    stranger.nas._known.clear()
    stranger.sync()
    assert stranger.rows() == []


def test_a_cleaned_folder_takes_the_rows_with_it(nas):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    import shutil

    shutil.rmtree(nas.folder)  # A nightly job empties the downloads folder.
    device.until(lambda: not device.rows())
    assert nas.all() == []
    again = device.add()  # ... and the next download makes it again.
    device.until(lambda: again.state == READY)


def test_a_row_stays_while_the_worker_does_not_answer(nas):
    nas.host.hold_at = 100_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == RUNNING)
    nas.server.shutdown()
    nas.server.server_close()
    device.sync()
    assert device.rows() == [job] and job.state == RUNNING
    assert "does not answer" in str(job.details["hint"])


def test_a_row_says_why_the_nas_refuses(nas, monkeypatch):
    nas.host.hold_at = 100_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == RUNNING)
    refusal = "The downloads folder is not available on the NAS."
    monkeypatch.setattr(
        nas.downloads,
        "listing",
        lambda: (_ for _ in ()).throw(JobError(refusal, "unavailable", 503)),
    )
    device.sync()
    assert job.details["hint"] == refusal


def test_failures_reach_the_row_and_retry_hands_it_over_again(nas):
    nas.host.error = DownloadError("link expired or removed")
    device = Device(nas)
    asked = []
    device.nas._relink = lambda job, user: (
        asked.append(user) or (lambda *_: {"ok": True, "url": URL})
    )
    job = device.add()
    device.until(lambda: job.state == ATTENTION)
    assert job.error_code == "removed"
    nas.host.error = None
    assert device.queue.retry(job.id)
    device.until(lambda: job.state == READY)
    assert asked == [True]


def test_an_expired_link_gets_a_new_one_and_keeps_the_partial_file(nas):
    nas.host.hold_at = 150_000
    device = Device(nas)
    linked = []

    def relink(job, user):
        linked.append(user)
        if len(linked) == 1:  # The first hand-over again fails here.
            raise DownloadError("the NAS did not answer")
        return lambda *_: {"ok": True, "url": URL}

    device.nas._relink = relink
    job = device.add(f95_handoff=True)
    device.until(lambda: job.bytes_done >= 150_000)
    assert device.queue.pause(job.id)
    device.until(lambda: nas.all()[0]["state"] == "paused")
    nas.host.release.set()
    nas.host.hold_at = None
    nas.host.error = DownloadError("link expired or removed")
    assert device.queue.resume(job.id)
    device.until(lambda: job.state == ATTENTION)
    # "removed" would offer no way to go on.
    assert job.error_code == "needs_browser"
    nas.host.error = None
    assert device.queue.retry(job.id)
    device.until(lambda: job.state == ATTENTION)
    assert device.queue.retry(job.id)
    device.until(lambda: job.state == READY)
    assert linked == [True, True]
    assert nas.host.offsets[-1] >= 100_000


def test_retry_sends_the_account_the_user_added(nas):
    nas.host.error = DownloadError("transfer quota or rate limit reached")
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == ATTENTION)
    assert job.error_code == "quota"
    credentials.put({credentials.PIXELDRAIN_API_KEY: "new-key"})
    nas.host.error = None
    assert device.queue.retry(job.id)
    device.until(lambda: job.state == READY)
    assert nas.host.accounts == ["", "new-key"]


def test_a_row_whose_hand_over_got_no_answer_follows_the_worker(nas, monkeypatch):
    real = WorkerClient.submit_download

    def lost(self, body):
        _ = real(self, body)
        raise WorkerError("timed out", "unreachable")

    monkeypatch.setattr(WorkerClient, "submit_download", lost)
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)


def test_a_forgotten_partial_file_is_deleted_at_the_next_start(nas):
    nas.stop()
    nas.folder.mkdir(exist_ok=True)
    (nas.folder / RECORDS).mkdir(exist_ok=True)
    old, new = nas.folder / "resume-1.part", nas.folder / "resume-2.part"
    killed = nas.folder / f"{'a' * 32}.part"  # A host that cannot resume.
    for part in (old, new, killed):
        part.write_bytes(b"x")
    os.utime(old, (1, 1))
    os.utime(killed, (1, 1))
    _ = nas.start()
    assert nas.all() == []
    assert new.exists() and not old.exists() and not killed.exists()


def test_the_same_mirror_again_continues_the_partial_file(nas):
    nas.host.hold_at = 150_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.bytes_done >= 150_000)
    assert device.queue.pause(job.id)
    device.until(lambda: nas.all()[0]["state"] == "paused")
    nas.host.release.set()
    nas.host.hold_at = None
    again = device.add(replaces=job.id)
    device.until(lambda: again.state == READY)
    assert again.id != job.id and nas.host.offsets[-1] >= 100_000


def test_a_removed_download_leaves_an_archive_that_is_being_installed(nas):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    archive = nas.folder / "Some Game v1.zip"
    nas.downloads.install_started(str(archive))
    _ = nas.client().download_action(job.id, "remove")
    assert nas.all() == [] and archive.exists()


def test_a_download_installed_by_this_device_does_not_come_back(nas):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    archive = str(job.details["archive_path"])
    (done,) = device.queue.installed(archive)
    device.nas.installed(done)
    device.until(lambda: not nas.all())
    assert os.path.exists(archive)
    # The worker's own install took it off its list already.
    assert nas.client().download_action(done, "installed")["state"] == "removed"


def test_no_part_of_an_archive_goes_while_it_is_installed(nas):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    second = nas.folder / "Some Game v1.zip"
    nas.downloads.install_started(str(nas.folder / "first"), [str(second)])
    _ = nas.client().download_action(job.id, "remove")
    assert second.exists()
    nas.downloads.install_ended(str(nas.folder / "first"), installed=False)
    assert not nas.downloads._open


def test_a_finished_download_whose_archive_is_gone_is_forgotten(nas):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    (nas.folder / "Some Game v1.zip").unlink()
    nas.downloads.tick()
    assert nas.all() == []


def test_nas_rows_use_no_slot_and_ignore_the_game_hold(nas):
    device = Device(nas)
    device.queue._running_games = lambda: [1]
    device.queue._pause_while_playing = True
    job = device.add()
    device.until(lambda: job.state == READY)
    assert device.queue.status()["queue"]["active"] == 0


def test_the_worker_retries_a_network_error_itself(tmp_path, monkeypatch):
    database.init_db()
    now = [1000.0]
    nas = Nas(tmp_path, monkeypatch).start(clock=lambda: now[0])
    try:
        nas.host.error = DownloadError("network error")
        _ = nas.client().submit_download(_body())
        for _ in range(100):
            if nas.all()[0]["error"]:
                break
            time.sleep(0.02)
        assert nas.all()[0]["state"] == "queued"
        nas.host.error = None
        now[0] += 31
        for _ in range(200):
            if nas.all()[0]["state"] == "done":
                break
            time.sleep(0.02)
        assert nas.all()[0]["state"] == "done"
    finally:
        nas.stop()


def _body(**change):
    return {
        "id": "job-1",
        "engine": "host",
        "host": "pixeldrain",
        "url": URL,
        "game": {"title": "Some Game", "f95_url": THREAD},
        **change,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"id": "../x"},
        {"id": ""},
        {"engine": "other"},
        {"host": "gofile"},
        {"url": "https://example.com/u/abc"},
        {"url": "http://127.0.0.1:8080/u/abc"},
        {"host": "mega"},
        {"host": "buzzheavier", "url": "https://buzzheavier.com/f/abc"},
        {"game": "text"},
        {"engine": "torrent", "torrent": "bm90IGEgdG9ycmVudA=="},
    ],
)
def test_the_worker_refuses_bad_requests(nas, change):
    with pytest.raises(WorkerError):
        _ = nas.client().submit_download(_body(**change))
    assert nas.all() == []


def test_a_changed_record_cannot_point_outside_the_folder(nas, tmp_path):
    outside = tmp_path / "keep.zip"
    outside.write_bytes(b"x")
    nas.stop()
    records = nas.folder / RECORDS
    records.mkdir(parents=True)
    (nas.folder / "keep.zip").write_bytes(b"x")
    (records / "job-1.json").write_text(
        json.dumps(
            {
                "id": "job-1",
                "engine": "host",
                "host": "pixeldrain",
                "state": "done",
                "archive": "../../keep.zip",
            }
        )
    )
    nas.start()
    assert nas.all()[0]["archive_path"] == str(nas.folder / "keep.zip")
    _ = nas.client().download_action("job-1", "remove")
    assert outside.exists()


def test_records_are_private_and_logs_hold_no_link_or_account(nas, caplog):
    caplog.set_level(logging.DEBUG)
    _ = nas.client().submit_download(_body(pixeldrain_api_key="very-secret"))
    record = nas.folder / RECORDS / "job-1.json"
    if os.name != "nt":  # Windows has no POSIX file modes
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert "very-secret" not in record.read_text()
    for _ in range(100):
        if nas.all()[0]["state"] == "done":
            break
        time.sleep(0.02)
    assert "abcDEF12" not in record.read_text()  # Finished: no link is kept.
    assert "abcDEF12" not in caplog.text and "very-secret" not in caplog.text


def test_no_downloads_folder_means_no_offer(tmp_path):
    (tmp_path / "lib").mkdir()
    config = WorkerConfig(folders=[str(tmp_path / "lib")])
    downloads = Downloads(config)
    assert downloads.offer() == {"folder": "", "hosts": [], "torrents": False}
    with pytest.raises(JobError):
        _ = downloads.submit(_body())


def test_a_missing_mount_is_not_filled(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    config = WorkerConfig(
        folders=[], inbox=[str(temp)], mounts=[str(temp)], downloads=str(temp)
    )
    with pytest.raises(JobError):
        _ = Downloads(config).submit(_body())
    assert list(temp.iterdir()) == []


# --- where a download runs -------------------------------------------------


@pytest.mark.parametrize(
    ("wanted", "default", "expected"),
    [
        (True, "false", True),
        (False, "true", False),
        (None, "true", True),
        (None, "false", False),
    ],
)
def test_the_user_chooses_where_a_download_runs(nas, wanted, default, expected):
    host, port = nas.address
    database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: f"http://{host}:{port}",
            remote_settings.SETTING_TOKEN: TOKEN,
            remote_settings.SETTING_DOWNLOADS: default,
        }
    )
    assert remote_settings.download_choice()["hosts"]
    assert remote_settings.runs_on_worker(wanted, "pixeldrain") is expected
    # A host the worker cannot do stays here, unless the NAS was asked for.
    if wanted is True:
        with pytest.raises(WorkerError):
            _ = remote_settings.runs_on_worker(True, "dlsite")
    else:
        assert remote_settings.runs_on_worker(wanted, "dlsite") is False


def test_a_game_on_this_device_is_downloaded_here_by_default(nas, tmp_path):
    """The NAS cannot install it, and its download may not be readable here."""
    host, port = nas.address
    (here := tmp_path / "Local").mkdir()
    database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: f"http://{host}:{port}",
            remote_settings.SETTING_TOKEN: TOKEN,
            remote_settings.SETTING_DOWNLOADS: "true",
            "library_folder": str(nas.lib),
        }
    )
    ids = [
        database.add_game(title=folder.name, exe_path=str(folder / "G" / "game.sh"))
        for folder in (nas.lib, here)
    ]
    assert remote_settings.download_choice()["default"] is True
    for game_id, there in zip(ids, (True, False), strict=True):
        assert remote_settings.download_choice(game_id)["default"] is there
        for wanted, expected in ((None, there), (True, True)):
            assert (
                remote_settings.runs_on_worker(wanted, "pixeldrain", game_id=game_id)
                is expected
            )
    # One that is on the NAS all the same says why it cannot be installed.
    client = remote_settings.configured_client()
    assert client is not None
    with pytest.raises(ArchiveInstallError, match="only on the NAS"):
        _ = install_archive_remote(
            client,
            str(nas.folder / "unseen.zip"),
            library_folder=str(here),
            pattern="{title}",
            title="Some Game",
        )


# --- RPDL torrents, with the real engine ------------------------------------

lt = pytest.importorskip("libtorrent")


def _torrent(folder: Path, port: int) -> bytes:
    """A private torrent of `folder` whose tracker is a local one."""
    storage = lt.file_storage()
    lt.add_files(storage, str(folder))
    made = lt.create_torrent(storage)
    made.set_priv(True)
    # libtorrent asks a local tracker only at plain /announce.
    made.add_tracker(f"http://127.0.0.1:{port}/announce", 0)
    made.add_tracker("http://tracker.invalid/passkey-123/announce", 1)
    lt.set_piece_hashes(made, str(folder.parent))
    return lt.bencode(made.generate())


class Swarm:
    """A seeder and a tiny tracker that always names it."""

    def __init__(self, folder: Path):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.session = lt.session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "allow_multiple_connections_per_ip": True,
            }
        )
        swarm = self

        class Tracker(BaseHTTPRequestHandler):
            def do_GET(self):
                port = swarm.session.listen_port()
                peers = bytes([127, 0, 0, 1]) + port.to_bytes(2, "big")
                body = lt.bencode({b"interval": 2, b"min interval": 1, b"peers": peers})
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.tracker = ThreadingHTTPServer(("127.0.0.1", 0), Tracker)
        threading.Thread(target=self.tracker.serve_forever, daemon=True).start()
        self.data = _torrent(folder, self.tracker.server_address[1])
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(self.data)
        params.save_path = str(folder.parent)
        self.session.add_torrent(params)

    def close(self):
        self.session.pause()
        self.tracker.shutdown()


def _engine():
    repo = str(Path(__file__).resolve().parent.parent)
    return torrents.TorrentSupervisor(
        lambda: (
            [sys.executable, "-m", "worker", "--torrent-helper"],
            {**os.environ, "PYTHONPATH": repo},
        ),
        options=lambda: {"download_kib": 0, "upload_kib": 0},
    )


@pytest.fixture
def torrent_nas(tmp_path, monkeypatch):
    # These run a real swarm over loopback, which finds no peers now and
    # then on Windows runners; the worker's torrent engine runs on Linux only.
    if sys.platform == "win32":
        pytest.skip("the worker runs on Linux only")
    database.init_db()
    nas = Nas(tmp_path, monkeypatch)

    def start():
        engine = _engine()
        nas.start(engine=engine)
        monkeypatch.setattr(roots, "fixed_roots", nas.downloads.roots)
        monkeypatch.setattr(torrents, "supervisor", engine)

    nas.start_engine = start
    start()
    yield nas
    nas.stop()


def _game_folder(tmp_path, *, archive: bool):
    folder = tmp_path / "seed" / "Some Game v1"
    folder.mkdir(parents=True)
    if archive:
        (folder / "Some Game v1.zip").write_bytes(_zip())
    else:
        (folder / "game.sh").write_text("#!/bin/sh\n")
        (folder / "data.bin").write_bytes(os.urandom(300_000))
    return folder


def _add_torrent(device, swarm):
    return device.queue.add(
        NAS_KIND,
        1,
        "Some Game",
        "1.0",
        {"engine": "torrent", "rpdl_id": 5},
        TorrentContext(fetch=lambda: swarm.data),
    )


@pytest.mark.parametrize("archive", [True, False])
def test_an_rpdl_torrent_downloads_and_installs_on_the_worker(
    torrent_nas, tmp_path, archive
):
    nas = torrent_nas
    database.update_settings({"torrent_seed_mode": "never"})
    swarm = Swarm(_game_folder(tmp_path, archive=archive))
    try:
        device = Device(nas)
        job = _add_torrent(device, swarm)
        device.until(lambda: job.state == READY, 40)
        path = str(job.details["archive_path"] or job.details["folder_path"])
        assert path.startswith(str(nas.folder / "torrents"))
        assert bool(job.details["archive_path"]) is archive
        seen = nas.client().inspect_archive(path, str(nas.lib))
        assert seen["source_kind"] == ("archive" if archive else "folder")
        assert seen["torrent_source"] is True
        result = install_archive_remote(
            nas.client(),
            path,
            library_folder=str(nas.lib),
            pattern="{title}/{version}",
            title="Some Game",
            version="1.0",
            source_kind=str(seen["source_kind"]),
            delete_archive=True,
            sleep=lambda _s: time.sleep(0.02),
        )
        assert Path(str(result["exe_path"])).is_file()
        assert str(result["exe_path"]).startswith(str(nas.lib))
        # Installed and not seeding: the torrent and its row are gone.
        device.until(lambda: not device.rows() and not nas.all())
        assert list((nas.folder / "torrents").iterdir()) == []
    finally:
        swarm.close()


def test_a_seeding_torrent_survives_a_restart_and_its_install(torrent_nas, tmp_path):
    nas = torrent_nas
    database.update_settings({"torrent_seed_mode": "always", "torrent_seed_ratio": "5"})
    swarm = Swarm(_game_folder(tmp_path, archive=False))
    try:
        device = Device(nas)
        job = _add_torrent(device, swarm)
        device.until(lambda: job.state == READY, 40)
        nas.stop()
        nas.start_engine()
        device.until(lambda: nas.all() and nas.all()[0]["seed_state"] == "seeding")
        assert nas.all()[0]["ratio_target"] == 5
        path = str(job.details["folder_path"])
        _ = install_archive_remote(
            nas.client(),
            path,
            library_folder=str(nas.lib),
            pattern="{title}",
            title="Some Game",
            source_kind="folder",
            sleep=lambda _s: time.sleep(0.02),
        )
        assert (Path(path) / "data.bin").is_file()  # Copied: still shared.
        device.nas.read_list()
        assert [item["title"] for item in device.nas.seeding()] == ["Some Game"]
        assert device.nas.stop_seeding(job.id)
        device.until(lambda: not nas.all())
        assert not Path(path).exists()
    finally:
        swarm.close()


def test_a_torrent_without_its_record_stops(torrent_nas, tmp_path):
    nas = torrent_nas
    database.update_settings({"torrent_seed_mode": "always"})
    swarm = Swarm(_game_folder(tmp_path, archive=False))
    try:
        device = Device(nas)
        job = _add_torrent(device, swarm)
        device.until(lambda: job.state == READY, 40)
        nas.stop()
        (nas.folder / RECORDS / f"{job.id}.json").unlink()
        nas.start_engine()
        assert nas.all() == []
        status = nas.downloads.torrents.status_for(job.id)
        assert status is None or status["seed_state"] != "seeding"
    finally:
        swarm.close()


def test_torrent_files_are_private_and_the_passkey_stays_out_of_logs(
    torrent_nas, tmp_path, caplog
):
    nas = torrent_nas
    caplog.set_level(logging.DEBUG)
    swarm = Swarm(_game_folder(tmp_path, archive=True))
    try:
        device = Device(nas)
        job = _add_torrent(device, swarm)
        device.until(lambda: job.state == READY, 40)
        meta = next((nas.folder / "torrents").glob("*/meta.torrent"))
        if os.name != "nt":  # Windows has no POSIX file modes
            assert stat.S_IMODE(meta.stat().st_mode) == 0o600
        assert b"passkey-123" in meta.read_bytes()
        assert "passkey-123" not in caplog.text
        assert "passkey-123" not in json.dumps(nas.all())
    finally:
        swarm.close()


def test_without_a_worker_nothing_asks_for_its_downloads():
    asked: list[str] = []

    def none_set_up() -> None:
        asked.append("settings")

    nas = NasWorker(cast(DownloadManager, object()), none_set_up)
    assert nas.unclaimed(set()) == []
    assert asked == ["settings"]
    assert nas._thread is None  # pyright: ignore[reportPrivateUsage]


def test_a_download_another_device_adds_later_is_shown(nas):
    device = Device(nas)
    device.sync()
    assert device.rows() == []
    asked = []
    device.nas._want_list = lambda: asked.append(1)
    _ = device.nas.unclaimed(set())
    assert asked  # Also with an empty list: the reader stops when nobody looks.


def test_a_row_removed_while_it_is_handed_over_does_not_stay_there(nas, monkeypatch):
    device = Device(nas)
    entered, go = threading.Event(), threading.Event()
    real = WorkerClient.submit_download

    def slow(self, body):
        entered.set()
        assert go.wait(5)
        return real(self, body)

    monkeypatch.setattr(WorkerClient, "submit_download", slow)
    job = device.add()
    device.until(entered.is_set)
    assert device.queue.remove(job.id)
    go.set()
    end = time.monotonic() + 10
    while nas.all() or not nas.host.jobs:
        assert time.monotonic() < end
        time.sleep(0.02)
    assert device.rows() == []


def test_a_row_read_before_its_hand_over_stays(nas, monkeypatch):
    """Another thread reads the rows while "Choose another" removes the old one."""
    device = Device(nas)
    nas.host.error = DownloadError("HTTP 500")
    old = device.add()
    device.until(lambda: old.state == ATTENTION)
    nas.host.error = None
    remove = device.queue._remove_data

    def while_read(job, *args, **kwargs):
        device.sync()
        return remove(job, *args, **kwargs)

    monkeypatch.setattr(device.queue, "_remove_data", while_read)
    job = device.add(replaces=old.id)
    device.until(lambda: job.state == READY)
    assert device.rows() == [job]


def test_a_row_removed_while_its_hand_over_loses_the_answer(nas, monkeypatch):
    device = Device(nas)
    entered, go = threading.Event(), threading.Event()
    real = WorkerClient.submit_download

    def lost(self, body):
        _ = real(self, body)
        entered.set()
        assert go.wait(5)
        raise WorkerError("timed out", "unreachable")

    monkeypatch.setattr(WorkerClient, "submit_download", lost)
    job = device.add()
    device.until(entered.is_set)
    assert device.queue.remove(job.id)
    go.set()
    end = time.monotonic() + 10
    while nas.all():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_retry_after_a_failed_hand_over_of_a_sent_row_goes_on(nas):
    nas.host.hold_at = 100_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.bytes_done >= 100_000)
    assert device.queue.pause(job.id)
    device.until(lambda: nas.all()[0]["state"] == "paused")
    device.nas._sending[job.id] = "The NAS did not answer."
    device.until(lambda: job.state == ATTENTION)
    nas.host.hold_at = None
    nas.host.release.set()
    assert device.queue.retry(job.id)
    device.until(lambda: job.state == READY)


def test_removing_a_download_while_its_link_is_read_leaves_nothing(nas):
    entered, go = threading.Event(), threading.Event()
    probe = nas.host.probe

    def slow(job, cancel):
        entered.set()
        assert go.wait(5)
        return probe(job, cancel)

    nas.downloads._probe = slow
    _ = nas.client().submit_download(_body())
    assert entered.wait(5)
    _ = nas.client().download_action(nas.all()[0]["id"], "remove")
    go.set()
    time.sleep(0.3)
    assert nas.all() == []
    assert [p.name for p in nas.folder.iterdir() if not p.name.startswith(".")] == []
    assert list((nas.folder / RECORDS).glob("*.json")) == []


def test_a_worker_whose_downloads_folder_is_away_keeps_the_rows(nas):
    """After a restart with a share not mounted yet, the list is not empty but
    unknown: an empty one would drop every row of the open apps."""
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    nas.stop()
    away = nas.temp.with_name("away")
    nas.temp.rename(away)
    nas.start()
    device.sync()
    assert device.rows() == [job]
    away.rename(nas.temp)
    device.until(lambda: job.state == READY and not device.nas._error)


def test_a_removal_the_worker_did_not_hear_brings_the_row_back(nas, monkeypatch):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    act = WorkerClient.download_action

    def away(*_args):
        raise WorkerError("away", "worker_unreachable")

    monkeypatch.setattr(WorkerClient, "download_action", away)
    assert device.queue.remove(job.id)
    device.until(device.rows)
    monkeypatch.setattr(WorkerClient, "download_action", act)
    assert device.queue.remove(device.rows()[0].id)
    device.until(lambda: not nas.all() and not device.rows())


def test_a_device_leaves_a_workers_downloads_folder_alone(nas, tmp_path):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    assert not roots.is_available(nas.folder)
    error = roots.validate_folder_for_save(str(nas.temp), [])[2]
    assert "remote worker" in error
    assert nas.client().inspect_archive(str(job.details["archive_path"]), "")[
        "downloaded"
    ]


def test_a_torrent_that_never_arrived_is_sent_again(nas, monkeypatch):
    device = Device(nas)
    fetched = []
    monkeypatch.setattr(device.nas, "prepare", lambda job, _: fetched.append(job.id))
    monkeypatch.setattr(
        device.nas, "_act", lambda job_id, action, **_: fetched.append(action)
    )
    job = device.add(engine="torrent")
    fetched.clear()
    for can_continue in (False, True):
        device.nas._items[job.id] = {
            "engine": "torrent",
            "state": "failed",
            "can_continue": can_continue,
        }
        device.nas.start(job)
    assert fetched == [job.id, "resume"]


def test_a_torrent_installed_by_this_device_is_done_on_the_nas(torrent_nas, tmp_path):
    nas = torrent_nas
    database.update_settings({"torrent_seed_mode": "never"})
    swarm = Swarm(_game_folder(tmp_path, archive=False))
    try:
        device = Device(nas)
        job = _add_torrent(device, swarm)
        device.until(lambda: job.state == READY, 40)
        (done,) = device.queue.installed(str(job.details["folder_path"]))
        device.nas.installed(done)
        device.until(lambda: not nas.all())
    finally:
        swarm.close()


@pytest.mark.parametrize("mark", ["installed", "queue_removed"])
def test_a_torrent_that_only_seeds_leaves_the_lists(nas, mark, monkeypatch):
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == READY)
    item = {**nas.all()[0], mark: True, "seed_state": "seeding"}
    listed = {"downloads": [item, {**item, "id": "other"}]}
    monkeypatch.setattr(WorkerClient, "downloads", lambda _self: listed)
    device.until(lambda: not device.rows())


def test_a_removed_torrent_nobody_answered_for_goes_with_its_files(
    torrent_nas, tmp_path
):
    """Its game was removed while "Seed it?" was still open."""
    nas = torrent_nas
    database.update_settings({"torrent_seed_mode": "ask"})
    swarm = Swarm(_game_folder(tmp_path, archive=False))
    try:
        device = Device(nas)
        job = _add_torrent(device, swarm)
        device.until(lambda: job.state == READY, 40)
        assert nas.all()[0]["seed_state"] == "awaiting_answer"
        path = Path(str(job.details["folder_path"]))
        assert device.queue.remove(job.id)
        device.until(lambda: not nas.all() and not path.exists())
    finally:
        swarm.close()


def test_a_row_removed_right_after_its_hand_over_does_not_stay_there(nas):
    nas.host.hold_at = 100_000
    device = Device(nas)
    job = device.add()
    end = time.monotonic() + 10
    while job.id not in device.nas._items:  # No tick: the queue has not seen it.
        assert time.monotonic() < end
        if not nas.host.jobs:
            device.queue.tick()
        time.sleep(0.005)
    job.source.pop("sent", None)
    assert device.queue.remove(job.id)
    while nas.all():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_a_torrent_paused_for_a_reason_shows_it(nas):
    status = {"stage": "paused", "error": "Free disk space, then resume"}

    class Engine:
        def status_for(self, _job_id):
            return status

    downloads = Downloads(WorkerConfig(folders=[str(nas.lib)]), torrents=Engine())
    job = Download("a" * 32, "torrent")
    downloads._jobs[job.id] = job
    shown = downloads._status(job)
    assert (shown["state"], shown["error"]) == ("failed", status["error"])
    status["error"] = ""
    assert downloads._status(job)["state"] == "paused"


def test_local_only_asks_before_the_nas_downloads(nas):
    device = Device(nas)
    database.update_setting(source_choices.LOCAL_ONLY_SETTING, "true")
    with pytest.raises(QueueError):
        _ = device.add()
    assert nas.all() == [] and device.rows() == []

    # One approval covers the hand-over, which another thread sends.
    nas.host.hold_at = 100_000
    job = device.add(allow_network_once=True)
    device.until(lambda: job.state == RUNNING and job.bytes_done >= 100_000)

    # What the NAS already has goes on: it uses no network of this device.
    device.queue.apply_policy(local_only_changed=True)
    device.sync()
    assert job.state == RUNNING
    nas.host.release.set()
    device.until(lambda: job.state == READY)


def test_local_only_asks_before_a_nas_download_goes_on(nas):
    nas.host.hold_at = 100_000
    device = Device(nas)
    job = device.add()
    device.until(lambda: job.state == RUNNING and job.bytes_done >= 100_000)
    _ = device.queue.pause(job.id)
    # The row says so before the worker did it.
    device.until(lambda: [row["state"] for row in nas.all()] == [PAUSED])
    device.until(lambda: job.state == PAUSED)
    nas.host.hold_at = None
    nas.host.release.set()

    database.update_setting(source_choices.LOCAL_ONLY_SETTING, "true")
    assert not device.queue.resume(job.id)
    device.sync()
    assert [row["state"] for row in nas.all()] == [PAUSED]
    assert device.queue.resume(job.id, allow_network_once=True)
    device.until(lambda: job.state == READY)

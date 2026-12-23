# SPDX-License-Identifier: GPL-3.0-or-later
"""Downloads the worker owns: file hosts and RPDL torrents.

An app resolves a link (a masked F95/LewdCorner link needs its browser
extension) or fetches a `.torrent` (it has the RPDL sign-in) and hands it
over. From then on the download is the worker's: it needs no app to finish,
continues after a worker restart, and every device sees the same list.

Everything lives in wLib's subfolder of the downloads folder:

    wLib downloads/               finished archives, partial files
    wLib downloads/.wlib-jobs/    one private JSON record per download
    wLib downloads/torrents/      the torrent engine's own folders

A download whose record is gone (something cleaned the folder) is gone too.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, cast
from urllib.parse import urlsplit

from core.downloads import failures, seeding
from core.downloads.hosts import buzzheavier, mega, pixeldrain
from core.downloads.manager import (
    MEGA_HOSTS,
    _failure_text,  # pyright: ignore[reportPrivateUsage]
    _Signals,  # pyright: ignore[reportPrivateUsage]
)
from core.downloads.pacing import SpeedLimiter
from core.downloads.roots import WORKER_RECORDS
from core.downloads.torrents import SeedPolicy, TorrentSupervisor
from core.downloads.transfer import (
    DownloadError,
    DownloadPaused,
    FileInfo,
    delete_part,
    resume_part_name,
    transfer,
)
from core.remote import protocol
from core.remote.protocol import within
from worker.common import (
    JobError,
    WorkerConfig,
    bad_request,
    mapping,
    optional_text,
)

_log = logging.getLogger("wlib.worker")

HOSTS = ("pixeldrain", "mega", "buzzheavier")
RESUMABLE_HOSTS = ("pixeldrain", "buzzheavier")
DEFAULT_ACTIVE = 2
PART_KEEP_SECONDS = 86400
MSG_TORRENT_LOST = (
    "The torrent had not started when the worker stopped, or its files are gone."
    + " Try again."
)
RETRY_DELAYS = (30.0, 120.0, 600.0)
SPEED_WINDOW_SECONDS = 3.0
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Text about the game that the apps show; never used as a path.
_GAME_KEYS = ("title", "version", "f95_url", "lc_url")

QUEUED = "queued"
RUNNING = "running"
PAUSED = "paused"
DONE = "done"
FAILED = "failed"


@dataclass
class Download:
    """One download. Torrents keep their state in the torrent engine; here
    only what the apps need to show them."""

    id: str
    engine: str  # "host" or "torrent"
    host: str = ""
    game: dict[str, str] = field(default_factory=dict)
    # The app's own description of the download (build, mirror, password).
    source: dict[str, object] = field(default_factory=dict)
    created: float = 0.0
    # File hosts only, from here on. The address is kept in the private record.
    url: str = ""
    share_url: str = ""
    user_agent: str = ""
    state: str = QUEUED
    bytes: int = 0
    total: int | None = None
    error: str = ""
    retries: int = 0
    archive: str = ""  # file name inside the downloads folder
    part_name: str = ""
    # In memory only. An account is optional, so it is never written down:
    # after a restart a download goes on without it.
    stage: str = ""
    speed: float = 0.0
    retry_at: float = 0.0
    pixeldrain_api_key: str = ""
    mega_session: str = ""
    signals: _Signals = field(default_factory=_Signals)
    thread: threading.Thread | None = None
    samples: list[tuple[float, int]] = field(default_factory=list)

    SAVED: ClassVar[tuple[str, ...]] = (
        "id",
        "engine",
        "host",
        "game",
        "source",
        "created",
        "url",
        "share_url",
        "user_agent",
        "state",
        "bytes",
        "total",
        "error",
        "archive",
        "part_name",
    )

    def busy(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


Probe = Callable[[Download, threading.Event], FileInfo]


class Downloads:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        torrents: TorrentSupervisor | None = None,
        clock: Callable[[], float] = time.monotonic,
        probe: Probe | None = None,
        max_active: int = DEFAULT_ACTIVE,
        limit_kib: int = 0,
    ) -> None:
        self.config: WorkerConfig = config
        self.torrents: TorrentSupervisor | None = torrents
        self._clock: Callable[[], float] = clock
        self._probe: Probe = probe or _probe
        self._max_active: int = max(1, max_active)
        self._limiter: SpeedLimiter = SpeedLimiter()
        self._limiter.set_rate(max(0, limit_kib) * 1024)
        self._limit_kib: int = max(0, limit_kib)
        self._lock: threading.RLock = threading.RLock()
        self._jobs: dict[str, Download] = {}
        # The files an install reads now, by its archive.
        self._open: dict[str, set[str]] = {}
        self._loaded: bool = False
        self._closing: bool = False

    # -- folder ------------------------------------------------------------

    def _root(self, *, create: bool = False) -> Path | None:
        root = self.config.downloads_root()
        if root is None:
            return None
        if create and not root.is_dir():
            root.mkdir(exist_ok=True)
            # Like the folder around it, so whoever manages that one (a
            # group, a clean-up job) can manage this one too.
            try:
                root.chmod(stat.S_IMODE(root.parent.stat().st_mode))
            except OSError:
                pass
        return root

    def _records(self, *, create: bool = False) -> Path | None:
        root = self._root(create=create)
        if root is None:
            return None
        records = root / WORKER_RECORDS
        if create:
            records.mkdir(mode=0o700, exist_ok=True)
        return records

    def roots(self) -> list[Path]:
        """For core.downloads.roots.fixed_roots: where torrents live."""
        root = self._root()
        return [root] if root is not None else []

    def _save(self, job: Download) -> bool:
        try:
            records = self._records(create=True)
            if records is None:
                return False
            data = json.dumps({key: getattr(job, key) for key in Download.SAVED})
            tmp = records / f"{job.id}.tmp"
            tmp.unlink(missing_ok=True)
            # Private from the start: it holds the link and archive password.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                _ = handle.write(data)
            os.replace(tmp, records / f"{job.id}.json")
        except OSError as exc:
            _log.warning("Could not save download %s: %s", job.id, type(exc).__name__)
            return False
        return True

    def _forget(self, job: Download) -> None:
        _ = self._jobs.pop(job.id, None)
        records = self._records()
        if records is not None:
            try:
                (records / f"{job.id}.json").unlink(missing_ok=True)
            except OSError:
                pass

    def _load(self) -> None:
        """Read the saved downloads once their folder is there."""
        records = self._records()
        if self._loaded or records is None:
            return
        self._loaded = True
        if self.torrents is not None:
            self.torrents.load()
            self.torrents.cleanup()
            self.torrents.set_download_limit(self._limit_kib)
        try:
            files = sorted(records.glob("*.json"))
        except OSError:
            files = []
        for path in files:
            job = _read_record(path)
            if job is None or job.id in self._jobs:
                continue
            if job.state == RUNNING:
                job.state = QUEUED
            self._jobs[job.id] = job
            if job.engine == "torrent" and self.torrents is not None:
                status = self.torrents.status_for(job.id)
                if status is None:
                    job.state, job.error = FAILED, MSG_TORRENT_LOST
                # The engine restores every unfinished torrent paused.
                if (
                    status is not None
                    and status.get("stage") == "paused"
                    and not status.get("loaded_paused")
                ):
                    _ = self.torrents.resume(job.id)
        if self.torrents is not None:
            # One whose record is lost would seed on unseen: tick() drops it.
            for status in self.torrents.status():
                job_id = str(status.get("job_id") or "")
                _ = self._jobs.setdefault(job_id, Download(id=job_id, engine="torrent"))
        self._delete_old_parts(records.parent)
        if self._jobs:
            _log.info("Continuing with %s saved downloads", len(self._jobs))

    # -- requests ----------------------------------------------------------

    def offer(self) -> dict[str, object]:
        """What hello() says about downloads ("folder" "" when there are none)."""
        root = self._root()
        return {
            "folder": str(root) if root is not None else "",
            "hosts": list(HOSTS) if root is not None else [],
            "torrents": root is not None and self.torrents is not None,
        }

    def listing(self) -> dict[str, object]:
        self.tick()
        if self.config.downloads and self._root() is None:
            # Not an empty list: the apps would drop their downloads.
            raise JobError(
                "The downloads folder is not available on the NAS.",
                protocol.CODE_UNREACHABLE,
                503,
            )
        with self._lock:
            statuses = [self._status(job) for job in self._jobs.values()]
        return {"downloads": [s for s in statuses if s]}

    def submit(self, body: Mapping[str, object]) -> dict[str, object]:
        """Take over a download. The same id again continues it, with the
        newer link when one is given."""
        job_id = _text(body, "id", 64)
        if not _ID_RE.fullmatch(job_id):
            raise bad_request("id is not a download id.")
        try:
            root = self._root(create=True)
        except OSError as exc:
            raise _cannot_save() from exc
        if root is None:
            raise JobError(
                "The worker's downloads folder is not available.",
                protocol.CODE_NOT_FOUND,
                404,
            )
        with self._lock:
            self._load()
        game = {key: _text(mapping(body, "game"), key, 2048) for key in _GAME_KEYS}
        job = Download(
            id=job_id,
            engine=_text(body, "engine", 16),
            host=_text(body, "host", 32),
            game=game,
            source=dict(mapping(body, "source")),
            created=time.time(),
        )
        if job.engine == "torrent":
            return self._submit_torrent(job, body, root)
        if job.engine != "host":
            raise bad_request("Unknown download kind.")
        job.url = _text(body, "url")
        job.share_url = _text(body, "share_url")
        job.user_agent = _text(body, "user_agent", 512)
        _set_account(job, body)
        if job.host not in HOSTS or _host_of(job.url) != job.host:
            raise bad_request(
                "The worker downloads Pixeldrain, MEGA and Buzzheavier links only."
            )
        if job.host == "buzzheavier" and not buzzheavier.matches(job.share_url):
            raise bad_request("share_url must be the Buzzheavier page.")
        with self._lock:
            old = self._jobs.get(job_id)
            if old is not None:
                if old.state == DONE:
                    return self._status(old) or {}
                # The partial file belongs to the host's file, not to the
                # link, so a new link continues it.
                self._stop(old, pause=True)
                job.created, job.bytes, job.total = old.created, old.bytes, old.total
                job.part_name = old.part_name
                # Until the old transfer has ended the new one waits: both
                # would write the same partial file.
                job.thread = old.thread
            if not self._save(job):
                raise _cannot_save()
            self._jobs[job_id] = job
            self._pump()
            _log.info("Download %s added (%s)", job.id, job.host)
            return self._status(job) or {}

    def _submit_torrent(
        self, job: Download, body: Mapping[str, object], root: Path
    ) -> dict[str, object]:
        if self.torrents is None:
            raise bad_request("Torrent downloads are unavailable on this worker.")
        try:
            data = base64.b64decode(
                _text(body, "torrent", protocol.MAX_BODY_BYTES), validate=True
            )
        except (binascii.Error, ValueError):
            data = b""
        if not data.startswith(b"d"):
            raise bad_request("torrent is not a torrent.")
        seed = mapping(body, "seed")
        mode = str(seed.get("mode") or "")
        policy = SeedPolicy(
            mode if mode in seeding.SEED_MODES else seeding.MODE_ASK,
            _number(seed.get("ratio")),
            _number(seed.get("hours")),
        )
        with self._lock:
            old = self._jobs.get(job.id)
            status = self.torrents.status_for(job.id)
            if old is not None and status is not None and status["stage"] == "done":
                return self._status(old) or {}
            if status is not None:
                _ = self.torrents.cancel(job.id)
            if not self._save(job):
                raise _cannot_save()
            try:
                _ = self.torrents.start(
                    # The engine allows one download per game. The worker does
                    # not know the apps' games, so each download is its own.
                    int.from_bytes(hashlib.sha256(job.id.encode()).digest()[:6]),
                    job.game["title"],
                    job.game["version"],
                    0,
                    lambda: data,
                    job_id=job.id,
                    root=root,
                    policy=policy,
                )
            except DownloadError as exc:
                self._forget(job)
                raise bad_request(str(exc)) from exc
            self._jobs[job.id] = job
            _log.info("Download %s added (torrent)", job.id)
            return self._status(job) or {}

    def act(
        self, job_id: str, action: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None and action == "installed":
                return {"id": job_id, "state": "removed"}  # Installed here.
            if job is None:
                raise JobError("No such download.", protocol.CODE_NOT_FOUND, 404)
            if job.engine == "torrent":
                self._act_torrent(job, action, body)
            elif action == "pause":
                if job.state in (QUEUED, RUNNING):
                    self._stop(job, pause=True)
                    job.state, job.retry_at, job.speed = PAUSED, 0.0, 0.0
                    _ = self._save(job)
            elif action == "resume":
                if job.state in (PAUSED, FAILED, QUEUED):
                    job.state, job.error = QUEUED, ""
                    job.retries, job.retry_at = 0, 0.0
                    _set_account(job, body)
                    _ = self._save(job)
            elif action == "remove":
                self._remove_host(job, keep_partial=body.get("keep_partial") is True)
            elif action == "installed":
                self._forget(job)
            else:
                raise JobError("Unknown action.", protocol.CODE_NOT_FOUND, 404)
            self._pump()
            return self._status(job) or {"id": job_id, "state": "removed"}

    def _act_torrent(
        self, job: Download, action: str, body: Mapping[str, object]
    ) -> None:
        engine = self.torrents
        if engine is None:
            raise JobError("Torrents are unavailable.", protocol.CODE_NOT_FOUND, 404)
        if action == "pause":
            _ = engine.pause(job.id)
        elif action == "resume":
            if not engine.resume(job.id):
                raise JobError(
                    str((engine.status_for(job.id) or {}).get("error") or "")
                    or "The torrent cannot continue.",
                    protocol.CODE_WRONG_STATE,
                    409,
                )
        elif action == "installed":
            folder = (engine.status_for(job.id) or {}).get("folder_path")
            if folder:
                self.install_ended(str(folder), installed=True)
        elif action == "remove":
            # An open question about seeding would keep the files for good.
            _ = engine.answer_seed(job.id, False)
            _ = engine.remove(job.id)
            status = engine.status_for(job.id)
            if status is None or not status.get("queue_removed"):
                self._forget(job)
        elif action == "seed":
            _ = engine.answer_seed(job.id, body.get("seed") is True)
        elif action == "stop_seeding":
            _ = engine.stop_seeding(job.id)
        else:
            raise JobError("Unknown action.", protocol.CODE_NOT_FOUND, 404)

    def _remove_host(self, job: Download, *, keep_partial: bool) -> None:
        busy = job.busy()
        # A cancelled run deletes its own file, a paused one keeps it.
        self._stop(job, pause=keep_partial)
        root = self._root()
        if root is not None:
            if not busy and not keep_partial:
                self._delete_part(job, root)
            with self._lock:
                held = set[str]().union(*self._open.values())
            if job.archive and protocol.real(str(root / job.archive)) not in held:
                try:
                    (root / job.archive).unlink(missing_ok=True)
                except OSError:
                    pass
        self._forget(job)

    def _delete_old_parts(self, root: Path) -> None:
        """Delete partial files kept for a download that never came."""
        used = {job.part_name for job in self._jobs.values()}
        for part in root.glob("*.part"):
            try:
                if (
                    part.name not in used
                    and part.stat().st_mtime < time.time() - PART_KEEP_SECONDS
                ):
                    part.unlink()
            except OSError:
                pass

    def _delete_part(self, job: Download, root: Path) -> None:
        """Delete a removed download's partial file, unless another uses it."""
        if job.part_name and not any(
            other is not job and other.part_name == job.part_name
            for other in self._jobs.values()
        ):
            _ = delete_part(job.part_name, directory=root)

    # -- installs ----------------------------------------------------------

    def in_torrents(self, path: str) -> bool:
        """Whether `path` is a torrent's: it goes with the torrent, never alone."""
        return any(
            within(path, [str(root / "torrents")], strictly=True)
            for root in self.roots()
        )

    def seeding(self, path: str) -> bool:
        return self.torrents is not None and self.torrents.is_seeding_path(path)

    def install_started(self, path: str, parts: Sequence[str] = ()) -> None:
        if not self.in_torrents(path):
            with self._lock:
                self._open[protocol.real(path)] = set(
                    map(protocol.real, (path, *parts))
                )
        elif self.torrents is not None:
            self.torrents.mark_open(path)

    def install_ended(
        self, path: str, *, installed: bool, parts: Sequence[str] = ()
    ) -> None:
        """An install of `path` (with its other `parts`) is over; installed
        downloads leave the list."""
        if self.in_torrents(path):
            if self.torrents is not None:
                self.torrents.release(path, installed=installed)
            self.tick()
            return
        with self._lock:
            _ = self._open.pop(protocol.real(path), None)
        if not installed:
            return
        gone = {protocol.real(part) for part in (path, *parts)}
        with self._lock:
            for job in list(self._jobs.values()):
                if job.archive and any(
                    protocol.real(str(root / job.archive)) in gone
                    for root in self.roots()
                ):
                    self._forget(job)

    # -- work --------------------------------------------------------------

    def tick(self) -> None:
        """Load once the folder is there, drop what was cleaned, start waiting ones."""
        with self._lock:
            self._load()
            records = self._records()
            if records is None:
                return
            for job in list(self._jobs.values()):
                if not (records / f"{job.id}.json").exists():
                    _log.info("Download %s is gone from its folder", job.id)
                    if job.engine == "torrent" and self.torrents is not None:
                        _ = self.torrents.stop_seeding(job.id)
                        _ = self.torrents.remove(job.id)
                    else:
                        self._stop(job, pause=False)
                    _ = self._jobs.pop(job.id, None)
                elif (
                    job.engine != "torrent"
                    and job.state == DONE
                    and not (records.parent / job.archive).exists()
                ):
                    self._forget(job)  # Installed or deleted by someone else.
                elif job.engine == "torrent" and self.torrents is not None:
                    status = self.torrents.status_for(job.id)
                    if status is None:
                        if job.state != FAILED:
                            self._forget(job)
                    elif (
                        status.get("installed") or status.get("queue_removed")
                    ) and status.get("seed_state") in ("", "ended"):
                        _ = self.torrents.discard(job.id)
                        self._forget(job)
            self._pump()

    def shutdown(self) -> None:
        """Stop cleanly: partial files and torrents are kept for the next start."""
        with self._lock:
            self._closing = True
            running = [job for job in self._jobs.values() if job.busy()]
            for job in running:
                job.signals.pause.set()
                job.signals.interrupt.set()
        for job in running:
            if job.thread is not None:
                job.thread.join(5)
        if self.torrents is not None:
            self.torrents.shutdown()

    def _pump(self) -> None:
        """Start waiting downloads while there is room. Call with the lock held."""
        if self._closing:
            return
        now = self._clock()
        active = sum(1 for job in self._jobs.values() if job.busy())
        waiting = sorted(
            (
                job
                for job in self._jobs.values()
                if job.engine == "host" and job.state == QUEUED and not job.busy()
            ),
            key=lambda job: job.created,
        )
        for job in waiting:
            if active >= self._max_active:
                return
            if job.retry_at > now:
                continue
            root = self._root(create=True)
            if root is None:
                return
            active += 1
            job.signals = _Signals()
            job.state, job.stage, job.error = RUNNING, "downloading", ""
            job.samples.clear()
            job.thread = threading.Thread(
                target=self._run,
                args=(job, job.signals, root),
                name=f"download-{job.id[:8]}",
                daemon=True,
            )
            _ = self._save(job)
            job.thread.start()

    @staticmethod
    def _stop(job: Download, *, pause: bool) -> None:
        """Tell a running transfer to stop. It ends by itself shortly after;
        busy() stays true until then, so nothing starts in its place."""
        if job.busy():
            (job.signals.pause if pause else job.signals.cancel).set()
            job.signals.interrupt.set()

    def _run(self, job: Download, signals: _Signals, root: Path) -> None:
        try:
            info = self._probe(job, signals.cancel)
            with self._lock:
                job.part_name = resume_part_name(info)
                job.total = info.size
                if self._jobs.get(job.id) is job:  # Not removed or replaced.
                    _ = self._save(job)
            if signals.pause.is_set() or signals.cancel.is_set():
                if info.close:
                    info.close()
                if signals.pause.is_set():
                    raise DownloadPaused()
                raise DownloadError("cancelled")

            def progress(current: int, total: int | None) -> None:
                now = self._clock()
                with self._lock:
                    job.bytes, job.total = current, total
                    job.samples.append((now, current))
                    while now - job.samples[0][0] > SPEED_WINDOW_SECONDS:
                        _ = job.samples.pop(0)
                    start, first = job.samples[0]
                    job.speed = (current - first) / max(now - start, 0.25)

            def verify() -> None:
                with self._lock:
                    job.stage = "verifying"

            path = transfer(
                info,
                job.id,
                signals.cancel,
                progress,
                verify,
                directory=root,
                pause=signals.pause,
                limiter=self._limiter,
                interrupt=signals.interrupt,
            )
        except BaseException as exc:
            self._end(job, signals, exc, root)
            return
        with self._lock:
            if self._jobs.get(job.id) is not job:
                # Removed in the moment it finished.
                path.unlink(missing_ok=True)
                return
            job.archive, job.part_name = path.name, ""
            job.state, job.stage, job.speed = DONE, "done", 0.0
            job.bytes = job.total = path.stat().st_size if path.exists() else job.bytes
            job.url = job.share_url = job.user_agent = ""
            job.pixeldrain_api_key = job.mega_session = ""
            _ = self._save(job)
        _log.info("Download %s done", job.id)

    def _end(
        self, job: Download, signals: _Signals, exc: BaseException, root: Path
    ) -> None:
        with self._lock:
            job.speed = 0.0
            if signals.cancel.is_set():  # Removed or cleaned away.
                self._delete_part(job, root)
                return
            if self._jobs.get(job.id) is not job:
                return  # Replaced.
            if isinstance(exc, DownloadPaused) or signals.pause.is_set():
                # A stop for shutdown keeps "running" in the record, so the
                # next start continues it; act() sets PAUSED itself.
                if job.state == RUNNING and not self._closing:
                    job.state = QUEUED
                return
            job.error = _failure_text(exc)
            if not isinstance(exc, DownloadError):
                # The type only: a message could quote the file-host address.
                _log.warning("Download %s failed: %s", job.id, type(exc).__name__)
            if failures.retryable(failures.classify(job.error)) and job.retries < len(
                RETRY_DELAYS
            ):
                job.retry_at = self._clock() + RETRY_DELAYS[job.retries]
                job.retries += 1
                job.state = QUEUED
            else:
                job.state = FAILED
            _ = self._save(job)

    # -- status ------------------------------------------------------------

    def _status(self, job: Download) -> dict[str, object] | None:
        if self._jobs.get(job.id) is not job:
            return None
        base: dict[str, object] = {
            "id": job.id,
            "engine": job.engine,
            "host": job.host,
            "game": job.game,
            "source": job.source,
            "created": job.created,
            "archive_path": "",
            "folder_path": "",
        }
        if job.engine == "torrent":
            return self._torrent_status(job, base)
        root = self._root()
        return {
            **base,
            "state": job.state,
            "stage": job.stage if job.state == RUNNING else "",
            "bytes": job.bytes,
            "total": job.total,
            "speed": job.speed if job.state == RUNNING else 0.0,
            "error": job.error,
            "can_continue": job.host in RESUMABLE_HOSTS,
            "archive_path": str(root / job.archive) if root and job.archive else "",
        }

    def _torrent_status(
        self, job: Download, base: dict[str, object]
    ) -> dict[str, object] | None:
        status = self.torrents.status_for(job.id) if self.torrents else None
        if status is None and job.state == FAILED:
            return {**base, "state": FAILED, "error": job.error, "can_continue": False}
        if status is None or status.get("stage") == "cancelled":
            return None
        stage = str(status.get("stage") or "")
        state = {"paused": PAUSED, "done": DONE, "failed": FAILED}.get(stage, RUNNING)
        if status.get("auto_paused") or (stage == "paused" and status.get("error")):
            state = FAILED  # no room to go on
        keep = (
            "peers",
            "upload_speed",
            "ratio",
            "ratio_target",
            "seed_state",
            "hint",
            "restarting",
            "installed",
            "queue_removed",
            "payload_kind",
            "archive_path",
            "folder_path",
            "speed",
            "error",
            "bytes",
            "total",
        )
        return {
            **base,
            **{key: status.get(key) for key in keep},
            "state": state,
            "stage": stage,
            # Without it the .torrent never arrived whole: it is sent again.
            "can_continue": stage != "failed" or bool(status.get("info_hash")),
        }


def _cannot_save() -> JobError:
    return JobError(
        "The worker cannot write to its downloads folder (full, or not writable?).",
        protocol.CODE_INTERNAL,
        500,
    )


def _read_record(path: Path) -> Download | None:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    data = cast(dict[str, object], value)
    job_id, engine = data.get("id"), data.get("engine")
    if (
        not isinstance(job_id, str)
        or not _ID_RE.fullmatch(job_id)
        or path.stem != job_id
        or engine not in ("host", "torrent")
    ):
        return None
    job = Download(id=job_id, engine=str(engine))
    for key in Download.SAVED[2:]:
        wanted = cast(object, getattr(job, key))
        found = data.get(key)
        if key == "total":
            job.total = found if isinstance(found, int) else None
        elif isinstance(wanted, float) and isinstance(found, int | float):
            setattr(job, key, float(found))
        elif type(found) is type(wanted):
            setattr(job, key, found)
    # Names only: a changed record must not point outside the folder.
    job.archive = os.path.basename(job.archive)
    job.part_name = os.path.basename(job.part_name)
    return job


def _text(body: Mapping[str, object], key: str, limit: int = 8192) -> str:
    """optional_text() up to `limit` characters, control characters blanked."""
    value = optional_text(body, key)
    if len(value) > limit:
        raise bad_request(f"{key} must be a string.")
    return re.sub(r"[\x00-\x1f\x7f]", " ", value)


def _set_account(job: Download, body: Mapping[str, object]) -> None:
    job.pixeldrain_api_key = _text(body, "pixeldrain_api_key", 256)
    job.mega_session = _text(body, "mega_session", 4096)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return float(value)


def _host_of(url: str) -> str:
    if pixeldrain.matches(url):
        return "pixeldrain"
    if urlsplit(url).hostname in MEGA_HOSTS:
        return "mega"
    if buzzheavier.matches(url):
        return "buzzheavier"
    return ""


def _probe(job: Download, cancel: threading.Event) -> FileInfo:
    # Explicit credentials: the worker has no settings of its own.
    if job.host == "pixeldrain":
        return pixeldrain.probe(
            job.url, api_key=job.pixeldrain_api_key, user_agent=job.user_agent
        )
    if job.host == "mega":
        return mega.probe(
            job.url, cancel, user_agent=job.user_agent, sid=job.mega_session
        )
    return buzzheavier.probe(job.url, job.share_url, user_agent=job.user_agent)

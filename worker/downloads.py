# SPDX-License-Identifier: GPL-3.0-or-later
"""File-host downloads on the worker.

The app resolves a mirror to its file-host address (a masked F95/LC link
needs the app's browser extension) and sends that address here; the worker
fetches the file into a served download folder with the app's own host code
(`probe()` and `transfer()`), so the bytes never cross the app's link.

A job keeps the app's download id. Pause keeps a resumable partial file and
cancel deletes it, as in the app. A job nobody polls for two minutes pauses:
its app is gone, and a later start with the same id continues the file.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from core.downloads.hosts import buzzheavier, mega, pixeldrain
from core.downloads.pacing import SpeedLimiter
from core.downloads.transfer import (
    DownloadError,
    DownloadPaused,
    FileInfo,
    resume_part_name,
    transfer,
)
from core.remote import protocol
from core.remote.protocol import within
from worker.common import JobError, WorkerConfig

_log = logging.getLogger("wlib.worker")

HOSTS = ("pixeldrain", "mega", "buzzheavier")
MEGA_HOSTS = ("mega.nz", "www.mega.nz", "mega.co.nz", "www.mega.co.nz")
ABANDON_SECONDS = 120.0
KEEP_ENDED_SECONDS = 3600.0
# How long a new start waits for the same id's earlier run to stop: well
# under the app's request timeout, so a slow stop is a clear "busy".
REPLACE_WAIT_SECONDS = 10.0
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")

RUNNING = "running"
DONE = "done"
PAUSED = "paused"
CANCELLED = "cancelled"
FAILED = "failed"
ENDED = frozenset({DONE, PAUSED, CANCELLED, FAILED})


@dataclass
class _Signals:
    cancel: threading.Event = field(default_factory=threading.Event)
    pause: threading.Event = field(default_factory=threading.Event)
    interrupt: threading.Event = field(default_factory=threading.Event)


@dataclass
class Download:
    id: str
    host: str
    directory: str
    started: float
    polled: float
    state: str = RUNNING
    stage: str = "starting"
    bytes: int = 0
    total: int | None = None
    error: str = ""
    archive_path: str = ""
    part_name: str = ""
    ended: float = 0.0
    signals: _Signals = field(default_factory=_Signals)
    limiter: SpeedLimiter = field(default_factory=SpeedLimiter)
    thread: threading.Thread | None = None

    def status(self) -> dict[str, object]:
        return {
            "id": self.id,
            "host": self.host,
            "state": self.state,
            "stage": self.stage,
            "bytes": self.bytes,
            "total": self.total,
            "error": self.error,
            "archive_path": self.archive_path,
            "part_name": self.part_name,
        }


@dataclass(frozen=True)
class _Request:
    id: str
    host: str
    url: str
    share_url: str
    user_agent: str
    directory: str  # resolved, written to
    requested_directory: str  # as the app named it, reported back
    rate: float
    pixeldrain_api_key: str
    mega_session: str


def _text(body: Mapping[str, object], key: str, limit: int = 8192) -> str:
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise JobError(f"{key} must be a string.", protocol.CODE_BAD_REQUEST)
    return value


def _rate(body: Mapping[str, object]) -> float:
    value = body.get("rate", 0)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise JobError("rate must be a number.", protocol.CODE_BAD_REQUEST)
    return float(value)


def _host_of(url: str) -> str:
    if pixeldrain.matches(url):
        return "pixeldrain"
    if urlsplit(url).hostname in MEGA_HOSTS:
        return "mega"
    if buzzheavier.matches(url):
        return "buzzheavier"
    return ""


class DownloadJobs:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        probe: Callable[[_Request, threading.Event], FileInfo] | None = None,
    ) -> None:
        self.config: WorkerConfig = config
        self._clock: Callable[[], float] = clock
        self._probe: Callable[[_Request, threading.Event], FileInfo] = probe or _probe
        self._lock: threading.Lock = threading.Lock()
        self._jobs: dict[str, Download] = {}
        self._starting: set[str] = set()

    # -- requests ---------------------------------------------------------

    def start(self, body: Mapping[str, object]) -> Download:
        request = self._request(body)
        with self._lock:
            if request.id in self._starting:
                raise JobError(
                    "The download is already starting.", protocol.CODE_BUSY, 409
                )
            self._starting.add(request.id)
            previous = self._jobs.get(request.id)
        try:
            return self._start(request, previous)
        finally:
            with self._lock:
                self._starting.discard(request.id)

    def _start(self, request: _Request, previous: Download | None) -> Download:
        if previous is not None and previous.thread is not None:
            # The app restarted this download (after its own restart, or a
            # pause and resume): stop the earlier run first, keeping its
            # partial file, so two runs never write one file.
            previous.signals.pause.set()
            previous.signals.interrupt.set()
            previous.thread.join(REPLACE_WAIT_SECONDS)
            if previous.thread.is_alive():
                raise JobError(
                    "The download's earlier run is still stopping.",
                    protocol.CODE_BUSY,
                    409,
                )
        now = self._clock()
        job = Download(
            id=request.id,
            host=request.host,
            directory=request.requested_directory,
            started=now,
            polled=now,
        )
        job.limiter.set_rate(request.rate)
        thread = threading.Thread(
            target=self._run,
            args=(job, request),
            name=f"download-{job.id}",
            daemon=True,
        )
        job.thread = thread
        with self._lock:
            self._jobs[job.id] = job
        thread.start()
        _log.info("Download %s started (%s)", job.id, job.host)
        return job

    def status(self, job_id: str) -> dict[str, object]:
        with self._lock:
            job = self._job_locked(job_id)
            job.polled = self._clock()
            return job.status()

    def pause(self, job_id: str) -> dict[str, object]:
        return self._stop(job_id, pause=True)

    def cancel(self, job_id: str) -> dict[str, object]:
        return self._stop(job_id, pause=False)

    def set_rate(self, job_id: str, body: Mapping[str, object]) -> dict[str, object]:
        rate = _rate(body)
        with self._lock:
            job = self._job_locked(job_id)
            job.polled = self._clock()
            job.limiter.set_rate(rate)
            return job.status()

    def expire(self) -> None:
        now = self._clock()
        with self._lock:
            for job in list(self._jobs.values()):
                if job.state == RUNNING and now - job.polled > ABANDON_SECONDS:
                    _log.warning("Download %s was not polled; pausing it", job.id)
                    job.signals.pause.set()
                    job.signals.interrupt.set()
                elif job.state in ENDED and now - job.ended > KEEP_ENDED_SECONDS:
                    del self._jobs[job.id]

    # -- work -------------------------------------------------------------

    def _run(self, job: Download, request: _Request) -> None:
        signals = job.signals
        try:
            info = self._probe(request, signals.cancel)
            with self._lock:
                job.part_name = resume_part_name(info)
                job.stage = "downloading"
            if signals.pause.is_set() or signals.cancel.is_set():
                if info.close:
                    info.close()
                if signals.pause.is_set():
                    raise DownloadPaused()
                raise DownloadError("cancelled")

            def progress(current: int, total: int | None) -> None:
                with self._lock:
                    job.bytes, job.total = current, total

            def verify() -> None:
                with self._lock:
                    job.stage = "verifying"

            path = transfer(
                info,
                job.id,
                signals.cancel,
                progress,
                verify,
                directory=Path(request.directory),
                pause=signals.pause,
                limiter=job.limiter,
                interrupt=signals.interrupt,
            )
        except BaseException as exc:
            self._end(job, exc)
            return
        with self._lock:
            # In the app's own spelling of the folder (it may reach the
            # files through a link the worker resolves).
            job.archive_path = os.path.join(request.requested_directory, path.name)
            job.part_name = ""
            job.state, job.stage, job.ended = DONE, "done", self._clock()
        _log.info("Download %s done", job.id)

    def _end(self, job: Download, exc: BaseException) -> None:
        signals = job.signals
        with self._lock:
            job.ended = self._clock()
            if isinstance(exc, DownloadPaused) or signals.pause.is_set():
                job.state, job.stage = PAUSED, "paused"
            elif signals.cancel.is_set() or str(exc) == "cancelled":
                job.state, job.stage, job.part_name = CANCELLED, "cancelled", ""
            else:
                job.state, job.stage = FAILED, "failed"
                job.error = (
                    str(exc)
                    if isinstance(exc, DownloadError)
                    else "Not enough disk space for the download"
                    if isinstance(exc, OSError)
                    and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
                    else "network error"
                )
        if job.state == FAILED and not isinstance(exc, DownloadError):
            # The type only: a message could quote the file-host address.
            _log.warning("Download %s failed: %s", job.id, type(exc).__name__)

    def _stop(self, job_id: str, *, pause: bool) -> dict[str, object]:
        with self._lock:
            job = self._job_locked(job_id)
            job.polled = self._clock()
            if job.state == RUNNING:
                (job.signals.pause if pause else job.signals.cancel).set()
                job.signals.interrupt.set()
            return job.status()

    def _job_locked(self, job_id: str) -> Download:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobError("No such download.", protocol.CODE_NOT_FOUND, 404)
        return job

    def _request(self, body: Mapping[str, object]) -> _Request:
        job_id = _text(body, "id", 128)
        if not _ID_RE.fullmatch(job_id):
            raise JobError("id is not a download id.", protocol.CODE_BAD_REQUEST)
        host = _text(body, "host", 32)
        url = _text(body, "url")
        if host not in HOSTS or _host_of(url) != host:
            raise JobError(
                "The worker downloads Pixeldrain, MEGA and Buzzheavier links only.",
                protocol.CODE_BAD_REQUEST,
            )
        share_url = _text(body, "share_url")
        if host == "buzzheavier" and not buzzheavier.matches(share_url):
            raise JobError(
                "share_url must be the Buzzheavier page.", protocol.CODE_BAD_REQUEST
            )
        directory = _text(body, "directory", 4096)
        if not directory or not os.path.isabs(directory):
            raise JobError(
                "directory must be an absolute path.", protocol.CODE_BAD_REQUEST
            )
        if not within(directory, self.config.archive_roots()):
            raise JobError(
                f"{directory} is not in a folder this worker serves.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        if not os.path.isdir(directory):
            raise JobError(f"{directory} was not found.", protocol.CODE_NOT_FOUND, 404)
        return _Request(
            id=job_id,
            host=host,
            url=url,
            share_url=share_url,
            user_agent=_text(body, "user_agent", 512),
            directory=os.path.realpath(directory),
            requested_directory=os.path.normpath(directory),
            rate=_rate(body),
            pixeldrain_api_key=_text(body, "pixeldrain_api_key", 256),
            mega_session=_text(body, "mega_session", 4096),
        )


def _probe(request: _Request, cancel: threading.Event) -> FileInfo:
    # Explicit credentials: the worker has no settings of its own.
    if request.host == "pixeldrain":
        return pixeldrain.probe(
            request.url,
            api_key=request.pixeldrain_api_key,
            user_agent=request.user_agent,
        )
    if request.host == "mega":
        return mega.probe(
            request.url,
            cancel,
            user_agent=request.user_agent,
            sid=request.mega_session,
        )
    return buzzheavier.probe(
        request.url, request.share_url, user_agent=request.user_agent
    )

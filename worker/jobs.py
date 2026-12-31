# SPDX-License-Identifier: GPL-3.0-or-later
"""Install jobs on the worker.

A job runs wLib's own install_archive() on a small copy of the library
(core/remote/library_copy.py), then waits for its app: that writes the changes
into its library and confirms. Until then the worker only notes the old
version's folder, and deletes it, and the archive, after the app confirmed.

An install runs to its end on the worker whether or not its app is there.
The app that started it may sleep, close or crash: once it is back it reads
the job's state and goes on. Each job is saved in its library folder
(`.wlib-worker/installs/<id>.json`, and `<id>.db` for the copy, the worker's
user only), so a worker restart goes on where it stopped:

- placing: the install starts again from the archive. One that stopped after
  it began to move the new version into place cannot: when its copy of the
  library has the new version, the app gets that; else it is reported.
- placed: it waits for its app again.

A placed install waits PLACED_WAIT_SECONDS for its app; then the job ends,
and both versions stay where they are.

Two jobs never work on the same game's files: a job claims the previous
version's folder and the new game's title in its library folder (see
worker.common.Claims). Other installs into the same library folder run side
by side; their staging folders are marked live, so the cleanup at the start
of one leaves the others alone.
"""

from __future__ import annotations

import contextlib
import glob
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import cast, override

from core import archive_install
from core.archive_install import (
    STAGING_PREFIX,
    UPLOAD_PREFIX,
    ArchiveInstallError,
    cleanup_staging_dir,
)
from core.file_worker import FileWorker, working_with
from core.game_scan import UNINSTALL_PREFIX
from core.launch_platform import launching_on
from core.staging_alive import (
    STAGING_ALIVE_SUFFIX,
    StagingHeartbeat,
    staging_named,
)
from worker.archive_tools import archive_support_gaps
from core.archive_volumes import volume_set
from core.remote import library_copy, protocol
from core.remote.protocol import within
from worker import inbox
from worker.common import (
    INSTALLS_DIR,
    STATE_DIR,
    Claims,
    JobError,
    WorkerConfig,
    bad_request,
    flag,
    mapping,
    optional_text,
    permission_hint,
    refused,
    text,
)
from worker.downloads import Downloads
from worker.mods import ModJobs

_log = logging.getLogger("wlib.worker")


def _failure(exc: BaseException) -> dict[str, object]:
    """A failed install's error fields, with what to change when the worker
    was not allowed to write."""
    payload = protocol.error_payload(exc)
    hint = permission_hint(exc)
    if hint:
        payload["error"] = f"{payload['error']}. {hint}"
    return payload


_MARKER_RE = re.compile(re.escape(protocol.MARKER_PREFIX) + r"[0-9a-f]{32}")
_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")

# A placed install whose app has not been back for this long is given up by the
# worker. Long enough for a laptop that is away for a few days.
PLACED_WAIT_SECONDS = 7 * 24 * 3600.0
# Ended jobs are kept this long, so an app that was away learns how its
# install ended.
KEEP_ENDED_SECONDS = 7 * 24 * 3600.0
# How often leftover staging folders (crashed installs, archive copies whose
# device stopped) are removed once they are no longer live.
STAGING_SWEEP_SECONDS = 3600.0
# From this stage of install_archive() on, a stopped install cannot simply
# start again: the previous version may already have been renamed.
_MOVING_STAGE = "moving into place"
# How a saved job is written. A record of another format is of a worker that
# installed in another way, so it cannot go on.
_RECORD_FORMAT = 4
# install_archive()'s arguments that an app may set.
_INSTALL_ARGS = frozenset(
    {
        "library_folder",
        "pattern",
        "title",
        "version",
        "creator",
        "engine",
        "cover_image",
        "tags",
        "site_tags",
        "rating",
        "lc_url",
        "lc_dismissed",
        "ownership",
        "collections",
        "screenshots",
        "game_id",
        "target_id",
        "mode",
        "version_name",
        "expected_destination",
        "part",
        "part_current",
        "make_default",
        "installed_part",
        "remove_old",
        "old_version",
        "source_kind",
        "exe_relpath",
        "password",
        "keep_added_files",
    }
)


@dataclass
class Job:
    id: str
    # The library folder it installs into, and where its record is kept: in
    # the served folder that holds it, which load() reads.
    folder: str
    records: str
    state: str = protocol.STATE_PLACING
    stage: str = ""
    done: int = 0
    total: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)
    # The archive, and every file of it.
    archive: str = ""
    parts: list[str] = field(default_factory=list)
    # The new version may be in place: see _MOVING_STAGE.
    moving: bool = False
    # The replaced versions' folders, deleted once the app confirmed:
    # [where it is, the path it had].
    replaced: list[list[str]] = field(default_factory=list)
    # {"install": install_archive()'s result, "changes": library_copy.diff(),
    # "library_folder"}, for the app.
    result: dict[str, object] | None = None
    error: dict[str, object] | None = None
    seen: float = field(default_factory=time.time)
    ended: float = 0.0
    # The request, to start again after a worker restart. Its password is
    # never saved, and the rest is dropped once the files are placed.
    body: dict[str, object] = field(default_factory=dict)
    # A folder the app copied the archive into (core/remote/upload.py),
    # removed when the job ends, however it ends.
    upload: str = ""
    heartbeat: StagingHeartbeat | None = None

    @property
    def copy(self) -> str:
        """The copy of the library that the install changes."""
        return os.path.join(self.records, f"{self.id}.db")

    def status(self) -> dict[str, object]:
        status: dict[str, object] = {
            "id": self.id,
            "state": self.state,
            "stage": self.stage,
            "done": self.done,
            "total": self.total,
        }
        if self.result is not None:
            status["result"] = self.result
        if self.error is not None:
            status.update(self.error)
        return status


@dataclass
class _PlaceRequest:
    archive_path: str
    parts: list[str]  # Every file of the archive.
    args: dict[str, object]  # For install_archive().
    library: Mapping[str, object]
    folders: list[str]  # The library folders the worker serves.
    upload: str
    # Folders and names the job claims (see worker.common.Claims).
    paths: list[str]
    names: list[str]

    @property
    def library_folder(self) -> str:
        return str(self.args["library_folder"])


class _KeepsReplaced(FileWorker):
    """Notes the old version's folder for later, instead of deleting it."""

    def __init__(self, note: Callable[[str, str], None]) -> None:
        self._note: Callable[[str, str], None] = note

    @override
    def takes_replaced(self, folder: str, was: str) -> bool:
        self._note(folder, was)
        return True


class JobManager:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        clock: Callable[[], float] = time.time,
        downloads: Downloads | None = None,
    ) -> None:
        self.config: WorkerConfig = config
        self.downloads: Downloads = downloads or Downloads(config)
        self._clock: Callable[[], float] = clock
        self._lock: threading.Lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        # What running installs, moves and mod changes hold.
        self.claims: Claims = Claims()
        # Library folders whose leftover trash was looked for.
        self._swept: set[str] = set()
        self.mods: ModJobs = ModJobs(config, self.claims, clock=clock)
        # Library folders whose saved jobs were read.
        self._loaded: set[str] = set()
        self._staging_swept: float | None = None
        # The last write check: (when, result). Each hello would otherwise
        # create a file in every folder.
        self._write_check: tuple[float, list[dict[str, str]]] | None = None

    # -- requests ---------------------------------------------------------

    def hello(self) -> dict[str, object]:
        return {
            # Archives the worker cannot extract (a tool missing from its image).
            "archive_gaps": archive_support_gaps(),
            **protocol.identity(),
            "served_folders": list(self.config.served()),
            "inbox": list(self.config.inboxes()),
            # Configured but not there now (a locked or unmounted share).
            "unavailable_folders": self.config.unavailable(),
            # There, but the worker cannot create files in them (its uid).
            "unwritable_folders": self.unwritable(),
            "downloads": self.downloads.offer(),
        }

    def unwritable(self) -> list[dict[str, str]]:
        """config.unwritable(), checked at most every 30 seconds."""
        now = self._clock()
        if self._write_check is None or now - self._write_check[0] >= 30.0:
            self._write_check = (now, self.config.unwritable())
        return self._write_check[1]

    def locate(self, body: Mapping[str, object]) -> dict[str, object]:
        """Where an app put its marker file: a served folder or one directly
        in it. Looks twice, since a share can show a new file a moment late."""
        name = optional_text(body, "name")
        if not _MARKER_RE.fullmatch(name):
            raise bad_request("Not a marker file.")
        for wait in (0.0, 0.5):
            time.sleep(wait)
            for folder in self.config.served():
                for path in (folder, *_folders_in(folder)):
                    if os.path.lexists(os.path.join(path, name)):
                        return {"folder": path}
        return {"folder": ""}

    def start_place(self, body: Mapping[str, object]) -> Job:
        request = self._parse_place(body)
        folder = protocol.real(request.library_folder)
        # The app names the job, so it can remember it before asking.
        job_id = optional_text(body, "id") or uuid.uuid4().hex
        if not _JOB_ID_RE.fullmatch(job_id):
            raise bad_request("The install id is not valid.")
        job = Job(job_id, folder, self._records(folder), body=dict(body))
        job.upload = request.upload
        job.archive, job.parts = request.archive_path, request.parts
        with self._lock:
            if job_id in self._jobs:
                raise JobError(
                    "This install was already started.", protocol.CODE_WRONG_STATE, 409
                )
            self._expire_locked()
            self.claims.claim(job.id, request.paths, request.names)
            job.seen = self._clock()
            self._jobs[job.id] = job
            self._save_locked(job)
        self._launch_place(job, request)
        return job

    def status(self, job_id: str) -> dict[str, object]:
        with self._lock:
            job = self._job_locked(job_id)
            job.seen = self._clock()
            return job.status()

    def cancel(self, job_id: str) -> dict[str, object]:
        with self._lock:
            job = self._job_locked(job_id)
            job.seen = self._clock()
            if job.state == protocol.STATE_PLACING:
                job.cancel.set()
            return job.status()

    def confirm(self, job_id: str, body: Mapping[str, object]) -> dict[str, object]:
        """The app wrote the changes into its library (`applied`), or cannot.

        Then the old version goes, and the archive with `delete_archive`; else
        everything stays. The job ends; its result has `kept`, the old folders
        that could not go, and `note`, what else could not be done. Asking
        again (the answer was lost) gives the same.
        """
        applied = flag(body, "applied")
        delete_archive = body.get("delete_archive") is True
        with self._lock:
            job = self._job_locked(job_id)
            if job.state == protocol.STATE_DONE:
                return job.status()
            if job.state != protocol.STATE_PLACED:
                raise JobError(
                    f"The job is {job.state}, not placed.",
                    protocol.CODE_WRONG_STATE,
                    409,
                )
            # Nothing else can end it while the files go.
            job.state = protocol.STATE_DONE
        if not applied:
            self._put_back(job)
            self.downloads.install_ended(job.archive, installed=False)
            self._end(job, protocol.STATE_FAILED, error=_not_applied_error())
            return job.status()
        kept, notes = self._delete_replaced(job), list[str]()
        if delete_archive:
            notes += self._delete_archive(job)
        # An archive from an inbox folder leaves the inbox list.
        # A torrent's files stay with the torrent.
        if not self.downloads.in_torrents(job.archive):
            _ = inbox.move_installed(self.config, job.archive, job.parts)
        self.downloads.install_ended(job.archive, installed=True, parts=job.parts)
        result: dict[str, object] = {"kept": kept, "note": " ".join(notes)}
        self._end(job, protocol.STATE_DONE, result=result)
        return job.status()

    def delete_trash(self, body: Mapping[str, object]) -> dict[str, object]:
        """Delete one wLib trash folder (`.wlib-trash-<ns>`) in the background.

        Only a folder with that name, directly in a folder inside a served
        library folder, is accepted: this endpoint cannot delete anything else.
        """
        path = optional_text(body, "path")
        name = os.path.basename(path.rstrip(os.sep))
        parent = os.path.dirname(path.rstrip(os.sep))
        if (
            not archive_install._TRASH_NAME_RE.fullmatch(name)  # pyright: ignore[reportPrivateUsage]
            or not within(parent, self.config.served())
            or protocol.real(path) != os.path.join(protocol.real(parent), name)
        ):
            raise refused(
                f"{path} is not a wLib trash folder in a served library folder."
            )
        resolved = os.path.join(protocol.real(parent), name)
        if not os.path.isdir(resolved) or os.path.islink(resolved):
            raise JobError(f"{path} was not found.", protocol.CODE_NOT_FOUND, 404)
        archive_install._start_trash_delete(resolved)  # pyright: ignore[reportPrivateUsage]
        return {"accepted": True}

    def sweep_trash(self) -> int:
        """Restart deletes of trash folders an interrupted delete left behind,
        in each library folder once it is there (at start, or when a locked
        share is unlocked later)."""
        fresh = [f for f in self.config.served() if f not in self._swept]
        self._swept.update(fresh)
        # A device's library folder can be one inside a served folder.
        return sum(
            archive_install.sweep_trash(path)
            for folder in fresh
            for path in (folder, *_folders_in(folder))
        )

    def expire(self) -> None:
        self.mods.expire()
        with self._lock:
            self._expire_locked()
        _ = self.sweep_trash()
        self.load()
        now = time.monotonic()
        if (
            self._staging_swept is None
            or now - self._staging_swept > STAGING_SWEEP_SECONDS
        ):
            self._staging_swept = now
            for folder in self.config.served():
                for path in (folder, *_folders_in(folder)):
                    _ = archive_install.cleanup_stale_staging(path)

    # -- place ----------------------------------------------------------------

    def _parse_place(self, body: Mapping[str, object]) -> _PlaceRequest:
        archive_path = optional_text(body, "archive_path")
        args = dict(mapping(body, "args"))
        unknown = args.keys() - _INSTALL_ARGS
        if unknown:
            raise bad_request(f"Unknown install options: {', '.join(sorted(unknown))}.")
        library_folder = text(args, "library_folder")
        title = text(args, "title")
        source_kind = optional_text(args, "source_kind") or "archive"
        upload = optional_text(body, "upload")
        if source_kind not in ("archive", "folder", "file"):
            raise bad_request("Unknown source_kind.")
        if source_kind == "folder" and not self.downloads.in_torrents(archive_path):
            raise refused("Only folders of the worker's own torrents can be installed.")
        if not self.config.serves(library_folder):
            raise refused(
                f"{library_folder} is not a library folder this worker serves."
            )
        if not within(archive_path, self.config.archive_roots()):
            raise refused(f"{archive_path} is not in a folder this worker can read.")
        volumes = volume_set(archive_path) if source_kind == "archive" else None
        if volumes is not None and not self.config.readable(volumes.parts):
            raise refused(
                "A part of this archive is not in a folder this worker can read."
            )
        parts = volumes.parts if volumes is not None else [archive_path]
        if upload:
            _check_upload(upload, library_folder, source_kind, parts)
        library = mapping(body, "library")
        served = self.config.served()
        exe_paths = library_copy.exe_paths(library)
        for path in exe_paths:
            # An update whose previous version the worker may not change.
            if not within(path, served, strictly=True):
                raise refused(f"{path} is not in a library folder this worker serves.")
        paths = sorted({protocol.real(os.path.dirname(p)) for p in exe_paths})
        names = [f"{protocol.real(library_folder)}\0{title.strip().casefold()}"]
        return _PlaceRequest(
            archive_path=archive_path,
            parts=list(parts),
            args=args,
            library=library,
            # Others mean nothing here; the ones the worker sees decide where
            # the previous install is.
            folders=[
                folder
                for folder in protocol.str_list(library.get("library_folders"))
                if within(folder, served)
            ],
            upload=upload,
            paths=paths,
            names=names,
        )

    def _launch_place(self, job: Job, request: _PlaceRequest) -> None:
        if job.upload and job.heartbeat is None:
            # Kept live until the job ends: no cleanup takes the archive.
            job.heartbeat = StagingHeartbeat(job.upload)
        # Held until the install is over, so a torrent that stops seeding
        # meanwhile does not delete the files under it.
        self.downloads.install_started(request.archive_path, request.parts)

        def run() -> None:
            try:
                result = self._install(job, request)
            except BaseException as exc:
                if not isinstance(exc, ArchiveInstallError):
                    _log.exception("Install job %s failed", job.id)
                self.downloads.install_ended(request.archive_path, installed=False)
                self._end(job, protocol.STATE_FAILED, error=_failure(exc))
                return
            self._placed(job, result)

        threading.Thread(target=run, name=f"place-{job.id[:8]}", daemon=True).start()

    def _install(self, job: Job, request: _PlaceRequest) -> dict[str, object]:
        """install_archive() on a copy of the app's library; Job.result."""
        os.makedirs(job.records, mode=0o700, exist_ok=True)
        library_copy.create(job.copy, request.library, request.folders)
        before = library_copy.read(job.copy)

        def note(folder: str, was: str) -> None:
            with self._lock:
                job.replaced.append([folder, was])
                self._save_locked(job)

        install = cast(
            Callable[..., dict[str, object]], archive_install.install_archive
        )
        with (
            library_copy.opened(job.copy),
            working_with(_KeepsReplaced(note)),
            launching_on(optional_text(job.body, "platform")),
            staging_named(job.id),
        ):
            result = install(
                request.archive_path,
                **request.args,
                progress_cb=partial(self._stage, job),
                bytes_cb=partial(self._bytes, job),
                cancel=job.cancel,
            )
        return {
            "install": result,
            "changes": library_copy.diff(before, library_copy.read(job.copy)),
            "library_folder": request.library_folder,
        }

    def _placed(self, job: Job, result: dict[str, object]) -> None:
        with self._lock:
            job.result = result
            job.state = protocol.STATE_PLACED
            job.seen = self._clock()
            # Not needed again, and not kept on disk longer than needed.
            job.body = {}
            self._save_locked(job)
        _remove_file(job.copy)

    # -- after the app answered --------------------------------------------------

    def _delete_replaced(self, job: Job) -> list[str]:
        """Delete the replaced versions; the folders that could not go."""
        served = self.config.served()
        kept: list[str] = []
        for folder, _was in job.replaced:
            if not os.path.isdir(folder):
                continue
            trash = archive_install.trash_root_for(folder, served)
            if (
                not within(folder, served, strictly=True)
                or not trash
                or not archive_install.defer_remove_tree(folder, trash)
            ):
                _log.error("Could not delete the previous version in %s", folder)
                kept.append(folder)
        return kept

    def _put_back(self, job: Job) -> None:
        """A folder under a name that wLib hides gets the one it had."""
        for folder, was in job.replaced:
            hidden = os.path.basename(folder).startswith(UNINSTALL_PREFIX)
            if hidden and not os.path.lexists(was):
                try:
                    os.rename(folder, was)
                except OSError as exc:
                    _log.error("Could not put %s back: %s", was, exc)

    def _delete_archive(self, job: Job) -> list[str]:
        """Delete the installed archive; why that was not possible, if so."""
        if self.downloads.in_torrents(job.archive) or job.upload:
            # A torrent's files go with the torrent; a copied archive goes
            # with its folder when the job ends.
            return []
        roots = self.config.archive_roots()
        if not all(within(part, roots, strictly=True) for part in job.parts):
            return [
                "The archive was kept: it is not in a folder the remote worker "
                + "can change."
            ]
        try:
            for part in job.parts:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(part)
        except OSError as exc:
            return [f"Could not delete archive: {exc}"]
        return []

    # -- state --------------------------------------------------------------

    def _job_locked(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            if any(protocol.real(f) not in self._loaded for f in self.config.folders):
                # Its record may be in the folder that is not there yet: the
                # app asks again instead of taking the install for lost.
                raise JobError(
                    "A library folder is not available on the NAS yet.",
                    protocol.CODE_UNREACHABLE,
                    503,
                )
            raise JobError("No such job.", protocol.CODE_NOT_FOUND, 404)
        return job

    def _stage(self, job: Job, stage: str) -> None:
        with self._lock:
            job.stage = stage
            if stage == _MOVING_STAGE:
                job.moving = True
                # A restart from here must not start the install again.
                self._save_locked(job)

    def _bytes(self, job: Job, done: int, total: int) -> None:
        with self._lock:
            job.done = done
            job.total = total

    def _end(
        self,
        job: Job,
        state: str,
        *,
        result: dict[str, object] | None = None,
        error: dict[str, object] | None = None,
    ) -> None:
        with self._lock:
            job.state = state
            if result is not None:
                job.result = result
            job.error = error
            job.body = {}
            job.ended = self._clock()
            self.claims.release(job.id)
            self._save_locked(job)
        _remove_file(job.copy)
        self._drop_upload(job)

    def _drop_upload(self, job: Job) -> None:
        """Remove the folder a copied archive came in (once the job ended)."""
        heartbeat, job.heartbeat = job.heartbeat, None
        if heartbeat is not None:
            heartbeat.stop()
        if job.upload and os.path.isdir(job.upload):
            cleanup_staging_dir(job.upload)

    def _give_up_locked(self, job: Job) -> None:
        """The app did not come back: its library still has the old version."""
        _log.warning("Install job %s was not confirmed; it ends", job.id)
        install = protocol.as_dict((job.result or {}).get("install")) or {}
        error = _abandoned_error(str(install.get("destination") or ""))
        # Not from another thread meanwhile; _end() takes the lock itself.
        job.error = error
        job.state = protocol.STATE_FAILED

        def run() -> None:
            self._put_back(job)
            self.downloads.install_ended(job.archive, installed=False)
            self._end(job, protocol.STATE_FAILED, error=error)

        threading.Thread(target=run, name=f"end-{job.id[:8]}", daemon=True).start()

    def _expire_locked(self) -> None:
        now = self._clock()
        for job in list(self._jobs.values()):
            if (
                job.state == protocol.STATE_PLACED
                and now - job.seen > PLACED_WAIT_SECONDS
                and self.config.serves(job.folder)
            ):
                self._give_up_locked(job)
            elif job.ended and now - job.ended > KEEP_ENDED_SECONDS:
                del self._jobs[job.id]
                _remove_record(job)

    # -- saved jobs -----------------------------------------------------------

    def _save_locked(self, job: Job) -> None:
        """Write the job's record (the worker's user only)."""
        record: dict[str, object] = {
            "format": _RECORD_FORMAT,
            "id": job.id,
            "folder": job.folder,
            "state": job.state,
            "stage": job.stage,
            "moving": job.moving,
            "result": job.result,
            "error": job.error,
            "seen": job.seen,
            "ended": job.ended,
            "upload": job.upload,
        }
        if job.state not in protocol.ENDED_STATES:
            # Never the password: the record is in the library folder.
            args = protocol.as_dict(job.body.get("args")) or {}
            record["protected"] = bool(args.pop("password", None))
            record["body"] = {**job.body, "args": args} if job.body else {}
            record["claims"] = self.claims.held(job.id)
            record["archive"] = job.archive
            record["parts"] = job.parts
            record["replaced"] = job.replaced
        path = os.path.join(job.records, f"{job.id}.json")
        try:
            if not self.config.mounted(job.records):
                raise OSError(f"{job.folder} is not mounted")
            os.makedirs(job.records, mode=0o700, exist_ok=True)
            temp = f"{path}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
            os.replace(temp, path)
        except OSError as exc:
            # The install itself goes on; only a restart would lose it.
            _log.error("Could not save job %s: %s", job.id, exc)

    def _records(self, folder: str) -> str:
        root = next((f for f in self.config.folders if within(folder, [f])), folder)
        return os.path.join(protocol.real(root), STATE_DIR, INSTALLS_DIR)

    def load(self) -> None:
        """Take up the saved jobs of each library folder once it is there. First
        called when the worker has its port: no other worker runs them then."""
        fresh = {protocol.real(f) for f in self.config.served()} - self._loaded
        if fresh:
            # An install that starts again asks which files a torrent seeds.
            self.downloads.tick()
        for real in sorted(fresh):
            if self._load_folder(real):
                self._loaded.add(real)

    def _load_folder(self, real: str) -> bool:
        """False when a saved job has to wait for another folder."""
        records = self._records(real)
        try:
            names = sorted(os.listdir(records))
        except FileNotFoundError:
            return True
        except OSError as exc:
            _log.error("Could not read the saved installs: %s", exc)
            # Asking again does not help against another uid's private folder.
            return isinstance(exc, PermissionError)
        complete = True
        saved: list[Mapping[str, object]] = []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(records, name)
            try:
                with open(path, encoding="utf-8") as handle:
                    record = cast(object, json.load(handle))
            except (OSError, ValueError) as exc:
                _log.error("Could not read the saved job %s: %s", path, exc)
                continue
            if isinstance(record, Mapping):
                saved.append(cast(Mapping[str, object], record))
                # Before any starts: an install sweeps old copies in the folder.
                _keep_live(str(saved[-1].get("upload") or ""))
        for record in saved:
            if self._waits(record):
                complete = False
                # Nothing else may change its game's files meanwhile.
                self._hold_again(str(record.get("id") or ""), record)
            else:
                self._resume(record, real)
        return complete

    def _waits(self, record: Mapping[str, object]) -> bool:
        """Whether a saved job needs a configured folder that is not there yet."""
        body = protocol.as_dict(record.get("body")) or {}
        args = protocol.as_dict(body.get("args")) or {}
        library = protocol.as_dict(body.get("library")) or {}
        needed = [
            str(body.get("archive_path") or ""),
            str(args.get("library_folder") or ""),
            *library_copy.exe_paths(library),
        ]
        away = self.config.unavailable()
        return any(within(p, away) or not self.config.mounted(p) for p in needed if p)

    def _resume(self, record: Mapping[str, object], root: str) -> None:
        """Take a saved job up again after a worker restart."""
        job_id = str(record.get("id") or "")
        if not job_id or job_id in self._jobs:
            return
        folder = str(record.get("folder") or "")
        if not within(folder, [root]):
            folder = root
        job = Job(job_id, folder, self._records(root))
        job.state = str(record.get("state") or "")
        job.stage = str(record.get("stage") or "")
        job.moving = record.get("moving") is True
        job.archive = str(record.get("archive") or "")
        job.parts = protocol.str_list(record.get("parts"))
        job.replaced = [
            pair
            for item in cast(list[object], record.get("replaced") or [])
            if len(pair := protocol.str_list(item)) == 2
        ]
        job.result = protocol.as_dict(record.get("result"))
        job.error = protocol.as_dict(record.get("error"))
        job.ended = _number(record.get("ended"), 0.0)
        # Restarts do not make an abandoned install look fresh, but its app
        # gets an hour: it could not reach a worker that was off.
        now = self._clock()
        job.seen = max(
            _number(record.get("seen"), now), now - PLACED_WAIT_SECONDS + 3600
        )
        job.upload = str(record.get("upload") or "")
        job.body = protocol.as_dict(record.get("body")) or {}
        if job.upload and not _upload_name_ok(job.upload, folder):
            job.upload = ""  # never remove what is not a copy folder
        with self._lock:
            self._jobs[job.id] = job
        if job.state in protocol.ENDED_STATES:
            if not job.ended:
                job.ended = self._clock()
            self._drop_upload(job)
            return
        known = record.get("format") == _RECORD_FORMAT
        if known and job.state == protocol.STATE_PLACING:
            self._resume_placing(job, record)
        elif known and job.state == protocol.STATE_PLACED:
            self._hold_all(job, record)
            _log.info("Install job %s waits for its app again", job.id)
        else:
            self._end(job, protocol.STATE_FAILED, error=_interrupted_error(folder))

    def _resume_placing(self, job: Job, record: Mapping[str, object]) -> None:
        if job.moving:
            result = self._rescued(job)
            if result is None:
                _log.error("Job %s stopped while it moved files into place", job.id)
                error = _interrupted_error(job.folder)
                self._end(job, protocol.STATE_FAILED, error=error)
                return
            _log.warning("Job %s stopped while it cleaned up", job.id)
            self._hold_all(job, record)
            self._placed(job, result)
            return
        if record.get("protected") is True:
            # Its password was not saved: the app asks again.
            self._end(
                job,
                protocol.STATE_FAILED,
                error={
                    "error": "The remote worker restarted during the install "
                    + "of a password-protected archive. Install it again.",
                    "error_code": protocol.CODE_INTERRUPTED,
                },
            )
            return
        try:
            request = self._parse_place(job.body)
            self.claims.claim(job.id, request.paths, request.names)
        except JobError as exc:
            self._end(
                job,
                protocol.STATE_FAILED,
                error={"error": str(exc), "error_code": exc.code},
            )
            return
        _log.info("Starting install job %s again after a restart", job.id)
        # What it unpacked before looks live for a while, and takes the room.
        left = os.path.join(glob.escape(job.folder), f"{STAGING_PREFIX}{job.id}*")
        for marker in glob.glob(left + STAGING_ALIVE_SUFFIX, include_hidden=True):
            with contextlib.suppress(OSError):
                os.remove(marker)
        job.stage = ""
        self._launch_place(job, request)

    def _rescued(self, job: Job) -> dict[str, object] | None:
        """Job.result of an install that stopped after it wrote its copy of the
        library, so only its clean-up is missing; None when it had not."""
        args = protocol.as_dict(job.body.get("args")) or {}
        library = protocol.as_dict(job.body.get("library")) or {}
        if not os.path.isfile(job.copy):
            return None
        try:
            with tempfile.TemporaryDirectory(prefix="wlib-library-") as folder:
                fresh = os.path.join(folder, "before.db")
                library_copy.create(fresh, library, [])
                before = library_copy.read(fresh)
            after = library_copy.read(job.copy)
        except (OSError, ValueError, sqlite3.Error) as exc:
            _log.error("Could not read the library copy of %s: %s", job.id, exc)
            return None
        changes = library_copy.diff(before, after)
        game = library_copy.installed_game(changes, after)
        if game is None or not os.path.isfile(str(game.get("exe_path") or "")):
            return None
        exe_path = str(game["exe_path"])
        return {
            "install": {
                "success": True,
                "game_id": game["id"],
                "exe_path": exe_path,
                "destination": os.path.dirname(exe_path),
                "unmoved_targets": [],
                "removed_old": bool(job.replaced),
                "kept_old_folder_reason": ""
                if job.replaced
                else "The remote worker restarted before the clean-up, so nothing "
                + "of the previous version was removed.",
            },
            "changes": changes,
            "library_folder": str(args.get("library_folder") or ""),
        }

    def _hold_all(self, job: Job, record: Mapping[str, object]) -> None:
        """What a placed job held before the restart."""
        if job.upload:
            job.heartbeat = StagingHeartbeat(job.upload)
        self.downloads.install_started(job.archive, job.parts)
        self._hold_again(job.id, record)

    def _hold_again(self, job_id: str, record: Mapping[str, object]) -> None:
        """Claim what the saved job held; another job cannot have it."""
        held = cast(list[object], record.get("claims") or [[], []])
        paths, names = map(protocol.str_list, held)
        self.claims.claim(job_id, paths, names, force=True)


def _check_upload(
    upload: str, library_folder: str, source_kind: str, parts: Sequence[str]
) -> None:
    """A copied archive must sit in a copy folder directly in the library folder."""
    if (
        source_kind == "folder"
        or not _upload_name_ok(upload, protocol.real(library_folder))
        or not os.path.isdir(upload)
        or os.path.islink(upload)
        or not all(within(part, [upload], strictly=True) for part in parts)
    ):
        raise refused(f"{upload} is not a folder an archive was copied into.")


def _keep_live(upload: str) -> None:
    """Keep the archive copy of an install that waits from being cleaned up."""
    try:
        os.utime(upload + STAGING_ALIVE_SUFFIX)
    except OSError:
        pass


def _upload_name_ok(upload: str, real_folder: str) -> bool:
    name = os.path.basename(upload.rstrip(os.sep))
    return (
        name.startswith(UPLOAD_PREFIX)
        and protocol.real(os.path.dirname(upload.rstrip(os.sep))) == real_folder
    )


def _remove_record(job: Job) -> None:
    _remove_file(os.path.join(job.records, f"{job.id}.json"))


def _remove_file(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def _number(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def _abandoned_error(folder: str) -> dict[str, object]:
    return {
        "error": "The remote worker gave this install up: the app that started "
        + f"it was away for more than {int(PLACED_WAIT_SECONDS // 86400)} days. "
        + f"The new files are still in {folder}.",
        "error_code": protocol.CODE_ABANDONED,
    }


def _not_applied_error() -> dict[str, object]:
    return {
        "error": "The app could not add this install to its library.",
        "error_code": protocol.CODE_NOT_APPLIED,
    }


def _interrupted_error(folder: str) -> dict[str, object]:
    return {
        "error": "The remote worker stopped while it moved files in "
        + f"{folder}. Check the game's folder there before installing again.",
        "error_code": protocol.CODE_INTERRUPTED,
    }


def _folders_in(folder: str) -> list[str]:
    try:
        with os.scandir(folder) as scan:
            return [entry.path for entry in scan if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []

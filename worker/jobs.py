# SPDX-License-Identifier: GPL-3.0-or-later
"""Install jobs on the worker: place, then finish or undo.

A job holds its library folder from the start of place_files() until
finish_install() or undo_placement() is done, so two installs never share
a folder: each install starts by deleting leftover staging folders.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

from core import archive_install
from core.archive_install import (
    ArchiveInstallError,
    InstallContext,
    PlacedInstall,
    RecordedInstall,
    finish_install,
    is_trash_name,
    place_files,
    undo_placement,
)
from core.archive_volumes import volume_set
from core.game_mods import MODS_BUSY
from core.remote import protocol
from core.remote.protocol import within
from worker import inbox
from worker.common import JobError, WorkerConfig
from worker.downloads import Downloads
from worker.mods import ModJobs

_log = logging.getLogger("wlib.worker")

_MARKER_RE = re.compile(re.escape(protocol.MARKER_PREFIX) + r"[0-9a-f]{32}")

# A place job that nobody polled for this long is cancelled: the app that
# started it is gone and would never record it.
ABANDON_SECONDS = 120.0
# A placed install that got neither finish nor undo for this long is closed
# by the worker: undone when the app never started its database write, else
# finished without removing anything (the old version and archive stay, the
# mods go back on), so the folder is free again and nothing is half done.
PLACED_ABANDON_SECONDS = 600.0
# Finished jobs are forgotten after this long.
KEEP_ENDED_SECONDS = 3600.0
# Stages before the library changes; cancel works during these.
CANCELLABLE_STAGES = frozenset(
    {
        "",
        "preparing",
        "extracting",
        "copying",
        "fixing permissions",
        "turning mods off",
        "carrying saves",
    }
)


@dataclass
class Job:
    id: str
    folder: str
    # Resolved folders of the installed version (its mods are inside).
    games: list[str] = field(default_factory=list)
    state: str = protocol.STATE_PLACING
    stage: str = ""
    done: int = 0
    total: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)
    placed: PlacedInstall | None = None
    # The app said it is writing its database for this install.
    recording: bool = False
    # The worker stopped the job because its app stopped checking on it.
    abandoned: bool = False
    result: dict[str, object] | None = None
    error: dict[str, object] | None = None
    created: float = field(default_factory=time.monotonic)
    seen: float = field(default_factory=time.monotonic)
    ended: float = 0.0

    def status(self) -> dict[str, object]:
        status: dict[str, object] = {
            "id": self.id,
            "state": self.state,
            "stage": self.stage,
            "done": self.done,
            "total": self.total,
            "cancellable": self.state == protocol.STATE_PLACING
            and self.stage in CANCELLABLE_STAGES
            and not self.cancel.is_set(),
        }
        if self.result is not None:
            status["result"] = self.result
        if self.error is not None:
            status.update(self.error)
        return status


def _text(body: Mapping[str, object], key: str) -> str:
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise JobError(f"{key} must be a string.", protocol.CODE_BAD_REQUEST)
    return value


def _optional_int(body: Mapping[str, object], key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise JobError(f"{key} must be a number.", protocol.CODE_BAD_REQUEST)
    return value


def _mapping(body: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = body.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise JobError(f"{key} must be an object.", protocol.CODE_BAD_REQUEST)
    return cast(Mapping[str, object], value)


def _launch_file_ok(path: str, folders: Sequence[str]) -> bool:
    """A launch file strictly inside a served folder; mods go next to it."""
    return within(path, folders, strictly=True) and within(
        os.path.dirname(path), folders
    )


class JobManager:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        downloads: Downloads | None = None,
    ) -> None:
        self.config: WorkerConfig = config
        self.downloads: Downloads = downloads or Downloads(config)
        self._clock: Callable[[], float] = clock
        self._lock: threading.Lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        # Resolved library folder -> id of the job holding it.
        self._busy: dict[str, str] = {}
        # Library folders whose leftover trash was looked for.
        self._swept: set[str] = set()
        self.mods: ModJobs = ModJobs(config, installing=self._installing, clock=clock)

    # -- requests ---------------------------------------------------------

    def hello(self) -> dict[str, object]:
        tools = {name: shutil.which(name) or "" for name in ("7zz", "7z", "unrar")}
        return {
            **protocol.identity(),
            "served_folders": list(self.config.served()),
            "inbox": list(self.config.inboxes()),
            # Configured but not there now (a locked or unmounted share).
            "unavailable_folders": self.config.unavailable(),
            "tools": tools,
            "downloads": self.downloads.offer(),
        }

    def locate(self, body: Mapping[str, object]) -> dict[str, object]:
        """Where an app put its marker file: a served folder or one directly
        in it. Looks twice, since a share can show a new file a moment late."""
        name = _text(body, "name")
        if not _MARKER_RE.fullmatch(name):
            raise JobError("Not a marker file.", protocol.CODE_BAD_REQUEST)
        for wait in (0.0, 0.5):
            time.sleep(wait)
            for folder in self.config.served():
                if os.path.lexists(os.path.join(folder, name)):
                    return {"folder": folder}
                try:
                    with os.scandir(folder) as scan:
                        inner = [
                            e.path for e in scan if e.is_dir(follow_symlinks=False)
                        ]
                except OSError:
                    continue
                for path in inner:
                    if os.path.lexists(os.path.join(path, name)):
                        return {"folder": path}
        return {"folder": ""}

    def start_place(self, body: Mapping[str, object]) -> Job:
        archive_path = _text(body, "archive_path")
        library_folder = _text(body, "library_folder")
        source_kind = _text(body, "source_kind") or "archive"
        if source_kind not in ("archive", "folder"):
            raise JobError("Unknown source_kind.", protocol.CODE_BAD_REQUEST)
        if source_kind == "folder" and not self.downloads.in_torrents(archive_path):
            raise JobError(
                "Only folders of the worker's own torrents can be installed.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        if not within(library_folder, self.config.served()):
            raise JobError(
                f"{library_folder} is not a library folder this worker serves.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        if not within(archive_path, self.config.archive_roots()):
            raise JobError(
                f"{archive_path} is not in a folder this worker can read.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        volumes = volume_set(archive_path) if source_kind == "archive" else None
        if volumes is not None and not all(
            not os.path.islink(part) and within(part, self.config.archive_roots())
            for part in volumes.parts
        ):
            raise JobError(
                "A part of this archive is not in a folder this worker can read.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        context = InstallContext.from_json(_mapping(body, "context"))
        self._check_context(context)
        game_id = _optional_int(body, "game_id")
        target_id = _optional_int(body, "target_id")
        folder = protocol.real(library_folder)
        with self._lock:
            self._expire_locked()
            holder = self._busy.get(folder)
            if holder is not None:
                raise JobError(
                    "Another install into this library folder is running.",
                    protocol.CODE_BUSY,
                    409,
                )
            job = Job(id=uuid.uuid4().hex, folder=folder)
            job.created = job.seen = self._clock()
            self._jobs[job.id] = job
            self._busy[folder] = job.id
            job.games = [
                protocol.real(os.path.dirname(path))
                for path in [
                    str((context.game or {}).get("exe_path") or ""),
                    *(str(t.get("exe_path") or "") for t in context.targets),
                ]
                if path.strip()
            ]
        if any(self.mods.busy(game) for game in job.games):
            with self._lock:
                del self._jobs[job.id]
                del self._busy[folder]
            raise JobError(MODS_BUSY, protocol.CODE_BUSY, 409)

        # Held until the install is over, so a torrent that stops seeding
        # meanwhile does not delete the files under it.
        self.downloads.install_started(archive_path)

        def run() -> None:
            try:
                placed = place_files(
                    archive_path,
                    context=context,
                    library_folder=library_folder,
                    pattern=_text(body, "pattern"),
                    title=_text(body, "title"),
                    version=_text(body, "version"),
                    creator=_text(body, "creator"),
                    engine=_text(body, "engine"),
                    game_id=game_id,
                    target_id=target_id,
                    progress_cb=lambda stage: self._stage(job, stage),
                    bytes_cb=lambda done, total: self._bytes(job, done, total),
                    cancel=job.cancel,
                    source_kind=source_kind,
                    exe_relpath=_text(body, "exe_relpath"),
                    password=_text(body, "password"),
                )
            except BaseException as exc:
                if not isinstance(exc, ArchiveInstallError):
                    _log.exception("Placing job %s failed", job.id)
                error = protocol.error_payload(exc)
                if job.abandoned:
                    error = _abandoned_error()
                self.downloads.install_ended(archive_path, installed=False)
                self._end(job, protocol.STATE_FAILED, error=error)
                return
            with self._lock:
                job.placed = placed
                job.result = placed.to_json()
                job.state = protocol.STATE_PLACED
                job.seen = self._clock()

        threading.Thread(target=run, name=f"place-{job.id[:8]}", daemon=True).start()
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

    def undo(self, job_id: str, body: Mapping[str, object]) -> dict[str, object]:
        """undo_placement() for a placed job; returns {"kept_new"}."""
        library_updated = body.get("library_updated") is True
        new_default_exe = _text(body, "new_default_exe")
        raw_error = body.get("new_default_error")
        new_default_error = None if raw_error is None else str(raw_error)
        with self._lock:
            job = self._job_locked(job_id)
            placed = self._placed_locked(job)
            job.state = protocol.STATE_FINISHING
        if new_default_exe and not _launch_file_ok(
            new_default_exe, self.config.served()
        ):
            # The mods stay with the previous version instead.
            _log.error("Undo: %s is not in a served library folder", new_default_exe)
            new_default_error = (
                f"{new_default_exe} is not in a folder the install worker serves."
            )
            new_default_exe = ""
        try:
            kept_new = undo_placement(
                placed,
                library_updated=library_updated,
                new_default_exe=new_default_exe,
                new_default_error=new_default_error,
            )
        except OSError as exc:
            _log.error("Undo of job %s failed: %s", job.id, exc)
            self.downloads.install_ended(placed.archive_path, installed=False)
            self._end(
                job,
                protocol.STATE_FAILED,
                error={"error": str(exc), "error_code": protocol.CODE_UNDO_FAILED},
            )
            raise JobError(str(exc), protocol.CODE_UNDO_FAILED, 500) from exc
        self.downloads.install_ended(placed.archive_path, installed=False)
        result: dict[str, object] = {"kept_new": kept_new}
        self._end(job, protocol.STATE_UNDONE, result=result)
        return result

    def recording(self, job_id: str) -> dict[str, object]:
        """The app is about to write its database for this placed install."""
        with self._lock:
            job = self._job_locked(job_id)
            _ = self._placed_locked(job)
            job.recording = True
            job.seen = self._clock()
            return job.status()

    def start_finish(self, job_id: str, body: Mapping[str, object]) -> Job:
        recorded = RecordedInstall.from_json(_mapping(body, "recorded"))
        remove_old = body.get("remove_old") is not False
        delete_archive = body.get("delete_archive") is True
        with self._lock:
            job = self._job_locked(job_id)
            placed = self._placed_locked(job)
            job.state = protocol.STATE_FINISHING
            job.seen = self._clock()
        # What the worker may not do is left undone rather than refused: the
        # finish still runs, so the mods go back on.
        remove_old, delete_archive, notes = self._check_finish(
            placed, recorded, remove_old, delete_archive
        )
        self._run_finish(job, placed, recorded, remove_old, delete_archive, notes)
        return job

    def _run_finish(
        self,
        job: Job,
        placed: PlacedInstall,
        recorded: RecordedInstall,
        remove_old: bool,
        delete_archive: bool,
        notes: Sequence[str] = (),
    ) -> None:
        def run() -> None:
            try:
                result = finish_install(
                    placed,
                    recorded,
                    remove_old=remove_old,
                    delete_archive=delete_archive,
                    progress_cb=lambda stage: self._stage(job, stage),
                )
            except BaseException as exc:
                _log.exception("Finishing job %s failed", job.id)
                self.downloads.install_ended(placed.archive_path, installed=True)
                self._end(job, protocol.STATE_FAILED, error=protocol.error_payload(exc))
                return
            if notes:
                kept = str(result.get("kept_old_folder_reason") or "")
                result = {
                    **result,
                    "kept_old_folder_reason": " ".join([*notes, kept]).strip(),
                }
            # An archive from an inbox folder leaves the inbox list.
            # A torrent's files stay with the torrent.
            if not self.downloads.in_torrents(placed.archive_path):
                moved = inbox.move_installed(self.config, placed)
                if moved:
                    result = {**result, "archive_moved_to": moved}
            self.downloads.install_ended(placed.archive_path, installed=True)
            self._end(job, protocol.STATE_DONE, result=result)

        threading.Thread(target=run, name=f"finish-{job.id[:8]}", daemon=True).start()

    def delete_trash(self, body: Mapping[str, object]) -> dict[str, object]:
        """Delete one wLib trash folder (`.wlib-trash-<ns>`) in the background.

        Only a folder with that name, directly in a folder inside a served
        library folder, is accepted: this endpoint cannot delete anything else.
        """
        path = _text(body, "path")
        name = os.path.basename(path.rstrip(os.sep))
        parent = os.path.dirname(path.rstrip(os.sep))
        if (
            not is_trash_name(name)
            or not within(parent, self.config.served())
            or protocol.real(path) != os.path.join(protocol.real(parent), name)
        ):
            raise JobError(
                f"{path} is not a wLib trash folder in a served library folder.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        resolved = os.path.join(protocol.real(parent), name)
        if not os.path.isdir(resolved) or os.path.islink(resolved):
            raise JobError(f"{path} was not found.", protocol.CODE_NOT_FOUND, 404)
        archive_install.delete_trash_here(resolved)
        return {"accepted": True}

    def sweep_trash(self) -> int:
        """Restart deletes of trash folders an interrupted delete left behind,
        in each library folder once it is there (at start, or when a locked
        share is unlocked later)."""
        fresh = [f for f in self.config.served() if f not in self._swept]
        self._swept.update(fresh)
        return sum(archive_install.sweep_trash(folder) for folder in fresh)

    def _installing(self, root: str) -> bool:
        """Whether an install is replacing the game in `root` (resolved)."""
        with self._lock:
            return any(root in self._jobs[i].games for i in self._busy.values())

    def expire(self) -> None:
        self.mods.expire()
        with self._lock:
            self._expire_locked()
        _ = self.sweep_trash()

    # -- checks -----------------------------------------------------------

    def _check_context(self, context: InstallContext) -> None:
        """Refuse an update whose previous version is outside the served folders."""
        folders = self.config.served()
        game = context.game or {}
        paths = [str(game.get("exe_path") or "")]
        paths.extend(str(t.get("exe_path") or "") for t in context.targets)
        for path in paths:
            if path.strip() and not within(path, folders, strictly=True):
                raise JobError(
                    f"{path} is not in a library folder this worker serves.",
                    protocol.CODE_PATH_REFUSED,
                    403,
                )
        # Other library folders mean nothing here; the ones the worker sees
        # still decide where the previous install and the trash are.
        context.library_folders = [
            folder for folder in context.library_folders if within(folder, folders)
        ]

    def _check_finish(
        self,
        placed: PlacedInstall,
        recorded: RecordedInstall,
        remove_old: bool,
        delete_archive: bool,
    ) -> tuple[bool, bool, list[str]]:
        """remove_old and delete_archive as the worker may do them, with notes."""
        folders = self.config.served()
        notes: list[str] = []
        exe = recorded.new_default_exe
        if exe and not _launch_file_ok(exe, folders):
            _log.error("Finish: %s is not in a served library folder", exe)
            recorded.new_default_exe = ""
            recorded.new_default_error = (
                f"{exe} is not in a folder the install worker serves."
            )
        if remove_old:
            for root in (placed.old_backup, placed.old_install):
                if root and not within(root, folders, strictly=True):
                    remove_old = False
                    notes.append(
                        f"The previous version was kept: {root} is not inside a "
                        + "library folder the install worker serves."
                    )
                    break
        if delete_archive and self.downloads.in_torrents(placed.archive_path):
            delete_archive = False
        if delete_archive:
            parts: Sequence[str] = placed.archive_parts or [placed.archive_path]
            if not all(
                within(part, self.config.archive_roots(), strictly=True)
                for part in parts
            ):
                delete_archive = False
                notes.append(
                    "The archive was kept: it is not in a folder the install "
                    + "worker can change."
                )
        return remove_old, delete_archive, notes

    # -- state --------------------------------------------------------------

    def _job_locked(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobError("No such job.", protocol.CODE_NOT_FOUND, 404)
        return job

    def _placed_locked(self, job: Job) -> PlacedInstall:
        if job.state != protocol.STATE_PLACED or job.placed is None:
            raise JobError(
                f"The job is {job.state}, not placed.", protocol.CODE_WRONG_STATE, 409
            )
        return job.placed

    def _stage(self, job: Job, stage: str) -> None:
        with self._lock:
            job.stage = stage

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
            job.placed = None
            job.ended = self._clock()
            if self._busy.get(job.folder) == job.id:
                del self._busy[job.folder]

    def _close_abandoned_locked(self, job: Job, placed: PlacedInstall) -> None:
        job.abandoned = True
        job.state = protocol.STATE_FINISHING
        if job.recording:
            # The app's database may name the new version: keep it, keep the
            # old one and the archive too, and turn the mods back on.
            _log.warning("Job %s was not finished; closing it safely", job.id)
            self._run_finish(
                job,
                placed,
                RecordedInstall(),
                remove_old=False,
                delete_archive=False,
                notes=["The app stopped before finishing; nothing was removed."],
            )
            return
        _log.warning("Job %s was not recorded; undoing it", job.id)

        def run() -> None:
            try:
                _ = undo_placement(placed, library_updated=False)
            except BaseException as exc:
                _log.error("Undoing abandoned job %s failed: %s", job.id, exc)
            self.downloads.install_ended(placed.archive_path, installed=False)
            self._end(job, protocol.STATE_UNDONE, error=_abandoned_error())

        threading.Thread(target=run, name=f"undo-{job.id[:8]}", daemon=True).start()

    def _expire_locked(self) -> None:
        now = self._clock()
        for job in list(self._jobs.values()):
            if (
                job.state == protocol.STATE_PLACING
                and now - job.seen > ABANDON_SECONDS
                and not job.cancel.is_set()
            ):
                _log.warning("Job %s was not polled; cancelling it", job.id)
                job.abandoned = True
                job.cancel.set()
            elif (
                job.state == protocol.STATE_PLACED
                and job.placed is not None
                and now - job.seen > PLACED_ABANDON_SECONDS
            ):
                self._close_abandoned_locked(job, job.placed)
            elif job.ended and now - job.ended > KEEP_ENDED_SECONDS:
                del self._jobs[job.id]


def _abandoned_error() -> dict[str, object]:
    return {
        "error": "The install worker stopped this install: the app stopped "
        + "checking on it.",
        "error_code": protocol.CODE_ABANDONED,
    }


def configured_folders(raw: str) -> list[str]:
    """Folders from an os.pathsep-separated list, as absolute paths."""
    return [
        os.path.abspath(os.path.expanduser(part.strip()))
        for part in raw.split(os.pathsep)
        if part.strip()
    ]

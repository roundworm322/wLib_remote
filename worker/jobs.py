# SPDX-License-Identifier: GPL-3.0-or-later
"""Install jobs on the worker: place, then finish or undo.

An install runs to its end on the worker whether or not its app is there.
The app that started it may sleep, close or crash: once it is back it reads
the job's state, writes its library database and asks for the finish. Each
job is saved in its library folder (`.wlib-worker/installs/<id>.json`, the
worker's user only), so a worker restart goes on where it stopped:

- placing: the install starts again from the archive (an install stopped
  while it moved the new version into place is reported instead, since
  running it again could not tell the two versions apart);
- placed: it waits for its app again;
- finishing: the finish runs again (an undo that stopped is reported).

A placed install waits PLACED_WAIT_SECONDS for its app; then the worker
closes it safely (see _close_abandoned_locked()).

Two jobs never work on the same game's files: a job claims the previous
version's folder and the new game's title in its library folder (see
worker.common.Claims). Other installs into the same library folder run side
by side; their staging folders are marked live, so the cleanup at the start
of one leaves the others alone.
"""

from __future__ import annotations

import dataclasses
import json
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
    UPLOAD_PREFIX,
    ArchiveInstallError,
    InstallContext,
    PlacedInstall,
    RecordedInstall,
    StagingHeartbeat,
    archive_support_gaps,
    cleanup_staging_dir,
    finish_install,
    is_trash_name,
    place_files,
    undo_placement,
)
from core.archive_volumes import volume_set
from core.game_mods import MODS_BUSY, UpdateCarry
from core.remote import protocol
from core.remote.protocol import within
from worker import inbox
from worker.common import (
    Claims,
    JobError,
    WorkerConfig,
    mapping,
    optional_integer,
    optional_text,
    permission_hint,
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

# Where each library folder keeps the worker's records of its installs.
STATE_DIR = ".wlib-worker"
INSTALLS_DIR = "installs"
# A placed install whose app has not been back for this long is closed by the
# worker: undone when the app never started its database write, else
# finished without removing anything (the old version and archive stay, the
# mods go back on), so nothing is left half done. Long enough for a laptop
# that is away for a few days.
PLACED_WAIT_SECONDS = 7 * 24 * 3600.0
# Ended jobs are kept this long, so an app that was away learns how its
# install ended.
KEEP_ENDED_SECONDS = 7 * 24 * 3600.0
# How often leftover staging folders (crashed installs, archive copies whose
# device stopped) are removed once they are no longer live.
STAGING_SWEEP_SECONDS = 3600.0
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
# place_files() stages after which a stopped install cannot simply start
# again: the previous version may already have been renamed.
_LATE_STAGES = frozenset({"moving into place", "updating library"})


@dataclass
class Job:
    id: str
    folder: str
    state: str = protocol.STATE_PLACING
    stage: str = ""
    done: int = 0
    total: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)
    placed: PlacedInstall | None = None
    # The app said it is writing its database for this install.
    recording: bool = False
    # The worker stopped the job because its app was away too long.
    abandoned: bool = False
    result: dict[str, object] | None = None
    error: dict[str, object] | None = None
    created: float = field(default_factory=time.time)
    seen: float = field(default_factory=time.time)
    ended: float = 0.0
    # The place request, to start again after a worker restart. Its
    # password is never saved, and dropped once the files are placed.
    body: dict[str, object] = field(default_factory=dict)
    # A folder the app copied the archive into (core/remote/upload.py),
    # removed when the job ends, however it ends.
    upload: str = ""
    heartbeat: StagingHeartbeat | None = None
    # What runs after placed: "finish", "close" (the worker closes an
    # abandoned job) or "undo", with what it needs.
    action: str = ""
    recorded: dict[str, object] | None = None
    finish: dict[str, object] | None = None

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


@dataclass
class _PlaceRequest:
    archive_path: str
    library_folder: str
    source_kind: str
    context: InstallContext
    game_id: int | None
    target_id: int | None
    upload: str
    # Folders and names the job claims (see worker.common.Claims).
    paths: list[str]
    names: list[str]


def _launch_file_ok(path: str, folders: Sequence[str]) -> bool:
    """A launch file strictly inside a served folder; mods go next to it."""
    return within(path, folders, strictly=True) and within(
        os.path.dirname(path), folders
    )


def carry_to_json(carry: UpdateCarry | None) -> dict[str, object] | None:
    """The mods an update turned off, as JSON (None when there were none)."""
    return None if carry is None else dataclasses.asdict(carry)


def carry_from_json(data: object) -> UpdateCarry | None:
    if not isinstance(data, Mapping):
        return None
    raw = cast(Mapping[str, object], data)

    def strings(value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(item) for item in cast(list[object], value)]

    def paths(value: object) -> dict[str, list[str]]:
        if not isinstance(value, Mapping):
            return {}
        return {
            str(key): strings(item)
            for key, item in cast(Mapping[object, object], value).items()
        }

    game_id, mod_count = raw.get("game_id"), raw.get("mod_count")
    if not isinstance(game_id, int) or not isinstance(mod_count, int):
        return None
    return UpdateCarry(
        root=str(raw.get("root") or ""),
        game_id=game_id,
        enabled=strings(raw.get("enabled")),
        replaced=paths(raw.get("replaced")),
        mod_count=mod_count,
        previous_restore=strings(raw.get("previous_restore")),
        changed=paths(raw.get("changed")),
    )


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
        # What running jobs (installs and moves) hold.
        self.claims: Claims = Claims()
        # Library folders whose leftover trash was looked for.
        self._swept: set[str] = set()
        self.mods: ModJobs = ModJobs(config, installing=self._installing, clock=clock)
        # Library folders whose saved jobs were read.
        self._loaded: set[str] = set()
        self._staging_swept: float | None = None
        # The last write check: (when, result). Each hello would otherwise
        # create a file in every folder.
        self._write_check: tuple[float, list[dict[str, str]]] | None = None
        self._load_new_folders()

    # -- requests ---------------------------------------------------------

    def hello(self) -> dict[str, object]:
        tools = {name: shutil.which(name) or "" for name in ("7zz", "7z", "unrar")}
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
            "tools": tools,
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
        request = self._parse_place(body)
        folder = protocol.real(request.library_folder)
        # The app names the job, so it can remember it before asking.
        job_id = optional_text(body, "id") or uuid.uuid4().hex
        if not _JOB_ID_RE.fullmatch(job_id):
            raise JobError("The install id is not valid.", protocol.CODE_BAD_REQUEST)
        job = Job(id=job_id, folder=folder, body=dict(body))
        job.upload = request.upload
        with self._lock:
            if job_id in self._jobs:
                raise JobError(
                    "This install was already started.", protocol.CODE_WRONG_STATE, 409
                )
            self._expire_locked()
            self._claim_locked(job.id, request.paths, request.names)
            job.created = job.seen = self._clock()
            self._jobs[job.id] = job
        # Taken first, then checked, as a mod change does it the other way
        # round: of two that start together at least one sees the other.
        if self.mods.holds(request.paths):
            with self._lock:
                del self._jobs[job.id]
                self.claims.release(job.id)
            raise JobError(MODS_BUSY, protocol.CODE_BUSY, 409)
        with self._lock:
            self._save_locked(job)
        self._launch_place(job, request)
        return job

    def claim(self, owner: str, paths: list[str], names: list[str]) -> None:
        """Hold game folders for another kind of job (a move); JobError if taken."""
        with self._lock:
            self._claim_locked(owner, paths, names)

    def release(self, owner: str) -> None:
        with self._lock:
            self.claims.release(owner)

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
        new_default_exe = optional_text(body, "new_default_exe")
        raw_error = body.get("new_default_error")
        new_default_error = None if raw_error is None else str(raw_error)
        with self._lock:
            job = self._job_locked(job_id)
            placed = self._placed_locked(job)
            job.state = protocol.STATE_FINISHING
            job.action = "undo"
            self._save_locked(job)
        if new_default_exe and not _launch_file_ok(
            new_default_exe, self.config.served()
        ):
            # The mods stay with the previous version instead.
            _log.error("Undo: %s is not in a served library folder", new_default_exe)
            new_default_error = (
                f"{new_default_exe} is not in a folder the remote worker serves."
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
            self._save_locked(job)
            return job.status()

    def start_finish(self, job_id: str, body: Mapping[str, object]) -> Job:
        recorded = RecordedInstall.from_json(mapping(body, "recorded"))
        remove_old = body.get("remove_old") is not False
        delete_archive = body.get("delete_archive") is True
        with self._lock:
            job = self._job_locked(job_id)
            placed = self._placed_locked(job)
        # What the worker may not do is left undone rather than refused: the
        # finish still runs, so the mods go back on.
        remove_old, delete_archive, notes = self._check_finish(
            job, placed, recorded, remove_old, delete_archive
        )
        with self._lock:
            # Placed again only if another finish or undo did not start
            # while the checks ran.
            placed = self._placed_locked(job)
            job.state = protocol.STATE_FINISHING
            job.seen = self._clock()
            job.action = "finish"
            job.recorded = recorded.to_json()
            job.finish = {
                "remove_old": remove_old,
                "delete_archive": delete_archive,
                "notes": list(notes),
            }
            self._save_locked(job)
        self._run_finish(job, placed, recorded, remove_old, delete_archive, notes)
        return job

    def delete_trash(self, body: Mapping[str, object]) -> dict[str, object]:
        """Delete one wLib trash folder (`.wlib-trash-<ns>`) in the background.

        Only a folder with that name, directly in a folder inside a served
        library folder, is accepted: this endpoint cannot delete anything else.
        """
        path = optional_text(body, "path")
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

    def expire(self) -> None:
        self.mods.expire()
        with self._lock:
            self._expire_locked()
        _ = self.sweep_trash()
        self._load_new_folders()
        now = time.monotonic()
        if (
            self._staging_swept is None
            or now - self._staging_swept > STAGING_SWEEP_SECONDS
        ):
            self._staging_swept = now
            for folder in self.config.served():
                _ = archive_install.cleanup_stale_staging(folder)

    # -- place ----------------------------------------------------------------

    def _parse_place(self, body: Mapping[str, object]) -> _PlaceRequest:
        archive_path = optional_text(body, "archive_path")
        library_folder = optional_text(body, "library_folder")
        source_kind = optional_text(body, "source_kind") or "archive"
        upload = optional_text(body, "upload")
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
        if upload:
            parts = volumes.parts if volumes is not None else [archive_path]
            _check_upload(upload, library_folder, source_kind, parts)
        context = InstallContext.from_json(mapping(body, "context"))
        self._check_context(context)
        game = context.game or {}
        exe_paths = [str(game.get("exe_path") or "")]
        exe_paths.extend(str(t.get("exe_path") or "") for t in context.targets)
        paths = sorted(
            {protocol.real(os.path.dirname(p)) for p in exe_paths if p.strip()}
        )
        title = optional_text(body, "title").strip().casefold()
        names = [f"{protocol.real(library_folder)}\0{title}"]
        return _PlaceRequest(
            archive_path=archive_path,
            library_folder=library_folder,
            source_kind=source_kind,
            context=context,
            game_id=optional_integer(body, "game_id"),
            target_id=optional_integer(body, "target_id"),
            upload=upload,
            paths=paths,
            names=names,
        )

    def _launch_place(self, job: Job, request: _PlaceRequest) -> None:
        body = job.body
        if job.upload and job.heartbeat is None:
            # Kept live until the job ends: no cleanup takes the archive.
            job.heartbeat = StagingHeartbeat(job.upload)
        # Held until the install is over, so a torrent that stops seeding
        # meanwhile does not delete the files under it.
        self.downloads.install_started(request.archive_path)

        def run() -> None:
            try:
                placed = place_files(
                    request.archive_path,
                    context=request.context,
                    library_folder=request.library_folder,
                    pattern=optional_text(body, "pattern"),
                    title=optional_text(body, "title"),
                    version=optional_text(body, "version"),
                    creator=optional_text(body, "creator"),
                    engine=optional_text(body, "engine"),
                    game_id=request.game_id,
                    target_id=request.target_id,
                    progress_cb=lambda stage: self._stage(job, stage),
                    bytes_cb=lambda done, total: self._bytes(job, done, total),
                    cancel=job.cancel,
                    source_kind=request.source_kind,
                    exe_relpath=optional_text(body, "exe_relpath"),
                    password=optional_text(body, "password"),
                    # Older apps send none: then the worker's own system.
                    platform=optional_text(body, "platform") or None,
                )
            except BaseException as exc:
                if not isinstance(exc, ArchiveInstallError):
                    _log.exception("Placing job %s failed", job.id)
                self.downloads.install_ended(request.archive_path, installed=False)
                self._end(job, protocol.STATE_FAILED, error=_failure(exc))
                return
            with self._lock:
                job.placed = placed
                job.result = placed.to_json()
                job.state = protocol.STATE_PLACED
                job.seen = self._clock()
                # Not needed again, and not kept on disk longer than needed.
                _ = job.body.pop("password", None)
                self._save_locked(job)

        threading.Thread(target=run, name=f"place-{job.id[:8]}", daemon=True).start()

    # -- finish -----------------------------------------------------------------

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
                self._end(job, protocol.STATE_FAILED, error=_failure(exc))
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

    def _installing(self, root: str) -> bool:
        """Whether an install or a move holds the game in `root` (resolved);
        the mod changes of worker/mods.py wait for it."""
        with self._lock:
            return bool(self.claims.clash([root], []))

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
        job: Job,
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
                f"{exe} is not in a folder the remote worker serves."
            )
        if remove_old:
            for root in (placed.old_backup, placed.old_install):
                if root and not within(root, folders, strictly=True):
                    remove_old = False
                    notes.append(
                        f"The previous version was kept: {root} is not inside a "
                        + "library folder the remote worker serves."
                    )
                    break
        if delete_archive and (
            self.downloads.in_torrents(placed.archive_path) or job.upload
        ):
            # A torrent's files go with the torrent; a copied archive goes
            # with its folder when the job ends.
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

    def _claim_locked(self, owner: str, paths: list[str], names: list[str]) -> None:
        holder = self.claims.clash(paths, names)
        if holder:
            raise JobError(
                "Another install or move of this game is running.",
                protocol.CODE_BUSY,
                409,
            )
        self.claims.claim(owner, paths, names)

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
            if stage in _LATE_STAGES:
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
            job.placed = None
            job.ended = self._clock()
            self.claims.release(job.id)
            self._save_locked(job)
        self._drop_upload(job)

    def _drop_upload(self, job: Job) -> None:
        """Remove the folder a copied archive came in (once the job ended)."""
        heartbeat, job.heartbeat = job.heartbeat, None
        if heartbeat is not None:
            heartbeat.stop()
        if job.upload and os.path.isdir(job.upload):
            cleanup_staging_dir(job.upload)

    def _close_abandoned_locked(self, job: Job, placed: PlacedInstall) -> None:
        job.abandoned = True
        job.state = protocol.STATE_FINISHING
        if job.recording:
            # The app's database may name the new version: keep it, keep the
            # old one and the archive too, and turn the mods back on.
            _log.warning("Job %s was not finished; closing it safely", job.id)
            notes = ["The app stopped before finishing; nothing was removed."]
            job.action = "close"
            job.recorded = RecordedInstall().to_json()
            job.finish = {"remove_old": False, "delete_archive": False, "notes": notes}
            self._save_locked(job)
            self._run_finish(
                job,
                placed,
                RecordedInstall(),
                remove_old=False,
                delete_archive=False,
                notes=notes,
            )
            return
        _log.warning("Job %s was not recorded; undoing it", job.id)
        job.action = "undo"
        self._save_locked(job)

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
                job.state == protocol.STATE_PLACED
                and job.placed is not None
                and now - job.seen > PLACED_WAIT_SECONDS
            ):
                self._close_abandoned_locked(job, job.placed)
            elif job.ended and now - job.ended > KEEP_ENDED_SECONDS:
                del self._jobs[job.id]
                _remove_record(job)

    # -- saved jobs -----------------------------------------------------------

    def _save_locked(self, job: Job) -> None:
        """Write the job's record (the worker's user only)."""
        record: dict[str, object] = {
            "id": job.id,
            "folder": job.folder,
            "state": job.state,
            "stage": job.stage,
            "recording": job.recording,
            "abandoned": job.abandoned,
            "result": job.result,
            "error": job.error,
            "created": job.created,
            "seen": job.seen,
            "ended": job.ended,
            "upload": job.upload,
        }
        if job.state not in protocol.ENDED_STATES:
            # Never the password: the record is in the library folder.
            record["body"] = {k: v for k, v in job.body.items() if k != "password"}
            record["protected"] = bool(job.body.get("password"))
            record["action"] = job.action
            record["recorded"] = job.recorded
            record["finish"] = job.finish
            if job.placed is not None:
                record["placed"] = job.placed.to_json()
                record["carry"] = carry_to_json(job.placed.mod_carry)
        folder = os.path.join(job.folder, STATE_DIR, INSTALLS_DIR)
        path = os.path.join(folder, f"{job.id}.json")
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            temp = f"{path}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
            os.replace(temp, path)
        except OSError as exc:
            # The install itself goes on; only a restart would lose it.
            _log.error("Could not save job %s: %s", job.id, exc)

    def _load_new_folders(self) -> None:
        """Read the saved jobs of each library folder once it is there."""
        for folder in self.config.served():
            real = protocol.real(folder)
            if real in self._loaded:
                continue
            self._loaded.add(real)
            records = os.path.join(real, STATE_DIR, INSTALLS_DIR)
            try:
                names = sorted(os.listdir(records))
            except OSError:
                continue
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
                    self._resume(cast(Mapping[str, object], record), real)

    def _resume(self, record: Mapping[str, object], folder: str) -> None:
        """Take a saved job up again after a worker restart."""
        job_id = str(record.get("id") or "")
        if not job_id or job_id in self._jobs:
            return
        job = Job(id=job_id, folder=folder)
        job.state = str(record.get("state") or "")
        job.stage = str(record.get("stage") or "")
        job.recording = record.get("recording") is True
        job.abandoned = record.get("abandoned") is True
        job.result = protocol.as_dict(record.get("result"))
        job.error = protocol.as_dict(record.get("error"))
        job.created = _number(record.get("created"), self._clock())
        job.ended = _number(record.get("ended"), 0.0)
        # Restarts do not make an abandoned install look fresh.
        job.seen = _number(record.get("seen"), self._clock())
        job.upload = str(record.get("upload") or "")
        job.body = protocol.as_dict(record.get("body")) or {}
        job.action = str(record.get("action") or "")
        job.recorded = protocol.as_dict(record.get("recorded"))
        job.finish = protocol.as_dict(record.get("finish"))
        if job.upload and not _upload_name_ok(job.upload, folder):
            job.upload = ""  # never remove what is not a copy folder
        with self._lock:
            self._jobs[job.id] = job
        if job.state in protocol.ENDED_STATES:
            if not job.ended:
                job.ended = self._clock()
            self._drop_upload(job)
            return
        if job.state == protocol.STATE_PLACING:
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
            self._resume_placing(job)
        elif job.state == protocol.STATE_PLACED:
            self._resume_placed(job, record)
        elif job.state == protocol.STATE_FINISHING:
            self._resume_finishing(job, record)
        else:
            self._end(job, protocol.STATE_FAILED, error=_interrupted_error(folder))

    def _resume_placing(self, job: Job) -> None:
        if job.stage in _LATE_STAGES:
            _log.error("Job %s stopped while it moved files into place", job.id)
            self._end(job, protocol.STATE_FAILED, error=_interrupted_error(job.folder))
            return
        try:
            request = self._parse_place(job.body)
            with self._lock:
                self._claim_locked(job.id, request.paths, request.names)
        except JobError as exc:
            self._end(
                job,
                protocol.STATE_FAILED,
                error={"error": str(exc), "error_code": exc.code},
            )
            return
        _log.info("Starting install job %s again after a restart", job.id)
        job.stage = ""
        self._launch_place(job, request)

    def _resume_placed(self, job: Job, record: Mapping[str, object]) -> None:
        placed = PlacedInstall.from_json(protocol.as_dict(record.get("placed")) or {})
        placed.mod_carry = carry_from_json(record.get("carry"))
        job.placed = placed
        if job.upload:
            job.heartbeat = StagingHeartbeat(job.upload)
        self.downloads.install_started(placed.archive_path)
        try:
            request = self._parse_place(job.body)
            paths, names = request.paths, request.names
        except JobError:
            paths, names = [], []
        with self._lock:
            # Placed files are there: they stay claimed even when the
            # request no longer checks out (a library folder renamed).
            self.claims.claim(job.id, paths, names)
            self._save_locked(job)
        _log.info("Install job %s waits for its app again", job.id)

    def _resume_finishing(self, job: Job, record: Mapping[str, object]) -> None:
        placed = PlacedInstall.from_json(protocol.as_dict(record.get("placed")) or {})
        placed.mod_carry = carry_from_json(record.get("carry"))
        if job.action not in ("finish", "close") or not placed.destination:
            # An undo that stopped part way cannot tell which version is where.
            self._end(job, protocol.STATE_FAILED, error=_interrupted_error(job.folder))
            return
        if job.upload:
            job.heartbeat = StagingHeartbeat(job.upload)
        finish = job.finish or {}
        notes = finish.get("notes")
        self.downloads.install_started(placed.archive_path)
        _log.info("Finishing install job %s again after a restart", job.id)
        self._run_finish(
            job,
            placed,
            RecordedInstall.from_json(job.recorded or {}),
            remove_old=finish.get("remove_old") is True,
            delete_archive=finish.get("delete_archive") is True,
            notes=[str(n) for n in cast(list[object], notes)]
            if isinstance(notes, list)
            else [],
        )


def _check_upload(
    upload: str, library_folder: str, source_kind: str, parts: Sequence[str]
) -> None:
    """A copied archive must sit in a copy folder directly in the library folder."""
    if (
        source_kind != "archive"
        or not _upload_name_ok(upload, protocol.real(library_folder))
        or not os.path.isdir(upload)
        or os.path.islink(upload)
        or not all(within(part, [upload], strictly=True) for part in parts)
    ):
        raise JobError(
            f"{upload} is not a folder an archive was copied into.",
            protocol.CODE_PATH_REFUSED,
            403,
        )


def _upload_name_ok(upload: str, real_folder: str) -> bool:
    name = os.path.basename(upload.rstrip(os.sep))
    return (
        name.startswith(UPLOAD_PREFIX)
        and protocol.real(os.path.dirname(upload.rstrip(os.sep))) == real_folder
    )


def _remove_record(job: Job) -> None:
    path = os.path.join(job.folder, STATE_DIR, INSTALLS_DIR, f"{job.id}.json")
    try:
        os.remove(path)
    except OSError:
        pass


def _number(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def _abandoned_error() -> dict[str, object]:
    return {
        "error": "The remote worker stopped this install: the app that "
        + f"started it was away for more than {int(PLACED_WAIT_SECONDS // 86400)} days.",
        "error_code": protocol.CODE_ABANDONED,
    }


def _interrupted_error(folder: str) -> dict[str, object]:
    return {
        "error": "The remote worker stopped while it moved files in "
        + f"{folder}. Check the game's folder there before installing again.",
        "error_code": protocol.CODE_INTERRUPTED,
    }


def configured_folders(raw: str) -> list[str]:
    """Folders from an os.pathsep-separated list, as absolute paths."""
    return [
        os.path.abspath(os.path.expanduser(part.strip()))
        for part in raw.split(os.pathsep)
        if part.strip()
    ]

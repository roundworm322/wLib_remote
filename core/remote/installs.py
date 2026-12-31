# SPDX-License-Identifier: GPL-3.0-or-later
"""The app's side of a remote install: the worker does the file work.

install_archive_remote() runs like core.archive_install.install_archive():
same arguments, same result, same exceptions. The worker runs that function
itself, on a copy of what it reads from the library (library_copy.py); this
device then writes what it changed into the library, and confirms, so that
the worker deletes the old version. installer() picks it or install_archive()
for each install.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import sqlite3
import sys
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from typing import Required, TypedDict, Unpack

from core import archive_install
from core.archive_install import (
    ArchivePasswordRequired,
    build_destination,
    ArchiveInstallError,
    in_torrent_area,
    install_archive,
    resolve_old_version_choice,
    single_file_name,
)
from core.remote import library_copy, pending, protocol, upload
from core.remote.connection import WorkerClient
from core.remote.settings import (
    away_folders,
    configured_client,
    hello,
    known_folders,
    lexically_within,
    outside_worker,
)
from core.remote.share_cache import refresh_folders, wait_until_seen
from core.remote.protocol import WorkerError, as_dict, str_list, within

_log = logging.getLogger("wlib.remote")

POLL_SECONDS = 0.5
_active_lock = threading.Lock()
_active_jobs = 0
# How long polling may fail in a row before the install gives up on the worker.
LOST_WORKER_SECONDS = 60.0


def active() -> bool:
    """Whether an install on a worker is running in this process."""
    with _active_lock:
        return _active_jobs > 0


def _set_active(delta: int) -> None:
    global _active_jobs
    with _active_lock:
        _active_jobs += delta


class WorkerLost(ArchiveInstallError):
    """The worker stopped answering while this device waited on it."""


class InstallContinues(archive_install.InstallContinues):
    """The install goes on on the worker; this device finishes it later."""

    def __init__(
        self,
        title: str,
        *,
        cancelled: bool = False,
        reason: str = "The NAS stopped answering.",
    ) -> None:
        name = title.strip() or "The game"
        super().__init__(
            f"{reason} "
            + (
                "wLib cancels the install there as soon as it answers again."
                if cancelled
                else "The NAS goes on with the install, and wLib adds "
                + f"{name} to your library when it is done."
            )
        )


class RetryLater(Exception):
    """The worker cannot be reached now: try this install again later."""


def _poll(
    client: WorkerClient,
    job_id: str,
    *,
    until: Sequence[str],
    progress_cb: Callable[[str], None] | None,
    bytes_cb: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    """Follow a job until it reaches one of `until` (or fails); its last status.

    Raises WorkerLost when the worker does not answer for LOST_WORKER_SECONDS
    (a laptop that sleeps does not count them: the clock stops with it).
    """
    last_stage = ""
    last_bytes: tuple[int, int] | None = None
    cancel_sent = False
    failing_since: float | None = None
    while True:
        if cancel is not None and cancel.is_set() and not cancel_sent:
            try:
                _ = client.cancel(job_id)
                cancel_sent = True
            except WorkerError as exc:
                _log.warning("Could not cancel worker job: %s", exc)
        try:
            status = client.status(job_id)
            failing_since = None
        except WorkerError as exc:
            if exc.code == protocol.CODE_NOT_FOUND:
                raise ArchiveInstallError(
                    f"Lost the remote worker: {exc} The install may not be complete."
                ) from exc
            now = time.monotonic()
            failing_since = failing_since or now
            if (
                exc.code != protocol.CODE_UNREACHABLE
                or now - failing_since > LOST_WORKER_SECONDS
            ):
                # The job goes on there; resume.py asks for it again.
                raise WorkerLost(str(exc)) from exc
            sleep(POLL_SECONDS)
            continue
        stage = str(status.get("stage") or "")
        if stage and stage != last_stage and progress_cb is not None:
            last_stage = stage
            try:
                progress_cb(stage)
            except Exception:
                pass
        done, total = status.get("done"), status.get("total")
        if (
            bytes_cb is not None
            and isinstance(done, int)
            and isinstance(total, int)
            and (done, total) != last_bytes
            and (done or total)
        ):
            last_bytes = (done, total)
            try:
                bytes_cb(done, total)
            except Exception:
                pass
        state = str(status.get("state") or "")
        if state == protocol.STATE_FAILED:
            protocol.raise_job_error(status)
        if state in until:
            return status
        sleep(POLL_SECONDS)


class InstallArgs(TypedDict, total=False):
    """install_archive()'s keyword arguments, which install_archive_remote()
    takes as they are."""

    library_folder: Required[str]
    pattern: Required[str]
    title: Required[str]
    version: str
    creator: str
    engine: str
    cover_image: str
    tags: str | list[str]
    site_tags: Sequence[str]
    rating: str
    lc_url: str
    lc_dismissed: str
    ownership: str
    collections: Sequence[str] | None
    screenshots: Sequence[str]
    game_id: int | None
    target_id: int | None
    mode: str | None
    version_name: str
    expected_destination: str
    part: str
    part_current: bool
    make_default: bool
    installed_part: str
    remove_old: bool
    old_version: str | None
    delete_archive: bool
    progress_cb: Callable[[str], None] | None
    bytes_cb: Callable[[int, int], None] | None
    cancel: threading.Event | None
    source_kind: str
    exe_relpath: str
    password: str
    keep_added_files: bool


# What stays on this device; the worker leaves the archive until confirmed.
_LOCAL_ARGS = frozenset({"progress_cb", "bytes_cb", "cancel", "delete_archive"})


def _install_here(archive_path: str, args: InstallArgs) -> dict[str, object]:
    readable = (known_folders() or ([], []))[1]
    if lexically_within(archive_path, readable) and not os.path.exists(archive_path):
        raise ArchiveInstallError(
            "This archive is only on the NAS, which cannot install into "
            + f"{args['library_folder']}. Choose a library folder on the NAS, or "
            + "download it on this device."
        )
    return install_archive(archive_path, **args)


def install_archive_remote(
    client: WorkerClient,
    archive_path: str,
    *,
    after: Mapping[str, object] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **args: Unpack[InstallArgs],
) -> dict[str, object]:
    """install_archive() with the file work on `client`'s worker.

    An archive on this device goes to the library folder's share first
    (core/remote/upload.py), then installs on the worker. Installs the worker
    cannot do (a torrent folder on this device, a previous version outside
    its folders) run here with install_archive(). Raises ArchiveInstallError
    when the worker is set up but unusable, and InstallContinues when it
    stopped answering after it took the install over: then core/remote/
    resume.py finishes the install later, and `after` (the caller's own
    data) goes to its on_installed hook.
    """
    library_folder = args["library_folder"]
    game_id = args.get("game_id")
    target_id = args.get("target_id")
    source_kind = args.get("source_kind", "archive")
    timeout = client.timeout
    if outside_worker(readable=(), served=[library_folder]):
        client.timeout = 5  # Likely this device's own folder: no long wait.
    try:
        info = hello(client)
    except WorkerError as exc:
        # An archive would be copied to the worker; a torrent's folder is
        # installed where it is.
        needed = [archive_path] if source_kind == "folder" else []
        if outside_worker(readable=needed, served=[library_folder]):
            _log.info("Installing here: %s", exc)
            return _install_here(archive_path, args)
        raise ArchiveInstallError(str(exc)) from exc
    finally:
        client.timeout = timeout
    # An invalid choice is refused before anything is sent.
    _ = resolve_old_version_choice(
        args.get("old_version"), args.get("remove_old", True)
    )
    library = library_copy.export(game_id)
    unavailable = str_list(info.get("unavailable_folders"))
    if lexically_within(library_folder, away_folders(unavailable, client.shares)):
        # Here it would go into the empty folder the share is mounted on.
        raise ArchiveInstallError(
            f"{library_folder} is not available on the NAS right now. Unlock or "
            + "mount it there and try again."
        )
    copy_parts = upload.parts_to_copy(
        info,
        archive_path=archive_path,
        library_folder=library_folder,
        exe_paths=library_copy.exe_paths(library),
        source_kind=source_kind,
    )
    if copy_parts is None:
        _log.info("The remote worker does not serve these paths; installing here")
        return _install_here(archive_path, args)
    if lexically_within(library_folder, str_list(info.get("absent_folders"))):
        raise ArchiveInstallError(
            f"{library_folder} is not mounted on this device now. Connect to the "
            + "NAS's share and try again."
        )

    if game_id is None and library_copy.in_library(args.get("lc_url", "")):
        raise ArchiveInstallError("This LewdCorner thread is already in the library.")
    if game_id is not None:
        _save_added_rpgm_plugins(game_id, target_id, args.get("mode"))
    progress_cb = args.get("progress_cb")
    bytes_cb = args.get("bytes_cb")
    cancel = args.get("cancel")
    copied: upload.CopiedArchive | None = None
    if copy_parts:
        _check_before_copying(archive_path, args)
        copied = upload.copy_archive(
            copy_parts,
            library_folder,
            # The worker cannot tell which part of the name wLib added here.
            name=single_file_name(archive_path) if source_kind == "file" else "",
            progress_cb=progress_cb,
            bytes_cb=bytes_cb,
            cancel=cancel,
        )
    # POST /v1/jobs/place, less the job id and the copy's folder.
    place: dict[str, object] = {
        "archive_path": copied.archive if copied is not None else archive_path,
        # The launch file is picked for this device's system.
        "platform": sys.platform,
        "args": {k: v for k, v in args.items() if k not in _LOCAL_ARGS},
        "library": library,
    }
    # From here on it goes on without this device; a copy does not.
    _set_active(1)
    try:
        return _run_remote(
            client,
            place,
            title=args["title"],
            game_id=game_id,
            copied=copied,
            delete_archive=args.get("delete_archive", False),
            progress_cb=progress_cb,
            bytes_cb=bytes_cb,
            cancel=cancel,
            after=after,
            sleep=sleep,
        )
    finally:
        _set_active(-1)


def _save_added_rpgm_plugins(
    game_id: int, target_id: int | None, mode: str | None
) -> None:
    """What install_archive() does first; the settings are on this device."""
    from core.database import get_game, get_game_launch_target
    from core.rpgm_plugins import save_added_entries

    game = get_game(game_id) or {}
    row: Mapping[str, object] = game
    if target_id is not None and mode not in ("version", "part"):
        row = get_game_launch_target(target_id) or {}
    exe = str(row.get("exe_path") or "").strip()
    folder = os.path.dirname(os.path.abspath(os.path.expanduser(exe))) if exe else ""
    if folder and os.path.isdir(folder):
        _ = save_added_entries(game, folder)


def _zip_needs_password(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return any(info.flag_bits & 0x1 for info in zf.infolist())
    except (OSError, zipfile.BadZipFile):
        return False  # Another format, or one the install reports on.


def _check_before_copying(archive_path: str, args: InstallArgs) -> None:
    """Refuse here what the worker would refuse once it has the whole archive."""
    if not args.get("password") and _zip_needs_password(archive_path):
        raise ArchivePasswordRequired()
    # An update may replace its folder, and the engine is known only inside.
    if args.get("game_id") is None and "{engine}" not in args["pattern"]:
        destination = build_destination(
            args["library_folder"],
            args["pattern"],
            args.get("creator", ""),
            args["title"],
            args.get("version", ""),
        )
        # Another device or the NAS may have just removed it.
        refresh_folders([os.path.dirname(destination)])
        if os.path.lexists(destination):
            raise ArchiveInstallError(
                f"The destination folder already exists: {destination}. Change the version or destination."
            )


def _run_remote(
    client: WorkerClient,
    place: dict[str, object],
    *,
    title: str,
    game_id: int | None,
    copied: upload.CopiedArchive | None,
    delete_archive: bool,
    progress_cb: Callable[[str], None] | None,
    bytes_cb: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    after: Mapping[str, object] | None,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    job_id = uuid.uuid4().hex
    entry = pending.PendingInstall(
        job=job_id,
        title=title,
        game_id=game_id,
        # A torrent's files go with the torrent, never here; a copied archive
        # goes with its folder on the worker.
        delete_archive=delete_archive
        and copied is None
        and not in_torrent_area(str(place["archive_path"])),
        after=dict(after or {}),
        originals=list(copied.originals) if delete_archive and copied else [],
        shares=[list(pair) for pair in client.shares],
    )
    # Remembered before it is asked for, so a crash right after the worker
    # took it leaves a job this device still follows; taken first, so the
    # background resume leaves it to this thread.
    _ = pending.claim(job_id)
    pending.save(entry)
    try:
        client.start_place(
            {
                **place,
                "id": job_id,
                "upload": copied.folder if copied is not None else "",
            }
        )
    except WorkerError as exc:
        if cancel is not None and cancel.is_set():
            entry.cancelled = True
            pending.save(entry)
        pending.release(job_id)
        if exc.code == protocol.CODE_UNREACHABLE:
            # The worker may have taken it before the answer was lost:
            # resume.py follows the entry, or reports that the NAS lacks it.
            if copied is not None:
                copied.hand_over()  # an unused copy is swept as a leftover
            raise InstallContinues(title, cancelled=entry.cancelled) from exc
        pending.remove(job_id)
        if copied is not None:
            copied.discard()
        raise ArchiveInstallError(str(exc)) from exc
    except BaseException:
        pending.release(job_id)
        raise
    if copied is not None:
        # The worker keeps the copy alive now and removes it when the job ends.
        copied.hand_over()
    try:
        try:
            status = _poll(
                client,
                job_id,
                until=(protocol.STATE_PLACED,),
                progress_cb=progress_cb,
                bytes_cb=bytes_cb,
                cancel=cancel,
                sleep=sleep,
            )
        except WorkerLost as exc:
            if cancel is not None and cancel.is_set():
                entry.cancelled = True
                pending.save(entry)
            raise InstallContinues(title, cancelled=entry.cancelled) from exc
        except BaseException:
            # Failed or cancelled on the worker: nothing is left to do.
            pending.remove(job_id)
            raise
        try:
            return complete_install(client, entry, status)
        except RetryLater as exc:
            raise InstallContinues(title, reason=str(exc)) from exc
    finally:
        pending.release(job_id)


def complete_install(
    client: WorkerClient,
    entry: pending.PendingInstall,
    status: Mapping[str, object],
    *,
    background: bool = False,
) -> dict[str, object]:
    """Write a placed install into the library and confirm it to the worker.

    `status` is the job's status: placed, or done for an entry whose
    confirmation was lost. Returns install_archive()'s result. Raises RetryLater
    when the library cannot be written yet; after that this device reports the
    install as done, and `entry.reported` lets resume.py only confirm it.
    """
    job_id = entry.job
    if entry.phase == pending.PHASE_PLACING:
        _apply(client, entry, status)
    result = entry.result or {}
    note = str(result.get("kept_old_folder_reason") or "")
    try:
        if str(status.get("state") or "") != protocol.STATE_DONE:
            status = client.confirm(
                job_id, applied=True, delete_archive=entry.delete_archive
            )
        ended = as_dict(status.get("result")) or {}
        kept = str_list(ended.get("kept"))
        if kept:
            result["removed_old"] = False
            note += f" Could not remove {', '.join(kept)}."
        note = f"{note} {ended.get('note') or ''}".strip()
        pending.remove(job_id)
        _delete_originals(entry.originals)
    except WorkerError as exc:
        # The library already has the new version; only the clean-up is missing.
        lost = exc.code == protocol.CODE_UNREACHABLE
        if lost and background:
            raise RetryLater(str(exc)) from exc
        _log.error("The worker could not clean up after the install: %s", exc)
        if lost:
            if result.get("removed_old"):
                note += (
                    " The NAS stopped answering; it removes the previous version "
                    + "when it answers again."
                )
            entry.reported = True
            pending.save(entry)
        else:
            note += f" The remote worker could not clean up after the install: {exc}"
            pending.remove(job_id)
    return {**result, "kept_old_folder_reason": note.strip()}


def _apply(
    client: WorkerClient, entry: pending.PendingInstall, status: Mapping[str, object]
) -> None:
    """Write what the install changed into the library: entry.result."""
    if status.get("state") != protocol.STATE_PLACED:
        pending.remove(entry.job)
        raise ArchiveInstallError(
            "The NAS closed this install while wLib was away. Install it again."
        )
    placed = as_dict(status.get("result")) or {}
    install = as_dict(placed.get("install")) or {}
    destination = str(install.get("destination") or "")
    if not _see_folders(
        str(placed.get("library_folder") or ""),
        destination,
        *filter(None, [str(install.get("exe_path") or "")]),
    ):
        # The share is not mounted here, or not where the paths say: the old
        # version must not go for a new one that this device cannot start.
        raise RetryLater(
            f"This device does not see {destination}. Is the share mounted?"
        )
    try:
        ids = library_copy.apply(
            entry.job, entry.game_id, as_dict(placed.get("changes")) or {}
        )
    except (library_copy.LibraryChanged, sqlite3.IntegrityError) as exc:
        with contextlib.suppress(WorkerError):
            _ = client.confirm(entry.job, applied=False)
        pending.remove(entry.job)
        raise ArchiveInstallError(f"{exc} The new files are in {destination}.") from exc
    except (sqlite3.Error, OSError) as exc:
        # Nothing was written, and the worker keeps everything until it was.
        raise RetryLater(f"The library could not be changed: {exc}.") from exc
    entry.result = as_dict(library_copy.renumbered(install, ids)) or {}
    entry.phase = pending.PHASE_RECORDED
    pending.save(entry)


def _delete_originals(parts: Sequence[str]) -> None:
    """Delete the archive this device copied to the NAS, as the user asked."""
    for part in parts:
        try:
            os.remove(part)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log.warning("Could not delete %s after the install: %s", part, exc)


InstallFn = Callable[..., dict[str, object]]


def _see_folders(library_folder: str, folder: str, *made: str) -> bool:
    """Let this device see what the worker put at `folder` (and above it),
    and wait until it sees `folder` and the files in `made`; False if not."""
    paths = [library_folder]
    current = folder
    while lexically_within(current, [library_folder]) and current not in paths:
        paths.append(current)
        current = os.path.dirname(current)
    refresh_folders(paths)
    return wait_until_seen([folder, *made])


def installer(local: InstallFn) -> InstallFn:
    """install_archive_remote() when this device has a worker set up, else `local`.

    Both take `after` (see install_archive_remote()); `local` never sees it.
    """
    client = configured_client()
    if client is None:

        def run_local(
            *args: object, after: object = None, **kwargs: object
        ) -> dict[str, object]:
            del after
            return local(*args, **kwargs)

        return run_local
    return functools.partial(install_archive_remote, client)


def delete_trash_on_worker(trash: str) -> bool:
    """Hand a `.wlib-trash-<ns>` folder to the worker; False to delete it here.

    Runs on the background thread that would delete the folder.
    """
    client = configured_client()
    known = known_folders()
    if client is None or (known and not lexically_within(trash, known[0])):
        return False
    try:
        _ = hello(client)
        client.delete_trash(trash)
    except Exception as exc:
        _log.info("Deleting %s here: %s", trash, exc)
        return False
    return True


# --- inbox -----------------------------------------------------------------


def nas_archives() -> dict[str, object]:
    """Archives waiting in the worker's inbox folders, for "Install from NAS"."""
    client = configured_client()
    if client is None:
        return {"success": False, "error": "No remote worker is set up."}
    try:
        _ = hello(client)
        listing = client.inbox()
    except WorkerError as exc:
        return {"success": False, "error": str(exc)}
    return {"success": True, **listing}


def inspect_on_worker(path: str, library_folder: str) -> dict[str, object] | None:
    """The worker's reading of an archive this device cannot see; None when
    no worker serves it (the dialog then reports it missing as before)."""
    client = configured_client()
    if client is None:
        return None
    try:
        info = hello(client)
    except WorkerError as exc:
        if outside_worker(readable=[path]):
            return None
        return {"success": False, "error": str(exc)}
    readable = [*str_list(info.get("served_folders")), *str_list(info.get("inbox"))]
    if not within(path, readable):
        return None
    try:
        return client.inspect_archive(path, library_folder)
    except WorkerError as exc:
        return {"success": False, "error": str(exc)}

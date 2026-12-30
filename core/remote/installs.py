# SPDX-License-Identifier: GPL-3.0-or-later
"""The app's side of a remote install: the worker does the file work.

install_archive_remote() runs like core.archive_install.install_archive():
same arguments, same result, same exceptions. The library database stays
here; the worker places the files, and finishes or undoes them on request.
installer() picks it or install_archive() for each install.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from typing import Required, TypedDict, Unpack, cast

from core import archive_install
from core.archive_install import (
    ArchivePasswordRequired,
    build_destination,
    ArchiveInstallError,
    absolute_game_path,
    gather_install_context,
    in_torrent_area,
    install_archive,
    install_result,
    prune_versions,
    record_install,
    resolve_old_version_choice,
    save_added_rpgm_plugins,
    save_prefix_settings,
    single_file_name,
)
from core.install_steps import PlacedInstall, RecordedInstall
from core.remote import pending, protocol, upload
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
        if state in (protocol.STATE_FAILED, protocol.STATE_UNDONE):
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
    old_version = resolve_old_version_choice(
        args.get("old_version"), args.get("remove_old", True)
    )
    context = gather_install_context(
        game_id,
        target_id,
        mode=args.get("mode"),
        version_name=args.get("version_name", ""),
        expected_destination=args.get("expected_destination", ""),
        part=args.get("part", ""),
        installed_part=args.get("installed_part", ""),
        keep_old=old_version in ("keep", "try"),
        keep_added_files=args.get("keep_added_files", True),
    )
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
        context=context,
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

    # The game's settings are on this device, and place_files() turns mods off.
    save_added_rpgm_plugins(context, target_id)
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
        "library_folder": library_folder,
        "pattern": args["pattern"],
        "title": args["title"],
        "version": args.get("version", ""),
        "creator": args.get("creator", ""),
        "engine": args.get("engine", ""),
        "game_id": game_id,
        "target_id": target_id,
        "source_kind": source_kind,
        "exe_relpath": args.get("exe_relpath", ""),
        "password": args.get("password", ""),
        # The launch file is picked for this device's system.
        "platform": sys.platform,
        "context": context.to_json(),
    }
    # record_install()'s arguments besides the placed install.
    record: dict[str, object] = {
        "cover_image": args.get("cover_image", ""),
        "tags": args.get("tags", ""),
        "site_tags": list(args.get("site_tags", ())),
        "rating": args.get("rating", ""),
        "lc_url": args.get("lc_url", ""),
        "lc_dismissed": args.get("lc_dismissed", ""),
        "ownership": args.get("ownership", ""),
        "collections": args.get("collections"),
        "screenshots": list(args.get("screenshots", ())),
        "part_current": args.get("part_current", False),
        "make_default": args.get("make_default", False),
        "installed_part": args.get("installed_part", ""),
        "try_old": old_version == "try",
    }
    # From here on it goes on without this device; a copy does not.
    _set_active(1)
    try:
        return _run_remote(
            client,
            place,
            record,
            copied=copied,
            remove_old=old_version == "remove",
            delete_archive=args.get("delete_archive", False),
            progress_cb=progress_cb,
            bytes_cb=bytes_cb,
            cancel=cancel,
            after=after,
            sleep=sleep,
        )
    finally:
        _set_active(-1)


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
    record: dict[str, object],
    *,
    copied: upload.CopiedArchive | None,
    remove_old: bool,
    delete_archive: bool,
    progress_cb: Callable[[str], None] | None,
    bytes_cb: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    after: Mapping[str, object] | None,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    job_id = uuid.uuid4().hex
    title = str(place["title"])
    raw_game_id = place.get("game_id")
    entry = pending.PendingInstall(
        job=job_id,
        title=title,
        game_id=raw_game_id if isinstance(raw_game_id, int) else None,
        record=record,
        finish={
            "remove_old": remove_old,
            # A torrent's files go with the torrent, never here; a copied
            # archive goes with its folder on the worker.
            "delete_archive": delete_archive
            and copied is None
            and not in_torrent_area(str(place["archive_path"])),
        },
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
            return complete_install(
                client, entry, status, progress_cb=progress_cb, sleep=sleep
            )
        except RetryLater as exc:
            raise InstallContinues(title, reason=str(exc)) from exc
    finally:
        pending.release(job_id)


def _already_recorded(placed: PlacedInstall) -> RecordedInstall | None:
    """The database row an interrupted write already added for a new game."""
    from core.database import get_all_games

    if placed.game_id is not None or not placed.exe_path:
        return None
    wanted = os.path.normpath(placed.exe_path)
    for row in get_all_games():
        if os.path.normpath(absolute_game_path(row.get("exe_path"))) == wanted:
            try:
                found = int(str(row.get("id")))
            except (TypeError, ValueError):
                continue
            return RecordedInstall(
                game_id=found,
                exe_path=placed.exe_path,
                guard={"removable": False, "reason": ""},
                new_default_exe=wanted,
            )
    return None


def complete_install(
    client: WorkerClient,
    entry: pending.PendingInstall,
    status: Mapping[str, object],
    *,
    progress_cb: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    background: bool = False,
) -> dict[str, object]:
    """Write the database for a placed install and have the worker finish it.

    `status` is the job's status: placed, or (for an entry that was
    recorded before) finishing or done. Returns install_archive()'s result.
    Raises RetryLater when the worker cannot be reached before the database is
    written; after that this device reports the install as done, and
    `entry.reported` lets resume.py only follow the worker's clean-up.
    """
    job_id = entry.job
    state = str(status.get("state") or "")
    if entry.phase in (pending.PHASE_PLACING, pending.PHASE_RECORDING):
        if state != protocol.STATE_PLACED:
            pending.remove(job_id)
            raise ArchiveInstallError(
                "The NAS closed this install while wLib was away. Install it again."
            )
        placed = PlacedInstall.from_json(as_dict(status.get("result")) or {})
        if not _see_folders(placed.library_folder, placed.destination):
            # The share is not mounted here: record_install() could not check
            # the launch files, whose old folder the worker then deletes.
            raise RetryLater(
                f"This device does not see {placed.destination}. Is the share mounted?"
            )
        entry.placed = placed.to_json()
        recorded = (
            _already_recorded(placed)
            if entry.phase == pending.PHASE_RECORDING
            else None
        )
        if recorded is None:
            entry.phase = pending.PHASE_RECORDING
            pending.save(entry)
            try:
                # Tells the worker the database may name the new version
                # from now on, so its files are never undone under it.
                client.recording(job_id)
            except WorkerError as exc:
                if exc.code == protocol.CODE_UNREACHABLE:
                    raise RetryLater(str(exc)) from exc
                pending.remove(job_id)
                raise ArchiveInstallError(
                    f"The remote worker refused the install: {exc}"
                ) from exc
            recorded = _record(client, entry, placed)
        entry.recorded = recorded.to_json()
        entry.phase = pending.PHASE_RECORDED
        pending.save(entry)
    else:
        placed = PlacedInstall.from_json(entry.placed or {})
        recorded = RecordedInstall.from_json(entry.recorded or {})

    finished: dict[str, object] = {}
    kept_reason = ""
    try:
        if state == protocol.STATE_PLACED:
            client.start_finish(
                job_id,
                {
                    "recorded": recorded.to_json(),
                    "remove_old": entry.finish.get("remove_old") is not False,
                    "delete_archive": entry.finish.get("delete_archive") is True,
                },
            )
        if state != protocol.STATE_DONE:
            status = _poll(
                client,
                job_id,
                until=(protocol.STATE_DONE,),
                progress_cb=progress_cb,
                bytes_cb=None,
                cancel=None,
                sleep=sleep,
            )
        finished = as_dict(status.get("result")) or {}
        kept_reason = str(finished.get("kept_old_folder_reason") or "")
        save_prefix_settings(recorded.game_id, finished.get("prefix_settings"))
        pending.remove(job_id)
        _ = _see_folders(
            placed.library_folder,
            os.path.dirname(recorded.exe_path),
            recorded.exe_path,
        )
    except (WorkerError, ArchiveInstallError) as exc:
        # The library already points at the new version; only the clean-up
        # after it is missing.
        lost = isinstance(exc, WorkerLost) or (
            isinstance(exc, WorkerError) and exc.code == protocol.CODE_UNREACHABLE
        )
        if lost and background:
            raise RetryLater(str(exc)) from exc
        _log.error("The worker could not finish the install: %s", exc)
        if lost:
            kept_reason = (
                "The NAS stopped answering; it removes the previous version "
                + "when it answers again."
            )
            entry.reported = True
            pending.save(entry)
        else:
            kept_reason = (
                f"The remote worker could not clean up after the install: {exc}"
            )
            pending.remove(job_id)
    if finished:
        _delete_originals(entry.originals)
    return install_result(
        placed,
        recorded,
        {
            **finished,
            **prune_versions(recorded),
            "kept_old_folder_reason": kept_reason,
        },
    )


def _record(
    client: WorkerClient, entry: pending.PendingInstall, placed: PlacedInstall
) -> RecordedInstall:
    """record_install() for a placed job; undoes it on the worker when that fails."""
    job_id = entry.job

    def undo(updated: bool, exe: str, error: str | None) -> str:
        try:
            kept_new, moved = client.undo(job_id, updated, exe, error)
            # record_install() saves where a Wine prefix is now.
            placed.prefixes["moved"] = moved
            return kept_new
        except WorkerError as exc:
            # Like a failed rename in undo_placement(): the error wins.
            raise OSError(
                f"The remote worker could not undo the install: {exc}"
            ) from exc

    args = entry.record
    raw_tags = args.get("tags")
    raw_collections = args.get("collections")
    try:
        return record_install(
            placed,
            cover_image=str(args.get("cover_image") or ""),
            tags=[str(t) for t in cast(list[object], raw_tags)]
            if isinstance(raw_tags, list)
            else str(raw_tags or ""),
            site_tags=str_list(args.get("site_tags")),
            rating=str(args.get("rating") or ""),
            lc_url=str(args.get("lc_url") or ""),
            lc_dismissed=str(args.get("lc_dismissed") or ""),
            ownership=str(args.get("ownership") or ""),
            collections=str_list(raw_collections)
            if raw_collections is not None
            else None,
            screenshots=str_list(args.get("screenshots")),
            part_current=args.get("part_current") is True,
            make_default=args.get("make_default") is True,
            installed_part=str(args.get("installed_part") or ""),
            try_old=args.get("try_old") is True,
            undo=undo,
        )
    except BaseException:
        # record_install() undid the files (or the worker will, unrecorded).
        pending.remove(job_id)
        raise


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

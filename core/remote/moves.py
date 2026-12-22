# SPDX-License-Identifier: GPL-3.0-or-later
"""Game moves between folders the remote worker serves, done on the worker.

To this device two shares are two filesystems, so a move between them
was a copy through it: every byte read and written over the network. The
worker copies next to its disks instead (or only renames, when both folders
are one filesystem there), and this device only updates its library.

The order keeps the library always naming a complete folder:

1. the worker copies the game into `<target>/.wlib-move-<ns>`; this device
   records that name first, so a crash leaves nothing behind (the next start
   has the worker remove it, see discard());
2. commit: the worker renames the copy (or the game folder) into place;
   this device records the move first, as a local rename does, so the next
   start settles a commit whose answer was lost (game_files
   finish_interrupted_renames(): for a copy, it keeps the folder the
   library names and deletes the other);
3. the library points at the new folder; when it cannot, the worker undoes
   the commit (revert);
4. the old folder goes to the trash, which the worker deletes too.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable

from core import game_files
from core.game_files import FilesContext, MoveJob, MoveOutcome
from core.remote import connection as remote_connection
from core.remote import settings as remote_settings
from core.remote import protocol
from core.remote.share_cache import refresh_folders, wait_until_seen
from core.remote.protocol import WorkerError, as_int

_log = logging.getLogger(__name__)

POLL_SECONDS = 0.5
# A worker that stops answering this long is given up on; the copy it made
# is removed on a later start.
LOST_WORKER_SECONDS = 120.0
# The worker no longer knows the move (it restarted): its copy is an orphan.
_GONE = "The NAS lost the move (it restarted?). The game stays where it was."
SLOW_MOVE = (
    "The NAS could not be reached, so the game was copied through this device "
    + "(slower)."
)
_LOST = (
    "The NAS stopped answering during the move. The game stays where it was; "
    + "the copy on the NAS is removed when it answers again."
)


def _named(path: str) -> str | None:
    """`path` under this device's name for the worker's library folder that
    holds it, None when none does. A game's folder comes resolved: on a mapped
    drive as its UNC path, below a link as the link's target."""
    known = remote_settings.known_folders()
    folders = known[0] if known is not None else []
    if remote_settings.lexically_within(path, folders):
        return path
    for folder in folders:
        if protocol.within(path, [folder]):
            rel = os.path.relpath(protocol.real(path), protocol.real(folder))
            return os.path.normpath(os.path.join(folder, rel))
    return None


def move_on_worker(
    job: MoveJob,
    root: str,
    dest: str,
    cancel: threading.Event,
    on_bytes: Callable[[int], None],
    set_total: Callable[[int], None],
    ctx: FilesContext | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> MoveOutcome | None:
    """Move `root` into `dest` on the worker; None to move it here."""
    source, target = _named(root), _named(dest)
    if source is None or target is None:
        return None
    client = remote_settings.configured_client()
    if client is None:
        return None
    try:
        _ = remote_settings.hello(client)
        status = client.start_move(source, target)
    except WorkerError as exc:
        if exc.code == protocol.CODE_WRONG_STATE:
            return MoveOutcome("skipped", game_files.TARGET_EXISTS)
        if exc.code == protocol.CODE_BUSY:
            return MoveOutcome("skipped", str(exc))
        if exc.code == protocol.CODE_UNREACHABLE:
            # The slow way through this device, with a warning.
            _log.warning("Moving %s here: %s", root, exc)
            return MoveOutcome("here", warning=SLOW_MOVE)
        if exc.code in (protocol.CODE_PATH_REFUSED, protocol.CODE_NOT_FOUND):
            # A worker that does not serve these folders after all.
            _log.info("Moving %s here: %s", root, exc)
            return None
        return MoveOutcome("failed", f"The NAS could not move the game: {exc}")
    outcome = _run(
        client, job, root, target, status, cancel, on_bytes, set_total, sleep, clock
    )
    if outcome.status == "moved" and status.get("mode") != "rename":
        # The old folder: to the trash, which the worker deletes as well.
        outcome.warning = game_files.trash_moved_root(root, ctx)
    return outcome


def _run(
    client: remote_connection.WorkerClient,
    job: MoveJob,
    root: str,
    dest: str,
    status: dict[str, object],
    cancel: threading.Event,
    on_bytes: Callable[[int], None],
    set_total: Callable[[int], None],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> MoveOutcome:
    from core.database import repoint_game_paths

    move_id = str(status.get("id") or "")
    # This device's own names: the worker answers with its resolved ones.
    temp = os.path.basename(str(status.get("temp") or ""))
    temp = temp and os.path.join(dest, temp)
    final = os.path.join(dest, os.path.basename(root))
    rename = status.get("mode") == "rename"
    if temp:
        with game_files._record_lock:  # pyright: ignore[reportPrivateUsage]
            game_files._active_records.add(temp)  # pyright: ignore[reportPrivateUsage]
        game_files.add_job("move", temp)
    keep_record = False
    try:
        outcome = _wait_ready(
            client, move_id, cancel, on_bytes, set_total, sleep, clock
        )
        if outcome is not None:
            keep_record = outcome.reason == _LOST or (
                outcome.reason == _GONE and temp != "" and not _discard(client, temp)
            )
            return outcome
        # Recorded first: the next start finishes (or undoes) a move whose
        # library update this device did not get to.
        record = game_files.add_rename(job.game_id, root, final, copy=not rename)
        with game_files._record_lock:  # pyright: ignore[reportPrivateUsage]
            game_files._active_records.add(final)  # pyright: ignore[reportPrivateUsage]
        error = _commit(client, move_id, root, temp, final, sleep, clock)
        if error is not None:
            if error.code == protocol.CODE_UNREACHABLE:
                # The commit may have happened: the records let the next
                # start settle it from the folders that are there then.
                keep_record = True
                return MoveOutcome("failed", _LOST)
            game_files.remove_rename(record)
            if error.code == protocol.CODE_NOT_FOUND:
                keep_record = temp != "" and not _discard(client, temp)
                return MoveOutcome("failed", _GONE)
            _cancel(client, move_id)
            if error.code == protocol.CODE_WRONG_STATE:
                return MoveOutcome("skipped", game_files.TARGET_EXISTS)
            return MoveOutcome("failed", f"The NAS could not move the game: {error}")
        # This device's share cache may not show the worker's change yet.
        refresh_folders([os.path.dirname(final), final, os.path.dirname(root)])
        _ = wait_until_seen([final])
        try:
            _ = repoint_game_paths(job.game_id, root, final)
        except Exception as exc:
            try:
                _ = client.move_action(move_id, "revert")
            except WorkerError as back_exc:
                # The record stays: the next start points the game at the
                # folder where it is now, or removes the copy it never took.
                _log.error("Could not undo the move of %s: %s", root, back_exc)
            else:
                game_files.remove_rename(record)
            return MoveOutcome("failed", f"Could not update the game's paths: {exc}")
        game_files.remove_rename(record)
    finally:
        if temp and not keep_record:
            game_files.remove_job("move", temp)
        with game_files._record_lock:  # pyright: ignore[reportPrivateUsage]
            game_files._active_records.discard(temp)  # pyright: ignore[reportPrivateUsage]
            game_files._active_records.discard(final)  # pyright: ignore[reportPrivateUsage]
    return MoveOutcome("moved")


def _wait_ready(
    client: remote_connection.WorkerClient,
    move_id: str,
    cancel: threading.Event,
    on_bytes: Callable[[int], None],
    set_total: Callable[[int], None],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> MoveOutcome | None:
    """None once the copy is ready, else how the move ended."""
    done = 0
    total = -1
    failing_since: float | None = None
    while True:
        if cancel.is_set():
            _cancel(client, move_id)
            return MoveOutcome("cancelled")
        try:
            status = client.move_status(move_id)
        except WorkerError as exc:
            if exc.code == protocol.CODE_NOT_FOUND:
                return MoveOutcome("failed", _GONE)
            if exc.code != protocol.CODE_UNREACHABLE:
                return MoveOutcome("failed", f"The NAS could not move the game: {exc}")
            now = clock()
            failing_since = now if failing_since is None else failing_since
            if now - failing_since > LOST_WORKER_SECONDS:
                return MoveOutcome("failed", _LOST)
            sleep(POLL_SECONDS)
            continue
        failing_since = None
        new_total = as_int(status.get("total"))
        if new_total != total and new_total > 0:
            total = new_total
            set_total(total)
        new_done = as_int(status.get("done"))
        if new_done > done:
            on_bytes(new_done - done)
            done = new_done
        state = status.get("state")
        if state == protocol.MOVE_READY:
            if cancel.is_set():
                _cancel(client, move_id)
                return MoveOutcome("cancelled")
            return None
        if state == protocol.MOVE_CANCELLED:
            if status.get("error"):
                # Not this device's cancel: the worker dropped the move.
                return MoveOutcome("failed", str(status.get("error")))
            return MoveOutcome("cancelled")
        if state == protocol.MOVE_FAILED:
            return MoveOutcome("failed", str(status.get("error") or "The move failed."))
        if state != protocol.MOVE_COPYING:
            return MoveOutcome("failed", f"The NAS reported the move as {state}.")
        sleep(POLL_SECONDS)


def _commit(
    client: remote_connection.WorkerClient,
    move_id: str,
    root: str,
    temp: str,
    final: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> WorkerError | None:
    """Commit the move; None once it is committed.

    When the answer is lost, asks the worker how the move stands until
    LOST_WORKER_SECONDS pass, and commits again if it was not. A worker that
    restarted no longer knows the move: the folders tell whether it was
    committed.
    """
    try:
        _ = client.move_action(move_id, "commit")
        return None
    except WorkerError as exc:
        if exc.code != protocol.CODE_UNREACHABLE:
            return exc
        lost = exc
    since = clock()
    while clock() - since <= LOST_WORKER_SECONDS:
        sleep(POLL_SECONDS)
        try:
            state = client.move_status(move_id).get("state")
            if state == protocol.MOVE_READY:
                _ = client.move_action(move_id, "commit")
                return None
        except WorkerError as exc:
            if exc.code == protocol.CODE_UNREACHABLE:
                continue
            if exc.code != protocol.CODE_NOT_FOUND:
                return exc
            refresh_folders([os.path.dirname(final), os.path.dirname(root)])
            source = temp or root
            if os.path.lexists(final) and not os.path.lexists(source):
                return None
            return exc
        if state == protocol.MOVE_COMMITTED:
            return None
        return WorkerError(f"The NAS reported the move as {state}.")
    return lost


def _cancel(client: remote_connection.WorkerClient, move_id: str) -> None:
    try:
        _ = client.move_action(move_id, "cancel")
    except WorkerError as exc:
        _log.info("Could not cancel move %s: %s", move_id, exc)


def _discard(client: remote_connection.WorkerClient, temp: str) -> bool:
    try:
        client.discard_move(temp)
    except WorkerError as exc:
        _log.info("Keeping the record of %s: %s", temp, exc)
        return False
    return True


def discard_on_worker(temp: str) -> bool | None:
    """Have the worker remove a move's copy that a crash left: True when it
    did, False to remove it here, None to keep the record (worker away)."""
    if _named(temp) is None:
        return False
    client = remote_settings.configured_client()
    if client is None:
        return False
    try:
        _ = remote_settings.hello(client)
        client.discard_move(temp)
    except WorkerError as exc:
        if exc.code == protocol.CODE_UNREACHABLE:
            _log.info("Keeping %s for later: %s", temp, exc)
            return None
        _log.info("Removing %s here: %s", temp, exc)
        return False
    return True

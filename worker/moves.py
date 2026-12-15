# SPDX-License-Identifier: GPL-3.0-or-later
"""Game moves between folders the worker serves.

To a device, two NFS exports are two filesystems, so a move between them is
a copy through the device: every byte twice over the network. The worker
does it next to the disks instead, and when both folders are one filesystem
on its side it only renames.

A move has two steps, so the app's library never names a folder that is not
complete:

1. POST /v1/moves: the worker copies the game into `<target>/.wlib-move-<ns>`
   (or, for a rename, only checks) and waits as "ready";
2. POST /v1/moves/<id>/commit: it renames the copy (or the game folder) to
   its final name; the app then points the library at it, and moves the old
   folder to the trash (deleted on the worker too, see /v1/trash).

/v1/moves/<id>/revert puts a committed move back when the library could not
take it; /v1/moves/<id>/cancel drops a move before its commit. Moves are not
saved: after a worker restart the app finds its move gone, and has the
copy removed with /v1/moves/discard (it keeps the copy's name for that).
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from core import archive_install, game_mods
from core.archive_install import (
    ArchiveInstallError,
    InstallCancelled,
    copy_tree_parallel,
    ensure_free_space,
    remove_tree_collect,
    tree_bytes,
)
from core.game_scan import MOVE_PREFIX
from core.remote import protocol
from core.remote.protocol import within
from worker.common import JobError, WorkerConfig
from worker.jobs import JobManager

_log = logging.getLogger("wlib.worker")

# The app asks for a move's status while it waits and commits at once; a
# move it stopped asking about this long ago is dropped (a copy that runs is
# cancelled), so its game and disk space are not held for nothing.
ABANDON_SECONDS = 600.0
ABANDONED_ERROR = (
    "The NAS dropped the move: wLib stopped asking about it for a while (the "
    + "device slept?). The game stays where it was."
)
# Ended moves are forgotten after this long.
KEEP_ENDED_SECONDS = 24 * 3600.0
# Files copied at the same time on the worker's own disks.
COPY_WORKERS = 4
_ENDED = frozenset(
    {
        protocol.MOVE_COMMITTED,
        protocol.MOVE_REVERTED,
        protocol.MOVE_FAILED,
        protocol.MOVE_CANCELLED,
    }
)


@dataclass
class Move:
    id: str
    source: str
    target: str
    final: str
    # "copy" or "rename".
    mode: str
    temp: str = ""
    state: str = protocol.MOVE_COPYING
    done: int = 0
    total: int = 0
    error: str = ""
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    seen: float = field(default_factory=time.time)
    ended: float = 0.0
    # Dropped because its app stopped asking about it, not cancelled by it.
    abandoned: bool = False

    def status(self) -> dict[str, object]:
        status: dict[str, object] = {
            "id": self.id,
            "state": self.state,
            "mode": self.mode,
            "temp": self.temp,
            "final": self.final,
            "done": self.done,
            "total": self.total,
        }
        if self.error:
            status["error"] = self.error
        elif self.abandoned:
            status["error"] = ABANDONED_ERROR
        return status


def _text(body: Mapping[str, object], key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str):
        raise JobError(f"{key} must be a string.", protocol.CODE_BAD_REQUEST)
    return value


def _refused(message: str) -> JobError:
    return JobError(message, protocol.CODE_PATH_REFUSED, 403)


class Moves:
    def __init__(
        self,
        config: WorkerConfig,
        jobs: JobManager,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config: WorkerConfig = config
        self._jobs: JobManager = jobs
        self._clock: Callable[[], float] = clock
        self._lock: threading.Lock = threading.Lock()
        self._moves: dict[str, Move] = {}

    def start(self, body: Mapping[str, object]) -> dict[str, object]:
        source = _text(body, "source").rstrip(os.sep)
        target = _text(body, "target").rstrip(os.sep)
        served = self.config.served()
        if not within(source, served, strictly=True):
            raise _refused(
                f"{source} is not inside a library folder this worker serves."
            )
        if not within(target, served):
            raise _refused(f"{target} is not in a library folder this worker serves.")
        if os.path.islink(source) or not os.path.isdir(source):
            raise _refused(f"{source} is not a folder.")
        if os.path.basename(source).startswith(".wlib-"):
            raise _refused(f"{source} is a folder of wLib's own.")
        source = protocol.real(source)
        target = protocol.real(target)
        if not os.path.isdir(target):
            raise JobError(f"{target} was not found.", protocol.CODE_NOT_FOUND, 404)
        if within(target, [source]):
            raise _refused("The destination is inside the game's folder.")
        final = os.path.join(target, os.path.basename(source))
        if os.path.lexists(final):
            raise JobError(
                "The target folder already exists.", protocol.CODE_WRONG_STATE, 409
            )
        try:
            same = _same_filesystem(source, target)
        except OSError as exc:
            raise JobError(str(exc), protocol.CODE_NOT_FOUND, 404) from exc
        move = Move(
            id=uuid.uuid4().hex,
            source=source,
            target=target,
            final=final,
            mode="rename" if same else "copy",
        )
        move.seen = self._clock()
        self._jobs.claim(move.id, [source, final], [])
        if self._jobs.mods.holds([source]):
            self._jobs.release(move.id)
            raise JobError(game_mods.MODS_BUSY, protocol.CODE_BUSY, 409)
        with self._lock:
            self._moves[move.id] = move
        if same:
            move.state = protocol.MOVE_READY
        else:
            move.temp = os.path.join(target, f"{MOVE_PREFIX}{time.time_ns()}")
            move.thread = threading.Thread(
                target=self._copy, args=(move,), name=f"move-{move.id[:8]}", daemon=True
            )
            move.thread.start()
        return move.status()

    def status(self, move_id: str) -> dict[str, object]:
        with self._lock:
            move = self._get_locked(move_id)
            move.seen = self._clock()
            return move.status()

    def cancel(self, move_id: str) -> dict[str, object]:
        with self._lock:
            move = self._get_locked(move_id)
        move.cancel.set()
        if move.thread is not None:
            move.thread.join(60)
        with self._lock:
            if move.state == protocol.MOVE_READY:
                self._end_locked(move, protocol.MOVE_CANCELLED)
                drop = move.temp
            else:
                drop = ""
            status = move.status()
        if drop:
            _drop(drop, self._trash_root(move.target))
        return status

    def commit(self, move_id: str) -> dict[str, object]:
        with self._lock:
            move = self._get_locked(move_id)
            if move.state != protocol.MOVE_READY:
                raise JobError(
                    f"The move is {move.state}, not ready.",
                    protocol.CODE_WRONG_STATE,
                    409,
                )
            if os.path.lexists(move.final):
                raise JobError(
                    "The target folder already exists.", protocol.CODE_WRONG_STATE, 409
                )
            try:
                os.rename(move.temp if move.mode == "copy" else move.source, move.final)
            except OSError as exc:
                raise JobError(
                    f"Could not move the folder: {exc}", protocol.CODE_INTERNAL, 500
                ) from exc
            self._end_locked(move, protocol.MOVE_COMMITTED)
            return move.status()

    def revert(self, move_id: str) -> dict[str, object]:
        """Undo a commit: the library could not take the new place."""
        with self._lock:
            move = self._get_locked(move_id)
            if move.state != protocol.MOVE_COMMITTED:
                raise JobError(
                    f"The move is {move.state}, not committed.",
                    protocol.CODE_WRONG_STATE,
                    409,
                )
            if move.mode == "rename":
                if os.path.lexists(move.source):
                    raise JobError(
                        f"{move.source} exists again; {move.final} was kept.",
                        protocol.CODE_WRONG_STATE,
                        409,
                    )
                try:
                    os.rename(move.final, move.source)
                except OSError as exc:
                    raise JobError(
                        f"Could not move the folder back: {exc}",
                        protocol.CODE_INTERNAL,
                        500,
                    ) from exc
            else:
                _drop(move.final, self._trash_root(move.target))
            move.state = protocol.MOVE_REVERTED
            return move.status()

    def discard(self, body: Mapping[str, object]) -> dict[str, object]:
        """Remove a move's copy that its app recorded (a crash, a lost move)."""
        temp = _text(body, "temp").rstrip(os.sep)
        name = os.path.basename(temp)
        parent = os.path.dirname(temp)
        if (
            not name.startswith(MOVE_PREFIX)
            or not name[len(MOVE_PREFIX) :].isdigit()
            or not within(parent, self.config.served())
            or os.path.islink(temp)
        ):
            raise _refused(f"{temp} is not a copy of a move.")
        with self._lock:
            running = [m for m in self._moves.values() if m.temp == temp]
        for move in running:
            _ = self.cancel(move.id)
        if os.path.isdir(temp):
            _drop(temp, self._trash_root(parent))
        return {"accepted": True}

    def expire(self) -> None:
        now = self._clock()
        drops: list[tuple[str, str]] = []
        with self._lock:
            for move in list(self._moves.values()):
                lost = now - move.seen > ABANDON_SECONDS
                if move.state == protocol.MOVE_COPYING and lost:
                    if not move.cancel.is_set():
                        _log.warning("Move %s: its app is gone; cancelling", move.id)
                        move.abandoned = True
                        move.cancel.set()  # the copy removes itself
                elif move.state == protocol.MOVE_READY and lost:
                    _log.warning("Move %s was not committed; dropping it", move.id)
                    move.abandoned = True
                    self._end_locked(move, protocol.MOVE_CANCELLED)
                    if move.temp:
                        drops.append((move.temp, self._trash_root(move.target)))
                elif move.ended and now - move.ended > KEEP_ENDED_SECONDS:
                    del self._moves[move.id]
        for temp, target in drops:
            _drop(temp, target)

    # -- internals ------------------------------------------------------------

    def _trash_root(self, folder: str) -> str:
        """The served library folder holding `folder`: its trash is swept
        when the worker starts, so a delete cut short is finished then."""
        for root in self.config.served():
            if within(folder, [root]):
                return root
        return ""

    def _copy(self, move: Move) -> None:
        def on_bytes(count: int) -> None:
            with self._lock:
                move.done += count

        try:
            total = tree_bytes(move.source)
            with self._lock:
                move.total = total
            ensure_free_space(move.target, total)
            os.mkdir(move.temp)
            _ = copy_tree_parallel(
                move.source, move.temp, COPY_WORKERS, move.cancel, on_bytes
            )
            if move.cancel.is_set():
                raise InstallCancelled()
            _copy_folder_meta(move.source, move.temp)
        except InstallCancelled:
            self._fail(move, protocol.MOVE_CANCELLED, "")
            return
        except (OSError, ArchiveInstallError) as exc:
            self._fail(move, protocol.MOVE_FAILED, f"Could not copy the game: {exc}")
            return
        except Exception as exc:
            _log.exception("Move %s failed", move.id)
            self._fail(move, protocol.MOVE_FAILED, f"Could not copy the game: {exc}")
            return
        with self._lock:
            if move.state == protocol.MOVE_COPYING:
                move.state = protocol.MOVE_READY
                move.seen = self._clock()

    def _fail(self, move: Move, state: str, error: str) -> None:
        if move.temp and os.path.lexists(move.temp):
            _ = remove_tree_collect(move.temp)
        with self._lock:
            move.error = error
            self._end_locked(move, state)

    def _end_locked(self, move: Move, state: str) -> None:
        move.state = state
        move.ended = self._clock()
        self._jobs.release(move.id)

    def _get_locked(self, move_id: str) -> Move:
        move = self._moves.get(move_id)
        if move is None:
            raise JobError("No such move.", protocol.CODE_NOT_FOUND, 404)
        return move


def _same_filesystem(source: str, target: str) -> bool:
    return os.stat(source).st_dev == os.stat(target).st_dev


def _drop(path: str, trash_root: str) -> None:
    """Delete a folder in the background (trash) or, failing that, now."""
    if not archive_install.defer_remove_tree(path, trash_root):
        _ = remove_tree_collect(path)


def _copy_folder_meta(src: str, dst: str) -> None:
    from core.game_files import (
        _copy_folder_meta as copy_meta,  # pyright: ignore[reportPrivateUsage]
    )

    copy_meta(src, dst)

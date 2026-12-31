# SPDX-License-Identifier: GPL-3.0-or-later
"""Marks a staging folder that an install is using now.

Another device, or another process next to the storage, can extract into the
same library folder. `<staging>.alive` tells it which staging folders to leave.
"""

from __future__ import annotations

import os
import secrets
import tempfile
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar

# A live install touches `<staging>.alive` every STAGING_BEAT_SECONDS; cleanup
# leaves a staging folder whose file was touched within STAGING_LIVE_SECONDS,
# since another device or the remote worker may be extracting into it.
STAGING_ALIVE_SUFFIX = ".alive"
STAGING_BEAT_SECONDS = 60.0
STAGING_LIVE_SECONDS = 15 * 60.0


def remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


class StagingHeartbeat:
    """Keeps `<staging>.alive` fresh while an install uses the staging folder."""

    def __init__(self, staging: str) -> None:
        self.path: str = staging + STAGING_ALIVE_SUFFIX
        self._stop: threading.Event = threading.Event()
        self._beat()
        self._thread: threading.Thread = threading.Thread(
            target=self._run, name="staging-heartbeat", daemon=True
        )
        self._thread.start()

    def _beat(self) -> None:
        if self._stop.is_set():
            return
        try:
            with open(self.path, "a", encoding="utf-8"):
                pass
            os.utime(self.path)
        except OSError:
            pass

    def _run(self) -> None:
        while not self._stop.wait(STAGING_BEAT_SECONDS):
            self._beat()

    def stop(self, *, remove: bool = True) -> None:
        """Stop beating; `remove` False leaves the file for another heartbeat
        that keeps the same folder alive (the remote worker's)."""
        self._stop.set()
        self._thread.join(5)
        if remove:
            # A beat stuck on a slow share may write it once more; the next
            # install's cleanup_stale_staging() deletes that one.
            remove_quietly(self.path)


_owner: ContextVar[str] = ContextVar("wlib_staging_owner", default="")
_beats_lock = threading.Lock()
_beats: dict[str, StagingHeartbeat] = {}


@contextmanager
def staging_named(owner: str) -> Generator[None]:
    """Start the random names of new staging folders in this thread with
    `owner`, so that an install that runs again knows which one it left."""
    token = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(token)


def make_marked_folder(base: str, prefix: str) -> str:
    """Create `<base>/<prefix><random>/` with its `.alive` file.

    The file is made first, so a cleanup by another install never sees the
    folder without one. Keep it fresh with StagingHeartbeat.
    """
    while True:
        path = os.path.join(base, prefix + _owner.get() + secrets.token_hex(6))
        marker = path + STAGING_ALIVE_SUFFIX
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            remove_quietly(marker)
            continue
        except OSError:
            remove_quietly(marker)
            raise
        return path


def make_live_folder(base: str, prefix: str) -> str:
    """make_marked_folder(), kept fresh until release_folder()."""
    path = make_marked_folder(base, prefix)
    beat = StagingHeartbeat(path)
    with _beats_lock:
        _beats[path] = beat
    return path


def release_folder(path: str) -> None:
    """The install does not use the folder any more, wherever it is now."""
    with _beats_lock:
        beat = _beats.pop(path, None)
    if beat is not None:
        beat.stop()


def share_now(folder: str, names: Sequence[str]) -> float:
    """The time by the clock that stamps files in `folder`: on a network
    share that is the server's, which can differ from this device's. Only
    asked for when some of the folder's `names` is marked live."""
    if not any(name.endswith(STAGING_ALIVE_SUFFIX) for name in names):
        return time.time()
    try:
        fd, probe = tempfile.mkstemp(prefix=".wlib-clock-", dir=folder)
    except OSError:
        return time.time()
    try:
        os.close(fd)
        return os.stat(probe).st_mtime
    except OSError:
        return time.time()
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass


def staging_in_use(candidate: str, now: float) -> bool:
    # `now` is the share's own clock (see share_now), so a device whose
    # clock is off cannot take a live staging for an old one.
    try:
        beat = os.stat(candidate + STAGING_ALIVE_SUFFIX).st_mtime
    except OSError:
        return False
    return beat > now - STAGING_LIVE_SECONDS

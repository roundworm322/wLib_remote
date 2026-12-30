# SPDX-License-Identifier: GPL-3.0-or-later
"""Marks a staging folder that an install is using now.

Another device, or another process next to the storage, can extract into the
same library folder. `<staging>.alive` tells it which staging folders to leave.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time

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


def share_now(folder: str) -> float:
    """The time by the clock that stamps files in `folder`: on a network
    share that is the server's, which can differ from this device's."""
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

# SPDX-License-Identifier: GPL-3.0-or-later
"""Make this device see what the remote worker changed in a shared folder.

A network mount remembers folder listings and names for a while (NFS with
`actimeo=60`: a minute). After the worker renames files in a folder this
device has read, it would still find the old files there. Asking the server
for the folder's attributes drops what is remembered when they changed
(refresh_folders, Linux).

A mount also remembers for a moment that a name was not there (SMB on Linux,
with its default actimeo=1: about a second), which asking for the folder does
not end: wait_until_seen() waits for what the worker made. An NFS 4.2 mount
was seen to keep that answer for minutes while a listing of the folder had the
name, so wait_until_seen() lists the folder too, and makes a change in it when
that is not enough.

A Linux SMB mount keeps a file open on the server for a second after it is closed
(closetimeo=1), so a file reopened within that second after the worker
replaced it still reads the old version: slow_close_mounts() finds those
mounts, for Test connection to name.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from core.remote.protocol import MARKER_PREFIX

_log = logging.getLogger(__name__)

_AT_FDCWD = -100
_AT_SYMLINK_NOFOLLOW = 0x100
_AT_STATX_FORCE_SYNC = 0x2000
_STATX_BASIC_STATS = 0x7FF
_PARALLEL = 16


@functools.cache
def _statx() -> Callable[..., int] | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        return cast(Callable[..., int], ctypes.CDLL(None).statx)
    except (OSError, AttributeError):
        return None


def _refresh(path: str) -> None:
    call = _statx()
    if call is None:
        return
    # struct statx is 256 bytes; only its side effect is wanted.
    _ = call(
        _AT_FDCWD,
        os.fsencode(path),
        _AT_STATX_FORCE_SYNC | _AT_SYMLINK_NOFOLLOW,
        _STATX_BASIC_STATS,
        ctypes.create_string_buffer(256),
    )


def refresh_folders(paths: Iterable[str]) -> None:
    """Ask the server about each folder again, parents first. Never fails."""
    if _statx() is None:
        return
    levels: dict[int, list[str]] = {}
    for path in sorted({os.path.normpath(p) for p in paths if p}):
        levels.setdefault(path.count(os.sep), []).append(path)
    try:
        with ThreadPoolExecutor(_PARALLEL) as pool:
            for _depth, level in sorted(levels.items()):
                _ = list(pool.map(_refresh, level))
    except (OSError, RuntimeError) as exc:
        _log.debug("Could not refresh folders: %s", exc)


# How long wait_until_seen() waits for a share to show the worker's change.
# Linux shows it within about a second; Windows' SMB client remembers that a
# path was missing for 5 seconds by default (FileNotFoundCacheLifetime).
SEEN_SECONDS = 12.0


def wait_until_seen(
    paths: Iterable[str],
    *,
    timeout: float = SEEN_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait until this device sees each of `paths`, which the worker just
    made; False (and a log line) when one is still missing after `timeout`."""
    wanted = [path for path in paths if path]
    deadline = clock() + timeout
    look_again = clock()
    while True:
        missing = [path for path in wanted if not os.path.lexists(path)]
        if not missing:
            return True
        if clock() >= deadline:
            _log.warning("This device does not see %s yet", ", ".join(missing))
            return False
        if clock() >= look_again:
            look_again = clock() + 1
            for path in missing:
                _look_again(path)
            continue
        sleep(0.1)


def _look_again(path: str) -> None:
    """Make a mount forget that `path` (or a folder above it) was missing.

    Listing the folder gives the mount its names again. When the list has the
    name and asking for it still fails, a change made from this device ends
    what the mount remembers of the folder: an empty file, removed at once.
    """
    parent, name = os.path.split(path)
    while name:
        try:
            names = os.listdir(parent)
        except OSError:
            parent, name = os.path.split(parent)
            continue
        if name in names and not os.path.lexists(os.path.join(parent, name)):
            _log.info("%s is listed but not found; asking again", path)
            try:
                fd, probe = tempfile.mkstemp(prefix=MARKER_PREFIX, dir=parent)
                os.close(fd)
                os.remove(probe)
            except OSError as exc:
                _log.debug("Could not refresh %s: %s", parent, exc)
        return


def _unescape(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def slow_close_mounts(
    folders: Iterable[str], *, mountinfo: str = "/proc/self/mountinfo"
) -> list[str]:
    """The folders on a Linux SMB mount that keeps closed files open on the
    server for a while (a closetimeo other than 0)."""
    mounts: list[tuple[str, str, str]] = []
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                before, _, after = line.partition(" - ")
                fields, rest = before.split(), after.split()
                if len(fields) >= 5 and len(rest) >= 3:
                    mounts.append((_unescape(fields[4]), rest[0], rest[2]))
    except OSError:
        return []
    slow: list[str] = []
    for folder in folders:
        path = os.path.realpath(os.path.expanduser(folder))
        holding = [
            m for m in mounts if path == m[0] or path.startswith(m[0].rstrip("/") + "/")
        ]
        if not holding:
            continue
        _point, kind, options = max(holding, key=lambda m: len(m[0]))
        if kind not in ("cifs", "smb3"):
            continue
        for option in options.split(","):
            name, _, value = option.partition("=")
            if name == "closetimeo" and value != "0":
                slow.append(folder)
    return slow

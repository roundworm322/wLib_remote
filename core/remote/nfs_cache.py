# SPDX-License-Identifier: GPL-3.0-or-later
"""Make this device see what the install worker changed in a shared folder.

A network mount remembers folder listings and names for a while (NFS with
`actimeo=60`: a minute). After the worker renames files in a folder this
device has read, it would still find the old files there. Asking the server
for the folder's attributes drops what is remembered when they changed.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import cast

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

# SPDX-License-Identifier: GPL-3.0-or-later
"""The system that a game will start on, where launch files are picked.

It is this one, unless an install runs for another device: a computer that
holds the storage can install a game that a Windows device starts.
"""

from __future__ import annotations

import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from core import host_platform

_platform: ContextVar[str] = ContextVar("wlib_launch_platform", default="")


def launch_platform() -> str:
    """As `sys.platform` names it."""
    return _platform.get() or sys.platform


def is_linux() -> bool:
    """Whether games are launched on Linux."""
    return host_platform.is_linux(launch_platform())


@contextmanager
def launching_on(platform: str) -> Generator[None]:
    """Pick launch files for `platform` in this thread ("": this system)."""
    token = _platform.set(platform)
    try:
        yield
    finally:
        _platform.reset(token)

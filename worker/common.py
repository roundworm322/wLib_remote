# SPDX-License-Identifier: GPL-3.0-or-later
"""What the worker's job modules share."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


class JobError(Exception):
    """A request the worker refuses; `code` is a protocol error code."""

    def __init__(self, message: str, code: str, status: int = 400) -> None:
        super().__init__(message)
        self.code: str = code
        self.status: int = status


@dataclass
class WorkerConfig:
    # Library folders the worker installs into (as the app names them).
    folders: list[str]
    # Further folders it may read archives from and download into (a
    # download manager's output folder, the apps' download folder).
    inbox: list[str] = field(default_factory=list)
    # Folder levels of an inbox folder that "From NAS" lists (1: only its
    # own files).
    inbox_depth: int = 2
    # Folder inside each inbox folder that installed archives move into;
    # "" leaves them where they are.
    installed_folder: str = "wlib-installed"
    # Mount points that must be mounted before folders at or below them are
    # used (an encrypted dataset that is still locked, a share not yet
    # mounted): writing to the bare mount point would fill the wrong disk.
    mounts: list[str] = field(default_factory=list)

    def available(self, folder: str) -> bool:
        """Whether a configured folder can be used now."""
        try:
            if not os.path.isdir(folder):
                return False
            for mount in self.mounts:
                if _at_or_below(folder, mount) and not os.path.ismount(mount):
                    return False
        except OSError:
            return False
        return True

    def served(self) -> list[str]:
        """The library folders that are there now (checked on each call)."""
        return [f for f in self.folders if self.available(f)]

    def inboxes(self) -> list[str]:
        """The inbox folders that are there now."""
        return [f for f in self.inbox if self.available(f)]

    def unavailable(self) -> list[str]:
        """Configured folders that are not there now."""
        return [f for f in [*self.folders, *self.inbox] if not self.available(f)]

    def archive_roots(self) -> list[str]:
        return [*self.served(), *self.inboxes()]


def _at_or_below(folder: str, mount: str) -> bool:
    folder, mount = os.path.normpath(folder), os.path.normpath(mount)
    return folder == mount or folder.startswith(mount.rstrip(os.sep) + os.sep)

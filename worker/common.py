# SPDX-License-Identifier: GPL-3.0-or-later
"""What the worker's job modules share."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from core.downloads.roots import SUBFOLDER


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
    # Further folders it may read archives from (a download manager's
    # output folder).
    inbox: list[str] = field(default_factory=list)
    # Folder levels of an inbox folder that "From NAS" lists (1: only its
    # own files).
    inbox_depth: int = 2
    # Folder inside each inbox folder that installed archives move into;
    # "" leaves them where they are.
    installed_folder: str = "wlib-installed"
    # Mount points that must be mounted before folders at or below them are
    # used (a share not mounted yet, an encrypted dataset still locked):
    # writing to the bare mount point would fill the wrong disk.
    mounts: list[str] = field(default_factory=list)
    # The folder the worker's own downloads go into (always one of `inbox`);
    # "" turns downloads on the worker off.
    downloads: str = ""

    def available(self, folder: str) -> bool:
        """Whether a configured folder can be used now."""
        try:
            for mount in self.mounts:
                if _at_or_below(folder, mount):
                    # Walking into it first: a mount that appears inside a
                    # container's bind mount (or an automount) is only made
                    # when something enters it, not by a plain stat.
                    with os.scandir(mount):
                        pass
                    if not os.path.ismount(mount):
                        return False
            return os.path.isdir(folder)
        except OSError:
            return False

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

    def downloads_root(self) -> Path | None:
        """wLib's own subfolder of the downloads folder, or None when the
        downloads folder is not set or not there. Creates nothing."""
        if not self.downloads or not self.available(self.downloads):
            return None
        return Path(self.downloads) / SUBFOLDER


def _at_or_below(folder: str, mount: str) -> bool:
    folder, mount = os.path.normpath(folder), os.path.normpath(mount)
    return folder == mount or folder.startswith(mount.rstrip(os.sep) + os.sep)

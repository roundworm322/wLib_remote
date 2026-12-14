# SPDX-License-Identifier: GPL-3.0-or-later
"""What the worker's job modules share."""

from __future__ import annotations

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

    def archive_roots(self) -> list[str]:
        return [*self.folders, *self.inbox]

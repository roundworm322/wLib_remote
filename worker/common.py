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
    # Further folders it may read archives from.
    inbox: list[str] = field(default_factory=list)

    def archive_roots(self) -> list[str]:
        return [*self.folders, *self.inbox]

# SPDX-License-Identifier: GPL-3.0-or-later
"""Where something else can do wLib's file work.

A library can be on another computer, where file work is much faster than over
the network. wLib asks file_worker() before it does such work. A FileWorker is
the answer when there is none: "not here", so wLib does the work itself.
Subclass it and call set_file_worker() at start to take work over; each method
says what its answers mean.

Two more places can be extended without a change here: the download queue takes
any core.downloads.queue.Worker (ApiBase._extra_download_workers()), and a
bridge mixin can extend another one (core/api.py).

This module imports nothing of wLib, so asking costs nothing. Values of the
asking module's own types are `object` here, so that no module imports another.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar


class FileWorker:
    """Does no work; the base of one that does."""

    # --- installs ---------------------------------------------------------

    def install[**P](
        self,
        local: Callable[P, dict[str, object]],
        after: Mapping[str, object],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> dict[str, object]:
        """Run `local`, which is archive_install.install_archive(), or its steps
        elsewhere. `after` is what DownloadsMixin._after_archive_install() needs
        when the install ends later (archive_install.InstallContinues)."""
        del after
        return local(*args, **kwargs)

    def inspect_archive(
        self, path: str, library_folder: str
    ) -> dict[str, object] | None:
        """The reading of an archive that this device does not see, or None."""
        del path, library_folder
        return None

    def inspect_download(self, path: str) -> dict[str, object]:
        """The same for an archive that this device sees too, if it was
        downloaded elsewhere, or {}."""
        del path
        return {}

    def unpacks_in(self, paths: Sequence[str]) -> bool:
        """Whether an install into these folders uses other archive tools than
        this device's."""
        del paths
        return False

    # --- downloads --------------------------------------------------------

    def takes_download(
        self, wanted: object, engine: str, host: str, game_id: int | None
    ) -> str | None:
        """The kind of queue worker for a new download, or None for `engine`
        ("host" or "torrent") on this device.

        `wanted`: True asks for elsewhere and raises DownloadError when that
        cannot be, False is this device, anything else is the default."""
        del wanted, engine, host, game_id
        return None

    # --- folders ----------------------------------------------------------

    def delete_trash(self, trash: str) -> bool:
        """Take a trash folder to delete; False deletes it here."""
        del trash
        return False

    def takes_replaced(self, folder: str, was: str) -> bool:
        """Take the folder of a version that an install replaced or removed, to
        delete it later; False deletes it now. `was` is the path it had."""
        del folder, was
        return False

    def measure(self, path: str, budget: object) -> object:
        """A folder's size (storage_usage.Measure), or None to measure it here."""
        del path, budget
        return None

    def serves_move(self, root: str, dest_parent: str) -> bool:
        """Whether move() may take this folder; it is then not measured here."""
        del root, dest_parent
        return False

    def move(
        self,
        job: object,
        root: str,
        dest: str,
        cancel: threading.Event,
        on_bytes: Callable[[int], None],
        add_total: Callable[[int], None],
        context: object,
    ) -> object:
        """Move a game's folder (game_files.MoveOutcome). None: move it here. Status "here": the same,
        with a warning, as the other computer is away."""
        del job, root, dest, cancel, on_bytes, add_total, context
        return None

    def discard_move(self, path: str) -> bool | None:
        """Take a copy that a stopped move left. False: delete it here. None:
        keep its record for a later start, as the other computer is away."""
        del path
        return False

    # --- mods -------------------------------------------------------------

    def mod_operations(self) -> object:
        """The mod_operations.ModOperations to use, or None for this device's."""
        return None


_file_worker = FileWorker()
_own: ContextVar[FileWorker | None] = ContextVar("wlib_file_worker", default=None)


def file_worker() -> FileWorker:
    return _own.get() or _file_worker


@contextmanager
def working_with(worker: FileWorker) -> Generator[None]:
    """Use `worker` in this thread only."""
    token = _own.set(worker)
    try:
        yield
    finally:
        _own.reset(token)


def set_file_worker(worker: FileWorker) -> None:
    global _file_worker
    _file_worker = worker

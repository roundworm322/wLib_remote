# SPDX-License-Identifier: GPL-3.0-or-later
"""The remote worker as wLib's file worker (core/file_worker.py).

Each method imports what it needs at its first use, so starting the app loads
nothing of the worker. Without a worker set up, each one answers "not here".
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from typing import cast, override

from core.file_worker import FileWorker


class RemoteFileWorker(FileWorker):
    @override
    def install[**P](
        self,
        local: Callable[P, dict[str, object]],
        after: Mapping[str, object],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> dict[str, object]:
        from core.remote.installs import installer

        return installer(local)(*args, **kwargs, after=after)

    @override
    def inspect_archive(
        self, path: str, library_folder: str
    ) -> dict[str, object] | None:
        from core.remote.installs import inspect_on_worker

        return inspect_on_worker(path, library_folder)

    @override
    def inspect_download(self, path: str) -> dict[str, object]:
        from core.remote.settings import in_worker_downloads

        if not in_worker_downloads(path):
            return {}
        return self.inspect_archive(path, "") or {}

    @override
    def unpacks_in(self, paths: Sequence[str]) -> bool:
        from core.remote.settings import outside_worker, set_up

        return set_up() and not outside_worker(readable=(), served=paths)

    @override
    def takes_download(
        self, wanted: object, engine: str, host: str, game_id: int | None
    ) -> str | None:
        from core.downloads.nas import NAS_KIND
        from core.downloads.transfer import DownloadError
        from core.remote.protocol import WorkerError
        from core.remote.settings import runs_on_worker

        try:
            there = runs_on_worker(
                wanted, host, game_id=game_id, torrent=engine == "torrent"
            )
        except WorkerError as exc:
            raise DownloadError(str(exc)) from exc
        return NAS_KIND if there else None

    @override
    def delete_trash(self, trash: str) -> bool:
        from core.remote.installs import delete_trash_on_worker

        return delete_trash_on_worker(trash)

    @override
    def measure(self, path: str, budget: object) -> object:
        from core.remote.storage import measure_on_worker
        from core.storage_usage import MeasureBudget

        return measure_on_worker(path, cast(MeasureBudget, budget))

    @override
    def serves_move(self, root: str, dest_parent: str) -> bool:
        from core.remote.moves import serves_move

        return serves_move(root, dest_parent)

    @override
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
        from core.game_files import FilesContext, MoveJob
        from core.remote.moves import move_on_worker

        return move_on_worker(
            cast(MoveJob, job),
            root,
            dest,
            cancel,
            on_bytes,
            add_total,
            cast(FilesContext, context),
        )

    @override
    def discard_move(self, path: str) -> bool | None:
        from core.remote.moves import discard_on_worker

        return discard_on_worker(path)

    @override
    def mod_operations(self) -> object:
        from core.remote.mods import OPERATIONS

        return OPERATIONS

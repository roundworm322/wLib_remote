# SPDX-License-Identifier: GPL-3.0-or-later
"""Disk use of folders on the worker's machine, for the apps' Storage page.

Measuring a game folder walks every file in it: one stat per file, cheap on
the worker's own disk and a network round trip each over NFS.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping

from core.remote import protocol
from core.remote.protocol import within
from worker.common import JobError, WorkerConfig


def measure(config: WorkerConfig, body: Mapping[str, object]) -> dict[str, object]:
    """{"bytes", "files", "skipped"} for a folder in a served or inbox folder."""
    from core.storage_usage import Measure, low_priority_thread
    from core.storage_usage import measure as measure_path

    path = body.get("path")
    if not isinstance(path, str) or not within(path, config.archive_roots()):
        raise JobError(
            f"{path} is not in a folder this worker serves.",
            protocol.CODE_PATH_REFUSED,
            403,
        )
    found: list[Measure] = []
    failed: list[BaseException] = []

    def run() -> None:
        # A thread of its own: the lowered priority ends with it, not with
        # the connection's thread.
        try:
            with low_priority_thread():
                found.append(measure_path(path))
        except BaseException as exc:
            failed.append(exc)

    thread = threading.Thread(target=run, name="measure", daemon=True)
    thread.start()
    thread.join()
    if failed or not found:
        raise JobError(f"Could not measure {path}.", protocol.CODE_INTERNAL, 500) from (
            failed[0] if failed else None
        )
    result = found[0]
    return {"bytes": result.bytes, "files": result.files, "skipped": result.skipped}

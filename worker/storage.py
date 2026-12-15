# SPDX-License-Identifier: GPL-3.0-or-later
"""Disk use of folders on the worker's machine, for the apps' Storage page.

Measuring a game folder walks every file in it: one stat per file, cheap on
the worker's own disk and a network round trip each over NFS.

A measure can be cancelled (POST /v1/measure/cancel with its "id") and stops
by itself after LIMIT_SECONDS, sooner than the app gives up on its answer.
The measures of one scan (its "scan" id) share the files they saw, so a file
with several hard links counts once, as in a scan on the device itself.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Mapping

from core.remote import protocol
from core.remote.protocol import within
from worker.common import JobError, WorkerConfig

# The app waits up to 600 seconds for an answer (core/remote/storage.py).
LIMIT_SECONDS = 540.0
# A scan's seen files are forgotten after this long without a measure.
SCAN_KEEP_SECONDS = 3600.0
_ID_RE = re.compile(r"[0-9a-f]{32}")


class Measures:
    def __init__(
        self, config: WorkerConfig, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._config: WorkerConfig = config
        self._clock: Callable[[], float] = clock
        self._lock: threading.Lock = threading.Lock()
        # Running measure id -> its cancel event.
        self._running: dict[str, threading.Event] = {}
        # Scan id -> (inodes seen, last used).
        self._scans: dict[str, tuple[set[tuple[int, int]], float]] = {}

    def measure(self, body: Mapping[str, object]) -> dict[str, object]:
        """{"bytes", "files", "skipped"} for a folder in a served or inbox folder."""
        from core.storage_usage import (
            Measure,
            MeasureBudget,
            ScanCancelled,
            low_priority_thread,
        )
        from core.storage_usage import measure as measure_path

        path = body.get("path")
        if not isinstance(path, str) or not within(path, self._config.archive_roots()):
            raise JobError(
                f"{path} is not in a folder this worker serves.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        measure_id = _id(body, "id")
        scan_id = _id(body, "scan")
        cancel = threading.Event()
        now = self._clock()
        with self._lock:
            for key, (_, used) in list(self._scans.items()):
                if now - used > SCAN_KEEP_SECONDS:
                    del self._scans[key]
            seen: set[tuple[int, int]] = set()
            if scan_id:
                seen = self._scans.get(scan_id, (seen, now))[0]
                self._scans[scan_id] = (seen, now)
            if measure_id:
                self._running[measure_id] = cancel
        found: list[Measure] = []
        failed: list[BaseException] = []

        def run() -> None:
            # A thread of its own: the lowered priority ends with it, not with
            # the connection's thread.
            try:
                with low_priority_thread():
                    budget = MeasureBudget(cancel=cancel, seen_inodes=seen)
                    found.append(measure_path(path, budget))
            except BaseException as exc:
                failed.append(exc)

        thread = threading.Thread(target=run, name="measure", daemon=True)
        thread.start()
        thread.join(LIMIT_SECONDS)
        cancel.set()  # past the limit: stop the walk
        thread.join()
        with self._lock:
            if measure_id:
                _ = self._running.pop(measure_id, None)
            if scan_id and scan_id in self._scans:
                self._scans[scan_id] = (seen, self._clock())
        if found:
            result = found[0]
            return {
                "bytes": result.bytes,
                "files": result.files,
                "skipped": result.skipped,
            }
        if failed and isinstance(failed[0], ScanCancelled):
            raise JobError(
                f"The measure of {path} was stopped.", protocol.CODE_CANCELLED, 409
            )
        raise JobError(f"Could not measure {path}.", protocol.CODE_INTERNAL, 500) from (
            failed[0] if failed else None
        )

    def cancel(self, body: Mapping[str, object]) -> dict[str, object]:
        measure_id = _id(body, "id")
        with self._lock:
            event = self._running.get(measure_id)
        if event is not None:
            event.set()
        return {"cancelled": event is not None}


def _id(body: Mapping[str, object], key: str) -> str:
    value = body.get(key)
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise JobError(f"{key} is not valid.", protocol.CODE_BAD_REQUEST)
    return value

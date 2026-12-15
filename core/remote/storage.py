# SPDX-License-Identifier: GPL-3.0-or-later
"""The Storage page's folder measures, on the install worker.

Measuring a folder reads every file's size: over NFS that is a network round
trip per file, on the worker one stat on its own disk. Folders the worker
serves (library and inbox folders, as it last said) are measured there;
anything else, or any failure, is measured here as before.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import TYPE_CHECKING

from core.remote import client as remote_client
from core.remote.protocol import WorkerError

if TYPE_CHECKING:
    from core.storage_usage import Measure, MeasureBudget

_log = logging.getLogger(__name__)

# One folder can hold a large game: give the worker time to walk it.
MEASURE_TIMEOUT_SECONDS = 600.0
# The worker is asked whether it is there with this, so a NAS that is off
# costs a few seconds once rather than a long wait per folder.
HELLO_TIMEOUT_SECONDS = 5.0
# How often a measure on the worker looks whether the scan was cancelled.
CANCEL_POLL_SECONDS = 0.2
# A worker that answered is not asked again for this long...
HELLO_FRESH_SECONDS = 60.0
# ...and one that did not is left alone for this long: folders are measured
# here meanwhile.
AWAY_SECONDS = 300.0

_lock = threading.Lock()
_checked: float = 0.0
_away_until: float = 0.0


def _reachable(clock: float) -> bool:
    global _checked, _away_until
    with _lock:
        if clock < _away_until:
            return False
        if clock - _checked < HELLO_FRESH_SECONDS:
            return True
    client = remote_client.configured_client(timeout=HELLO_TIMEOUT_SECONDS)
    if client is None:
        return False
    try:
        _ = remote_client.hello(client)
    except WorkerError as exc:
        _log.warning("Measuring folders here, which is slower: %s", exc)
        with _lock:
            _away_until = clock + AWAY_SECONDS
        return False
    with _lock:
        _checked = clock
    return True


def measure_on_worker(path: str, budget: MeasureBudget) -> Measure | None:
    """The worker's measure of `path`, or None to measure it here.

    Raises ScanCancelled as soon as the budget's cancel is set (and stops the
    worker's walk too)."""
    from core.storage_usage import Measure, ScanCancelled

    known = remote_client.known_folders()
    if known is None or not remote_client.lexically_within(path, known[1]):
        return None
    if not _reachable(time.monotonic()):
        return None
    client = remote_client.configured_client(timeout=MEASURE_TIMEOUT_SECONDS)
    if client is None:
        return None
    if not budget.remote_scan:
        budget.remote_scan = uuid.uuid4().hex
    measure_id = uuid.uuid4().hex
    answer: list[dict[str, object]] = []
    failed: list[WorkerError] = []
    done = threading.Event()

    def ask() -> None:
        try:
            answer.append(client.measure(path, measure_id, budget.remote_scan))
        except WorkerError as exc:
            failed.append(exc)
        except Exception as exc:
            failed.append(WorkerError(str(exc) or type(exc).__name__))
        finally:
            done.set()

    threading.Thread(target=ask, name="measure-on-worker", daemon=True).start()
    while not done.wait(CANCEL_POLL_SECONDS):
        if budget.cancel is not None and budget.cancel.is_set():
            _stop(measure_id)
            raise ScanCancelled()
    if failed:
        _log.warning("Measuring %s here, which is slower: %s", path, failed[0])
        return None
    result = answer[0]
    try:
        return Measure(
            int(str(result["bytes"])),
            int(str(result["files"])),
            int(str(result.get("skipped") or 0)),
        )
    except (KeyError, ValueError):
        return None


def _stop(measure_id: str) -> None:
    client = remote_client.configured_client(timeout=HELLO_TIMEOUT_SECONDS)
    if client is None:
        return
    try:
        client.cancel_measure(measure_id)
    except WorkerError as exc:
        _log.info("Could not stop the measure on the worker: %s", exc)


def install_measure_hook() -> None:
    """Measure the worker's folders on the worker when one is set up."""
    from core import storage_usage

    storage_usage.remote_measure = measure_on_worker


def reset() -> None:
    """Forget whether the worker answered (tests, settings changes)."""
    global _checked, _away_until
    with _lock:
        _checked = 0.0
        _away_until = 0.0

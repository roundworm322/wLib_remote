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
from typing import TYPE_CHECKING

from core.remote import client as remote_client
from core.remote.protocol import WorkerError

if TYPE_CHECKING:
    from core.storage_usage import Measure

_log = logging.getLogger(__name__)

# One folder can hold a large game: give the worker time to walk it.
MEASURE_TIMEOUT_SECONDS = 600.0
# The worker is asked whether it is there with this, so a NAS that is off
# costs a few seconds once rather than a long wait per folder.
HELLO_TIMEOUT_SECONDS = 5.0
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
        _log.info("Measuring folders here: %s", exc)
        with _lock:
            _away_until = clock + AWAY_SECONDS
        return False
    with _lock:
        _checked = clock
    return True


def measure_on_worker(path: str) -> Measure | None:
    """The worker's measure of `path`, or None to measure it here."""
    from core.storage_usage import Measure

    known = remote_client.known_folders()
    if known is None or not remote_client._lexically_within(path, known[1]):  # pyright: ignore[reportPrivateUsage]
        return None
    if not _reachable(time.monotonic()):
        return None
    client = remote_client.configured_client(timeout=MEASURE_TIMEOUT_SECONDS)
    if client is None:
        return None
    try:
        result = client.measure(path)
    except WorkerError as exc:
        _log.info("Measuring %s here: %s", path, exc)
        return None
    try:
        return Measure(
            int(str(result["bytes"])),
            int(str(result["files"])),
            int(str(result.get("skipped") or 0)),
        )
    except (KeyError, ValueError):
        return None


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

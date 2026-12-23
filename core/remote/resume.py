# SPDX-License-Identifier: GPL-3.0-or-later
"""Finish the NAS installs the install dialog stopped waiting for.

The worker goes on with an install when the app sleeps, closes or crashes,
or when it stops answering for a while. core/remote/pending.py remembers
each one; start() follows them on a background thread: at app start, after
the dialog gave one up, and every RETRY_SECONDS while any is left. For each
it writes the library database and has the worker finish, as the dialog
would, then calls on_installed (the app's own after-install steps, the
library refresh and a notice) or on_failed.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping

from core.archive_install import (
    ArchiveInstallError,
    PlacedInstall,
    RecordedInstall,
    defer_remove_tree,
    install_result,
)
from core.remote import connection as remote_connection
from core.remote import installs as remote_installs
from core.remote import settings as remote_settings
from core.remote import pending, protocol
from core.remote.protocol import WorkerError, as_dict

_log = logging.getLogger("wlib.remote")

# While an install is running on the worker.
ACTIVE_SECONDS = 5.0
# While the worker does not answer.
RETRY_SECONDS = 60.0

InstalledHook = Callable[[pending.PendingInstall, dict[str, object]], None]
FailedHook = Callable[[pending.PendingInstall, str], None]

# Set by the app (core/api_mixins/downloads.py).
on_installed: InstalledHook | None = None
on_failed: FailedHook | None = None

_lock = threading.Lock()
_thread: threading.Thread | None = None
_wake = threading.Event()
# The last status of each install followed here, for the app's list of
# installs running in the background: {stage, done, total, waiting}.
_progress: dict[str, dict[str, object]] = {}


def progress(job: str) -> dict[str, object]:
    """What is known of a followed install; {} before its first status."""
    with _lock:
        return dict(_progress.get(job, {}))


def _note(job: str, values: dict[str, object]) -> None:
    with _lock:
        _progress[job] = values


def start() -> None:
    """Follow the waiting installs, unless already doing so."""
    global _thread
    if not pending.entries():
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            _wake.set()
            return
        _thread = threading.Thread(target=_loop, name="wlib-nas-installs", daemon=True)
        _thread.start()


def _loop() -> None:
    global _thread
    while True:
        _wake.clear()
        entries = pending.entries()
        with _lock:
            for job in set(_progress) - {entry.job for entry in entries}:
                del _progress[job]
        # Turned off: the installs wait until the worker is set up again.
        client = remote_settings.configured_client() if entries else None
        if client is None:
            with _lock:
                if _wake.is_set():
                    continue  # start() was called after the list was read.
                _thread = None
                return
        busy = False
        for job in [entry.job for entry in entries]:
            if not pending.claim(job):
                busy = True  # the dialog follows it
                continue
            try:
                # Read again: the dialog may have finished it meanwhile.
                for entry in pending.entries():
                    if entry.job == job:
                        busy = step(client, entry) or busy
            except Exception:
                _log.exception("Could not resume the NAS install %s", job)
            finally:
                pending.release(job)
        _ = _wake.wait(ACTIVE_SECONDS if busy else RETRY_SECONDS)


def step(client: remote_connection.WorkerClient, entry: pending.PendingInstall) -> bool:
    """Move one install on as far as it goes now; True while it is running."""
    if entry.shares:
        client.shares = tuple((here, there) for here, there in entry.shares)
    try:
        status = client.status(entry.job)
    except WorkerError as exc:
        if exc.code != protocol.CODE_NOT_FOUND:
            # A NAS that is away is what "waiting" says; a refusal has a reason.
            away = exc.code == protocol.CODE_UNREACHABLE
            _wait(entry, "" if away else str(exc))
            return False
        pending.remove(entry.job)
        if entry.phase == pending.PHASE_RECORDED:
            _cleaned_up_or_not(entry)
        elif entry.cancelled:
            _log.info("%s was cancelled before the NAS got it", entry.title)
        else:
            _failed(
                entry,
                "The NAS does not have this install: it never got it, or it"
                + " ended long ago. Install it again.",
            )
        return False
    state = str(status.get("state") or "")
    _note(
        entry.job,
        {
            "stage": str(status.get("stage") or ""),
            "done": status.get("done") or 0,
            "total": status.get("total") or 0,
            "waiting": False,
        },
    )
    if state == protocol.STATE_PLACING and entry.cancelled:
        try:
            _ = client.cancel(entry.job)
        except WorkerError as exc:
            _log.info("Could not cancel %s yet: %s", entry.title, exc)
    if state in (protocol.STATE_PLACING, protocol.STATE_FINISHING):
        return True
    if state in (protocol.STATE_FAILED, protocol.STATE_UNDONE):
        pending.remove(entry.job)
        if entry.phase == pending.PHASE_RECORDED:
            _log.warning(
                "The NAS could not clean up after %s: %s",
                entry.title,
                status.get("error"),
            )
            _cleaned_up_or_not(entry)
        elif entry.cancelled and status.get("error_code") == protocol.CODE_CANCELLED:
            _log.info("%s was cancelled on the NAS", entry.title)
        else:
            _failed(entry, str(status.get("error") or "The install did not finish."))
        return False
    if entry.cancelled and entry.phase == pending.PHASE_PLACING:
        _undo_placed(client, entry, as_dict(status.get("result")) or {})
        return False
    try:
        result = remote_installs.complete_install(
            client, entry, status, background=True
        )
    except remote_installs.RetryLater as exc:
        _log.info("%s waits: %s", entry.title, exc)
        _wait(entry, str(exc))
        return False
    except ArchiveInstallError as exc:
        _failed(entry, str(exc))
        return False
    except Exception as exc:
        # The database write failed; record_install() undid the files.
        _failed(entry, str(exc) or type(exc).__name__)
        return False
    _installed(entry, result)
    return False


def _wait(entry: pending.PendingInstall, reason: str) -> None:
    _note(entry.job, {**progress(entry.job), "waiting": True, "reason": reason})


def _undo_placed(
    client: remote_connection.WorkerClient,
    entry: pending.PendingInstall,
    result: Mapping[str, object],
) -> None:
    """The cancel came too late to stop it; nothing is recorded yet. Undo it and
    delete the new version, whose folder would refuse the next install."""
    placed = PlacedInstall.from_json(result)
    try:
        new = client.undo(entry.job, False, "", None) or placed.destination
    except WorkerError as exc:
        _log.info("Could not undo %s yet: %s", entry.title, exc)
        return
    pending.remove(entry.job)
    # A torrent's folder was moved there, not copied: it is the download.
    if placed.source_kind == "folder" or not defer_remove_tree(
        new, placed.library_folder
    ):
        _failed(entry, f"It was cancelled, but its files stay in {new}.")


def _cleaned_up_or_not(entry: pending.PendingInstall) -> None:
    """The game is in the library, however the worker's clean-up ended."""
    _installed(
        entry,
        install_result(
            PlacedInstall.from_json(entry.placed or {}),
            RecordedInstall.from_json(entry.recorded or {}),
            {},
        ),
    )


def _installed(entry: pending.PendingInstall, result: dict[str, object]) -> None:
    if on_installed is not None and not entry.reported:
        try:
            on_installed(entry, result)
        except Exception:
            _log.exception("After-install steps for %s failed", entry.title)


def _failed(entry: pending.PendingInstall, message: str) -> None:
    _log.error("The NAS install of %s did not finish: %s", entry.title, message)
    if on_failed is not None:
        try:
            on_failed(entry, message)
        except Exception:
            _log.exception("Could not report the failed install of %s", entry.title)

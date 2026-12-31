# SPDX-License-Identifier: GPL-3.0-or-later
"""NAS installs this device started that are not over yet.

The worker runs an install to its end with or without the app, but the
library database is on this device: once the files are placed, this device
must write its database and confirm it. It remembers each install it hands
over (`nas-installs.json` in its data folder) until then. The install dialog
does the rest while it waits; when it stops waiting (the app closed or
crashed, or the worker did not answer), core/remote/resume.py does it later.

An entry moves through these phases:

    placing    handed over; the worker installs it
    recorded   the library has it; the worker may not know that yet

`reported` marks an install whose result the dialog already showed (the
worker stopped answering before its clean-up): it is only confirmed, with
nothing more done here.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import cast

from core.remote.protocol import as_dict, str_list

_log = logging.getLogger("wlib.remote")

FILE = "nas-installs.json"

PHASE_PLACING = "placing"
PHASE_RECORDED = "recorded"


@dataclass
class PendingInstall:
    job: str
    title: str = ""
    game_id: int | None = None
    phase: str = PHASE_PLACING
    # The worker deletes its archive after the install.
    delete_archive: bool = False
    # What the app does after an install (its own data; see resume.py).
    after: dict[str, object] = field(default_factory=dict)
    # install_archive()'s result, once the library has the install.
    result: dict[str, object] | None = None
    # An archive on this device that was copied to the NAS for the install:
    # its parts, deleted here after a successful install when asked.
    originals: list[str] = field(default_factory=list)
    reported: bool = False
    # The user cancelled it while the worker did not answer.
    cancelled: bool = False
    # How this device's folders and the worker's matched when it started
    # (client.shares): the job's paths are read with these.
    shares: list[list[str]] = field(default_factory=list)

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> PendingInstall | None:
        job = data.get("job")
        if not isinstance(job, str) or not job:
            return None
        game_id = data.get("game_id")
        return cls(
            job=job,
            title=str(data.get("title") or ""),
            game_id=game_id
            if isinstance(game_id, int) and not isinstance(game_id, bool)
            else None,
            phase=PHASE_RECORDED
            if data.get("phase") == PHASE_RECORDED
            else PHASE_PLACING,
            delete_archive=data.get("delete_archive") is True,
            after=as_dict(data.get("after")) or {},
            # 2.1.1 and older kept the game's id and launch file in `recorded`.
            result=as_dict(data.get("result")) or as_dict(data.get("recorded")),
            # 1.3.2 and older also listed the ones to keep, with False here.
            originals=str_list(data.get("originals"))
            if data.get("delete_originals") is not False
            else [],
            reported=data.get("reported") is True,
            cancelled=data.get("cancelled") is True,
            shares=[
                pair
                for item in cast(list[object], data.get("shares") or [])
                if len(pair := str_list(item)) == 2
            ],
        )


_lock = threading.Lock()
# Jobs a thread of this process is working on: the dialog's own install, or
# one the background resume took.
# Each claimed job and the thread that has it.
_claimed: dict[str, int] = {}


def _path() -> str:
    from core.host_platform import get_data_dir

    return os.path.join(get_data_dir(), FILE)


def _read_locked() -> list[PendingInstall]:
    try:
        with open(_path(), encoding="utf-8") as handle:
            raw = cast(object, json.load(handle))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        _log.error("Could not read the NAS installs list: %s", exc)
        return []
    if not isinstance(raw, list):
        return []
    entries: list[PendingInstall] = []
    for item in cast(list[object], raw):
        if isinstance(item, Mapping):
            entry = PendingInstall.from_json(cast(Mapping[str, object], item))
            if entry is not None:
                entries.append(entry)
    return entries


def _write_locked(entries: list[PendingInstall]) -> None:
    path = _path()
    if not entries:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    temp = f"{path}.tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # The entries can name private things (thread URLs, paths): this
    # device's user only.
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump([asdict(entry) for entry in entries], handle)
    os.replace(temp, path)


def entries() -> list[PendingInstall]:
    with _lock:
        return _read_locked()


def save(entry: PendingInstall) -> None:
    """Add the entry, or replace the one with its job id."""
    with _lock:
        current = [e for e in _read_locked() if e.job != entry.job]
        current.append(entry)
        try:
            _write_locked(current)
        except OSError as exc:
            # The install goes on; only a later resume would miss it.
            _log.error("Could not save the NAS install %s: %s", entry.job, exc)


def remove(job: str) -> None:
    with _lock:
        current = _read_locked()
        kept = [e for e in current if e.job != job]
        if len(kept) != len(current):
            try:
                _write_locked(kept)
            except OSError as exc:
                _log.error("Could not update the NAS installs list: %s", exc)


def claim(job: str) -> bool:
    """Take a job for this thread; False when another thread has it."""
    with _lock:
        if job in _claimed:
            return False
        _claimed[job] = threading.get_ident()
        return True


def release(job: str) -> None:
    with _lock:
        _ = _claimed.pop(job, None)


def claimed_by(job: str) -> int | None:
    """The thread that has the job (threading.get_ident()), if any."""
    with _lock:
        return _claimed.get(job)

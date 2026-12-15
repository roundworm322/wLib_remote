# SPDX-License-Identifier: GPL-3.0-or-later
"""NAS installs this device started that are not over yet.

The worker runs an install to its end with or without the app, but the
library database is on this device: once the files are placed, this device
must write its database and ask for the finish. It remembers each install it
hands over (`nas-installs.json` in its data folder) until then. The install
dialog does the rest while it waits; when it stops waiting (the app closed or
crashed, or the worker did not answer), core/remote/resume.py does it later.

An entry moves through these phases:

    placing    handed over; the worker extracts and places the files
    recording  this device is writing its database (it may have stopped
               in the middle)
    recorded   the database is written; the finish was asked for

`reported` marks an install whose result the dialog already showed (the
worker stopped answering during its clean-up): it is only followed to its
end, with nothing more done here.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import cast

_log = logging.getLogger("wlib.remote")

FILE = "nas-installs.json"

PHASE_PLACING = "placing"
PHASE_RECORDING = "recording"
PHASE_RECORDED = "recorded"


@dataclass
class PendingInstall:
    job: str
    title: str = ""
    game_id: int | None = None
    phase: str = PHASE_PLACING
    # record_install() arguments besides the placed install.
    record: dict[str, object] = field(default_factory=dict)
    # {"remove_old", "delete_archive"} for the finish.
    finish: dict[str, object] = field(default_factory=dict)
    # What the app does after an install (its own data; see resume.py).
    after: dict[str, object] = field(default_factory=dict)
    # The placed install (PlacedInstall.to_json()), once known.
    placed: dict[str, object] | None = None
    # The database write (RecordedInstall.to_json()), once done.
    recorded: dict[str, object] | None = None
    # An archive on this device that was copied to the NAS for the install:
    # its parts, deleted here after a successful install when asked.
    originals: list[str] = field(default_factory=list)
    delete_originals: bool = False
    reported: bool = False
    # False until the worker answered the request: an entry is saved before
    # it, so a crash never leaves a job this device does not know.
    sent: bool = True
    created: float = field(default_factory=time.time)

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> PendingInstall | None:
        job = data.get("job")
        if not isinstance(job, str) or not job:
            return None
        game_id = data.get("game_id")
        created = data.get("created")
        originals = data.get("originals")
        return cls(
            job=job,
            title=str(data.get("title") or ""),
            game_id=game_id
            if isinstance(game_id, int) and not isinstance(game_id, bool)
            else None,
            phase=str(data.get("phase") or PHASE_PLACING),
            record=_object(data.get("record")) or {},
            finish=_object(data.get("finish")) or {},
            after=_object(data.get("after")) or {},
            placed=_object(data.get("placed")),
            recorded=_object(data.get("recorded")),
            originals=[str(p) for p in cast(list[object], originals)]
            if isinstance(originals, list)
            else [],
            delete_originals=data.get("delete_originals") is True,
            reported=data.get("reported") is True,
            sent=data.get("sent") is not False,
            created=float(created)
            if isinstance(created, int | float) and not isinstance(created, bool)
            else time.time(),
        )


def _object(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return {str(k): v for k, v in cast(Mapping[object, object], value).items()}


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
    # Record arguments can name private things (cover URLs, tags): this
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

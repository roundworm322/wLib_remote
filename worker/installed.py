# SPDX-License-Identifier: GPL-3.0-or-later
"""Where the games in each served library folder are installed.

Every app has its own library database, and wLib's sync leaves out paths,
since they usually differ between devices. The worker keeps one small index
inside each folder it serves, with paths relative to that folder; an app adds
what it installs and reads where other devices installed theirs, each in its
own paths (core/remote/shares.py).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from typing import cast

from core.remote import protocol
from core.remote.protocol import within
from worker.common import JobError, WorkerConfig

_log = logging.getLogger("wlib.worker")

INDEX = ".wlib-installed.json"
MAX_GAMES = 20_000
_KEY_RE = re.compile(r"(f95|lc):\d{1,20}")


class Installed:
    def __init__(self, config: WorkerConfig) -> None:
        self.config: WorkerConfig = config
        self._lock: threading.Lock = threading.Lock()

    def listing(self) -> dict[str, object]:
        """Every known game whose launch file is there now."""
        games: list[dict[str, object]] = []
        with self._lock:
            for folder in self.config.served():
                for key, entry in _read(folder).items():
                    path = os.path.join(folder, str(entry.get("exe") or ""))
                    if within(path, [folder], strictly=True) and os.path.isfile(path):
                        games.append(
                            {
                                "key": key,
                                "exe_path": path,
                                "version": str(entry.get("version") or ""),
                            }
                        )
        return {"games": games}

    def add(self, body: Mapping[str, object]) -> dict[str, object]:
        """{"games": [{"key", "exe_path", "version"}], "replace": bool}.

        Without `replace`, a game that is already listed and still there
        stays as it is: an older copy on another device never wins."""
        raw = body.get("games")
        if not isinstance(raw, list) or len(cast(list[object], raw)) > MAX_GAMES:
            raise JobError("games must be a list.", protocol.CODE_BAD_REQUEST)
        replace = body.get("replace") is True
        added = 0
        with self._lock:
            served = self.config.served()
            indexes = {folder: _read(folder) for folder in served}
            changed: set[str] = set()
            for item in cast(list[object], raw):
                if not isinstance(item, dict):
                    continue
                game = cast(dict[str, object], item)
                key, exe = game.get("key"), game.get("exe_path")
                if (
                    not isinstance(key, str)
                    or not _KEY_RE.fullmatch(key)
                    or not isinstance(exe, str)
                ):
                    continue
                folder = next(
                    (f for f in served if within(exe, [f], strictly=True)), None
                )
                relative = os.path.relpath(exe, folder) if folder else ""
                if (
                    folder is None
                    or relative.startswith("..")
                    or not os.path.isfile(exe)
                ):
                    continue
                if not replace and any(
                    key in index
                    and os.path.isfile(os.path.join(where, str(index[key].get("exe"))))
                    for where, index in indexes.items()
                ):
                    continue
                for where, index in indexes.items():
                    if where != folder and index.pop(key, None) is not None:
                        changed.add(where)
                indexes[folder][key] = {
                    "exe": relative,
                    "version": str(game.get("version") or "")[:200],
                }
                changed.add(folder)
                added += 1
            for folder in changed:
                _write(folder, indexes[folder])
        return {"added": added}


def _read(folder: str) -> dict[str, dict[str, object]]:
    try:
        with open(os.path.join(folder, INDEX), encoding="utf-8") as handle:
            value = cast(object, json.load(handle))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        key: cast(dict[str, object], entry)
        for key, entry in cast(dict[str, object], value).items()
        if _KEY_RE.fullmatch(key) and isinstance(entry, dict)
    }


def _write(folder: str, index: Mapping[str, object]) -> None:
    path = os.path.join(folder, INDEX)
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(index, handle, indent=0, sort_keys=True)
        os.replace(path + ".tmp", path)
    except OSError as exc:
        _log.warning("Could not save the list of games: %s", type(exc).__name__)

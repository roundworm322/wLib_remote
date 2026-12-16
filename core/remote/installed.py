# SPDX-License-Identifier: GPL-3.0-or-later
"""Find games that another device installed on the NAS (worker/installed.py).

This device only fills a gap: a game it knows, with no launch file or one
that is gone, gets the place the worker names, and only when the file is
really there on this device (the library is mounted). A game that launches
now is never changed.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import cast

from core import database, lewdcorner
from core.f95zone import extract_thread_id
from core.remote.connection import WorkerClient
from core.remote.settings import configured_client, hello
from core.remote.protocol import WorkerError, within

_log = logging.getLogger("wlib.remote")


def game_key(game: Mapping[str, object]) -> str:
    """The game's thread as the index names it, or "" without one."""
    f95 = extract_thread_id(str(game.get("f95_url") or ""))
    if f95:
        return f"f95:{f95}"
    lc = lewdcorner.extract_thread_id(game.get("lc_url"))
    return f"lc:{lc}" if lc else ""


def _entry(game: Mapping[str, object]) -> dict[str, object]:
    return {
        "key": game_key(game),
        "exe_path": str(game.get("exe_path") or ""),
        "version": str(game.get("version") or ""),
    }


def share_game(game_id: int) -> None:
    """Tell the worker where this device just installed a game."""
    client = configured_client(timeout=10)
    game = database.get_game(game_id)
    if client is None or game is None or not game_key(game):
        return
    try:
        _ = client.add_installed([_entry(game)], replace=True)
    except WorkerError as exc:
        _log.info("The worker was not told about an install: %s", exc)


def sync_installed(client: WorkerClient | None = None) -> list[int]:
    """Take over what other devices installed and add what they cannot know.

    Returns the ids of the games that got a launch file."""
    client = client or configured_client(timeout=10)
    if client is None:
        return []
    try:
        info = hello(client)
        served = [str(f) for f in cast(list[object], info.get("served_folders") or [])]
        listed = {
            str(item.get("key")): item
            for item in cast(
                list[dict[str, object]], client.installed().get("games") or []
            )
        }
    except WorkerError as exc:
        _log.info("Could not read the games on the NAS: %s", exc)
        return []
    linked: list[int] = []
    unknown: list[dict[str, object]] = []
    for game in database.get_all_games():
        key, game_id = game_key(game), game.get("id")
        if not key or not isinstance(game_id, int):
            continue
        exe = os.path.expanduser(str(game.get("exe_path") or "").strip())
        if exe and os.path.isfile(exe):
            if key not in listed and within(exe, served, strictly=True):
                unknown.append(_entry(game))
            continue
        # A path outside the NAS may be on a drive that is not mounted now.
        if exe and not within(exe, served):
            continue
        found = listed.get(key)
        path = str(found.get("exe_path") or "") if found else ""
        if found is None or not within(path, served, strictly=True):
            continue
        if not os.path.isfile(path):
            continue
        fields: dict[str, object] = {"exe_path": path}
        if found.get("version"):
            fields["version"] = found["version"]
        _ = database.update_game(game_id, fields)
        linked.append(game_id)
    if unknown:
        try:
            _ = client.add_installed(unknown, replace=False)
        except WorkerError as exc:
            _log.info("Could not add games to the NAS list: %s", exc)
    return linked

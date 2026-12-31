# SPDX-License-Identifier: GPL-3.0-or-later
"""The part of the library an install needs, on the worker and back.

wLib's install_archive() reads and writes the library database, which is on
the device. For an install on the worker the device sends what the install
reads (export()): the updated game's rows, the paths that other games use and
a list of settings. The worker makes a small database of it (create()), runs
install_archive() on that unchanged, and sends back what changed (diff()),
which the device writes into its own library in one transaction (apply()).

What is not known here cannot go wrong here: columns that only one side has
are left out, and new rows get their ids from the device. The worker never
gets a password, token or cookie, notes or play history.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Generator, Mapping, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from typing import cast

from core import database
from core.archive_install import ArchiveInstallError, other_game_paths
from core.remote.protocol import as_dict, str_list

Row = dict[str, object]
# Each table's rows by their primary key, written as JSON.
Contents = dict[str, dict[str, Row]]
Changes = dict[str, dict[str, list[Row]]]

# What an install changes: a game and the rows that belong to it. In this
# order, so that a new game has its id before its other rows are written.
TABLES = (
    "games",
    "game_launch_targets",
    "game_version_events",
    "game_links",
    "game_source_state",
    "source_field_evidence",
    "game_field_origins",
)
# The worker's new rows start here, and those of the next table as much higher:
# no device has such ids, and no two new rows have the same one.
NEW_IDS = 10**12
# Not read by an install, and nobody else's business.
_PRIVATE_COLUMNS = frozenset(
    {
        "progress",
        "note_links",
        "personal_bookmarks",
        "command_line_args",
        "pre_launch_command",
        "post_exit_command",
        "runner_scripts",
        "user_screenshot_files",
        "last_played",
        "playtime_seconds",
    }
)
# What sync shares anyway, less what has nothing to do with an install.
_PRIVATE_SETTINGS = ("discover_", "library_filter_presets", "onboarding")
_DEVICE_SETTINGS = (
    "downloads_folder",
    "library_folder_pattern",
    database.PREVIOUS_VERSIONS_KEEP_SETTING,
)
# The installs written into this library, so that none is written twice:
# {job: {the worker's id: the id here}}. Never exported or synced.
APPLIED_SETTING = "nas_installs_applied"
_APPLIED_KEPT = 20


class LibraryChanged(ArchiveInstallError):
    """The library changed meanwhile, so the install does not fit any more."""


def _rows(conn: sqlite3.Connection, query: str, *values: object) -> list[Row]:
    cursor = conn.execute(query, values)
    names = [str(column[0]) for column in cursor.description]
    found = cast(list[tuple[object, ...]], cursor.fetchall())
    return [dict(zip(names, row, strict=True)) for row in found]


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, bool]:
    """The table's columns, each with whether it is in the primary key."""
    rows = _rows(conn, f"PRAGMA table_info({table})")
    return {str(row["name"]): bool(row["pk"]) for row in rows}


def _insert(conn: sqlite3.Connection, table: str, row: Row, verb: str) -> int:
    names, marks = ", ".join(row), ", ".join("?" * len(row))
    cursor = conn.execute(
        f"{verb} INTO {table} ({names}) VALUES ({marks})", list(row.values())
    )
    return cursor.lastrowid or 0


# --- the device: what the install reads -------------------------------------


def export(game_id: int | None) -> dict[str, object]:
    """What install_archive() reads of this library to install `game_id`."""
    from core.launcher import launch_env_overrides

    tables: dict[str, list[Row]] = {}
    prefix = ""
    with closing(database.get_connection()) as conn:
        settings = {
            str(row["key"]): str(row["value"])
            for row in _rows(conn, "SELECT key, value FROM settings")
        }
        if game_id is not None:
            for table in TABLES:
                key = "id" if table == "games" else "game_id"
                rows = _rows(conn, f"SELECT * FROM {table} WHERE {key} = ?", game_id)
                if table == "games" and rows:
                    named = launch_env_overrides(
                        rows[0].get("command_line_args"), rows[0].get("launch_mode")
                    )
                    prefix = named.get("WINEPREFIX", "")
                tables[table] = [
                    {k: v for k, v in row.items() if k not in _PRIVATE_COLUMNS}
                    for row in rows
                ]
    if game_id is not None and not tables["games"]:
        raise ArchiveInstallError("The game to update was not found.")
    wanted = (*database.GENERAL_SETTINGS_KEYS, *_DEVICE_SETTINGS)
    folders, default = database.get_library_folders()
    return {
        "tables": tables,
        "settings": {
            key: settings[key]
            for key in wanted
            if key in settings and not key.startswith(_PRIVATE_SETTINGS)
        },
        # Lists, not JSON in a setting: the paths in them are translated.
        "library_folders": folders,
        "library_folder": default,
        "other_paths": other_game_paths(game_id),
        "wine_prefix": prefix,
    }


def exe_paths(library: Mapping[str, object]) -> list[str]:
    """The launch files of the exported game."""
    tables = as_dict(library.get("tables")) or {}
    paths: list[str] = []
    for table in ("games", "game_launch_targets"):
        for row in cast(list[object], tables.get(table) or []):
            path = str((as_dict(row) or {}).get("exe_path") or "").strip()
            if path:
                paths.append(os.path.abspath(os.path.expanduser(path)))
    return paths


# --- the worker: the copy ----------------------------------------------------

_copy: ContextVar[str] = ContextVar("wlib_library_copy", default="")
_route_lock = threading.Lock()


def _open_copy(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10)
    _ = conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _route() -> None:
    """Have core.database open the copy in a thread that is in opened()."""
    with _route_lock:
        before = database.get_connection
        if getattr(before, "opens_copies", False):
            return

        def get_connection() -> sqlite3.Connection:
            path = _copy.get()
            return _open_copy(path) if path else before()

        get_connection.opens_copies = True  # pyright: ignore[reportFunctionMemberAccess]
        database.get_connection = get_connection


@contextmanager
def opened(path: str) -> Generator[None]:
    """Use the copy at `path` as the library, in this thread only."""
    _route()
    token = _copy.set(path)
    try:
        yield
    finally:
        _copy.reset(token)


def create(path: str, library: Mapping[str, object], folders: Sequence[str]) -> None:
    """Make the copy at `path` from an export(); `folders` are its library
    folders. Raises ValueError for an export that cannot be read."""
    # Made on this computer's own disk: the library's can be one where SQLite
    # has no write-ahead log, which wLib's own start-up turns on.
    with tempfile.TemporaryDirectory(prefix="wlib-library-") as made_in:
        made = os.path.join(made_in, "library.db")
        with opened(made):
            database.init_db()
        with closing(_open_copy(made)) as conn:
            _ = conn.execute("PRAGMA journal_mode=DELETE")
            _ = conn.execute("PRAGMA foreign_keys=OFF")
            with conn:
                try:
                    _fill(conn, library, folders)
                except (sqlite3.Error, TypeError) as exc:
                    raise ValueError(f"The library rows are not valid: {exc}") from exc
        with open(made, "rb") as source:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as target:
                shutil.copyfileobj(source, target)


def _fill(
    conn: sqlite3.Connection, library: Mapping[str, object], folders: Sequence[str]
) -> None:
    # The device's own triggers run when it writes the changes.
    for row in _rows(conn, "SELECT name FROM sqlite_master WHERE type = 'trigger'"):
        _ = conn.execute(f'DROP TRIGGER "{row["name"]}"')
    settings = as_dict(library.get("settings")) or {}
    default = str(library.get("library_folder") or "")
    settings["library_folders"] = json.dumps(list(folders))
    settings["library_folder"] = default if default in folders else ""
    for key, value in settings.items():
        row: Row = {"key": key, "value": str(value)}
        _ = _insert(conn, "settings", row, "INSERT OR REPLACE")
    tables = as_dict(library.get("tables")) or {}
    prefix = str(library.get("wine_prefix") or "")
    for table in TABLES:
        known = _columns(conn, table)
        for item in cast(list[object], tables.get(table) or []):
            row = {k: v for k, v in (as_dict(item) or {}).items() if k in known}
            if table == "games" and prefix:
                row["command_line_args"] = (
                    f"{shlex.quote(f'WINEPREFIX={prefix}')} %command%"
                )
            _ = _insert(conn, table, row, "INSERT")
    # Other games are here only for the folders they use.
    for number, path in enumerate(str_list(library.get("other_paths")), 1):
        row = {"id": -number, "title": "", "exe_path": path}
        _ = _insert(conn, "games", row, "INSERT")
    _ = conn.execute("DELETE FROM sqlite_sequence")
    counted = _rows(
        conn, "SELECT name FROM sqlite_master WHERE sql LIKE '%AUTOINCREMENT%'"
    )
    for number, item in enumerate(counted, 1):
        row = {"name": item["name"], "seq": number * NEW_IDS}
        _ = _insert(conn, "sqlite_sequence", row, "INSERT")


def read(path: str) -> Contents:
    """The copy's rows by their primary key, for diff()."""
    contents: Contents = {}
    with closing(_open_copy(path)) as conn:
        for table in TABLES:
            keys = [name for name, primary in _columns(conn, table).items() if primary]
            contents[table] = {
                json.dumps({key: row[key] for key in keys}): row
                for row in _rows(conn, f"SELECT * FROM {table}")
            }
    return contents


def diff(before: Contents, after: Contents) -> Changes:
    """What an install changed: for each table the new rows ("insert"), the
    new values ("update") and the rows that are gone ("delete")."""
    changes: Changes = {}
    for table in TABLES:
        old, new = before[table], after[table]
        updated: list[Row] = []
        for key, row in new.items():
            if key in old and old[key] != row:
                values = {k: v for k, v in row.items() if old[key][k] != v}
                updated.append(
                    {"key": as_dict(cast(object, json.loads(key))), "set": values}
                )
        found = {
            "insert": [row for key, row in new.items() if key not in old],
            "update": updated,
            "delete": [
                as_dict(cast(object, json.loads(key))) or {} for key in old.keys() - new
            ],
        }
        if any(found.values()):
            changes[table] = found
    return changes


def installed_game(changes: Changes, after: Contents) -> Row | None:
    """The game that an install added or gave another version, if it did."""
    found = changes.get("games") or {}
    if found.get("insert"):
        return found["insert"][0]
    for item in found.get("update") or []:
        if "exe_path" in item["set"] or "version" in item["set"]:  # pyright: ignore[reportOperatorIssue]
            return after["games"][json.dumps(item["key"])]
    return None


# --- the device: writing what changed ------------------------------------------


def in_library(lc_url: str) -> bool:
    """Whether a game with this LewdCorner thread is in the library."""
    from core import lewdcorner

    wanted = lewdcorner.validated_thread_url(lc_url)
    if not wanted:
        return False
    with closing(database.get_connection()) as conn:
        return _has_thread(conn, wanted)


def _has_thread(conn: sqlite3.Connection, lc_url: str) -> bool:
    conn.row_factory = sqlite3.Row
    try:
        return bool(
            database._find_lc_game_row(conn, lc_url)  # pyright: ignore[reportPrivateUsage]
        )
    finally:
        conn.row_factory = None


def renumbered(value: object, ids: Mapping[int, int]) -> object:
    """`value` with the worker's new ids replaced by this library's."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return ids.get(value, value) if value > NEW_IDS else value
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value).items()
        return {key: renumbered(item, ids) for key, item in items}
    if isinstance(value, list):
        return [renumbered(item, ids) for item in cast(list[object], value)]
    return value


def apply(
    job: str, game_id: int | None, changes: Mapping[str, object]
) -> dict[int, int]:
    """Write an install's diff() into this library, once for each `job`.

    `game_id` is the game that was updated, or None for a new one: rows of any
    other game are refused. Returns the new rows' ids for renumbered(). Raises
    LibraryChanged, with nothing written, when the game is gone or a new one
    is already there; sqlite3.Error when the library cannot be written now.
    """
    from core import play_history

    with closing(database.get_connection()) as conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        with conn:
            applied = _applied(conn)
            if job in applied:
                return applied[job]
            ids: dict[int, int] = {}
            own: set[int] = set() if game_id is None else {game_id}
            if game_id is not None and not _rows(
                conn, "SELECT 1 FROM games WHERE id = ?", game_id
            ):
                raise LibraryChanged("The game is not in the library any more.")
            for table in TABLES:
                found = as_dict(changes.get(table)) or {}
                _write(conn, table, found, ids, own)
            added = {game for game in own if game != game_id}
            if added:
                _ = play_history.give_back(conn.cursor(), sorted(added))
            applied[job] = ids
            kept = dict(list(applied.items())[-_APPLIED_KEPT:])
            row: Row = {"key": APPLIED_SETTING, "value": json.dumps(kept)}
            _ = _insert(conn, "settings", row, "INSERT OR REPLACE")
    return ids


def _applied(conn: sqlite3.Connection) -> dict[str, dict[int, int]]:
    rows = _rows(conn, "SELECT value FROM settings WHERE key = ?", APPLIED_SETTING)
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        saved = cast(
            dict[str, dict[str, int]], json.loads(str(rows[0]["value"])) if rows else {}
        )
        return {
            job: {int(there): int(here) for there, here in ids.items()}
            for job, ids in saved.items()
        }
    return {}


def _write(
    conn: sqlite3.Connection,
    table: str,
    found: Mapping[str, object],
    ids: dict[int, int],
    own: set[int],
) -> None:
    known = _columns(conn, table)
    owner = "id" if table == "games" else "game_id"

    def rows(kind: str) -> list[Row]:
        items = cast(list[object], found.get(kind) or [])
        return [as_dict(renumbered(item, ids)) or {} for item in items]

    def where(key: Row) -> tuple[str, list[object]]:
        names = [name for name, primary in known.items() if primary]
        # A row of another game matches nothing.
        games = ", ".join(str(int(number)) for number in own)
        parts = [*(f"{name} = ?" for name in names), f"{owner} IN ({games})"]
        return " AND ".join(parts), [key.get(name) for name in names]

    for key in rows("delete"):
        clause, values = where(key)
        _ = conn.execute(f"DELETE FROM {table} WHERE {clause}", values)
    for item in rows("update"):
        clause, values = where(as_dict(item.get("key")) or {})
        fresh = {
            k: v for k, v in (as_dict(item.get("set")) or {}).items() if k in known
        }
        if fresh:
            sets = ", ".join(f"{name} = ?" for name in fresh)
            _ = conn.execute(
                f"UPDATE {table} SET {sets} WHERE {clause}", [*fresh.values(), *values]
            )
    for row in rows("insert"):
        there = row.pop("id", None)
        fresh = {name: value for name, value in row.items() if name in known}
        if table == "games":
            if own:
                raise LibraryChanged("The remote worker added a second game.")
            if fresh.get("lc_url") and _has_thread(conn, str(fresh["lc_url"])):
                raise LibraryChanged(
                    "This LewdCorner thread is already in the library."
                )
            # A collection can have been deleted while the worker unpacked.
            names = str_list(
                cast(object, json.loads(str(fresh.get("collections") or "[]")))
            )
            fresh["collections"] = json.dumps(
                database._new_row_collections(  # pyright: ignore[reportPrivateUsage]
                    conn.cursor(), names
                )
            )
        elif fresh.get("game_id") not in own:
            raise LibraryChanged("The remote worker changed another game.")
        # Replacing a game would delete the one that is there.
        verb = "INSERT" if table == "games" else "INSERT OR REPLACE"
        here = _insert(conn, table, fresh, verb)
        if isinstance(there, int):
            ids[there] = here
        if table == "games":
            own.add(here)

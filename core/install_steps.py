# SPDX-License-Identifier: GPL-3.0-or-later
"""What the steps of an install hand to each other, as plain data.

core/archive_install.py installs in four steps: gather_install_context() reads
the library, place_files() does the file work, record_install() writes the
library, and finish_install() cleans up. The two file steps never open the
library database, so they can run in another process or on another machine,
and after a restart: each step's result goes through to_json() and from_json().

The functions that a file step shares with the rest of wLib read the library
through this module (get_game(), list_game_launch_targets() and so on). In a
file step they answer from its InstallContext, and elsewhere from the database.
"""

from __future__ import annotations

import copy
import functools
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from dataclasses import fields as dataclass_fields
from typing import TYPE_CHECKING, ClassVar, Self, cast

if TYPE_CHECKING:
    from core.database import LaunchTarget
    from core.game_mods import UpdateCarry

# The game settings that can point into a prefix.
PREFIX_SETTINGS = ("custom_prefix", "save_path_override")

# Fields of the updated game's library row that an install reads.
UPDATE_GAME_FIELDS = (
    "id",
    "sync_uid",
    "title",
    "developer",
    "version",
    "engine",
    "exe_path",
    "save_path_override",
    "default_target_label",
)
TARGET_FIELDS = (
    "id",
    "label",
    "exe_path",
    "version",
    "install_root",
    "version_kind",
)


# The type of the fields below whose default is None.
_NULLABLE: dict[str, type] = {
    "game": dict,
    "installed_target": dict,
    "kept_version_target": dict,
    "game_id": int,
    "target_id": int,
    "override_rel": str,
    "new_default_error": str,
}


class _JsonData:
    """A dataclass that goes to the machine doing the other steps as JSON."""

    # Fields that never leave this process.
    LOCAL: ClassVar[frozenset[str]] = frozenset()

    def to_json(self) -> dict[str, object]:
        return {
            name: copy.deepcopy(cast(object, getattr(self, name)))
            for name in self._names()
        }

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> Self:
        """Rebuild from to_json(); a value of another type leaves the default."""
        made = cls()
        for name in cls._names():
            value = data.get(name)
            default = cast(object, getattr(made, name))
            if type(value) is (_NULLABLE.get(name) or default.__class__):
                setattr(made, name, copy.deepcopy(value))
        return made

    @classmethod
    def _names(cls) -> list[str]:
        fields = dataclass_fields(cast(type[InstallContext], cls))
        return [item.name for item in fields if item.name not in cls.LOCAL]


@dataclass
class InstallContext(_JsonData):
    """What an install reads from the library database, as plain data.

    gather_install_context() reads it where the database is; place_files()
    only uses it, so the file work can run on another machine.
    """

    # get_library_folders(), as configured.
    library_folders: list[str] = dataclass_field(default_factory=list)
    downloads_folder: str = ""
    # The updated game's row (UPDATE_GAME_FIELDS only); None for a new game.
    game: dict[str, object] | None = None
    # The updated game's launch targets (TARGET_FIELDS only).
    targets: list[dict[str, object]] = dataclass_field(default_factory=list)
    # other_game_paths() for the updated game.
    other_paths: list[str] = dataclass_field(default_factory=list)
    # The new folder becomes another version of the game, next to the default.
    # A part does the same (`mode` "part", named `part`).
    adding_version: bool = False
    mode: str = ""
    version_name: str = ""
    # The part (season, episode) that the files are, or "".
    part: str = ""
    # The folder the user was shown for it; another one stops the install.
    expected_destination: str = ""
    # Keep the replaced version as a launch target, where that can be done.
    keep_old: bool = False
    # Copy the files the user added to the replaced folder (core/added_files.py).
    keep_added_files: bool = True
    # The game's own Wine prefixes, and the one its custom_prefix names
    # (core/install_prefixes.py).
    wine_prefixes: list[str] = dataclass_field(default_factory=list)
    custom_prefix: str = ""

    @property
    def exe_paths(self) -> list[str]:
        """The launch files of the updated game and its targets."""
        rows = [self.game or {}, *self.targets]
        found = [str(row.get("exe_path") or "") for row in rows]
        return [path for path in found if path.strip()]


@dataclass
class PlacedInstall(_JsonData):
    """A new version moved into place, before the library database knows of it.

    place_files() returns it; record_install() writes the database from it;
    finish_install() and undo_placement() do the file work after (or instead
    of) that. Everything but LOCAL survives to_json(), so
    the database side can run on another machine than the file side.
    """

    LOCAL: ClassVar[frozenset[str]] = frozenset(
        {
            "mod_carry",
            "mods_handled",
            "mods_moved",
            "mods_turned_off",
            "kept_mods_error",
        }
    )

    archive_path: str = ""
    # Every part of a multi-part archive, for delete_archive.
    archive_parts: list[str] = dataclass_field(default_factory=list)
    source_kind: str = "archive"
    # The archive or folder is still there: a downloaded folder can be moved.
    source_left: bool = False
    library_folder: str = ""
    library_folders: list[str] = dataclass_field(default_factory=list)
    pattern: str = ""
    game_id: int | None = None
    target_id: int | None = None
    title: str = ""
    version: str = ""
    creator: str = ""
    # The engine to store: the caller's, the stored one, or detected for {engine}.
    engine: str = ""
    destination: str = ""
    dest_real: str = ""
    # The launch file in the new version ("" with needs_executable).
    exe_path: str = ""
    needs_executable: bool = False
    # The folder the game runs from: saves and targets are relative to it.
    new_install_dir: str = ""
    detected_engine: str = ""
    # The game row's executable before the update.
    default_exe: str = ""
    old_root: str = ""
    old_install: str = ""
    old_override: str = ""
    # The version of the replaced default target or part.
    old_version: str = ""
    default_target_label: str = ""
    # An in-place update's previous folder, renamed to .wlib-old-<ts>.
    old_backup: str = ""
    old_root_for_targets: str = ""
    override_rel: str | None = None
    override_from_install: bool = False
    # The new folder is another version of the game, under this name, or
    # another part of it, named `part`.
    adding_version: bool = False
    mode: str = ""
    version_name: str = ""
    part: str = ""
    # The replaced target is a part, which has its own mods.
    replacing_part: bool = False
    # The replaced version stays, as a launch target.
    keeping_old: bool = False
    # can_remove_old_folder() as the file work left it.
    guard: dict[str, object] = dataclass_field(default_factory=dict)
    # The previous install had mods, turned off for the update.
    carries_mods: bool = False
    mods_rel: str = ""
    mod_carry: UpdateCarry | None = dataclass_field(
        default=None, repr=False, compare=False
    )
    mods_handled: bool = False
    mods_moved: int = 0
    mods_turned_off: int = 0
    # Why the kept previous version could not get its mods back.
    kept_mods_error: str = ""
    # InstallPrefixes.to_json(): the Wine prefixes an in-place update renamed
    # aside, to move back into the new version.
    prefixes: dict[str, object] = dataclass_field(default_factory=dict)
    # InstallFiles.to_json(): the files the user added to the replaced version.
    added_files: dict[str, object] = dataclass_field(default_factory=dict)


@dataclass
class RecordedInstall(_JsonData):
    """What record_install() wrote, for finish_install()."""

    game_id: int | None = None
    exe_path: str = ""
    unmoved_targets: list[dict[str, object]] = dataclass_field(default_factory=list)
    guard: dict[str, object] = dataclass_field(default_factory=dict)
    # The updated game's (or part's) executable now, where the mods go.
    new_default_exe: str = ""
    # Why the row could not be read back (None when it was).
    new_default_error: str | None = None
    # The launch targets this install added for a version (database rows).
    installed_target: dict[str, object] | None = None
    kept_version_target: dict[str, object] | None = None


# The context of the file step that runs now; None outside one.
_reading: ContextVar[InstallContext | None] = ContextVar("reading", default=None)


def file_step[**P, R](step: Callable[P, R]) -> Callable[P, R]:
    """Make the library reads below answer from the step's `context` argument."""

    @functools.wraps(step)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _reading.set(cast(InstallContext, kwargs["context"]))
        try:
            return step(*args, **kwargs)
        finally:
            _reading.reset(token)

    return run


def get_game(game_id: int) -> Mapping[str, object] | None:
    context = _reading.get()
    if context is not None:
        return context.game
    from core import database

    return database.get_game(game_id)


def list_game_launch_targets(game_id: int) -> list[LaunchTarget]:
    context = _reading.get()
    if context is not None:
        return cast("list[LaunchTarget]", cast(object, context.targets))
    from core import database

    return database.list_game_launch_targets(game_id)


def get_library_folders() -> tuple[list[str], str]:
    context = _reading.get()
    if context is not None:
        folders = list(context.library_folders)
        return folders, folders[0] if folders else ""
    from core import database

    return database.get_library_folders()


def known_other_paths() -> list[str] | None:
    """archive_install.other_game_paths() for the updated game, in a file step."""
    context = _reading.get()
    return None if context is None else list(context.other_paths)

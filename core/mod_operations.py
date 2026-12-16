# SPDX-License-Identifier: GPL-3.0-or-later
"""Where a game's mods are read and changed.

The API (core/api_mixins/mods.py) and recipes (core/recipe_apply.py) call the
mod operations through mod_operations(). The remote worker fills in
`remote_operations` (core/remote/hooks.py) with a subclass that runs each one
on the machine that holds the game folder when that folder is on its share.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Sequence

from core import game_mods, game_mods_staging
from core.game_mods import (
    Mod,
    ModState,
    Preview,
    RecipeRef,
    RecoveredChange,
    RootDetection,
)


class ModOperations:
    """The operations that read or change a game's mods, run on this device."""

    def on_worker(self, root: str) -> bool:
        """Whether the remote worker changes this folder's mods."""
        _ = root
        return False

    def read_state(self, root: str) -> ModState:
        return game_mods.read_state(root)

    def tidy(self, root: str, keep: Iterable[str] = ()) -> None:
        """Repair an unfinished change and delete previews an earlier session left."""
        _ = game_mods.recover_root(root)
        game_mods.discard_all_staged(root, keep=keep)

    def recover_pending_changes(
        self, on_repaired: Callable[[RecoveredChange], None] | None = None
    ) -> list[RecoveredChange]:
        return game_mods.recover_pending_changes(on_repaired)

    def hash_file(
        self,
        root: str,
        path: str,
        *,
        cancel: threading.Event | None = None,
        bytes_cb: Callable[[int, int], None] | None = None,
    ) -> tuple[int, str]:
        _ = root
        return game_mods_staging.hash_file(path, cancel=cancel, bytes_cb=bytes_cb)

    def stage_archive(
        self,
        root: str,
        archive_path: str,
        *,
        password: str = "",
        cancel: threading.Event | None = None,
        bytes_cb: Callable[[int, int], None] | None = None,
    ) -> str:
        return game_mods_staging.stage_archive(
            root, archive_path, password=password, cancel=cancel, bytes_cb=bytes_cb
        )

    def stage_folder(
        self,
        root: str,
        folder: str,
        *,
        cancel: threading.Event | None = None,
        bytes_cb: Callable[[int, int], None] | None = None,
    ) -> str:
        return game_mods_staging.stage_folder(
            root, folder, cancel=cancel, bytes_cb=bytes_cb
        )

    def detect_mod_root(self, root: str, staged_id: str) -> RootDetection:
        return game_mods.detect_mod_root(game_mods.staging_dir(root, staged_id), root)

    def build_preview(
        self,
        game_root: str,
        staged_id: str,
        mod_root: str,
        target: str,
        state: ModState,
    ) -> Preview:
        return game_mods.build_preview(game_root, staged_id, mod_root, target, state)

    def preview_folders(self, root: str, staged_id: str) -> tuple[list[str], list[str]]:
        """The mod's folders and the game's folders that the preview offers."""
        return game_mods.staged_folder_list(root, staged_id), game_mods.game_folders(
            root
        )

    def discard_staged(self, root: str, staged_id: str) -> None:
        game_mods.discard_staged(root, staged_id)

    def add_staged_mod(
        self,
        root: str,
        game_id: int,
        staged_id: str,
        *,
        mod_root: str,
        target: str,
        name: str,
        made_for: str,
        source: str,
        added_at: str,
        source_size: int = 0,
        source_sha256: str = "",
        recipe: RecipeRef | None = None,
    ) -> Mod:
        """add_staged_mod(); the mod is added turned off."""
        return game_mods.add_staged_mod(
            root,
            game_id,
            staged_id,
            mod_root=mod_root,
            target=target,
            name=name,
            made_for=made_for,
            source=source,
            added_at=added_at,
            source_size=source_size,
            source_sha256=source_sha256,
            recipe=recipe,
        )

    def set_enabled(
        self, root: str, game_id: int, mod_id: str, enabled: bool
    ) -> ModState:
        return game_mods.set_enabled(root, game_id, mod_id, enabled)

    def set_order(self, root: str, game_id: int, order: Sequence[str]) -> ModState:
        return game_mods.set_order(root, game_id, order)

    def change_mods(self, root: str, game_id: int, mods: Sequence[Mod]) -> ModState:
        return game_mods.change_mods(root, game_id, mods)

    def remove_mod(self, root: str, game_id: int, mod_id: str) -> ModState:
        return game_mods.remove_mod(root, game_id, mod_id)

    def restore_after_update(self, root: str, game_id: int) -> ModState:
        return game_mods.restore_after_update(root, game_id)

    def update_details(
        self,
        root: str,
        mod_id: str,
        *,
        name: str | None = None,
        made_for: str | None = None,
    ) -> Mod:
        return game_mods.update_details(root, mod_id, name=name, made_for=made_for)

    def mark_seen(self, root: str) -> None:
        game_mods.mark_seen(root)


_LOCAL_OPERATIONS = ModOperations()
# Filled in by core/remote/hooks.py; None runs every operation here.
remote_operations: ModOperations | None = None


def mod_operations() -> ModOperations:
    return remote_operations or _LOCAL_OPERATIONS

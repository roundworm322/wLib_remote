# SPDX-License-Identifier: GPL-3.0-or-later
"""Game mods in a library folder the remote worker serves, changed by the worker.

Turning a mod on or off renames every file of it, and each rename checks both
paths first. Over a network share that is several round trips per file; on
the machine that holds the share it is none.

The functions here are the operations of core/mod_operations.py, which
WorkerModOperations (at the end) puts in place of the local ones. Each runs on
the worker when it serves the game's folder, and as the local operation
otherwise: a game on this device's own drive is never sent to the worker.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import cast, override

from core import game_mods, game_mods_staging
from core.archive_install import ArchiveInstallError
from core.archive_volumes import volume_set
from core.game_mods import (
    Mod,
    ModError,
    ModState,
    Preview,
    RecipeRef,
    RecoveredChange,
    RootCandidate,
    RootDetection,
)
from core.mod_operations import ModOperations
from core.remote import settings as remote_settings
from core.remote import protocol
from core.remote.connection import WorkerClient
from core.remote.share_cache import refresh_folders
from core.remote.protocol import WorkerError, str_list

_log = logging.getLogger(__name__)

SETTING_MODS = "remote_worker_mods"

# The worker's identity and folders are asked for again after this long.
HELLO_SECONDS = 30.0
# A change whose worker stops answering is given up after this long.
LOST_SECONDS = 60.0
RETRY_SECONDS = 0.5

BytesCb = Callable[[int, int], None]

# Tells this run of wLib from other devices, so the worker keeps their previews.
_SESSION = uuid.uuid4().hex

_hello_lock = threading.Lock()
_hello: tuple[tuple[str, str], float, dict[str, object]] | None = None


def enabled() -> bool:
    """Whether this device has a worker set up and lets it change mods."""
    from core.database import get_setting

    try:
        if (get_setting(SETTING_MODS) or "true") != "true":
            return False
    except (OSError, sqlite3.Error):
        return False
    return remote_settings.configured_client() is not None


def on_worker(root: str) -> bool:
    """Whether the mods of the game in `root` are changed on the worker.

    Decided from the folders it had when last reached, without asking it."""
    known = remote_settings.library_roots()
    return (
        known is not None and remote_settings.lexically_within(root, known)
    ) and enabled()


def _worker(root: str) -> WorkerClient | None:
    """The worker that changes the mods in `root`; None for this device.

    Raises ModError when the worker serves the folder but cannot be used now:
    changing the files from here could interleave with a change it runs."""
    if not enabled():
        return None
    known = remote_settings.library_roots()
    if known is not None and not remote_settings.lexically_within(
        root, [*known, *remote_settings.folders_to_compare()]
    ):
        return None
    client = remote_settings.configured_client()
    if client is None:
        return None
    try:
        info = _identity(client)
    except WorkerError as exc:
        if known is None:
            return None  # Never reached: it has never changed anything here.
        raise ModError(
            f"{exc} Mods of games on the NAS are changed there; "
            + "you can turn that off in Settings, Remote worker."
        ) from exc
    served = info.get("served_folders")
    folders = [str(f) for f in cast(list[object], served)] if served else []
    if protocol.within(root, folders, strictly=True):
        return client
    _forget_identity()
    away = info.get("unavailable_folders")
    if protocol.within(root, str_list(away)):
        raise ModError(
            "This game's library folder is not available on the NAS right now."
        )
    return None


def _identity(client: WorkerClient) -> dict[str, object]:
    global _hello
    key = (client.base, client.token_key)
    with _hello_lock:
        if (
            _hello is not None
            and _hello[0] == key
            and time.monotonic() - _hello[1] < HELLO_SECONDS
        ):
            return _hello[2]
    info = remote_settings.hello(client)
    with _hello_lock:
        _hello = (key, time.monotonic(), info)
    return info


def _forget_identity() -> None:
    global _hello
    with _hello_lock:
        _hello = None


# --- one operation on the worker -------------------------------------------


def _run(
    client: WorkerClient,
    root: str,
    op: str,
    args: Mapping[str, object] | None = None,
    *,
    cancel: threading.Event | None = None,
    bytes_cb: BytesCb | None = None,
) -> dict[str, object]:
    """Run one operation on the worker and wait for it; its result.

    The operation's id is made here, so asking again after a lost answer
    never runs it twice."""
    op_id = uuid.uuid4().hex
    body = {"id": op_id, "op": op, "root": root, "args": dict(args or {})}
    started = cancel_sent = False
    failing_since: float | None = None
    last: tuple[object, object] | None = None
    while True:
        try:
            if cancel is not None and cancel.is_set() and started and not cancel_sent:
                _ = client.cancel_mods(op_id)
                cancel_sent = True
            status = client.mods_status(op_id) if started else client.start_mods(body)
        except WorkerError as exc:
            if exc.code != protocol.CODE_UNREACHABLE:
                _forget_identity()
                raise ModError(str(exc)) from exc
            now = time.monotonic()
            failing_since = failing_since or now
            if now - failing_since > LOST_SECONDS:
                _forget_identity()
                raise LostWorker(
                    f"Lost the remote worker: {exc} An unfinished change is "
                    + "undone when the mods are next opened with the worker running."
                ) from exc
            time.sleep(RETRY_SECONDS)
            continue
        started, failing_since = True, None
        done, total = status.get("done"), status.get("total")
        if (
            bytes_cb is not None
            and isinstance(done, int)
            and isinstance(total, int)
            and total
            and (done, total) != last
        ):
            last = (done, total)
            bytes_cb(done, total)
        state = status.get("state")
        if state == protocol.STATE_FAILED:
            _raise(status)
        if state == protocol.STATE_DONE:
            result = status.get("result")
            found = cast(dict[str, object], result) if isinstance(result, dict) else {}
            _see(root, found)
            return found


class LostWorker(ModError):
    """The worker stopped answering; whether the change finished is unknown."""


def _raise(status: Mapping[str, object]) -> None:
    kind = status.get("kind")
    message = str(status.get("error") or "The remote worker could not change the mods.")
    path = str(status.get("path") or "")
    for error in (
        game_mods.ModStateDamaged,
        game_mods.ModFileMissing,
        game_mods.ModPathConflict,
        ModError,
    ):
        if kind == error.__name__:
            raise error(message, path)
    if str(status.get("error_code") or "") == protocol.CODE_INTERNAL:
        raise ModError(message)
    protocol.raise_job_error(status)


def _see(root: str, result: Mapping[str, object]) -> None:
    """Let this device see the folders the worker changed."""
    changed = result.get("folders")
    if not isinstance(changed, list):
        return
    refresh_folders(
        [
            os.path.dirname(root),
            root,
            game_mods.mods_dir(root),
            game_mods.to_os(root, game_mods.join_rel(game_mods.MODS_DIR, "staging")),
            *(game_mods.to_os(root, str(rel)) for rel in cast(list[object], changed)),
        ]
    )


def _state(result: Mapping[str, object]) -> ModState:
    return game_mods.state_from_json(result.get("state"))


def _change(
    client: WorkerClient, root: str, game_id: int, op: str, args: Mapping[str, object]
) -> dict[str, object]:
    """An operation that moves game files. Listed on this device while it runs,
    so the next start has an interrupted one undone (recover_pending_changes)."""
    game_mods.add_pending_change(game_id, root)
    try:
        result = _run(client, root, op, {**args, "game_id": game_id})
    except LostWorker:
        raise
    except BaseException:
        game_mods.remove_pending_change(root)
        raise
    game_mods.remove_pending_change(root)
    return result


# --- reading ----------------------------------------------------------------


def read_state(root: str) -> ModState:
    """The mod list, as it is on the share now."""
    if on_worker(root):
        refresh_folders([root, game_mods.mods_dir(root)])
    return game_mods.read_state(root)


def tidy(root: str, keep: Iterable[str] = ()) -> None:
    """Repair an unfinished change and delete previews an earlier session left."""
    kept = list(keep)
    if not on_worker(root):
        _ = game_mods.recover_root(root)
        game_mods.discard_all_staged(root, keep=kept)
        return
    try:
        client = _worker(root)
        if client is not None:
            _ = _run(client, root, "tidy", {"keep": kept, "session": _SESSION})
        else:  # Asked just now: the folder is not the worker's.
            _ = game_mods.recover_root(root)
            game_mods.discard_all_staged(root, keep=kept)
    except game_mods.ModStateDamaged:
        raise
    except ModError as exc:
        # The list can still be read; nothing is repaired from here, where a
        # change the worker is running would look like an unfinished one.
        _log.info("The remote worker did not check the mods: %s", exc)


def recover_pending_changes(
    on_repaired: Callable[[RecoveredChange], None] | None = None,
) -> list[RecoveredChange]:
    """At start: undo unfinished changes; the worker undoes its own, meanwhile."""
    if any(on_worker(pending.root) for pending in game_mods.list_pending_changes()):
        threading.Thread(
            target=recover_on_worker,
            args=(on_repaired,),
            name="wlib-mods-recovery",
            daemon=True,
        ).start()
    return game_mods.recover_pending_changes(on_repaired, skip=on_worker)


def recover_on_worker(
    on_repaired: Callable[[RecoveredChange], None] | None = None,
) -> None:
    for pending in game_mods.list_pending_changes():
        if not on_worker(pending.root):
            continue
        try:
            client = _worker(pending.root)
            if client is None:
                continue
            result = _run(
                client, pending.root, "tidy", {"keep": [], "session": _SESSION}
            )
        except (ModError, ArchiveInstallError, OSError) as exc:
            _log.warning("Mod recovery waits for the remote worker: %s", exc)
            continue
        if result.get("busy") is True:
            continue
        recovered = result.get("recovered")
        if recovered is not False:
            game_mods.remove_pending_change(pending.root)
        if isinstance(recovered, bool) and on_repaired is not None:
            on_repaired(RecoveredChange(pending.game_id, pending.root, recovered))
    # Folders that turned out not to be the worker's.
    _ = game_mods.recover_pending_changes(on_repaired, skip=on_worker)


# --- adding a mod -----------------------------------------------------------


def _readable(path: str) -> bool:
    """Whether the worker can read `path` itself (its library or inbox)."""
    known = remote_settings.known_folders()
    return known is not None and remote_settings.lexically_within(path, known[1])


def hash_file(
    root: str,
    path: str,
    *,
    cancel: threading.Event | None = None,
    bytes_cb: BytesCb | None = None,
) -> tuple[int, str]:
    if _readable(path) and (client := _worker(root)) is not None:
        result = _run(
            client, root, "hash", {"path": path}, cancel=cancel, bytes_cb=bytes_cb
        )
        size = result.get("size")
        return size if isinstance(size, int) else 0, str(result.get("sha256") or "")
    return game_mods_staging.hash_file(path, cancel=cancel, bytes_cb=bytes_cb)


def stage_archive(
    root: str,
    archive_path: str,
    *,
    password: str = "",
    cancel: threading.Event | None = None,
    bytes_cb: BytesCb | None = None,
) -> str:
    client = _worker(root)
    if client is None:
        return game_mods_staging.stage_archive(
            root, archive_path, password=password, cancel=cancel, bytes_cb=bytes_cb
        )
    if _readable(archive_path):
        return _stage(client, root, archive_path, password, cancel, bytes_cb)
    # One large file crosses the network quickly; its many small ones do not.
    volumes = volume_set(archive_path)
    parts = [str(p) for p in volumes.parts] if volumes is not None else [archive_path]
    with _Parcel(root, cancel, bytes_cb) as parcel:
        for part in parts:
            parcel.copy(part, sum(os.path.getsize(p) for p in parts))
        sent = os.path.join(parcel.folder, os.path.basename(archive_path))
        return _stage(client, root, sent, password, cancel, bytes_cb)


def stage_folder(
    root: str,
    folder: str,
    *,
    cancel: threading.Event | None = None,
    bytes_cb: BytesCb | None = None,
) -> str:
    client = _worker(root)
    source = os.path.abspath(os.path.expanduser(folder))
    if client is not None and _readable(source):
        return _stage(client, root, source, "", cancel, bytes_cb)
    if client is None or not os.path.isdir(source):
        return game_mods_staging.stage_folder(
            root, folder, cancel=cancel, bytes_cb=bytes_cb
        )
    with _Parcel(root, cancel, bytes_cb) as parcel:
        packed = parcel.pack(source)
        if packed is not None:
            return _stage(client, root, packed, "", cancel, bytes_cb)
    return game_mods_staging.stage_folder(
        root, folder, cancel=cancel, bytes_cb=bytes_cb
    )


def _stage(
    client: WorkerClient,
    root: str,
    path: str,
    password: str,
    cancel: threading.Event | None,
    bytes_cb: BytesCb | None,
) -> str:
    result = _run(
        client,
        root,
        "stage",
        {"path": path, "password": password, "session": _SESSION},
        cancel=cancel,
        bytes_cb=bytes_cb,
    )
    return str(result.get("staged_id") or "")


class _Parcel:
    """A folder next to the mod previews that carries an archive to the worker."""

    def __init__(
        self, root: str, cancel: threading.Event | None, bytes_cb: BytesCb | None
    ) -> None:
        self.root: str = root
        self.id: str = game_mods.new_mod_id()
        self.folder: str = game_mods.staging_dir(root, self.id)
        self.cancel: threading.Event | None = cancel
        self.bytes_cb: BytesCb | None = bytes_cb
        self.done: int = 0

    def __enter__(self) -> _Parcel:
        os.makedirs(self.folder)
        return self

    def __exit__(self, *_exc: object) -> None:
        game_mods.discard_staged(self.root, self.id)

    def _check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise ModError(game_mods.CANCELLED)

    def copy(self, path: str, total: int) -> None:
        target = os.path.join(self.folder, os.path.basename(path))
        with open(path, "rb") as source, open(target, "xb") as sent:
            while chunk := source.read(1 << 20):
                self._check()
                _ = sent.write(chunk)
                self.done += len(chunk)
                if self.bytes_cb is not None:
                    self.bytes_cb(self.done, total)

    def pack(self, source: str) -> str | None:
        """The folder as one uncompressed .zip; None when a .zip cannot hold it
        (links, odd names), so that it is copied file by file instead."""
        target = os.path.join(self.folder, "mod.zip")
        entries: list[tuple[str, str]] = []
        total = 0
        for current, dirs, files in os.walk(source):
            for name in [*dirs, *files]:
                path = os.path.join(current, name)
                if os.path.islink(path) or "\\" in name:
                    return None
                entries.append((path, os.path.relpath(path, source)))
                if name in files:
                    if not os.path.isfile(path):
                        return None
                    total += os.path.getsize(path)
        try:
            with zipfile.ZipFile(target, "x", strict_timestamps=False) as packed:
                for path, rel in entries:
                    self._check()
                    if os.path.isdir(path):
                        packed.mkdir(rel.replace(os.sep, "/"), 0o755)
                        continue
                    info = zipfile.ZipInfo.from_file(path, rel, strict_timestamps=False)
                    with open(path, "rb") as data, packed.open(info, "w") as sent:
                        shutil.copyfileobj(data, sent, 1 << 20)
                    self.done += info.file_size
                    if self.bytes_cb is not None and total:
                        self.bytes_cb(self.done, total)
        except (UnicodeError, ValueError, zipfile.LargeZipFile) as exc:
            _log.info("A mod folder is copied file by file: %s", type(exc).__name__)
            return None
        return target


def detect_mod_root(root: str, staged_id: str) -> RootDetection:
    client = _worker(root)
    if client is None:
        return game_mods.detect_mod_root(game_mods.staging_dir(root, staged_id), root)
    result = _run(client, root, "detect", {"staged_id": staged_id})
    candidates = [
        RootCandidate(**cast(dict[str, object], item))  # pyright: ignore[reportArgumentType]
        for item in cast(list[object], result.get("candidates") or [])
    ]
    best = result.get("best")
    return RootDetection(
        candidates,
        candidates[best] if isinstance(best, int) else None,
        result.get("clear") is True,
        result.get("not_drop_in") is True,
    )


def build_preview(
    game_root: str, staged_id: str, mod_root: str, target: str, state: ModState
) -> Preview:
    client = _worker(game_root)
    if client is None:
        return game_mods.build_preview(game_root, staged_id, mod_root, target, state)
    result = _run(
        client,
        game_root,
        "preview",
        {"staged_id": staged_id, "mod_root": mod_root, "target": target},
    )
    preview = cast(dict[str, object], result.get("preview"))
    return Preview(**preview)  # pyright: ignore[reportArgumentType]


def preview_folders(root: str, staged_id: str) -> tuple[list[str], list[str]]:
    """The mod's folders and the game's folders that the preview offers."""
    client = _worker(root)
    if client is None:
        return game_mods.staged_folder_list(root, staged_id), game_mods.game_folders(
            root
        )
    result = _run(client, root, "folders", {"staged_id": staged_id})
    return str_list(result.get("mod_folders"), keep_empty=True), str_list(
        result.get("game_folders"), keep_empty=True
    )


def discard_staged(root: str, staged_id: str) -> None:
    if on_worker(root):
        try:
            client = _worker(root)
            if client is not None:
                _ = _run(client, root, "discard", {"staged_id": staged_id})
                return
        except ModError as exc:
            # The worker deletes it later (tidy).
            _log.info("A mod preview was not deleted yet: %s", exc)
            return
    game_mods.discard_staged(root, staged_id)


# --- changing mods ----------------------------------------------------------


def add_staged_mod(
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
    """game_mods.add_staged_mod(); the mod is added turned off."""
    client = _worker(root)
    if client is None:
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
    args: dict[str, object] = {
        "game_id": game_id,
        "staged_id": staged_id,
        "mod_root": mod_root,
        "target": target,
        "name": name,
        "made_for": made_for,
        "source": source,
        "added_at": added_at,
        "source_size": source_size,
        "source_sha256": source_sha256,
    }
    if recipe is not None:
        args["recipe"] = {"id": recipe.id, "name": recipe.name}
    mod = _state(_run(client, root, "add", args)).mod(staged_id)
    if mod is None:
        raise ModError("The mod was not added.")
    return mod


def set_enabled(root: str, game_id: int, mod_id: str, enabled: bool) -> ModState:
    client = _worker(root)
    if client is None:
        return game_mods.set_enabled(root, game_id, mod_id, enabled)
    args = {"mod_id": mod_id, "enabled": enabled}
    return _state(_change(client, root, game_id, "enable", args))


def set_order(root: str, game_id: int, order: Sequence[str]) -> ModState:
    client = _worker(root)
    if client is None:
        return game_mods.set_order(root, game_id, order)
    return _state(_change(client, root, game_id, "order", {"order": list(order)}))


def change_mods(root: str, game_id: int, mods: Sequence[Mod]) -> ModState:
    """game_mods.change_mods() for a list that differs in order and switches only."""
    client = _worker(root)
    if client is None:
        return game_mods.change_mods(root, game_id, mods)
    wanted = [{"id": mod.id, "enabled": mod.enabled} for mod in mods]
    return _state(_change(client, root, game_id, "change", {"mods": wanted}))


def remove_mod(root: str, game_id: int, mod_id: str) -> ModState:
    client = _worker(root)
    if client is None:
        return game_mods.remove_mod(root, game_id, mod_id)
    return _state(_change(client, root, game_id, "remove", {"mod_id": mod_id}))


def restore_after_update(root: str, game_id: int) -> ModState:
    client = _worker(root)
    if client is None:
        return game_mods.restore_after_update(root, game_id)
    return _state(_change(client, root, game_id, "restore", {}))


def update_details(
    root: str, mod_id: str, *, name: str | None = None, made_for: str | None = None
) -> Mod:
    client = _worker(root)
    if client is None:
        return game_mods.update_details(root, mod_id, name=name, made_for=made_for)
    args = {"mod_id": mod_id, "name": name, "made_for": made_for}
    mod = _state(_run(client, root, "details", args)).mod(mod_id)
    if mod is None:
        raise ModError("This mod is not in the list.")
    return mod


def mark_seen(root: str) -> None:
    client = _worker(root)
    if client is None:
        game_mods.mark_seen(root)
        return
    _ = _run(client, root, "seen")


class WorkerModOperations(ModOperations):
    """The mod operations, each run by the worker when it serves the folder."""

    @override
    def on_worker(self, root: str) -> bool:
        return on_worker(root)

    @override
    def read_state(self, root: str) -> ModState:
        return read_state(root)

    @override
    def tidy(self, root: str, keep: Iterable[str] = ()) -> None:
        tidy(root, keep)

    @override
    def recover_pending_changes(
        self, on_repaired: Callable[[RecoveredChange], None] | None = None
    ) -> list[RecoveredChange]:
        return recover_pending_changes(on_repaired)

    @override
    def hash_file(
        self,
        root: str,
        path: str,
        *,
        cancel: threading.Event | None = None,
        bytes_cb: BytesCb | None = None,
    ) -> tuple[int, str]:
        return hash_file(root, path, cancel=cancel, bytes_cb=bytes_cb)

    @override
    def stage_archive(
        self,
        root: str,
        archive_path: str,
        *,
        password: str = "",
        cancel: threading.Event | None = None,
        bytes_cb: BytesCb | None = None,
    ) -> str:
        return stage_archive(
            root, archive_path, password=password, cancel=cancel, bytes_cb=bytes_cb
        )

    @override
    def stage_folder(
        self,
        root: str,
        folder: str,
        *,
        cancel: threading.Event | None = None,
        bytes_cb: BytesCb | None = None,
    ) -> str:
        return stage_folder(root, folder, cancel=cancel, bytes_cb=bytes_cb)

    @override
    def detect_mod_root(self, root: str, staged_id: str) -> RootDetection:
        return detect_mod_root(root, staged_id)

    @override
    def build_preview(
        self,
        game_root: str,
        staged_id: str,
        mod_root: str,
        target: str,
        state: ModState,
    ) -> Preview:
        return build_preview(game_root, staged_id, mod_root, target, state)

    @override
    def preview_folders(self, root: str, staged_id: str) -> tuple[list[str], list[str]]:
        return preview_folders(root, staged_id)

    @override
    def discard_staged(self, root: str, staged_id: str) -> None:
        discard_staged(root, staged_id)

    @override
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
        return add_staged_mod(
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

    @override
    def set_enabled(
        self, root: str, game_id: int, mod_id: str, enabled: bool
    ) -> ModState:
        return set_enabled(root, game_id, mod_id, enabled)

    @override
    def set_order(self, root: str, game_id: int, order: Sequence[str]) -> ModState:
        return set_order(root, game_id, order)

    @override
    def change_mods(self, root: str, game_id: int, mods: Sequence[Mod]) -> ModState:
        return change_mods(root, game_id, mods)

    @override
    def remove_mod(self, root: str, game_id: int, mod_id: str) -> ModState:
        return remove_mod(root, game_id, mod_id)

    @override
    def restore_after_update(self, root: str, game_id: int) -> ModState:
        return restore_after_update(root, game_id)

    @override
    def update_details(
        self,
        root: str,
        mod_id: str,
        *,
        name: str | None = None,
        made_for: str | None = None,
    ) -> Mod:
        return update_details(root, mod_id, name=name, made_for=made_for)

    @override
    def mark_seen(self, root: str) -> None:
        mark_seen(root)


OPERATIONS = WorkerModOperations()

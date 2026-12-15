# SPDX-License-Identifier: GPL-3.0-or-later
"""Game mods on the worker: each request runs one core/game_mods.py operation.

The app names the game folder and the operation; the mod list, the planned
renames and the journal are those of core/game_mods.py, so a change stopped
half way is undone by whoever opens the mods next. One operation at a time
changes a game folder, and none while an install replaces that folder.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import cast, final

from core import game_mods, game_mods_staging
from core.archive_volumes import volume_set
from core.game_mods import ModError, ModState, RecipeRef
from core.remote import protocol
from core.remote.protocol import within
from worker.common import JobError, WorkerConfig, nested

_log = logging.getLogger("wlib.worker")

# A request answers at once when its operation ends within this; otherwise
# the app asks again. Most changes are over by then.
ANSWER_SECONDS = 1.0
# Reading a mod is cancelled when its app stopped asking for this long. A
# change of the game folder always runs to its end.
ABANDON_SECONDS = 120.0
KEEP_ENDED_SECONDS = 600.0
# A preview folder nobody here knows (another session, a device copying an
# archive into it) is deleted once it is this old.
STAGING_KEEP_SECONDS = 3600.0

_ID_RE = re.compile(r"[0-9a-f]{32}")


@dataclass
class _Op:
    id: str
    name: str
    root: str
    args: Mapping[str, object]
    state: str = "running"
    done: int = 0
    total: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)
    over: threading.Event = field(default_factory=threading.Event)
    result: dict[str, object] | None = None
    error: dict[str, object] | None = None
    seen: float = 0.0
    ended: float = 0.0

    def status(self) -> dict[str, object]:
        status: dict[str, object] = {
            "id": self.id,
            "state": self.state,
            "done": self.done,
            "total": self.total,
        }
        if self.result is not None:
            status["result"] = self.result
        if self.error is not None:
            status.update(self.error)
        return status


def _bad(message: str) -> JobError:
    return JobError(message, protocol.CODE_BAD_REQUEST)


def _text(args: Mapping[str, object], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise _bad(f"{key} must be a string.")
    return value


def _number(args: Mapping[str, object], key: str) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(f"{key} must be a number.")
    return value


def _flag(args: Mapping[str, object], key: str) -> bool:
    value = args.get(key)
    if not isinstance(value, bool):
        raise _bad(f"{key} must be true or false.")
    return value


def _texts(args: Mapping[str, object], key: str) -> list[str]:
    value = args.get(key)
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in cast(list[object], value)
    ):
        raise _bad(f"{key} must be a list of strings.")
    return cast(list[str], value)


def _inside(rel: str) -> bool:
    return bool(rel) and all(part not in ("", ".", "..") for part in rel.split("/"))


def check_state(state: ModState) -> None:
    """Refuse a mod list whose paths leave the game folder. wLib never writes
    one, but a program on any device can write to the share."""
    paths = [*state.originals.values(), *state.created_dirs]
    for mod in state.mods:
        paths.extend(mod.files)
        if mod.target:
            paths.append(mod.target)
    for item in state.deployed.values():
        paths.extend((item.path, item.rel, item.mod))
    if not all(_inside(path) for path in paths):
        raise game_mods.ModStateDamaged(
            "The mod list of this game names files outside the game folder. "
            + "It was not changed."
        )


def changed_folders(before: ModState, after: ModState) -> list[str]:
    """The game folders whose listing differs between two mod lists."""

    def placed(state: ModState) -> set[tuple[str, str, str]]:
        return {(d.path, d.mod, d.rel) for d in state.deployed.values()}

    paths = {path for path, _mod, _rel in placed(before) ^ placed(after)}
    paths |= set(before.originals.values()) ^ set(after.originals.values())
    paths |= set(before.created_dirs) ^ set(after.created_dirs)
    folders: set[str] = set()
    for path in paths:
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            folders.add(path)
    return sorted(folders | set(after.created_dirs))


@final
class ModJobs:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        installing: Callable[[str], bool] = lambda _root: False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        # Whether an install is replacing the game in a folder.
        self._installing = installing
        self._clock = clock
        self._lock = threading.Lock()
        self._ops: dict[str, _Op] = {}
        # Resolved game folder -> id of the operation that has it.
        self._busy: dict[str, str] = {}
        # Previews made here: staged id -> the run of wLib that asked for it.
        self._staged: dict[str, str] = {}
        self._closing = False
        self._run: dict[str, Callable[[_Op], dict[str, object]]] = {
            "tidy": self._tidy,
            "stage": self._stage,
            "discard": self._discard,
            "add": self._add,
            "enable": self._enable,
            "order": self._order,
            "change": self._change,
            "remove": self._remove,
            "restore": self._restore,
            "details": self._details,
            "seen": self._seen,
        }
        # These only read, so they need no turn.
        self._read: dict[str, Callable[[_Op], dict[str, object]]] = {
            "hash": self._hash,
            "detect": self._detect,
            "preview": self._preview,
            "folders": self._folders,
        }

    # -- requests ---------------------------------------------------------

    def start(self, body: Mapping[str, object]) -> dict[str, object]:
        op_id, name, root = _text(body, "id"), _text(body, "op"), _text(body, "root")
        args = body.get("args")
        if not _ID_RE.fullmatch(op_id) or not isinstance(args, dict):
            raise _bad("The mod request is not valid.")
        run = self._run.get(name) or self._read.get(name)
        if run is None:
            raise _bad("Unknown mod operation.")
        if not within(root, self._config.served(), strictly=True) or not os.path.isdir(
            root
        ):
            raise JobError(
                "The game folder is not in a library folder this worker serves.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        real = protocol.real(root)
        with self._lock:
            known = self._ops.get(op_id)
            if known is None:
                if self._closing:
                    raise JobError(
                        "The worker is stopping.", protocol.CODE_UNREACHABLE, 503
                    )
                op = _Op(
                    op_id, name, real, cast(dict[str, object], args), seen=self._clock()
                )
                if name in self._run:
                    if real in self._busy:
                        return self._taken(op)
                    self._busy[real] = op_id
                self._ops[op_id] = op
            else:
                op = known  # The app asked again after a lost answer.
        if known is None:
            # Taken first, then checked: an install does it the same way round,
            # so of two that start together at least one sees the other.
            if name in self._run and self._installing(real):
                with self._lock:
                    del self._ops[op_id]
                    _ = self._busy.pop(real, None)
                return self._taken(op)
            threading.Thread(
                target=self._work, args=(op, run), name=f"mods-{op_id[:8]}", daemon=True
            ).start()
        return self._answer(op)

    def _taken(self, op: _Op) -> dict[str, object]:
        if op.name == "tidy":
            op.state, op.result = protocol.STATE_DONE, {"busy": True}
        else:
            op.state = protocol.STATE_FAILED
            op.error = {"error": game_mods.MODS_BUSY, "kind": ModError.__name__}
        return op.status()

    def status(self, op_id: str) -> dict[str, object]:
        return self._answer(self._find(op_id))

    def cancel(self, op_id: str) -> dict[str, object]:
        op = self._find(op_id)
        op.cancel.set()
        with self._lock:
            return op.status()

    def busy(self, root: str) -> bool:
        """Whether an operation changes this game folder now."""
        with self._lock:
            return protocol.real(root) in self._busy

    def holds(self, paths: list[str]) -> bool:
        """Whether an operation changes a game folder that is one of `paths`
        (resolved), holds one or lies inside one."""
        with self._lock:
            return any(nested(path, root) for path in paths for root in self._busy)

    def expire(self) -> None:
        now = self._clock()
        with self._lock:
            for op in list(self._ops.values()):
                if op.ended and now - op.ended > KEEP_ENDED_SECONDS:
                    del self._ops[op.id]
                elif not op.ended and now - op.seen > ABANDON_SECONDS:
                    op.cancel.set()

    def shutdown(self, wait: float = 20.0) -> None:
        """Take nothing new, cancel reading, and let changes of games finish."""
        with self._lock:
            self._closing = True
            running = [op for op in self._ops.values() if not op.ended]
        deadline = time.monotonic() + wait
        for op in running:
            op.cancel.set()
        for op in running:
            if not op.over.wait(max(0.0, deadline - time.monotonic())):
                _log.error("A mod change was still running at the stop")

    def _find(self, op_id: str) -> _Op:
        with self._lock:
            op = self._ops.get(op_id)
            if op is None:
                raise JobError("No such mod request.", protocol.CODE_NOT_FOUND, 404)
            op.seen = self._clock()
            return op

    def _answer(self, op: _Op) -> dict[str, object]:
        _ = op.over.wait(ANSWER_SECONDS)
        with self._lock:
            op.seen = self._clock()
            return op.status()

    def _work(self, op: _Op, run: Callable[[_Op], dict[str, object]]) -> None:
        result: dict[str, object] | None = None
        error: dict[str, object] | None = None
        try:
            result = run(op)
        except JobError as exc:
            error = {"error": str(exc), "error_code": exc.code}
        except ModError as exc:
            error = {"error": str(exc), "kind": type(exc).__name__, "path": exc.path}
        except OSError as exc:
            error = {
                "error": f"Could not change the mods: {exc.strerror or type(exc).__name__}",
                "kind": ModError.__name__,
            }
        except Exception as exc:
            error = protocol.error_payload(exc)
            if error.get("error_code") == protocol.CODE_INTERNAL:
                _log.error("Mod operation %s failed: %s", op.name, type(exc).__name__)
                error["error"] = "The worker could not change the mods; see its log."
        with self._lock:
            op.result, op.error = result, error
            op.state = protocol.STATE_DONE if error is None else protocol.STATE_FAILED
            op.ended = self._clock()
            if self._busy.get(op.root) == op.id:
                del self._busy[op.root]
        op.over.set()

    # -- reading a mod ----------------------------------------------------

    def _progress(self, op: _Op) -> Callable[[int, int], None]:
        def progress(done: int, total: int) -> None:
            op.done, op.total = done, total

        return progress

    def _source(self, op: _Op) -> str:
        path = _text(op.args, "path")
        roots = self._config.archive_roots()
        parts = [path]
        if not os.path.isdir(path):
            volumes = volume_set(path)
            if volumes is not None:
                parts = [str(part) for part in volumes.parts]
        if not all(
            within(part, roots, strictly=True) and not os.path.islink(part)
            for part in parts
        ):
            raise JobError(
                "The mod is not in a folder this worker can read.",
                protocol.CODE_PATH_REFUSED,
                403,
            )
        return path

    def _hash(self, op: _Op) -> dict[str, object]:
        size, digest = game_mods_staging.hash_file(
            self._source(op), cancel=op.cancel, bytes_cb=self._progress(op)
        )
        return {"size": size, "sha256": digest}

    def _stage(self, op: _Op) -> dict[str, object]:
        path = self._source(op)
        if os.path.isdir(path):
            staged_id = game_mods_staging.stage_folder(
                op.root, path, cancel=op.cancel, bytes_cb=self._progress(op)
            )
        else:
            staged_id = game_mods_staging.stage_archive(
                op.root,
                path,
                password=_text(op.args, "password"),
                cancel=op.cancel,
                bytes_cb=self._progress(op),
            )
        with self._lock:
            self._staged[staged_id] = _text(op.args, "session")
        return {"staged_id": staged_id, "folders": []}

    def _detect(self, op: _Op) -> dict[str, object]:
        staging = game_mods.staging_dir(op.root, _text(op.args, "staged_id"))
        found = game_mods.detect_mod_root(staging, op.root)
        return {
            "candidates": [asdict(c) for c in found.candidates],
            "best": found.candidates.index(found.best) if found.best else None,
            "clear": found.clear,
            "not_drop_in": found.not_drop_in,
        }

    def _preview(self, op: _Op) -> dict[str, object]:
        preview = game_mods.build_preview(
            op.root,
            _text(op.args, "staged_id"),
            _text(op.args, "mod_root"),
            _text(op.args, "target"),
            game_mods.read_state(op.root),
        )
        return {"preview": asdict(preview)}

    def _folders(self, op: _Op) -> dict[str, object]:
        staged_id = _text(op.args, "staged_id")
        return {
            "mod_folders": game_mods.staged_folder_list(op.root, staged_id),
            "game_folders": game_mods.game_folders(op.root),
        }

    def _discard(self, op: _Op) -> dict[str, object]:
        staged_id = _text(op.args, "staged_id")
        game_mods.discard_staged(op.root, staged_id)
        with self._lock:
            _ = self._staged.pop(staged_id, None)
        return {"folders": []}

    def _tidy(self, op: _Op) -> dict[str, object]:
        recovered = self._recover(op.root)
        keep, asking = set(_texts(op.args, "keep")), _text(op.args, "session")
        with self._lock:
            made = dict(self._staged)
        # What this app made and does not name any more is left over; another
        # device's previews, and folders nobody made here, may be in use.
        keep |= {i for i, session in made.items() if session != asking}
        staging = game_mods.to_os(
            op.root, game_mods.join_rel(game_mods.MODS_DIR, "staging")
        )
        now = time.time()
        try:
            with os.scandir(staging) as scan:
                keep |= {
                    entry.name
                    for entry in scan
                    if entry.name not in made
                    and now - entry.stat(follow_symlinks=False).st_mtime
                    < STAGING_KEEP_SECONDS
                }
        except OSError:
            pass
        game_mods.discard_all_staged(op.root, keep=keep)
        return {
            "recovered": recovered,
            # After a repair any folder may differ; the list is short enough.
            "folders": self._all_folders(op.root) if recovered is not None else [],
        }

    def _all_folders(self, root: str) -> list[str]:
        state = game_mods.read_state(root)
        return changed_folders(
            ModState(),
            replace(
                state,
                deployed={
                    game_mods.fold(path): game_mods.Deployed(path, mod.id, rel)
                    for mod in state.mods
                    for rel, path in game_mods.mod_paths(mod)
                },
            ),
        )

    # -- changing mods ----------------------------------------------------

    def _recover(self, root: str) -> bool | None:
        """game_mods.recover_root() for a journal whose paths stay inside."""
        journal = game_mods.read_journal(root)
        if journal is None:
            return None
        if not re.fullmatch(r"[0-9a-f]*", journal.change) or not all(
            _inside(op.dst) and (op.kind == "mkdir" or _inside(op.src))
            for op in journal.ops
        ):
            raise game_mods.ModStateDamaged(
                "The mod change record of this game is damaged. It was not used."
            )
        return game_mods.recover_root(root)

    def _ready(self, op: _Op) -> ModState:
        """The mod list before a change, after repairing an unfinished one."""
        _ = self._recover(op.root)
        state = game_mods.read_state(op.root)
        check_state(state)
        return state

    def _changed(
        self, op: _Op, change: Callable[[ModState], object]
    ) -> dict[str, object]:
        before = self._ready(op)
        _ = change(before)
        after = game_mods.read_state(op.root)
        return {
            "state": game_mods.state_to_json(after),
            "folders": changed_folders(before, after),
        }

    def _add(self, op: _Op) -> dict[str, object]:
        args = op.args
        raw = args.get("recipe")
        recipe: RecipeRef | None = None
        if isinstance(raw, dict):
            named = cast(dict[str, object], raw)
            recipe = RecipeRef(_text(named, "id"), _text(named, "name"))
        staged_id = _text(args, "staged_id")
        result = self._changed(
            op,
            lambda _before: game_mods.add_staged_mod(
                op.root,
                _number(args, "game_id"),
                staged_id,
                mod_root=_text(args, "mod_root"),
                target=_text(args, "target"),
                name=_text(args, "name"),
                made_for=_text(args, "made_for"),
                source=_text(args, "source"),
                added_at=_text(args, "added_at"),
                source_size=_number(args, "source_size"),
                source_sha256=_text(args, "source_sha256"),
                recipe=recipe,
            ),
        )
        with self._lock:
            _ = self._staged.pop(staged_id, None)
        return result

    def _enable(self, op: _Op) -> dict[str, object]:
        return self._changed(
            op,
            lambda _before: game_mods.set_enabled(
                op.root,
                _number(op.args, "game_id"),
                _text(op.args, "mod_id"),
                _flag(op.args, "enabled"),
            ),
        )

    def _order(self, op: _Op) -> dict[str, object]:
        return self._changed(
            op,
            lambda _before: game_mods.set_order(
                op.root, _number(op.args, "game_id"), _texts(op.args, "order")
            ),
        )

    def _change(self, op: _Op) -> dict[str, object]:
        raw = op.args.get("mods")
        wanted = [
            (_text(item, "id"), _flag(item, "enabled"))
            for item in cast(list[Mapping[str, object]], raw or [])
        ]

        def change(before: ModState) -> object:
            by_id = {mod.id: mod for mod in before.mods}
            if sorted(by_id) != sorted(mod_id for mod_id, _on in wanted):
                raise ModError("The mod list changed. Open the Mods tab again.")
            mods = [replace(by_id[mod_id], enabled=on) for mod_id, on in wanted]
            return game_mods.change_mods(op.root, _number(op.args, "game_id"), mods)

        return self._changed(op, change)

    def _remove(self, op: _Op) -> dict[str, object]:
        mod_id = _text(op.args, "mod_id")
        return self._changed(
            op,
            lambda _before: game_mods.remove_mod(
                op.root, _number(op.args, "game_id"), mod_id
            ),
        )

    def _restore(self, op: _Op) -> dict[str, object]:
        return self._changed(
            op,
            lambda _before: game_mods.restore_after_update(
                op.root, _number(op.args, "game_id")
            ),
        )

    def _details(self, op: _Op) -> dict[str, object]:
        name, made_for = op.args.get("name"), op.args.get("made_for")
        return self._changed(
            op,
            lambda _before: game_mods.update_details(
                op.root,
                _text(op.args, "mod_id"),
                name=name if isinstance(name, str) else None,
                made_for=made_for if isinstance(made_for, str) else None,
            ),
        )

    def _seen(self, op: _Op) -> dict[str, object]:
        return self._changed(op, lambda _before: game_mods.mark_seen(op.root))

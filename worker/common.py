# SPDX-License-Identifier: GPL-3.0-or-later
"""What the worker's job modules share."""

from __future__ import annotations

import errno
import os
import re
import secrets
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from core.downloads.roots import SUBFOLDER
from core.remote import protocol

# Where each library folder keeps the worker's records of its installs.
STATE_DIR = ".wlib-worker"
INSTALLS_DIR = "installs"


class JobError(Exception):
    """A request the worker refuses; `code` is a protocol error code."""

    def __init__(self, message: str, code: str, status: int = 400) -> None:
        super().__init__(message)
        self.code: str = code
        self.status: int = status


# --- reading request bodies ---------------------------------------------------
# A value of the wrong type is refused with 400 bad_request.


def bad_request(message: str) -> JobError:
    return JobError(message, protocol.CODE_BAD_REQUEST)


def refused(message: str) -> JobError:
    """A path outside the folders this worker serves."""
    return JobError(message, protocol.CODE_PATH_REFUSED, 403)


def text(body: Mapping[str, object], key: str) -> str:
    """A required string."""
    value = body.get(key)
    if not isinstance(value, str):
        raise bad_request(f"{key} must be a string.")
    return value


def optional_text(body: Mapping[str, object], key: str) -> str:
    """A string field; a missing one is ""."""
    return "" if body.get(key) is None else text(body, key)


def texts(body: Mapping[str, object], key: str) -> list[str]:
    """A required list of strings."""
    value = body.get(key)
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in cast(list[object], value)
    ):
        raise bad_request(f"{key} must be a list of strings.")
    return cast(list[str], value)


def integer(body: Mapping[str, object], key: str) -> int:
    """A required whole number (not a bool)."""
    value = optional_integer(body, key)
    if value is None:
        raise bad_request(f"{key} must be a number.")
    return value


def optional_integer(body: Mapping[str, object], key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad_request(f"{key} must be a number.")
    return value


def flag(body: Mapping[str, object], key: str) -> bool:
    """A required true or false."""
    value = body.get(key)
    if not isinstance(value, bool):
        raise bad_request(f"{key} must be true or false.")
    return value


def mapping(body: Mapping[str, object], key: str) -> Mapping[str, object]:
    """An object field; a missing one is {}."""
    value = body.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise bad_request(f"{key} must be an object.")
    return cast(Mapping[str, object], value)


def configured_folders(raw: str) -> list[str]:
    """Folders from an os.pathsep-separated list, as absolute paths."""
    return [
        os.path.abspath(os.path.expanduser(part.strip()))
        for part in raw.split(os.pathsep)
        if part.strip()
    ]


@dataclass
class WorkerConfig:
    # Library folders the worker installs into (as the app names them).
    folders: list[str]
    # Further folders it may read archives from (a download manager's
    # output folder).
    inbox: list[str] = field(default_factory=list)
    # Folder levels of an inbox folder that "From NAS" lists (1: only its
    # own files).
    inbox_depth: int = 2
    # Folder inside each inbox folder that installed archives move into;
    # "" leaves them where they are.
    installed_folder: str = "wlib-installed"
    # Mount points that must be mounted before folders at or below them are
    # used (a share not mounted yet, an encrypted dataset still locked):
    # writing to the bare mount point would fill the wrong disk.
    mounts: list[str] = field(default_factory=list)
    # The folder the worker's own downloads go into (always one of `inbox`);
    # "" turns downloads on the worker off.
    downloads: str = ""

    def mounted(self, path: str) -> bool:
        """Whether the mount points at or above `path` are mounted now."""
        try:
            for mount in self.mounts:
                if _at_or_below(path, mount):
                    # Walking into it first: a mount that appears inside a
                    # container's bind mount (or an automount) is only made
                    # when something enters it, not by a plain stat.
                    with os.scandir(mount):
                        pass
                    if not os.path.ismount(mount):
                        return False
        except OSError:
            return False
        return True

    def available(self, folder: str) -> bool:
        """Whether a configured folder can be used now."""
        return self.mounted(folder) and os.path.isdir(folder)

    def served(self) -> list[str]:
        """The library folders that are there now (checked on each call)."""
        return [f for f in self.folders if self.available(f)]

    def serves(self, path: str, *, strictly: bool = False) -> bool:
        """Whether files may be written at `path` now: in a served library
        folder, and not under a mount point inside it that is not mounted."""
        return protocol.within(path, self.served(), strictly=strictly) and self.mounted(
            path
        )

    def inboxes(self) -> list[str]:
        """The inbox folders that are there now."""
        return [f for f in self.inbox if self.available(f)]

    def unavailable(self) -> list[str]:
        """Configured folders that are not there now."""
        return [f for f in [*self.folders, *self.inbox] if not self.available(f)]

    def unwritable(self) -> list[dict[str, str]]:
        """Library folders, and the downloads folder, that are there but the
        worker cannot create files in: [{"folder", "reason"}]."""
        wanted = [*self.served()]
        if self.downloads and self.available(self.downloads):
            wanted.append(self.downloads)
        found: list[dict[str, str]] = []
        for folder in wanted:
            # Also its own private folders there, made as an earlier uid.
            own = os.path.join(folder, STATE_DIR)
            for path in (folder, own, os.path.join(own, INSTALLS_DIR)):
                reason = write_problem(path) if os.path.isdir(path) else ""
                if reason:
                    found.append({"folder": path, "reason": reason})
                    break
        return found

    def archive_roots(self) -> list[str]:
        return [*self.served(), *self.inboxes()]

    def readable(self, parts: Sequence[str]) -> bool:
        """Whether every part of an archive lies inside those, none a link."""
        roots = self.archive_roots()
        return all(
            not os.path.islink(part) and protocol.within(part, roots, strictly=True)
            for part in parts
        )

    def downloads_root(self) -> Path | None:
        """wLib's own subfolder of the downloads folder, or None when the
        downloads folder is not set or not there. Creates nothing."""
        if not self.downloads or not self.available(self.downloads):
            return None
        return Path(self.downloads) / SUBFOLDER


# --- write access --------------------------------------------------------------
# The most common setup mistake: the worker runs as a uid that cannot write
# to the library (a folder made with sudo, a NAS user other than 1000).


def identity() -> str:
    """The uid and gid the worker runs as, for messages."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        return "this system's user"  # Windows has no uids
    return f"uid {getuid()}, gid {getgid()}"


def write_problem(folder: str) -> str:
    """Why the worker cannot create files in `folder`, or "" when it can.

    Creates and deletes a small file: permission bits alone do not tell (a
    squashing NFS export, ACLs, a read-only mount)."""
    probe = os.path.join(folder, f".wlib-write-check-{secrets.token_hex(6)}")
    try:
        handle = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as exc:
        reason = exc.strerror or str(exc)
        try:
            stat = os.stat(folder)
            owner = f"owned by uid {stat.st_uid}, gid {stat.st_gid}; "
        except OSError:
            owner = ""
        return f"{reason} ({owner}the worker runs as {identity()})"
    os.close(handle)
    try:
        os.unlink(probe)
    except OSError:
        pass
    return ""


UID_HINT = (
    "Set WLIB_WORKER_UID and WLIB_WORKER_GID (in .env) to the library's owner,"
    + " or give the worker's uid or group access to it."
)


def permission_hint(exc: BaseException) -> str:
    """A sentence on what to change when `exc` (or what caused it) is a
    permission error, else ""."""
    seen: BaseException | None = exc
    for _ in range(5):
        if seen is None:
            break
        if isinstance(seen, PermissionError) or (
            isinstance(seen, OSError) and seen.errno in (errno.EACCES, errno.EPERM)
        ):
            return (
                f"The worker runs as {identity()} and has no access there. {UID_HINT}"
            )
        seen = seen.__cause__ or seen.__context__
    if "[Errno 13]" in str(exc) or "[Errno 1]" in str(exc):
        return f"The worker runs as {identity()} and has no access there. {UID_HINT}"
    return ""


def _at_or_below(folder: str, mount: str) -> bool:
    folder, mount = os.path.normpath(folder), os.path.normpath(mount)
    return folder == mount or folder.startswith(mount.rstrip(os.sep) + os.sep)


def given_address(environ: Mapping[str, str]) -> tuple[str, str]:
    """(host, port) of WLIB_WORKER_ADDRESS, each "" when it has none; an IPv6
    address in brackets."""
    text = (environ.get("WLIB_WORKER_ADDRESS") or "").strip()
    text = text.split("://", 1)[-1].split("/", 1)[0]
    if text.count(":") > 1 and not text.startswith("["):
        return f"[{text}]", ""
    host, port = re.fullmatch(r"(.*?)(?::(\d+))?", text, re.S).groups("")  # pyright: ignore[reportOptionalMemberAccess]
    return host, port


class Claims:
    """What running work holds, so two never change the same game's files.

    An install or a move claims folders (the previous version's folder, a
    move's source and target) and names (a new game's title in its library
    folder); a mod change claims its game folder. Two claims clash when a
    folder is the same as, inside or around another, or when a name is the
    same.
    """

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._held: dict[str, tuple[list[str], list[str], str]] = {}

    def claim(
        self,
        owner: str,
        paths: list[str],
        names: list[str] | None = None,
        *,
        message: str = "Another install or move of this game is running.",
        force: bool = False,
    ) -> None:
        """Hold these; JobError with the holder's `message` when one is taken
        (`force`: hold them anyway, for files that are already in place)."""
        names = names or []
        with self._lock:
            for holder, (held_paths, held_names, held_by) in self._held.items():
                if force or holder == owner:
                    continue
                if any(name in held_names for name in names) or any(
                    nested(p, held) for p in paths for held in held_paths
                ):
                    raise JobError(held_by, protocol.CODE_BUSY, 409)
            self._held[owner] = (paths, names, message)

    def held(self, owner: str) -> tuple[list[str], list[str]]:
        with self._lock:
            paths, names, _message = self._held.get(owner, ([], [], ""))
            return paths, names

    def release(self, owner: str) -> None:
        with self._lock:
            _ = self._held.pop(owner, None)


def nested(a: str, b: str) -> bool:
    """Whether one of two resolved paths is the other or inside it."""

    if a == b:
        return True
    return a.startswith(b.rstrip(os.sep) + os.sep) or b.startswith(
        a.rstrip(os.sep) + os.sep
    )

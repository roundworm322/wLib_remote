# SPDX-License-Identifier: GPL-3.0-or-later
"""Which folders of this device are the worker's, and what it calls them.

The same storage often has another path on each machine, and the same path can
be different storage: a local /mnt/games is not the NAS's. So paths are never
compared to find out. This device puts an empty marker file in a library
folder, asks the worker where it sees it, and deletes it again. Every path in
a request or an answer is then translated (client.WorkerClient).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from core.remote.protocol import MARKER_PREFIX, WorkerError

_log = logging.getLogger("wlib.remote")

# (folder on this device, the same folder on the worker)
Pairs = tuple[tuple[str, str], ...]


class Finder(Protocol):
    """The part of client.WorkerClient used here."""

    base: str

    def locate(self, marker: str) -> str: ...


_lock = threading.Lock()
# What the worker answered, for as long as the folder is the same mount.
_found: dict[tuple[object, ...], str] = {}


# --- translating -------------------------------------------------------------


def _tail(path: str, folder: str, sep: str) -> str | None:
    """`path` below `folder` ("" for the folder itself), or None outside it.

    Windows paths ("\\" separators) are compared without case, as Windows
    does: a file dialog can name the library folder Z:\\games."""
    base = folder.rstrip(sep)
    fold = str.casefold if sep == "\\" else str
    if fold(path.rstrip(sep)) == fold(base):
        return ""
    head = len(base) + 1
    if len(path) > head and fold(path[:head]) == fold(base + sep):
        return path[head:]
    return None


def _renamed(path: str, pairs: Sequence[tuple[str, str]], seps: str) -> str | None:
    for old, new in pairs:
        tail = _tail(path, old, seps[0])
        if tail is not None:
            tail = tail.replace(seps[0], seps[1])
            return new.rstrip(seps[1]) + seps[1] + tail if tail else new
    return None


def _translate(value: object, rename: Callable[[str], str | None]) -> object:
    if isinstance(value, str):
        found = rename(value)
        return value if found is None else found
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value).items()
        return {
            key: item if key == "password" else _translate(item, rename)
            for key, item in items
        }
    if isinstance(value, list | tuple):
        return [_translate(item, rename) for item in cast(Sequence[object], value)]
    return value


def _longest_first(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    return sorted(pairs, key=lambda pair: -len(pair[0]))


def to_worker(value: object, pairs: Pairs, sep: str = os.sep) -> object:
    """This device's paths in `value` as the worker names them, also those
    that reach its folders through a link (or a mapped drive's UNC path).

    The library keeps a `~` as it was typed; it is this device's home."""
    if sep != "/" and all(here == there for here, there in pairs):
        return value  # Only a worker on Windows, as in the tests, has those.
    known = _longest_first(pairs)

    def rename(path: str) -> str | None:
        home = sep == os.sep and path.startswith(("~/", "~" + os.sep))
        if home:
            path = os.path.normpath(os.path.expanduser(path))
        found = _renamed(path, known, sep + "/")
        if found is None and sep == os.sep and os.path.isabs(path):
            # Only now: resolving can hang while the share's server is away.
            resolved = [(os.path.realpath(here), there) for here, there in known]
            found = _renamed(
                os.path.realpath(path), _longest_first(resolved), sep + "/"
            )
        return path if home and found is None else found

    return _translate(value, rename)


def from_worker(value: object, pairs: Pairs, sep: str = os.sep) -> object:
    """The worker's paths in `value` as this device names them, also those
    inside a message."""
    if all(here == there for here, there in pairs):
        return value
    back = _longest_first((there, here) for here, there in pairs)
    names = {there.rstrip("/"): here.rstrip(sep) for there, here in back}
    within_text = re.compile(rf"(?<=[\s'\"(])({'|'.join(map(re.escape, names))})(?=/)")

    def rename(text: str) -> str:
        found = _renamed(text, back, "/" + sep)
        if found is None:
            found = within_text.sub(lambda match: names[match[1]], text)
        return found

    return _translate(value, rename)


# --- finding out -------------------------------------------------------------


@dataclass(frozen=True)
class View:
    """The worker's library folders as this device has them."""

    served: list[str]
    away: list[str]
    # Folders here that only share their path with one of the worker's.
    other: list[str]
    # The worker's, but not mounted on this device at the moment.
    absent: list[str]
    pairs: Pairs


def forget() -> None:
    """Compare every folder again: the settings or the worker's changed."""
    with _lock:
        _found.clear()


def _locate(client: Finder, folder: str, served: Sequence[str]) -> str | None:
    """What the worker calls `folder`; "" when it does not have it, None when
    this device cannot put a marker there (a read-only share)."""
    try:
        stat = os.stat(folder)
    except OSError:
        return None
    key = (client.base, folder, stat.st_dev, stat.st_ino, *served)
    with _lock:
        if key in _found:
            return _found[key]
    name = MARKER_PREFIX + uuid.uuid4().hex
    marker = os.path.join(folder, name)
    try:
        with open(marker, "x"):
            pass
    except OSError:
        return None
    try:
        found = client.locate(name)
    except WorkerError as exc:
        _log.info("The worker did not look for a library folder: %s", exc)
        return None
    finally:
        try:
            os.remove(marker)
        except OSError as exc:
            _log.warning("Could not delete a marker file: %s", exc.strerror)
    with _lock:
        _found[key] = found
    return found


def _share_root(folder: str) -> str:
    """Where the network share that holds `folder` is mounted, or ""."""
    from core.archive_install import is_network_filesystem

    if not os.path.isdir(folder) or not is_network_filesystem(folder):
        return ""
    path = os.path.abspath(folder)
    while not os.path.ismount(path):
        path = os.path.dirname(path)
    return path if path not in (folder, os.path.abspath(os.sep)) else ""


def _holds_files(folder: str) -> bool:
    try:
        with os.scandir(folder) as scan:
            return any(not entry.name.startswith(".") for entry in scan)
    except OSError:
        return False


def look(
    client: Finder,
    *,
    served: Sequence[str],
    away: Sequence[str],
    library: Sequence[str],
    before: Pairs = (),
) -> View:
    """Match this device's library folders with the folders the worker named.

    `before` are the pairs of the last contact: they stay for a folder that is
    not mounted here, or locked there, at the moment."""
    from core.archive_install import is_network_filesystem

    pairs: dict[str, str] = {}
    other: list[str] = []
    known = dict(before)
    seen_here: set[str] = set()  # The worker found this device's marker there.

    def locate(folder: str) -> str | None:
        found = _locate(client, folder, served)
        if found:
            seen_here.add(folder)
        # No marker now (a full disk): what was found before still holds.
        return known.get(folder) if found is None else found

    for folder in dict.fromkeys([*library, *served]):
        found = locate(folder) if os.path.isdir(folder) else None
        if found:
            pairs[folder] = found
        elif folder not in served and (mount := _share_root(folder)):
            # A folder deep inside the share: the whole share may be served.
            if above := locate(mount):
                pairs[mount] = above
        elif folder in served and _holds_files(folder):
            # Its own files, at a path the worker also uses. Where no marker
            # could be put, a network share there is taken for the worker's.
            if found == "" or not is_network_filesystem(folder):
                other.append(folder)
    for here, there in before:
        if here in pairs or here in other:
            continue
        unused = all(_tail(folder, here, os.sep) is None for folder in library)
        if unused and there in pairs.values():
            continue  # The share is mounted somewhere else now.
        gone = not os.path.isdir(here) or not _holds_files(here)
        if there in away or (there in served and gone):
            pairs[here] = there
    renamed = {there for here, there in pairs.items() if here != there}
    seen = [f for f in served if f not in other and (f in pairs or f not in renamed)]
    seen += [h for h, t in pairs.items() if h not in seen and t not in away]
    return View(
        served=seen,
        away=[
            *(f for f in away if f in pairs or f not in renamed),
            *(h for h, t in pairs.items() if t in away and h != t),
        ],
        other=other,
        absent=[f for f in seen if f not in seen_here and not _holds_files(f)],
        # What is there now comes first: from_worker() names that one.
        pairs=tuple(pairs.items()),
    )

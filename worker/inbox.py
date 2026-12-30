# SPDX-License-Identifier: GPL-3.0-or-later
"""Archives waiting in the worker's inbox folders.

An inbox folder is any folder the worker is told about (WLIB_WORKER_INBOX),
typically where a download manager puts finished archives. The apps need not
mount it: the worker lists it, reads what the install dialog needs from an
archive, and after an install moves the archive (every part of it) into the
configured folder inside its inbox folder (`wlib-installed/` by default), so
the list shows only what is still to install. The move needs write access to
the inbox folder only; when it is mounted read-only, the archive stays.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping

from core.install_steps import PlacedInstall
from core.archive_formats import archive_suffix, single_file_suffix
from core.archive_install import (
    ArchiveInstallError,
    archive_format,
    check_volume_set,
    detect_archive_tool,
    single_file_problem,
)
from core.archive_volumes import VolumeSet, volume_set
from core.downloads.roots import SUBFOLDER
from core.remote.protocol import real, within
from core.single_file import source_hints
from worker.common import (
    WorkerConfig,
    bad_request,
    optional_text,
    refused,
)
from worker.downloads import Downloads

_log = logging.getLogger("wlib.worker")

LIST_LIMIT = 1000


def list_archives(config: WorkerConfig) -> dict[str, object]:
    """Archives in the inbox folders, one entry per archive (first part only),
    and the games that are one launch file."""
    archives: list[dict[str, object]] = []
    listed: set[str] = set()  # One inbox folder may lie inside another.
    for folder in config.inboxes():
        for path, volumes in _archive_files(folder, config):
            # Listed once: under its first part, or its lowest part present
            # when the first is missing.
            lead = volumes and (volumes.first or (volumes.parts or ("",))[0])
            if volumes is not None and real(lead or "") != real(path):
                continue
            if real(path) in listed:
                continue
            listed.add(real(path))
            parts = list(volumes.parts) if volumes is not None else [path]
            try:
                size = sum(os.path.getsize(part) for part in parts)
                mtime = max(os.path.getmtime(part) for part in parts)
            except OSError:
                continue
            archives.append(
                {
                    "path": path,
                    "name": os.path.relpath(path, folder),
                    "folder": folder,
                    "size": size,
                    "modified": mtime,
                    "parts": len(parts),
                    "complete": volumes is None or volumes.complete,
                }
            )
    archives.sort(key=lambda entry: float(str(entry["modified"])), reverse=True)
    return {"folders": list(config.inboxes()), "archives": archives[:LIST_LIMIT]}


def _archive_files(
    folder: str, config: WorkerConfig
) -> list[tuple[str, VolumeSet | None]]:
    found: list[tuple[str, VolumeSet | None]] = []
    base_depth = folder.rstrip(os.sep).count(os.sep)
    for current, dirs, files in os.walk(folder):
        depth = current.rstrip(os.sep).count(os.sep) - base_depth
        dirs[:] = [
            d
            for d in sorted(dirs)
            if (
                depth < config.inbox_depth - 1
                # What the worker downloaded is listed whatever the depth.
                or (depth == 0 and folder == config.downloads and d == SUBFOLDER)
            )
            and not d.startswith(".")
            and not (depth == 0 and d == config.installed_folder)
            and not (d == "torrents" and os.path.basename(current) == SUBFOLDER)
            and not os.path.islink(os.path.join(current, d))
        ]
        # Deeper in an inbox folder, a program is part of an unpacked game.
        in_downloads = folder == config.downloads and within(
            current, [os.path.join(folder, SUBFOLDER)]
        )
        # The parts of an archive share their name up to the first dot. Looking
        # for them among all files each time takes minutes in a big folder.
        alike: dict[str, list[str]] = {}
        for name in files:
            alike.setdefault(name.lower().split(".", 1)[0], []).append(name)
        for name in sorted(files):
            path = os.path.join(current, name)
            if name.startswith(".") or os.path.islink(path):
                continue
            siblings = alike[name.lower().split(".", 1)[0]]
            volumes = volume_set(path, siblings=siblings)
            single = (depth == 0 or in_downloads) and single_file_suffix(name)
            if archive_suffix(name) or volumes is not None or single:
                found.append((path, volumes))
    return found


def inspect(
    config: WorkerConfig, downloads: Downloads, body: Mapping[str, object]
) -> dict[str, object]:
    """What the install dialog reads from the archive file itself."""
    path = body.get("path")
    library_folder = body.get("library_folder") or ""
    if not isinstance(path, str) or not os.path.isabs(path):
        raise bad_request("path must be an absolute path.")
    if not isinstance(library_folder, str):
        raise bad_request("library_folder must be a string.")
    if not within(path, config.archive_roots()):
        raise refused(f"{path} is not in a folder this worker serves.")
    torrent = {
        "torrent_source": downloads.in_torrents(path),
        "torrent_seeding": downloads.seeding(path),
    }
    if torrent["torrent_source"] and os.path.isdir(path):
        return {
            "success": True,
            "source_kind": "folder",
            "entry_path": path,
            "tool_error": "",
            **torrent,
        }
    if not os.path.isfile(path):
        return {"success": False, "error": "Archive file was not found."}
    downloaded = not torrent["torrent_source"] and within(
        path, [str(root) for root in downloads.roots()]
    )
    entry_path = path
    volumes = volume_set(path)
    if volumes is not None and not config.readable(volumes.parts):
        raise refused("A part of this archive is not in a folder this worker serves.")
    if volumes is not None:
        try:
            check_volume_set(volumes)
        except ArchiveInstallError as exc:
            return {"success": False, "error": str(exc), "error_code": "parts_missing"}
        entry_path = volumes.first
    if archive_format(entry_path) not in ("zip", "7z", "rar", "tar"):
        # The game runs on the device that asks, not here.
        problem = single_file_problem(
            entry_path, optional_text(body, "platform") or None
        )
        if problem:
            return {"success": False, "error": problem, "error_code": "file_type"}
        return {
            "success": True,
            "source_kind": "file",
            "source_hints": source_hints(entry_path),
            "entry_path": entry_path,
            "tool_error": "",
            "downloaded": downloaded,
            **torrent,
        }
    served_library = library_folder if within(library_folder, config.served()) else ""
    _tool, tool_error = detect_archive_tool(entry_path, library_folder=served_library)
    return {
        "success": True,
        "source_kind": "archive",
        "entry_path": entry_path,
        "tool_error": tool_error or "",
        "downloaded": downloaded,
        **torrent,
    }


def move_installed(config: WorkerConfig, placed: PlacedInstall) -> str:
    """Move an installed inbox archive aside; its new path, or "" if it stayed."""
    archive = placed.archive_path
    if not config.installed_folder:
        return ""  # Configured to leave installed archives in place.
    if not archive or not os.path.isfile(archive):
        return ""  # Deleted by the install, or never a file.
    folder = next((f for f in config.inboxes() if within(archive, [f])), "")
    if not folder or within(archive, config.served()):
        return ""
    parts = [p for p in (placed.archive_parts or [archive]) if os.path.isfile(p)]
    if not all(within(p, [folder]) for p in parts):
        return ""
    if any(os.path.islink(p) for p in parts):
        return ""
    target = os.path.join(folder, config.installed_folder)
    if os.path.islink(target) or (
        os.path.lexists(target) and not os.path.isdir(target)
    ):
        _log.warning("%s is not a plain folder; installed archives stay put", target)
        return ""
    if any(os.path.lexists(os.path.join(target, os.path.basename(p))) for p in parts):
        # Names taken by an earlier install: keep this set together, renamed
        # parts would no longer form a set.
        target = os.path.join(target, time.strftime("%Y%m%d-%H%M%S"))
        if os.path.lexists(target):
            return ""
    moved = ""
    done: list[tuple[str, str]] = []
    try:
        os.makedirs(target, exist_ok=True)
        # Inbox folders are written by other programs: the folder must still
        # be the plain one inside the inbox folder, not a link elsewhere.
        expected = os.path.join(real(folder), os.path.relpath(target, folder))
        if os.path.islink(target) or real(target) != expected:
            _log.warning(
                "%s is not a plain folder; installed archives stay put", target
            )
            return ""
        for part in parts:
            destination = os.path.join(target, os.path.basename(part))
            os.rename(part, destination)
            done.append((part, destination))
            if part == archive:
                moved = destination
    except OSError as exc:
        _log.warning("Could not move an installed archive aside: %s", exc.strerror)
        # The parts stay together: the ones already moved go back.
        for part, destination in reversed(done):
            try:
                os.rename(destination, part)
            except OSError as back:
                _log.error(
                    "Could not put %s back after a failed move: %s",
                    part,
                    back.strerror,
                )
        return ""
    return moved

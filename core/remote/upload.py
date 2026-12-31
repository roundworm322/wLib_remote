# SPDX-License-Identifier: GPL-3.0-or-later
"""Send an archive on this device to the remote worker through the share.

Without this, an archive this device downloaded (DLsite, a browser download,
a download kept on this device) installs here, and every file it unpacks
crosses the network on its own: thousands of small writes over NFS. Instead
the archive crosses once, as one stream, into a staging folder of the
library folder (`.wlib-staging-upload-<random>`), and the worker installs
it from there like an archive of its own.

No copy outlives its install:

- while this device copies, the folder is marked live (StagingHeartbeat);
  a failed or cancelled copy is removed at once;
- the worker takes the folder over with the job (POST /v1/jobs/place
  "upload"), keeps it live and removes it when the job ends, however it
  ends; a refused job's copy is removed here;
- a copy whose device or worker stopped is an ordinary leftover staging
  folder: the next install into that library folder (on any device or the
  worker), and the worker's hourly sweep, remove it once it is no longer
  live.

The archive on this device stays unless the user ticked "Delete the
archive": then it is deleted after a successful install.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from core.archive_install import (
    UPLOAD_PREFIX,
    ArchiveInstallError,
    InstallCancelled,
    cleanup_staging_dir,
    ensure_free_space,
    is_network_filesystem,
)
from core.archive_volumes import volume_set
from core.staging_alive import make_marked_folder
from core.staging_alive import StagingHeartbeat
from core.remote.protocol import as_dict, str_list, within

COPY_STAGE = "copying to the NAS"
_CHUNK = 4 * 1024 * 1024


@dataclass
class CopiedArchive:
    # The copy folder in the library folder, and the archive inside it.
    folder: str
    archive: str
    # The archive's parts on this device.
    originals: list[str] = field(default_factory=list)
    heartbeat: StagingHeartbeat | None = None

    def hand_over(self) -> None:
        """The worker took the folder: it keeps it live from now on."""
        if self.heartbeat is not None:
            self.heartbeat.stop(remove=False)
            self.heartbeat = None

    def discard(self) -> None:
        """Remove the copy (the worker did not take it)."""
        if self.heartbeat is not None:
            self.heartbeat.stop()
            self.heartbeat = None
        cleanup_staging_dir(self.folder)


def on_own_disk(path: str, library_folder: str) -> bool:
    """Whether `path` is on this device's own disk and the library is not: then
    it is not the worker's, though a folder there can have the same path."""
    return (
        is_network_filesystem(library_folder)
        and os.path.exists(path)
        and not is_network_filesystem(path)
    )


def parts_to_copy(
    info: Mapping[str, object],
    *,
    archive_path: str,
    library_folder: str,
    exe_paths: Sequence[str],
    source_kind: str,
) -> list[str] | None:
    """The archive's parts to copy for an install on the worker that sent
    `info`; [] when it can read the archive itself, None to install here.

    The worker must serve the library folder and the previous version, whose
    launch files are `exe_paths`.
    """
    served = str_list(info.get("served_folders"))
    if not within(library_folder, served) or not all(
        within(path, served, strictly=True) for path in exe_paths
    ):
        return None
    if source_kind == "folder":
        # The worker installs its own torrents' folders, not this device's.
        own = str((as_dict(info.get("downloads")) or {}).get("folder") or "")
        return [] if within(archive_path, [own]) else None
    readable = [*served, *str_list(info.get("inbox"))]
    if within(archive_path, readable) and not on_own_disk(archive_path, library_folder):
        return []
    if not os.path.isfile(archive_path):
        return None
    volumes = volume_set(archive_path) if source_kind == "archive" else None
    parts = list(volumes.parts) if volumes is not None else [archive_path]
    if not all(os.path.isfile(part) for part in parts):
        return None  # A missing part: the install reports it as it would here.
    # The chosen part first: its name is the archive the worker installs.
    return [archive_path, *[p for p in parts if p != archive_path]]


def copy_archive(
    parts: Sequence[str],
    library_folder: str,
    *,
    name: str = "",
    progress_cb: Callable[[str], None] | None = None,
    bytes_cb: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
) -> CopiedArchive:
    """Copy `parts` (the archive first) into a new copy folder in the library
    folder. `name` is another name for the copy of a single file. Raises InstallCancelled or ArchiveInstallError with nothing left."""
    try:
        total = sum(os.path.getsize(part) for part in parts)
    except OSError as exc:
        raise ArchiveInstallError(f"Could not read the archive: {exc}") from exc
    ensure_free_space(library_folder, total)
    if progress_cb is not None:
        try:
            progress_cb(COPY_STAGE)
        except Exception:
            pass
    try:
        base = os.path.abspath(library_folder)
        os.makedirs(base, exist_ok=True)
        folder = make_marked_folder(base, UPLOAD_PREFIX)
        if os.name != "nt":
            os.chmod(folder, 0o755)  # The worker can be another user.
    except OSError as exc:
        raise ArchiveInstallError(
            f"Could not copy the archive to the NAS: {exc}"
        ) from exc
    copied = CopiedArchive(
        folder=folder,
        archive=os.path.join(folder, name or os.path.basename(parts[0])),
        originals=list(parts),
        heartbeat=StagingHeartbeat(folder),
    )
    done = 0
    try:
        for part in parts:
            target = (
                copied.archive
                if part == parts[0]
                else os.path.join(folder, os.path.basename(part))
            )
            with open(part, "rb") as source, open(target, "xb") as sink:
                while chunk := source.read(_CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise InstallCancelled()
                    _ = sink.write(chunk)
                    done += len(chunk)
                    if bytes_cb is not None:
                        try:
                            bytes_cb(done, total)
                        except Exception:
                            pass
    except OSError as exc:
        copied.discard()
        raise ArchiveInstallError(
            f"Could not copy the archive to the NAS: {exc}"
        ) from exc
    except BaseException:
        copied.discard()
        raise
    return copied

# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker notices folders it cannot write to (its uid is not the owner's)."""

from __future__ import annotations

import errno
import os

from core.archive_install import ArchiveInstallError
from worker import common
from worker.common import WorkerConfig, permission_hint, write_problem


def test_a_writable_folder_has_no_problem_and_keeps_no_probe(tmp_path):
    assert write_problem(str(tmp_path)) == ""
    assert list(tmp_path.iterdir()) == []


def test_a_folder_the_worker_cannot_write_names_both_uids(tmp_path, monkeypatch):
    real_open = os.open

    def refuse(path, *args, **kwargs):
        if ".wlib-write-check-" in str(path):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(common.os, "open", refuse)
    problem = write_problem(str(tmp_path))
    assert problem.startswith("Permission denied (owned by uid ")
    assert f"the worker runs as uid {os.getuid()}, gid {os.getgid()}" in problem


def test_unwritable_lists_library_and_downloads_folders(tmp_path, monkeypatch):
    lib, inbox, downloads = (tmp_path / n for n in ("lib", "inbox", "dl"))
    for folder in (lib, inbox, downloads):
        folder.mkdir()
    config = WorkerConfig(
        folders=[str(lib)], inbox=[str(inbox), str(downloads)], downloads=str(downloads)
    )
    monkeypatch.setattr(common, "write_problem", lambda folder: "no" if folder else "")
    assert config.unwritable() == [
        {"folder": str(lib), "reason": "no"},
        {"folder": str(downloads), "reason": "no"},
    ]


def test_a_permission_error_says_what_to_change():
    try:
        try:
            raise PermissionError(errno.EACCES, "Permission denied", "/library/x")
        except PermissionError as exc:
            raise ArchiveInstallError(str(exc)) from exc
    except ArchiveInstallError as wrapped:
        hint = permission_hint(wrapped)
    assert "WLIB_WORKER_UID" in hint
    assert f"uid {os.getuid()}" in hint
    assert permission_hint(ArchiveInstallError("[Errno 13] Permission denied: '/x'"))
    assert permission_hint(ValueError("bad archive")) == ""

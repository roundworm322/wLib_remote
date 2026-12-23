# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker notices folders it cannot write to (its uid is not the owner's)."""

from __future__ import annotations

import errno
import os
import socket
import subprocess
import sys

import pytest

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
    assert f"the worker runs as {common.identity()}" in problem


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


def test_records_of_an_earlier_uid_are_named(tmp_path, monkeypatch):
    """After a change of WLIB_WORKER_UID the library is fine, they are not."""
    lib = tmp_path / "lib"
    records = lib / common.STATE_DIR / common.INSTALLS_DIR
    records.mkdir(parents=True)
    monkeypatch.setattr(
        common, "write_problem", lambda p: "no" if common.STATE_DIR in p else ""
    )
    assert WorkerConfig(folders=[str(lib)]).unwritable() == [
        {"folder": str(records.parent), "reason": "no"}
    ]


@pytest.mark.skipif(os.sep != "/", reason="the worker runs on Linux only")
@pytest.mark.parametrize("name", ["FOLDERS", "INBOX", "DOWNLOADS"])
def test_the_whole_disk_is_never_served(name, tmp_path, monkeypatch, caplog):
    from worker import main

    monkeypatch.setattr(main.sys, "argv", ["worker"])

    monkeypatch.setenv("WLIB_WORKER_STATE", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("WLIB_WORKER_FOLDERS", str(tmp_path / "lib"))
    monkeypatch.setenv(f"WLIB_WORKER_{name}", os.sep)
    assert main.main() == 2
    assert "whole filesystem" in caplog.text


def test_a_permission_error_says_what_to_change():
    try:
        try:
            raise PermissionError(errno.EACCES, "Permission denied", "/library/x")
        except PermissionError as exc:
            raise ArchiveInstallError(str(exc)) from exc
    except ArchiveInstallError as wrapped:
        hint = permission_hint(wrapped)
    assert "WLIB_WORKER_UID" in hint
    assert f"runs as {common.identity()}" in hint
    assert permission_hint(ArchiveInstallError("[Errno 13] Permission denied: '/x'"))
    assert permission_hint(ValueError("bad archive")) == ""


def test_local_only_never_applies_to_the_worker():
    """The policy lives in the database, which the worker must not open, and a
    policy that cannot be read turns every download off."""
    code = """
from worker.main import _guard_database
_guard_database()
from core.network_policy import request_allowed
from core.source_choices import local_only
assert not local_only()
assert request_allowed(url="https://pixeldrain.com/api/file/x")[0]
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_a_taken_port_is_said_in_one_line(tmp_path):
    lib, state = tmp_path / "lib", tmp_path / "state"
    lib.mkdir()
    state.mkdir()
    with socket.create_server(("127.0.0.1", 0)) as taken:
        ran = subprocess.run(
            [sys.executable, "-m", "worker"],
            env={
                **os.environ,
                "WLIB_WORKER_ADDRESS": "127.0.0.1",
                "WLIB_WORKER_BIND": "127.0.0.1",
                "WLIB_WORKER_PORT": str(taken.getsockname()[1]),
                "WLIB_WORKER_FOLDERS": str(lib),
                "WLIB_WORKER_STATE": str(state),
                "WLIB_WORKER_DOWNLOADS": "off",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert ran.returncode == 2, ran.stderr
    assert "Cannot listen on 127.0.0.1" in ran.stderr
    assert "Traceback" not in ran.stderr

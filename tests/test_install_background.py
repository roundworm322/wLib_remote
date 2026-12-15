# SPDX-License-Identifier: GPL-3.0-or-later
"""An install whose dialog was closed reports how it ended."""

from __future__ import annotations

import threading
import zipfile

import pytest

import core.archive_install as ai
import core.desktop_notify as desktop_notify
from core import database
from core.api import Api


@pytest.fixture
def api(tmp_path, monkeypatch):
    database.init_db()
    lib = tmp_path / "library"
    lib.mkdir()
    database.update_setting("library_folder", str(lib))
    database.update_setting("library_folders", f'["{lib}"]')
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        desktop_notify, "send_notification", lambda t, b: sent.append((t, b))
    )
    instance = Api()
    instance.sent = sent  # pyright: ignore[reportAttributeAccessIssue]
    yield instance
    instance._download_queue.close()


def _archive(tmp_path):
    path = tmp_path / "Demo.zip"
    with zipfile.ZipFile(path, "w") as packed:
        packed.writestr("Demo/game.sh", "#!/bin/sh\n")
    return str(path)


def _install(api, tmp_path, monkeypatch, outcome):
    """install_archive() whose install is sent to the background midway."""
    answered: list[dict[str, object]] = []

    def install(*_args, **_kwargs):
        # The dialog's button, from another bridge thread.
        thread = threading.Thread(
            target=lambda: answered.append(api.background_archive_install())
        )
        thread.start()
        thread.join()
        return outcome()

    monkeypatch.setattr(ai, "install_archive", install)
    response = api.install_archive(
        {"archive_path": _archive(tmp_path), "title": "Demo"}
    )
    assert answered == [{"success": True}]
    return response


def test_a_failed_background_install_is_notified(api, tmp_path, monkeypatch):
    def fail():
        raise ai.ArchiveInstallError("The disk is full.")

    response = _install(api, tmp_path, monkeypatch, fail)
    assert response["success"] is False
    assert api.sent == [("Demo was not installed", "The disk is full.")]
    # The next install starts in its dialog again.
    monkeypatch.setattr(ai, "install_archive", lambda *_a, **_k: fail())
    _ = api.install_archive({"archive_path": _archive(tmp_path), "title": "Demo"})
    assert len(api.sent) == 1


def test_a_cancelled_background_install_is_quiet(api, tmp_path, monkeypatch):
    def cancelled():
        raise ai.InstallCancelled()

    _ = _install(api, tmp_path, monkeypatch, cancelled)
    assert api.sent == []


def test_nothing_to_send_to_the_background(api):
    assert api.background_archive_install()["error_code"] == "not_running"

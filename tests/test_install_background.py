# SPDX-License-Identifier: GPL-3.0-or-later
"""An install whose dialog was closed reports how it ended."""

from __future__ import annotations

import threading
from types import SimpleNamespace
import zipfile

import pytest

import core.archive_install as ai
import core.desktop_notify as desktop_notify
from core import database
from core.remote.api import RemoteApi as Api
from core.remote import pending, resume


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


def test_a_background_install_is_listed_while_it_runs(api, tmp_path, monkeypatch):
    seen: list[dict[str, object]] = []

    def install(*_args, **kwargs):
        assert api.get_background_installs() == {"success": True, "installs": []}
        assert api.background_archive_install() == {"success": True}
        kwargs["bytes_cb"](40, 100)
        seen.append(api.get_background_installs())
        return {"success": True}

    monkeypatch.setattr(ai, "install_archive", install)
    _ = api.install_archive({"archive_path": _archive(tmp_path), "title": "Demo"})
    listed = seen[0]["installs"]
    assert isinstance(listed, list) and len(listed) == 1
    assert listed[0]["id"] == "device"
    assert listed[0]["title"] == "Demo"
    assert listed[0]["on_nas"] is False
    assert (listed[0]["done"], listed[0]["total"]) == (40, 100)
    assert api.get_background_installs()["installs"] == []


def test_nas_installs_are_listed_with_what_is_known(api, monkeypatch):
    pending.save(pending.PendingInstall(job="a" * 32, title="Saga", game_id=7))
    resume._note("a" * 32, {"stage": "extracting", "done": 3, "total": 9})
    try:
        # Nothing follows them once the worker is turned off.
        monkeypatch.setattr("core.remote.settings.set_up", lambda: False)
        assert api.get_background_installs()["installs"] == []
        monkeypatch.setattr("core.remote.settings.set_up", lambda: True)
        installs = api.get_background_installs()["installs"]
    finally:
        pending.remove("a" * 32)
    assert installs == [
        {
            "id": "a" * 32,
            "title": "Saga",
            "game_id": 7,
            "on_nas": True,
            "stage": "extracting",
            "done": 3,
            "total": 9,
            "waiting": False,
            "reason": "",
        }
    ]


def test_the_dialogs_own_nas_install_is_not_listed_twice(api, monkeypatch):
    monkeypatch.setattr("core.remote.settings.set_up", lambda: True)
    pending.save(pending.PendingInstall(job="b" * 32, title="Saga"))
    assert pending.claim("b" * 32)
    api._archive_install_thread = threading.get_ident()
    try:
        assert api.get_background_installs()["installs"] == []
    finally:
        api._archive_install_thread = None
        pending.release("b" * 32)
        pending.remove("b" * 32)


def test_a_nas_install_that_ends_tells_the_window(api, monkeypatch):
    events: list[tuple[str, object]] = []
    monkeypatch.setattr(api, "_post_ui_event", lambda n, d=None: events.append((n, d)))
    monkeypatch.setattr(api, "_after_archive_install", lambda *_a: None)
    entry = pending.PendingInstall(job="c" * 32, title="Saga")
    api._nas_install_finished(entry, {})
    result = {"mods_turned_off": 2, "kept_old_folder_reason": "It is in use."}
    api._nas_install_finished(entry, result)
    api._nas_install_failed(entry, "The disk is full.")
    ended = [detail for name, detail in events if name == "wlib-background-install"]
    assert ended == [
        {"title": "Saga", "ok": True, "message": "The install on the NAS is done."},
        {
            "title": "Saga",
            "ok": True,
            "message": "The install on the NAS is done. Mods turned off: 2. Turn them"
            + " on again in the Mods tab. Old folder kept: It is in use.",
        },
        {"title": "Saga", "ok": False, "message": "The disk is full."},
    ]


def test_a_nas_install_says_that_its_dropped_cover_was_lost(api, monkeypatch):
    events: list[tuple[str, object]] = []
    monkeypatch.setattr(api, "_post_ui_event", lambda n, d=None: events.append((n, d)))
    monkeypatch.setattr(api, "_after_archive_install", lambda *_a: 7)
    entry = pending.PendingInstall(
        job="d" * 32, title="Saga", after={"dropped_cover_stage": "e" * 32}
    )
    api._nas_install_finished(entry, {})
    [detail] = [d for name, d in events if name == "wlib-background-install"]
    assert isinstance(detail, dict)
    assert "It has no local cover. This drop is no longer valid" in detail["message"]


def test_waiting_nas_installs_go_on_once_there_is_a_window(api, monkeypatch):
    """Before, how they ended could not be shown."""
    started: list[int] = []
    monkeypatch.setattr("core.remote.resume.start", lambda: started.append(1))
    api.set_window(None)
    assert started == []
    api.set_window(SimpleNamespace())
    assert started == [1]

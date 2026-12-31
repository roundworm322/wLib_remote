# SPDX-License-Identifier: GPL-3.0-or-later
"""Mods changed by the remote worker: where, when, and what when it fails."""

import json
import os
import threading
import time
import zipfile

import pytest
from mods_worker import TOKEN, app_env, serving
from test_api_game_mods import _add, _install, _wait, _write
from test_api_game_mods import env as _local_env

import core.game_mods as gm
from core.remote.api import RemoteApi as Api
from core.database import get_setting, update_setting
from core.remote import settings as remote_settings
from core.remote import mods as remote_mods
from core.remote import upload
from core.remote.connection import WorkerClient
from core.remote.protocol import WorkerError
from worker import mods as worker_mods

CHANGES = {"stage", "add", "enable", "order", "change", "remove", "restore"}


def _read(root, rel):
    with open(os.path.join(root, *rel.split("/")), encoding="utf-8") as handle:
        return handle.read()


def _client(jobs):
    port = jobs.server.server_address[1]
    return WorkerClient(f"http://127.0.0.1:{port}", TOKEN)


def _op(client, root, op, args=None, op_id="a" * 32):
    body = {"id": op_id, "op": op, "root": str(root), "args": args or {}}
    status = client.start_mods(body)
    while status["state"] == "running":
        status = client.mods_status(op_id)
    return status


@pytest.fixture
def env(tmp_path, monkeypatch):
    return app_env(_local_env, tmp_path, monkeypatch)


@pytest.fixture
def nas(env, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    with serving([env[1]], [inbox]) as jobs:
        yield env[0], env[1], jobs


def test_a_game_on_the_nas_is_changed_there(nas, tmp_path):
    api, library, jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"}, enable=True)
    assert _read(root, "game/script.rpy") == "mod"
    assert api.get_game_mods(game_id)["on_nas"] is True
    assert api.remove_game_mod(game_id, mod_id)["success"]
    assert _wait(api, game_id)["success"]
    assert _read(root, "game/script.rpy") == "game script"
    assert {"stage", "add", "enable", "remove"} <= set(jobs.ops)
    assert gm.list_pending_changes() == []
    # Nothing of the trip there is left.
    assert not os.path.exists(os.path.join(root, ".wlib-mods", "staging"))


def test_a_game_on_this_device_never_goes_to_the_worker(nas, tmp_path):
    api, _library, jobs = nas
    local = tmp_path / "Local"
    local.mkdir()
    game_id, root = _install(local)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"}, enable=True)
    assert _read(root, "game/script.rpy") == "mod"
    listed = api.get_game_mods(game_id)
    assert listed["on_nas"] is False and listed["mods"][0]["enabled"] is True
    assert api.remove_game_mod(game_id, mod_id)["success"]
    assert _wait(api, game_id)["success"]
    assert jobs.ops == []


def test_an_archive_in_the_inbox_is_read_where_it_is(nas, tmp_path, monkeypatch):
    api, library, jobs = nas
    game_id, root = _install(library)
    archive = tmp_path / "inbox" / "mod.zip"
    with zipfile.ZipFile(archive, "w") as packed:
        packed.writestr("game/script.rpy", "mod")

    def no_copy(*_args):
        raise AssertionError("the archive came through this device")

    monkeypatch.setattr(remote_mods._Parcel, "copy", no_copy)
    assert api.inspect_mod_source(game_id, {"kind": "file", "path": str(archive)})[
        "success"
    ]
    found = _wait(api, game_id)
    assert found["success"], found
    assert jobs.ops.count("hash") == 1 and jobs.ops.count("stage") == 1
    assert archive.exists()


def test_a_worker_that_is_away_changes_nothing_here(env, tmp_path, monkeypatch):
    monkeypatch.setattr(remote_mods, "LOST_SECONDS", 0.2)
    monkeypatch.setattr(remote_mods, "RETRY_SECONDS", 0.05)
    api, library, _running = env
    with serving([library]):
        game_id, root = _install(library)
        mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"})
    assert api.set_game_mod_enabled(game_id, mod_id, True)["success"]
    result = _wait(api, game_id)
    assert result["success"] is False
    assert "are changed there" in result["error"]
    assert _read(root, "game/script.rpy") == "game script"
    # The list still opens, and a change in progress there is left alone.
    gm.write_journal(root, gm.Journal("abc", [gm.Op("mkdir", "", "game/new")]))
    listed = api.get_game_mods(game_id)
    assert listed["success"] is True and listed["mods"][0]["id"] == mod_id
    assert gm.read_journal(root) is not None


def test_a_lost_answer_is_asked_for_again_and_runs_once(nas, tmp_path, monkeypatch):
    monkeypatch.setattr(remote_mods, "RETRY_SECONDS", 0.01)
    api, library, jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"})
    real = WorkerClient.start_mods
    lost = []

    def flaky(self, body):
        answer = real(self, body)
        if body["op"] == "enable" and not lost:
            lost.append(body["id"])
            raise WorkerError("gone", "unreachable")
        return answer

    monkeypatch.setattr(WorkerClient, "start_mods", flaky)
    runs = []
    enable = jobs.mods._run["enable"]
    jobs.mods._run["enable"] = lambda op: runs.append(op.id) or enable(op)
    assert api.set_game_mod_enabled(game_id, mod_id, True)["success"]
    assert _wait(api, game_id)["success"]
    assert runs == lost and jobs.ops.count("enable") == 2
    assert _read(root, "game/script.rpy") == "mod"


def test_a_change_the_worker_did_not_finish_is_undone_at_the_next_start(nas, tmp_path):
    api, library, _jobs = nas
    game_id, root = _install(library, name="Crashy")
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod", "game/b.rpy": "b"})
    state = gm.read_state(root)
    mods = [gm.Mod(**{**m.__dict__, "enabled": m.id == mod_id}) for m in state.mods]
    plan = gm.plan_change(gm.DiskTree(root), state, mods)
    gm.add_pending_change(game_id, root)
    gm.write_journal(root, gm.Journal(plan.change, plan.ops))
    for step in plan.ops[:2]:
        gm._do(root, step)
    fresh = Api()
    notices = []
    deadline = time.monotonic() + 5
    while not notices and time.monotonic() < deadline:
        notices = fresh.take_mod_notices()
        time.sleep(0.01)
    assert notices == [{"game_id": game_id, "title": "Crashy", "complete": True}]
    assert _read(root, "game/script.rpy") == "game script"
    assert gm.list_pending_changes() == []


def test_a_mod_change_and_an_install_of_the_game_exclude_each_other(nas, tmp_path):
    api, library, jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"})
    real = os.path.realpath(root)
    jobs.claims.claim("install", [real])
    assert api.set_game_mod_enabled(game_id, mod_id, True)["success"]
    result = _wait(api, game_id)
    assert "Another install or move" in result["error"]
    jobs.claims.release("install")
    client = _client(jobs)
    # The other way round: an update is refused while its mods change.
    archive = tmp_path / "inbox" / "Game-0.6.zip"
    with zipfile.ZipFile(archive, "w") as packed:
        packed.writestr("Game/Game.sh", "new")
    exe = os.path.join(root, "Game.sh")
    jobs.claims.claim("mods", [real], message="Mods are being changed.")
    request = {
        "archive_path": str(archive),
        "args": {
            "library_folder": str(library),
            "title": "Game",
            "game_id": game_id,
        },
        "library": {"tables": {"games": [{"id": game_id, "exe_path": exe}]}},
    }
    with pytest.raises(WorkerError, match="Mods are being changed"):
        _ = client.start_place(request)
    jobs.claims.release("mods")
    # The refused install holds nothing.
    jobs.claims.claim("x", [real])


def test_only_one_device_changes_a_game_at_a_time(nas, tmp_path):
    api, library, jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"})
    entered, go = threading.Event(), threading.Event()
    enable = jobs.mods._run["enable"]

    def slow(op):
        entered.set()
        assert go.wait(5)
        return enable(op)

    jobs.mods._run["enable"] = slow
    assert api.set_game_mod_enabled(game_id, mod_id, True)["success"]
    assert entered.wait(5)
    other = _client(jobs)
    refused = _op(other, root, "remove", {"game_id": 9, "mod_id": mod_id})
    assert refused["state"] == "failed" and refused["error"] == gm.MODS_BUSY
    # Opening the Mods tab there does not repair the running change.
    tidied = _op(other, root, "tidy", {"keep": [], "session": "b"}, "b" * 32)
    assert tidied["result"] == {"busy": True}
    go.set()
    assert _wait(api, game_id)["success"]
    assert _read(root, "game/script.rpy") == "mod"


def test_previews_of_another_device_are_kept(nas, tmp_path):
    api, library, jobs = nas
    game_id, root = _install(library)
    source = tmp_path / "mod"
    _write(str(source), "game/a.rpy", "a")
    assert api.inspect_mod_source(game_id, {"kind": "folder", "path": str(source)})[
        "success"
    ]
    staged = _wait(api, game_id)["staged_id"]
    path = os.path.join(root, ".wlib-mods", "staging", staged)
    _ = _op(_client(jobs), root, "tidy", {"keep": [], "session": "other"})
    assert os.path.isdir(path)
    assert api.discard_mod_source(game_id, staged)["success"]
    assert not os.path.exists(path)


def test_a_stop_lets_a_change_finish(nas, tmp_path):
    api, library, jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"})
    entered = threading.Event()
    enable = jobs.mods._run["enable"]

    def slow(op):
        entered.set()
        time.sleep(0.3)
        return enable(op)

    jobs.mods._run["enable"] = slow
    assert api.set_game_mod_enabled(game_id, mod_id, True)["success"]
    assert entered.wait(5)
    jobs.mods.shutdown()
    assert _read(root, "game/script.rpy") == "mod"
    assert gm.read_journal(root) is None
    with pytest.raises(WorkerError, match="stopping"):
        _ = _op(_client(jobs), root, "seen", op_id="c" * 32)


@pytest.mark.parametrize(
    "bad",
    [
        {"files": ["../../outside.txt"]},
        {"files": ["/etc/passwd"]},
        {"target": "../other"},
    ],
)
def test_a_mod_list_that_leaves_the_game_folder_is_refused(nas, tmp_path, bad):
    api, library, _jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/a.rpy": "a"})
    path = os.path.join(root, ".wlib-mods", "state.json")
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
    state["mods"][0].update(bad)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    assert api.set_game_mod_enabled(game_id, mod_id, True)["success"]
    result = _wait(api, game_id)
    assert result["success"] is False and "outside the game folder" in result["error"]


def test_a_journal_that_leaves_the_game_folder_is_not_used(nas, tmp_path):
    api, library, jobs = nas
    game_id, root = _install(library)
    _ = _add(api, game_id, tmp_path, {"game/a.rpy": "a"})
    victim = library / "victim.txt"
    victim.write_text("v")
    gm.write_journal(
        root, gm.Journal("ab", [gm.Op("move", "game/stolen.txt", "../victim.txt")])
    )
    status = _op(_client(jobs), root, "tidy", {"keep": [], "session": "x"})
    assert status["state"] == "failed" and status["kind"] == "ModStateDamaged"
    assert victim.read_text() == "v"


def test_paths_outside_the_served_folders_are_refused(nas, tmp_path):
    _api, library, jobs = nas
    _game_id, root = _install(library)
    client = _client(jobs)
    outside = tmp_path / "outside"
    _write(str(outside), "secret.zip", "s")
    for wrong in (outside, library):
        with pytest.raises(WorkerError, match="not in a library folder"):
            _ = _op(client, wrong, "tidy", {"keep": [], "session": ""})
    secret = str(outside / "secret.zip")
    link = os.path.join(root, "link.zip")
    os.symlink(secret, link)
    for index, path in enumerate((secret, link)):
        status = _op(client, root, "hash", {"path": path}, f"{index}" * 32)
        assert status["state"] == "failed"
        assert "not in a folder" in status["error"]


def test_a_library_locked_at_the_last_contact_is_still_the_workers(env, tmp_path):
    api, library, _running = env
    with serving([library]) as jobs:
        remembered = json.loads(get_setting(remote_settings.SETTING_FOLDERS))
        remembered.update(served=[], away=[str(library)])
        update_setting(remote_settings.SETTING_FOLDERS, json.dumps(remembered))
        game_id, _root = _install(library)
        _ = _add(api, game_id, tmp_path, {"game/a.rpy": "a"})
        assert "stage" in jobs.ops


def test_mod_downloads_follow_the_game(nas, tmp_path, monkeypatch):
    api, library, _jobs = nas
    there, _root = _install(library)
    local = tmp_path / "Local"
    local.mkdir()
    here, _root = _install(local, name="Here")
    asked = []

    class _Job:
        id = "j"

    def start(*_args, **kwargs):
        asked.append(kwargs["on_nas"])
        return _Job()

    monkeypatch.setattr(api._update_downloads, "start", start)
    assert api.get_nas_downloads(there)["mods"] is True
    assert api.get_nas_downloads(here)["mods"] is False
    assert api.start_mod_download(there, "l")["success"]
    assert api.start_mod_download(there, "l", None, True)["success"]
    assert api.start_mod_download(here, "l")["success"]
    refused = api.start_mod_download(here, "l", None, True)
    assert refused["success"] is False and "this device" in refused["error"]
    assert asked == [None, True, False]


def test_a_worker_restarted_during_a_change_may_have_finished_it(
    nas, tmp_path, monkeypatch
):
    api, library, jobs = nas
    game_id, root = _install(library)
    mod_id = _add(api, game_id, tmp_path, {"game/script.rpy": "mod"})
    enable, real = jobs.mods._run["enable"], WorkerClient.mods_status

    def slow(op):
        time.sleep(1.5)
        return enable(op)

    def restarted(self, op_id):
        _ = real(self, op_id)
        raise WorkerError("No such mod change.", "not_found")

    jobs.mods._run["enable"] = slow
    monkeypatch.setattr(WorkerClient, "mods_status", restarted)
    with pytest.raises(remote_mods.LostWorker):
        _ = remote_mods.OPERATIONS.set_enabled(root, game_id, mod_id, True)


def test_a_mod_folder_around_the_game_is_refused_before_it_is_sent(nas, monkeypatch):
    _api, library, _jobs = nas
    _game_id, root = _install(library)
    monkeypatch.setattr(remote_mods, "_readable", lambda *_: False)
    with pytest.raises(gm.ModError, match="outside the game folder"):
        _ = remote_mods.OPERATIONS.stage_folder(root, str(library.parent))
    assert not os.path.exists(os.path.join(root, ".wlib-mods", "staging"))


def test_a_windows_path_in_a_mod_list_leaves_the_folder(monkeypatch):
    names = ("..\\..\\x.bat", "C:/x.bat", "game/x.rpa")
    assert [gm._leaves_folder(n) for n in names] == [os.name == "nt"] * 2 + [False]
    monkeypatch.setattr(os, "sep", "\\")
    assert [gm._leaves_folder(n) for n in names] == [True, True, False]
    # Any other colon is a name a Linux device gave a file.
    assert not gm._leaves_folder("game/Part 2: The End.rpy")


def test_a_mod_on_this_devices_disk_is_sent_though_the_path_is_the_nas_s(
    nas, tmp_path, monkeypatch
):
    api, library, jobs = nas
    game_id, _root = _install(library)
    # The worker's inbox folder and this device's own have the same path.
    monkeypatch.setattr(
        upload, "is_network_filesystem", lambda p: str(p).startswith(str(library))
    )
    monkeypatch.setattr(
        remote_mods, "_stage", lambda _c, _r, path, *_: seen.append(path) or "x" * 32
    )
    seen = []
    mod = tmp_path / "inbox" / "mod.zip"
    with zipfile.ZipFile(mod, "w") as packed:
        packed.writestr("game/x.rpy", "x")
    root = str(library / "Game")
    _ = remote_mods.OPERATIONS.stage_archive(root, str(mod))
    assert seen and seen[0].startswith(str(library))
    _ = remote_mods.OPERATIONS.hash_file(root, str(mod))
    assert "hash" not in jobs.ops


def test_a_change_of_a_game_that_is_gone_is_forgotten(nas):
    _api, library, jobs = nas
    gm.add_pending_change(7, str(library / "Uninstalled"))
    remote_mods.OPERATIONS._recover_on_worker()
    assert gm.list_pending_changes() == [] and jobs.ops == []


@pytest.mark.skipif(os.name == "nt", reason="names Windows cannot have")
def test_a_mod_folder_no_archive_can_hold_is_copied(nas, tmp_path):
    _api, library, _jobs = nas
    _game_id, root = _install(library)
    mod = tmp_path / "mod"
    for name in ("D/x", "d/y", "con"):
        (mod / name).parent.mkdir(parents=True, exist_ok=True)
        (mod / name).write_text(name)
    staged = remote_mods.OPERATIONS.stage_folder(root, str(mod))
    folder = gm.staging_dir(root, staged)
    assert {n for n in ("D/x", "d/y", "con") if os.path.isfile(f"{folder}/{n}")} == {
        "D/x",
        "d/y",
        "con",
    }


def test_packing_a_mod_folder_stops_for_cancel_and_unreadable_folders(
    nas, tmp_path, monkeypatch
):
    _api, library, _jobs = nas
    _game_id, root = _install(library)
    mod = tmp_path / "mod"
    mod.mkdir()
    (mod / "big.rpa").write_bytes(b"x" * (3 << 20))
    cancel, seen = threading.Event(), []

    def progress(done, _total):
        seen.append(done)
        cancel.set()

    with pytest.raises(gm.ModError, match=gm.CANCELLED):
        _ = remote_mods.OPERATIONS.stage_folder(
            root, str(mod), cancel=cancel, bytes_cb=progress
        )
    assert seen == [1 << 20]  # In the middle of the file.

    real = os.walk

    def walk(top, *args, onerror=None, **kwargs):
        if top == str(mod):
            onerror(PermissionError(13, "Permission denied", top))
        return real(top, *args, onerror=onerror, **kwargs)

    with remote_mods._Parcel(root, None, None) as parcel:
        assert parcel.pack(str(mod)) is not None
    monkeypatch.setattr(remote_mods.os, "walk", walk)
    with (
        remote_mods._Parcel(root, None, None) as parcel,
        pytest.raises(PermissionError),
    ):
        _ = parcel.pack(str(mod))


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_game_and_a_mod_reached_through_a_link_go_to_the_nas(nas, tmp_path):
    _api, library, jobs = nas
    _game_id, root = _install(library)
    (tmp_path / "link").symlink_to(tmp_path)
    linked = str(tmp_path / "link" / os.path.relpath(root, tmp_path))
    with zipfile.ZipFile(tmp_path / "inbox" / "mod.zip", "w") as bundle:
        bundle.writestr("game/script.rpy", "mod")
    archive = str(tmp_path / "link" / "inbox" / "mod.zip")
    ops = remote_mods.OPERATIONS
    _size, digest = ops.hash_file(linked, archive)
    assert digest
    staged = ops.stage_archive(linked, archive)
    assert ops.detect_mod_root(linked, staged).best is not None
    assert jobs.ops == ["hash", "stage", "detect"]


def test_a_cancel_does_not_wait_for_a_nas_that_is_away(nas, tmp_path, monkeypatch):
    monkeypatch.setattr(remote_mods, "RETRY_SECONDS", 0.01)
    _api, library, jobs = nas
    _game_id, root = _install(library)
    client, cancel = _client(jobs), threading.Event()

    def away(_body):
        cancel.set()
        raise WorkerError("gone", "unreachable")

    monkeypatch.setattr(client, "start_mods", away)
    with pytest.raises(remote_mods.LostWorker):
        _ = remote_mods._run(client, root, "hash", cancel=cancel)


def test_an_archive_still_being_copied_is_kept(nas):
    _api, library, jobs = nas
    _game_id, root = _install(library)
    staging = os.path.join(root, ".wlib-mods", "staging")
    old = time.time() - 7200
    copying, left = "a" * 32, "b" * 32
    for name in (copying, left):
        _write(staging, f"{name}/mod.zip", "x")
        os.utime(os.path.join(staging, name), (old, old))
    os.utime(os.path.join(staging, left, "mod.zip"), (old, old))
    _ = _op(_client(jobs), root, "tidy", {"keep": [], "session": "other"})
    assert os.listdir(staging) == [copying]


@pytest.mark.skipif(os.sep != "/", reason="makes links")
def test_a_mod_the_worker_would_refuse_is_copied_to_it(nas, tmp_path):
    api, library, _jobs = nas
    game_id, _root = _install(library)
    inbox = tmp_path / "inbox"
    outside = tmp_path / "outside.zip"
    with zipfile.ZipFile(outside, "w") as bundle:
        bundle.writestr("game/link.rpy", "linked")
    (inbox / "link.zip").symlink_to(outside)
    _write(str(tmp_path / "folder"), "game/folder.rpy", "linked")
    (inbox / "link").symlink_to(tmp_path / "folder")
    for kind, name in (("file", "link.zip"), ("folder", "link")):
        options = {"kind": kind, "path": str(inbox / name)}
        assert api.inspect_mod_source(game_id, options)["success"]
        found = _wait(api, game_id)
        assert found["success"], (name, found)


def test_a_vanishing_staging_folder_keeps_the_previews_of_others(nas, monkeypatch):
    _api, library, jobs = nas
    _game_id, root = _install(library)
    staging = os.path.join(root, ".wlib-mods", "staging")
    for name in ("a" * 32, "b" * 32):
        _write(staging, f"{name}/mod.zip", "x")
    real = os.stat

    def stat(path, *args, **kwargs):
        if str(path).endswith("a" * 32):
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(worker_mods.os, "stat", stat)
        _ = _op(_client(jobs), root, "tidy", {"keep": [], "session": "other"})
    assert os.path.isdir(os.path.join(staging, "b" * 32))

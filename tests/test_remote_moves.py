# SPDX-License-Identifier: GPL-3.0-or-later
"""Game moves between the remote worker's folders run on the worker."""

import os
import threading
import time

import pytest
from api_patching import use_remote_worker

import core.database
import core.game_files as gf
from core.database import add_game, get_game, init_db
from core.remote import settings as remote_settings
from core.remote import moves as remote_moves
from core.remote import protocol
from core.remote.connection import WorkerClient
from core.remote.protocol import WorkerError

from worker import moves as worker_moves
from worker.common import JobError, WorkerConfig
from worker.jobs import JobManager
from worker.moves import Moves
from worker.server import WorkerServer

TOKEN = "t" * 40


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    init_db()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(remote_moves, "POLL_SECONDS", 0.01)
    # App and worker share this process: the app's hook would hand the
    # worker's own trash back to it, which then takes it as already deleting.
    use_remote_worker(monkeypatch, delete_trash=lambda _trash: False)


@pytest.fixture
def libs(tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    return one, two


@pytest.fixture
def jobs(libs):
    return JobManager(WorkerConfig(folders=[str(p) for p in libs], inbox=[]))


@pytest.fixture
def worker(jobs):
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _url(server):
    host, port = server.server_address[:2]
    return f"http://{host}:{port}"


def _configure(url, served):
    core.database.update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: url,
            remote_settings.SETTING_TOKEN: TOKEN,
        }
    )
    remote_settings.remember_folders({"served_folders": served, "inbox": []})


def _game_folder(root):
    (root / "data").mkdir(parents=True)
    (root / "Game.exe").write_bytes(b"MZ")
    (root / "data" / "a.bin").write_bytes(b"a" * 50000)


def _wait_state(moves, move_id, states, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        status = moves.status(move_id)
        if status["state"] in states:
            return status
        time.sleep(0.01)
    raise AssertionError(f"move stayed {moves.status(move_id)}")


def _wait_gone(path, seconds=10):
    deadline = time.monotonic() + seconds
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not path.exists()


def _copying(monkeypatch):
    monkeypatch.setattr(worker_moves, "_can_rename", lambda _s, _t: False)


# ── The worker ──


def test_cancel_stops_inside_a_large_file(libs, jobs, monkeypatch):
    one, two = libs
    (one / "Game").mkdir()
    (one / "Game" / "big.rpa").write_bytes(b"x" * (8 << 20))
    _copying(monkeypatch)
    real, seen = worker_moves.copy_tree_parallel, []

    def copy(src, dst, workers, cancel, on_bytes):
        def counted(count):
            seen.append(count)
            cancel.set()
            on_bytes(count)

        return real(src, dst, workers, cancel, counted)

    monkeypatch.setattr(worker_moves, "copy_tree_parallel", copy)
    moves = Moves(jobs.config, jobs)
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    _ = _wait_state(moves, status["id"], {protocol.MOVE_CANCELLED})
    assert len(seen) == 1


def test_copy_waits_for_its_commit_then_can_be_undone(libs, jobs, monkeypatch):
    one, two = libs
    _game_folder(one / "Game")
    _copying(monkeypatch)
    moves = Moves(jobs.config, jobs)
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    assert status["mode"] == "copy"
    ready = _wait_state(moves, status["id"], {protocol.MOVE_READY})
    assert ready["done"] == ready["total"] > 0
    temp = two / str(ready["temp"]).rsplit("/", 1)[-1]
    assert (temp / "data" / "a.bin").stat().st_size == 50000
    assert not (two / "Game").exists()

    committed = moves.commit(status["id"])
    assert committed["state"] == protocol.MOVE_COMMITTED
    assert (two / "Game" / "Game.exe").is_file()
    assert not temp.exists()
    assert (one / "Game").is_dir()

    reverted = moves.revert(status["id"])
    assert reverted["state"] == protocol.MOVE_REVERTED
    _wait_gone(two / "Game")
    assert (one / "Game" / "Game.exe").is_file()


def test_same_filesystem_renames_and_reverts(libs, jobs):
    one, two = libs
    _game_folder(one / "Game")
    moves = Moves(jobs.config, jobs)
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    assert status["mode"] == "rename" and status["state"] == protocol.MOVE_READY
    assert status["temp"] == ""
    _ = moves.commit(status["id"])
    assert (two / "Game" / "Game.exe").is_file() and not (one / "Game").exists()
    _ = moves.revert(status["id"])
    assert (one / "Game" / "Game.exe").is_file() and not (two / "Game").exists()


def test_cancel_drops_the_copy_and_frees_the_game(libs, jobs, monkeypatch):
    one, two = libs
    _game_folder(one / "Game")
    _copying(monkeypatch)
    moves = Moves(jobs.config, jobs)
    body = {"source": str(one / "Game"), "target": str(two)}
    status = moves.start(body)
    with pytest.raises(JobError) as caught:
        _ = moves.start(body)
    assert caught.value.code == protocol.CODE_BUSY
    _ = _wait_state(moves, status["id"], {protocol.MOVE_READY})
    cancelled = moves.cancel(status["id"])
    assert cancelled["state"] == protocol.MOVE_CANCELLED
    _wait_gone(two / str(status["temp"]).rsplit("/", 1)[-1])
    again = moves.start(body)
    assert _wait_state(moves, again["id"], {protocol.MOVE_READY})


def test_move_holds_the_game_against_installs(libs, jobs):
    one, two = libs
    _game_folder(one / "Game")
    moves = Moves(jobs.config, jobs)
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    with pytest.raises(JobError) as caught:
        jobs.claims.claim("install", [str(one / "Game" / "data")])
    assert caught.value.code == protocol.CODE_BUSY
    _ = moves.commit(status["id"])
    jobs.claims.claim("install", [str(one / "Game" / "data")])


def test_worker_refuses_what_it_should_not_move(tmp_path, libs, jobs):
    one, two = libs
    _game_folder(one / "Game")
    _game_folder(two / "Game")
    (tmp_path / "elsewhere").mkdir()
    moves = Moves(jobs.config, jobs)
    refused = [
        {"source": str(tmp_path / "elsewhere"), "target": str(two)},
        {"source": str(one / "Game"), "target": str(tmp_path / "elsewhere")},
        {"source": str(one), "target": str(two)},
        {"source": str(one / "Game"), "target": str(one / "Game" / "data")},
        {"source": str(one / ".wlib-worker"), "target": str(two)},
    ]
    (one / ".wlib-worker").mkdir()
    for body in refused:
        with pytest.raises(JobError) as caught:
            _ = moves.start(body)
        assert caught.value.code == protocol.CODE_PATH_REFUSED, body
    with pytest.raises(JobError) as caught:
        _ = moves.start({"source": str(one / "Game"), "target": str(two)})
    assert caught.value.code == protocol.CODE_WRONG_STATE


def test_discard_removes_only_move_copies(libs, jobs):
    one, two = libs
    temp = two / f"{gf.MOVE_PREFIX}123"
    _game_folder(temp)
    _game_folder(two / "Game")
    moves = Moves(jobs.config, jobs)
    for path in (two / "Game", two / ".wlib-move-x", two):
        with pytest.raises(JobError):
            _ = moves.discard({"temp": str(path)})
    assert moves.discard({"temp": str(temp)}) == {"accepted": True}
    _wait_gone(temp)
    assert (two / "Game").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_discard_through_a_link_cancels_the_running_move(tmp_path, libs, monkeypatch):
    one, two = libs
    link = tmp_path / "link"
    link.symlink_to(two)
    config = WorkerConfig(folders=[str(one), str(link)])
    moves = Moves(config, JobManager(config))
    _game_folder(one / "Game")
    _copying(monkeypatch)
    status = moves.start({"source": str(one / "Game"), "target": str(link)})
    ready = _wait_state(moves, status["id"], {protocol.MOVE_READY})
    name = os.path.basename(str(ready["temp"]))
    _ = moves.discard({"temp": str(link / name)})
    assert moves.status(status["id"])["state"] == protocol.MOVE_CANCELLED


def test_uncommitted_copy_is_dropped_when_its_app_is_gone(libs, jobs, monkeypatch):
    one, two = libs
    _game_folder(one / "Game")
    _copying(monkeypatch)
    now = [1000.0]
    moves = Moves(jobs.config, jobs, clock=lambda: now[0])
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    ready = _wait_state(moves, status["id"], {protocol.MOVE_READY})
    now[0] += worker_moves.ABANDON_SECONDS - 1
    moves.expire()
    assert moves.status(status["id"])["state"] == protocol.MOVE_READY
    # The status call above was the app asking: the wait starts again.
    now[0] += worker_moves.ABANDON_SECONDS + 1
    moves.expire()
    assert moves.status(status["id"])["state"] == protocol.MOVE_CANCELLED
    _wait_gone(two / str(ready["temp"]).rsplit("/", 1)[-1])
    jobs.claims.claim("install", [str(one / "Game")])


def test_copy_whose_app_is_gone_is_cancelled(libs, jobs, monkeypatch):
    one, two = libs
    _game_folder(one / "Game")
    _copying(monkeypatch)
    release = threading.Event()
    real_copy = worker_moves.copy_tree_parallel

    def held(*args, **kwargs):
        _ = release.wait(10)
        return real_copy(*args, **kwargs)

    monkeypatch.setattr(worker_moves, "copy_tree_parallel", held)
    now = [1000.0]
    moves = Moves(jobs.config, jobs, clock=lambda: now[0])
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    now[0] += worker_moves.ABANDON_SECONDS + 1
    moves.expire()
    release.set()
    dropped = _wait_state(moves, status["id"], {protocol.MOVE_CANCELLED})
    assert dropped["error"] == worker_moves.ABANDONED_ERROR
    assert [p.name for p in two.iterdir()] == []
    jobs.claims.claim("install", [str(one / "Game")])


# ── The app ──


def _ctx(libs):
    return gf.FilesContext(
        library_folders=[str(p) for p in libs],
        downloads_folder="",
        pattern="{title}",
    )


def _hooks(moved=None):
    return gf.MoveHooks(
        running=lambda gid: False,
        busy=lambda gid: None,
        moved=(moved.append if moved is not None else (lambda gid: None)),
    )


def _game(root):
    _game_folder(root)
    game_id = add_game(title="Game", exe_path=str(root / "Game.exe"), developer="Dev")
    assert game_id is not None
    return game_id


def _move(game_id, dest, ctx, moved=None, cancel=None, copied=None):
    return gf.run_move_job(
        gf.MoveJob(game_id, str(dest)),
        cancel or threading.Event(),
        (copied.append if copied is not None else (lambda _n: None)),
        lambda _n: None,
        _hooks(moved),
        ctx,
    )


@pytest.fixture
def two_devices(monkeypatch):
    """To this device the two folders are two filesystems (two NFS mounts)."""
    monkeypatch.setattr(gf, "_same_device", lambda _a, _b: False)


def test_app_move_copies_on_the_worker(libs, worker, two_devices, monkeypatch):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    local_copies = []
    monkeypatch.setattr(
        gf, "copy_tree_parallel", lambda *a, **k: local_copies.append(a)
    )
    moved, copied = [], []
    outcome = _move(game_id, two, _ctx(libs), moved=moved, copied=copied)
    assert outcome.status == "moved", outcome
    assert local_copies == []
    assert sum(copied) > 50000
    assert moved == [game_id]
    row = get_game(game_id)
    assert row is not None and row["exe_path"] == str(two / "Game" / "Game.exe")
    _wait_gone(one / "Game")
    assert gf.list_jobs("move") == [] and gf.list_renames() == []
    assert [p.name for p in two.iterdir() if p.name.startswith(".wlib-move")] == []


def test_every_version_of_a_game_moves_on_the_worker(
    libs, worker, two_devices, monkeypatch
):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game-2.0")
    _game_folder(one / "Game-1.0")
    _ = core.database.add_game_launch_target(
        game_id,
        "v1.0",
        str(one / "Game-1.0" / "Game.exe"),
        version="1.0",
        install_root=str(one / "Game-1.0"),
        version_kind="kept",
    )
    totals, copied = [], []
    outcome = gf.run_move_job(
        gf.MoveJob(game_id, str(two)),
        threading.Event(),
        copied.append,
        totals.append,
        _hooks(),
        _ctx(libs),
    )
    assert outcome.status == "moved", outcome
    assert sorted(p.name for p in two.iterdir() if p.name[0] != ".") == [
        "Game-1.0",
        "Game-2.0",
    ]
    # The worker reports each folder's size; the total grows, never restarts.
    assert totals == sorted(totals)
    assert totals[-1] == sum(copied) == 2 * 50002


def test_app_move_renames_on_the_worker(libs, worker, two_devices):
    one, two = libs
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome == gf.MoveOutcome("moved")
    assert not (one / "Game").exists()
    row = get_game(game_id)
    assert row is not None and row["exe_path"] == str(two / "Game" / "Game.exe")
    assert gf.list_renames() == []


def test_failed_library_update_undoes_the_move(libs, worker, two_devices, monkeypatch):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")

    def broken(*_args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(core.database, "repoint_game_paths", broken)
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "failed" and "disk full" in outcome.reason
    _wait_gone(two / "Game")
    assert (one / "Game" / "Game.exe").is_file()
    row = get_game(game_id)
    assert row is not None and row["exe_path"] == str(one / "Game" / "Game.exe")
    assert gf.list_jobs("move") == []


def test_cancelled_app_move_leaves_nothing(libs, worker, two_devices, monkeypatch):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    cancel = threading.Event()
    real = WorkerClient.move_status

    def cancel_then_status(self, move_id):
        cancel.set()
        return real(self, move_id)

    monkeypatch.setattr(WorkerClient, "move_status", cancel_then_status)
    outcome = _move(game_id, two, _ctx(libs), cancel=cancel)
    assert outcome.status == "cancelled"
    deadline = time.monotonic() + 10
    while any(p.name.startswith(".wlib-") for p in two.iterdir()):
        assert time.monotonic() < deadline, list(two.iterdir())
        time.sleep(0.02)
    assert (one / "Game" / "Game.exe").is_file()
    assert gf.list_jobs("move") == []


def test_folders_outside_the_worker_move_here(tmp_path, libs, worker, two_devices):
    one, two = libs
    _configure(_url(worker), [str(one)])
    game_id = _game(one / "Game")
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "moved"
    assert (two / "Game" / "Game.exe").is_file()


def test_unreachable_worker_moves_here_with_a_warning(libs, two_devices):
    one, two = libs
    _configure("http://127.0.0.1:9", [str(one), str(two)])
    game_id = _game(one / "Game")
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "moved"
    assert outcome.warning.startswith(remote_moves.SLOW_MOVE)
    assert (two / "Game" / "Game.exe").is_file()


def test_next_start_has_the_worker_remove_a_crashed_copy(libs, worker):
    one, two = libs
    _configure(_url(worker), [str(one), str(two)])
    temp = two / f"{gf.MOVE_PREFIX}{time.time_ns()}"
    _game_folder(temp)
    gf.add_job("move", str(temp))
    removed_here = []
    real = gf.remove_tree_collect

    def spy(path):
        removed_here.append(path)
        return real(path)

    gf.remove_tree_collect = spy
    try:
        _ = gf.sweep_leftovers([str(one), str(two)])
        _wait_gone(temp)
    finally:
        gf.remove_tree_collect = real
    assert removed_here == []
    deadline = time.monotonic() + 5
    while gf.list_jobs("move") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert gf.list_jobs("move") == []


def test_crashed_copy_waits_while_the_worker_is_away(libs):
    one, two = libs
    _configure("http://127.0.0.1:9", [str(one), str(two)])
    temp = two / f"{gf.MOVE_PREFIX}{time.time_ns()}"
    _game_folder(temp)
    gf.add_job("move", str(temp))
    assert remote_moves.discard_on_worker(str(temp)) is None
    assert temp.is_dir()


def test_lost_worker_during_copy_keeps_the_record(
    libs, worker, two_devices, monkeypatch
):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    monkeypatch.setattr(remote_moves, "LOST_WORKER_SECONDS", 0.05)

    def lost(self, move_id):
        raise WorkerError("gone", protocol.CODE_UNREACHABLE)

    monkeypatch.setattr(WorkerClient, "move_status", lost)
    monkeypatch.setattr(WorkerClient, "discard_move", lost)
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "failed" and "stopped answering" in outcome.reason
    assert len(gf.list_jobs("move")) == 1
    row = get_game(game_id)
    assert row is not None and row["exe_path"] == str(one / "Game" / "Game.exe")


def test_worker_restart_during_copy_removes_the_orphan(
    libs, jobs, worker, two_devices, monkeypatch
):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    real = WorkerClient.move_status

    def restarted(self, move_id):
        status = real(self, move_id)
        if status["state"] == protocol.MOVE_READY:
            # The worker restarts: it forgets its moves, the copy stays.
            worker.moves._moves.clear()
            jobs.claims.release(move_id)
            raise WorkerError("No such move.", protocol.CODE_NOT_FOUND)
        return status

    monkeypatch.setattr(WorkerClient, "move_status", restarted)
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "failed" and "lost the move" in outcome.reason
    deadline = time.monotonic() + 10
    while any(p.name.startswith(".wlib-") for p in two.iterdir()):
        assert time.monotonic() < deadline, list(two.iterdir())
        time.sleep(0.02)
    assert gf.list_jobs("move") == []
    assert (one / "Game" / "Game.exe").is_file()


def test_moves_and_mod_changes_exclude_each_other(libs, jobs):
    one, two = libs
    _game_folder(one / "Game")
    moves = Moves(jobs.config, jobs)
    root = os.path.realpath(one / "Game")
    jobs.claims.claim("mods", [root], message="Mods are being changed.")
    with pytest.raises(JobError) as caught:
        _ = moves.start({"source": str(one / "Game"), "target": str(two)})
    assert caught.value.code == protocol.CODE_BUSY
    jobs.claims.release("mods")
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    # A mod change of the game waits for the move.
    with pytest.raises(JobError):
        jobs.claims.claim("mods", [os.path.join(root, "game")])
    _ = moves.cancel(status["id"])
    jobs.claims.claim("mods", [root])


def test_move_warnings_reach_the_summary():
    def runner(job, _cancel, _bytes, _total):
        return gf.MoveOutcome("moved", warning=f"slow {job.game_id}")

    queue = gf.MoveQueue(runner)
    _ = queue.enqueue([gf.MoveJob(1, "/x"), gf.MoveJob(2, "/x")])
    deadline = time.monotonic() + 5
    while "summary" not in (status := queue.status()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert status["summary"]["first_warning"] == "slow 1"


def _commit_answer_lost(monkeypatch, *, worker_answers):
    """The worker commits, but its answer never arrives; then it answers the
    status asks, or stops answering."""
    real = WorkerClient.move_action

    def lost_answer(self, move_id, action):
        result = real(self, move_id, action)
        if action == "commit":
            raise WorkerError("timed out", protocol.CODE_UNREACHABLE)
        return result

    monkeypatch.setattr(WorkerClient, "move_action", lost_answer)
    if worker_answers:
        return
    real_status = WorkerClient.move_status

    def status(self, move_id):
        current = real_status(self, move_id)
        if current["state"] == protocol.MOVE_COMMITTED:
            raise WorkerError("gone", protocol.CODE_UNREACHABLE)
        return current

    monkeypatch.setattr(WorkerClient, "move_status", status)


def test_lost_commit_answer_is_settled_with_the_worker(
    libs, worker, two_devices, monkeypatch
):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    _commit_answer_lost(monkeypatch, worker_answers=True)
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "moved", outcome
    row = get_game(game_id)
    assert row is not None and row["exe_path"] == str(two / "Game" / "Game.exe")
    _wait_gone(one / "Game")
    assert gf.list_jobs("move") == [] and gf.list_renames() == []


def test_next_start_removes_the_copy_of_a_lost_commit(
    libs, worker, two_devices, monkeypatch
):
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    monkeypatch.setattr(remote_moves, "LOST_WORKER_SECONDS", 0.05)
    _commit_answer_lost(monkeypatch, worker_answers=False)
    outcome = _move(game_id, two, _ctx(libs))
    assert outcome.status == "failed" and "stopped answering" in outcome.reason
    # The commit happened: both folders are there, the library names the old.
    assert (two / "Game" / "Game.exe").is_file()
    assert [r.copy for r in gf.list_renames()] == [True]

    _ = gf.finish_interrupted_renames()
    _wait_gone(two / "Game")
    assert (one / "Game" / "Game.exe").is_file()
    row = get_game(game_id)
    assert row is not None and row["exe_path"] == str(one / "Game" / "Game.exe")
    assert gf.list_renames() == []


def test_next_start_finishes_a_copy_the_library_took(libs, two_devices):
    one, two = libs
    game_id = _game(one / "Game")
    _game_folder(two / "Game")
    _ = gf.add_rename(game_id, str(one / "Game"), str(two / "Game"), copy=True)
    _ = core.database.repoint_game_paths(game_id, str(one / "Game"), str(two / "Game"))
    _ = gf.finish_interrupted_renames()
    _wait_gone(one / "Game")
    assert (two / "Game" / "Game.exe").is_file()
    assert gf.list_renames() == []


def test_next_start_removes_a_copy_the_library_never_took(libs, two_devices):
    one, two = libs
    game_id = _game(one / "Game")
    (one / "Game" / ".DS_Store").write_text("junk")  # Not in the copy.
    _game_folder(two / "Game")
    _ = gf.add_rename(game_id, str(one / "Game"), str(two / "Game"), copy=True)
    _ = gf.finish_interrupted_renames()
    _wait_gone(two / "Game")
    assert (one / "Game" / "Game.exe").is_file()


@pytest.mark.parametrize("taken", [True, False])
def test_next_start_settles_the_copy_of_another_version(libs, two_devices, taken):
    """Its folder holds none of the files of the version the game starts with."""
    one, two = libs
    game_id = _game(one / "Game-2.0")
    old, copy = one / "Game-1.0", two / "Game-1.0"
    _game_folder(old)
    _game_folder(copy)
    _ = core.database.add_game_launch_target(
        game_id,
        "v1.0",
        str((copy if taken else old) / "Game.exe"),
        version="1.0",
        install_root=str(copy if taken else old),
        version_kind="kept",
    )
    _ = gf.add_rename(game_id, str(old), str(copy), copy=True)
    _ = gf.finish_interrupted_renames()
    _wait_gone(old if taken else copy)
    assert (copy if taken else old).is_dir() and (one / "Game-2.0").is_dir()
    assert gf.list_renames() == []


def test_next_start_keeps_folders_that_differ(libs, two_devices):
    one, two = libs
    game_id = _game(one / "Game")
    (two / "Game").mkdir()
    (two / "Game" / "other.txt").write_text("not a copy")
    _ = gf.add_rename(game_id, str(one / "Game"), str(two / "Game"), copy=True)
    _ = gf.finish_interrupted_renames()
    assert (two / "Game" / "other.txt").is_file()
    assert (one / "Game" / "Game.exe").is_file()
    assert gf.list_renames() == []


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_a_library_behind_a_link_moves_on_the_worker(
    tmp_path, libs, worker, two_devices, monkeypatch
):
    """The app knows the folders by links, the worker answers with real paths."""
    one, two = libs
    here = tmp_path / "here"
    here.mkdir()
    for folder in libs:
        (here / folder.name).symlink_to(folder)
    names = [str(here / "one"), str(here / "two")]
    _configure(_url(worker), names)
    monkeypatch.setattr(
        gf, "copy_tree_parallel", lambda *_a, **_k: pytest.fail("copied here")
    )
    _game_folder(one / "Game")
    game_id = add_game(
        title="Game", exe_path=str(here / "one" / "Game" / "Game.exe"), developer="D"
    )
    ctx = gf.FilesContext(library_folders=names, downloads_folder="", pattern="{title}")
    assert _move(game_id, here / "two", ctx).status == "moved"
    row = get_game(game_id)
    assert row is not None
    assert row["exe_path"] == str(here / "two" / "Game" / "Game.exe")
    assert (two / "Game" / "Game.exe").is_file()


def test_folders_that_refuse_a_rename_are_copied(libs, jobs, monkeypatch):
    """Two bind mounts of one filesystem have one device number and still
    refuse rename()."""
    one, two = libs
    _game_folder(one / "Game")
    real = os.rename

    def across(source, target, **kwargs):
        if str(source).startswith(str(one)) and str(target).startswith(str(two)):
            raise OSError(18, "Invalid cross-device link")
        return real(source, target, **kwargs)

    monkeypatch.setattr(os, "rename", across)
    moves = Moves(jobs.config, jobs)
    status = moves.start({"source": str(one / "Game"), "target": str(two)})
    assert status["mode"] == "copy"
    _ = _wait_state(moves, status["id"], {protocol.MOVE_READY})
    assert [p.name for p in one.iterdir()] == ["Game"]


@pytest.mark.parametrize("code", [protocol.CODE_UNREACHABLE, protocol.CODE_NOT_FOUND])
def test_a_cancel_the_worker_missed_leaves_no_copy(
    libs, worker, two_devices, monkeypatch, code
):
    """The worker is away, or restarted and forgot the move, when it is cancelled."""
    one, two = libs
    _copying(monkeypatch)
    _configure(_url(worker), [str(one), str(two)])
    game_id = _game(one / "Game")
    cancel = threading.Event()
    discard = WorkerClient.discard_move
    away = [code == protocol.CODE_UNREACHABLE]

    def fails(self, move_id, *_args):
        worker.jobs.claims.release(move_id)
        worker.moves._moves.pop(move_id, None)
        cancel.set()
        raise WorkerError("x", code)

    def discarded(self, temp):
        if away[0]:
            raise WorkerError("away", code)
        discard(self, temp)

    monkeypatch.setattr(WorkerClient, "move_status", fails)
    monkeypatch.setattr(WorkerClient, "move_action", fails)
    monkeypatch.setattr(WorkerClient, "discard_move", discarded)
    assert _move(game_id, two, _ctx(libs), cancel=cancel).status != "moved"
    if away[0]:
        # Its record is kept, so the next start has the copy removed.
        (record,) = gf.list_jobs("move")
        away[0] = False
        assert remote_moves.discard_on_worker(record) is True
    else:
        assert gf.list_jobs("move") == []
    deadline = time.monotonic() + 10
    while [p.name for p in two.iterdir() if p.name.startswith(".wlib-move")]:
        assert time.monotonic() < deadline
        time.sleep(0.02)

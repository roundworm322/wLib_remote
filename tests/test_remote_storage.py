# SPDX-License-Identifier: GPL-3.0-or-later
"""The Storage page measures the worker's folders on the worker."""

import threading

import pytest

import core.database as database
import core.storage_usage as storage_usage
from core.remote import client as remote_client
from core.remote import storage as remote_storage
from core.remote.protocol import WorkerError
from core.storage_usage import Measure, MeasureBudget
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "t" * 40


@pytest.fixture(autouse=True)
def db():
    database.init_db()
    remote_storage.reset()
    yield
    remote_storage.reset()


@pytest.fixture
def lib(tmp_path):
    folder = tmp_path / "lib"
    (folder / "Game").mkdir(parents=True)
    (folder / "Game" / "a.bin").write_bytes(b"a" * 10000)
    (folder / "Game" / "b.bin").write_bytes(b"b" * 3000)
    return folder


@pytest.fixture
def worker(lib):
    jobs = JobManager(WorkerConfig(folders=[str(lib)], inbox=[]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _configure(url, served):
    database.update_settings(
        {
            remote_client.SETTING_ENABLED: "true",
            remote_client.SETTING_URL: url,
            remote_client.SETTING_TOKEN: TOKEN,
        }
    )
    remote_client.remember_folders({"served_folders": served, "inbox": []})


def _url(server):
    host, port = server.server_address[:2]
    return f"http://{host}:{port}"


def test_worker_measures_a_folder_it_serves(lib, worker):
    host, port = worker.server_address[:2]
    client = remote_client.WorkerClient(f"http://{host}:{port}", TOKEN, timeout=5)
    here = storage_usage.measure(str(lib / "Game"))
    there = client.measure(str(lib / "Game"))
    assert there == {"bytes": here.bytes, "files": 2, "skipped": here.skipped}


def test_worker_refuses_folders_it_does_not_serve(tmp_path, lib, worker):
    host, port = worker.server_address[:2]
    client = remote_client.WorkerClient(f"http://{host}:{port}", TOKEN, timeout=5)
    with pytest.raises(WorkerError) as caught:
        client.measure(str(tmp_path))
    assert caught.value.code == "path_refused"


def test_scan_units_in_served_folders_go_to_the_worker(
    tmp_path, lib, worker, monkeypatch
):
    _configure(_url(worker), [str(lib)])
    asked: list[str] = []
    real = remote_client.WorkerClient.measure

    def spy(self, path):
        asked.append(path)
        return real(self, path)

    monkeypatch.setattr(remote_client.WorkerClient, "measure", spy)
    progress: list[tuple[int, int]] = []
    budget = MeasureBudget(on_progress=lambda f, b: progress.append((f, b)))
    monkeypatch.setattr(
        storage_usage, "remote_measure", remote_storage.measure_on_worker
    )

    result = storage_usage._measure_unit(str(lib / "Game"), budget)
    assert asked == [str(lib / "Game")]
    assert result == storage_usage.measure(str(lib / "Game"))
    assert progress == [(result.files, result.bytes)]

    elsewhere = tmp_path / "saves"
    elsewhere.mkdir()
    (elsewhere / "s").write_bytes(b"s" * 100)
    _ = storage_usage._measure_unit(str(elsewhere), MeasureBudget())
    assert asked == [str(lib / "Game")]


def test_unreachable_worker_measures_here_and_is_left_alone(lib, monkeypatch):
    _configure("http://127.0.0.1:9", [str(lib)])
    hellos: list[int] = []
    real = remote_client.hello

    def counting(client):
        hellos.append(1)
        return real(client)

    monkeypatch.setattr(remote_client, "hello", counting)
    monkeypatch.setattr(
        storage_usage, "remote_measure", remote_storage.measure_on_worker
    )
    for _ in range(3):
        result = storage_usage._measure_unit(str(lib / "Game"), MeasureBudget())
        assert result == storage_usage.measure(str(lib / "Game"))
    assert len(hellos) == 1


def test_no_worker_set_up_measures_here(lib, monkeypatch):
    monkeypatch.setattr(
        storage_usage, "remote_measure", remote_storage.measure_on_worker
    )
    assert remote_storage.measure_on_worker(str(lib / "Game")) is None
    assert storage_usage._measure_unit(
        str(lib / "Game"), MeasureBudget()
    ) == storage_usage.measure(str(lib / "Game"))


def test_cancelled_scan_stops_after_a_worker_measure(monkeypatch):
    monkeypatch.setattr(storage_usage, "remote_measure", lambda _p: Measure(1, 1, 0))
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(storage_usage.ScanCancelled):
        storage_usage._measure_unit("/x", MeasureBudget(cancel=cancel))

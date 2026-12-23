# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings bridge for the remote worker."""

import json
import threading

import pytest

from core import database
from core.api_mixins.remote_worker import RemoteWorkerMixin
from core.remote import connection as remote_connection
from core.remote import settings as remote_settings
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "k" * 40


class _Bridge(RemoteWorkerMixin):
    def __init__(self) -> None:  # ApiBase needs nothing for these methods
        pass


@pytest.fixture
def bridge():
    database.init_db()
    return _Bridge()


def test_settings_start_off_and_never_return_the_token(bridge):
    assert bridge.get_remote_worker() == {
        "success": True,
        "enabled": False,
        "downloads": True,
        "background_local": False,
        "url": "",
        "token_set": False,
        "cert_sha256": "",
    }
    saved = bridge.save_remote_worker(
        {"url": " http://192.168.1.10:7841/ ", "token": TOKEN}
    )
    assert saved == {
        "success": True,
        "enabled": False,
        "downloads": True,
        "background_local": False,
        "url": "http://192.168.1.10:7841",
        "token_set": True,
        "cert_sha256": "",
    }
    assert TOKEN not in repr(saved)
    assert database.get_setting(remote_settings.SETTING_TOKEN) == TOKEN


def test_enabling_needs_address_and_token(bridge):
    result = bridge.save_remote_worker({"enabled": True})
    assert result["success"] is False
    assert "address and token" in str(result["error"])
    _ = bridge.save_remote_worker({"url": "http://nas:7841", "token": TOKEN})
    assert bridge.save_remote_worker({"enabled": True})["enabled"] is True
    assert remote_settings.configured_client() is not None
    cleared = bridge.save_remote_worker({"clear_token": True})
    assert cleared["token_set"] is False
    assert remote_settings.configured_client() is None


def test_bad_values_are_refused(bridge):
    assert bridge.save_remote_worker("x")["success"] is False
    assert bridge.save_remote_worker({"url": "ftp://nas"})["success"] is False
    malformed = {"url": "https://[fd00::1:7841", "token": TOKEN}
    assert "not valid" in str(bridge.save_remote_worker(malformed)["error"])
    assert "not valid" in str(bridge.test_remote_worker(malformed)["error"])
    assert bridge.save_remote_worker({"url": 5})["success"] is False
    assert bridge.save_remote_worker({"token": ["a"]})["success"] is False
    # A blank token leaves the saved one alone.
    _ = bridge.save_remote_worker({"token": TOKEN})
    assert bridge.save_remote_worker({"token": "  "})["token_set"] is True


def test_connection_test_reports_served_library_folders(bridge, tmp_path):
    served = tmp_path / "warm"
    local = tmp_path / "local"
    served.mkdir()
    local.mkdir()
    database.update_settings(
        {
            "library_folders": json.dumps([str(served), str(local)]),
            "library_folder": str(served),
        }
    )
    jobs = JobManager(WorkerConfig(folders=[str(served)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host, port = server.server_address[:2]
        url = f"http://{host}:{port}"
        result = bridge.test_remote_worker({"url": url, "token": TOKEN})
        assert result["success"] is True, result
        assert result["served_folders"] == [str(served)]
        assert str(served) in result["library_folders_served"]
        assert str(local) in result["library_folders_local"]
        assert result["unwritable_folders"] == []

        wrong = bridge.test_remote_worker({"url": url, "token": "x" * 40})
        assert wrong["success"] is False
        assert wrong["error_code"] == "unauthorized"
    finally:
        server.shutdown()
        server.server_close()


def test_connection_test_names_folders_the_worker_cannot_write(
    bridge, tmp_path, monkeypatch
):
    served = tmp_path / "lib"
    served.mkdir()
    database.update_settings(
        {"library_folders": json.dumps([str(served)]), "library_folder": str(served)}
    )
    from worker import common

    monkeypatch.setattr(common, "write_problem", lambda _folder: "Permission denied")
    jobs = JobManager(WorkerConfig(folders=[str(served)]))
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host, port = server.server_address[:2]
        result = bridge.test_remote_worker(
            {"url": f"http://{host}:{port}", "token": TOKEN}
        )
        assert result["success"] is True, result
        assert result["unwritable_folders"] == [
            {"folder": str(served), "here": str(served), "reason": "Permission denied"}
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_connection_test_without_settings(bridge):
    result = bridge.test_remote_worker({})
    assert result["success"] is False


def test_saved_token_goes_only_to_the_saved_address(bridge, monkeypatch):
    sent: list[tuple[str, str]] = []

    class Recorder:
        shares = ()

        def __init__(
            self, url: str, token: str, timeout: float = 0, cert_sha256: str = ""
        ) -> None:
            del timeout, cert_sha256
            if token != "-":  # Saving checks the address with a placeholder.
                sent.append((url, token))

        def hello(self) -> dict[str, object]:
            return {"served_folders": []}

    monkeypatch.setattr(remote_connection, "WorkerClient", Recorder)
    _ = bridge.save_remote_worker({"url": "http://nas.lan:7841", "token": TOKEN})
    assert bridge.test_remote_worker({})["success"] is True
    assert bridge.test_remote_worker({"url": "http://nas.lan:7841"})["success"] is True
    typo = bridge.test_remote_worker({"url": "http://nas.lna:7841"})
    assert typo["success"] is False
    assert sent == [("http://nas.lan:7841", TOKEN)] * 2


def test_another_worker_address_forgets_the_old_folders(bridge):
    _ = bridge.save_remote_worker({"url": "http://nas:7841", "token": TOKEN})
    remote_settings.remember_folders({"served_folders": ["/mnt/games"], "inbox": []})
    _ = bridge.save_remote_worker({"url": "http://nas:7841/"})  # the same one
    assert remote_settings.known_folders() == (["/mnt/games"], ["/mnt/games"])
    _ = bridge.save_remote_worker({"url": "http://other-nas:7841"})
    assert remote_settings.known_folders() is None


def test_background_for_installs_on_this_device_is_a_choice(bridge):
    # Offered for an install here only when turned on; needs no worker.
    assert bridge.get_remote_worker()["background_local"] is False
    assert bridge.save_remote_worker({"background_local": True})["background_local"]
    assert bridge.get_remote_worker()["background_local"] is True
    assert (
        bridge.save_remote_worker({"background_local": False})["background_local"]
        is False
    )

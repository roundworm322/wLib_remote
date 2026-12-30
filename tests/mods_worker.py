# SPDX-License-Identifier: GPL-3.0-or-later
"""A real remote worker for the mod tests, serving one library folder."""

import json
import threading
from contextlib import contextmanager

from core.database import update_settings
from core.file_worker import set_file_worker
from core.mod_operations import mod_operations
from core.remote import settings as remote_settings
from core.remote.api import RemoteApi
from core.remote.file_worker import RemoteFileWorker
from core.remote.mods import WorkerModOperations
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "m" * 40


def app_env(local_env, tmp_path, monkeypatch):
    """The `env` fixture of one of wLib's own test files, with the bridge that
    the app starts: that one uses the worker, core.api.Api does not."""
    make = local_env.__wrapped__
    if "Api" in make.__globals__:
        monkeypatch.setitem(make.__globals__, "Api", RemoteApi)
    set_file_worker(RemoteFileWorker())
    return make(tmp_path, monkeypatch)


@contextmanager
def serving(folders, inbox=(), monkeypatch=None):
    """Start a worker and set this device up to use it. Yields its JobManager
    with `ops`, the names of the mod operations the app asked for."""
    assert isinstance(mod_operations(), WorkerModOperations)
    config = WorkerConfig(
        folders=[str(f) for f in folders], inbox=[str(f) for f in inbox]
    )
    jobs = JobManager(config)
    jobs.ops = []
    start = jobs.mods.start

    def counted(body):
        jobs.ops.append(body["op"])
        return start(body)

    jobs.mods.start = counted
    server = WorkerServer(("127.0.0.1", 0), token=TOKEN, jobs=jobs)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    remote_settings.forget_hello()
    update_settings(
        {
            remote_settings.SETTING_ENABLED: "true",
            remote_settings.SETTING_URL: f"http://127.0.0.1:{server.server_address[1]}",
            remote_settings.SETTING_TOKEN: TOKEN,
            remote_settings.SETTING_FOLDERS: json.dumps(
                {"served": config.folders, "inbox": config.inbox}
            ),
        }
    )
    jobs.server = server
    try:
        yield jobs
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        remote_settings.forget_hello()

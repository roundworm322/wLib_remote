# SPDX-License-Identifier: GPL-3.0-or-later
"""A real remote worker for the mod tests, serving one library folder."""

import json
import threading
from contextlib import contextmanager

from core.database import update_settings
from core.remote import settings as remote_settings
from core.remote import mods as remote_mods
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.server import WorkerServer

TOKEN = "m" * 40


@contextmanager
def serving(folders, inbox=(), monkeypatch=None):
    """Start a worker and set this device up to use it. Yields its JobManager
    with `ops`, the names of the mod operations the app asked for."""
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
    remote_mods._forget_identity()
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
    remote_settings.forget_set_up()
    jobs.server = server
    try:
        yield jobs
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        remote_mods._forget_identity()
        remote_settings.forget_set_up()

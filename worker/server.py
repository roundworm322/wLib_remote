# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker's HTTP API: JSON in and out, a bearer token on every request.

    GET  /v1/hello                -> identity, served folders, archive tools
    POST /v1/jobs/place           -> {"id", ...status}; place_files() runs
    GET  /v1/jobs/<id>            -> status: state, stage, done, total, result/error
    POST /v1/jobs/<id>/cancel     -> status
    POST /v1/jobs/<id>/undo       -> {"kept_new"}; undo_placement()
    POST /v1/jobs/<id>/finish     -> status; finish_install() runs

Request bodies are never logged: they carry archive passwords.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast, override

from core.remote import protocol
from worker.jobs import JobError, JobManager

_log = logging.getLogger("wlib.worker")

EXPIRE_EVERY_SECONDS = 10.0


class WorkerServer(ThreadingHTTPServer):
    daemon_threads: bool = True

    def __init__(
        self, address: tuple[str, int], *, token: str, jobs: JobManager
    ) -> None:
        if not token:
            raise ValueError("The worker needs a token.")
        self.token: bytes = token.encode("utf-8")
        self.jobs: JobManager = jobs
        self._stop_expiry: threading.Event = threading.Event()
        super().__init__(address, _Handler)
        threading.Thread(
            target=self._expire_loop, name="expire-jobs", daemon=True
        ).start()

    def _expire_loop(self) -> None:
        while not self._stop_expiry.wait(EXPIRE_EVERY_SECONDS):
            try:
                self.jobs.expire()
            except Exception:
                _log.exception("Expiring jobs failed")

    @override
    def server_close(self) -> None:
        self._stop_expiry.set()
        super().server_close()


class _Handler(BaseHTTPRequestHandler):
    server_version: str = "wlib-worker"
    sys_version: str = ""
    protocol_version: str = "HTTP/1.1"

    @property
    def _server(self) -> WorkerServer:
        return cast(WorkerServer, self.server)

    @override
    def log_message(self, format: str, *args: object) -> None:
        # Method and path only (the default also logs nothing from the body).
        _log.info("%s %s", self.address_string(), format % args)

    def _send(self, status: int, payload: dict[str, object]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        _ = self.wfile.write(data)

    def _fail(self, status: int, message: str, code: str) -> None:
        self._send(status, {"error": message, "error_code": code})

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization") or ""
        scheme, _, given = header.partition(" ")
        ok = scheme.lower() == "bearer" and hmac.compare_digest(
            given.strip().encode("utf-8"), self._server.token
        )
        if not ok:
            self._fail(401, "A valid worker token is required.", "unauthorized")
        return ok

    def _body(self) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > protocol.MAX_BODY_BYTES:
            self._fail(413, "The request body is too large.", protocol.CODE_BAD_REQUEST)
            self.close_connection = True  # pyright: ignore[reportUnannotatedClassAttribute]
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = cast(object, json.loads(raw or b"{}"))
        except (ValueError, UnicodeDecodeError):
            self._fail(400, "The request body is not JSON.", protocol.CODE_BAD_REQUEST)
            return None
        if not isinstance(body, dict):
            self._fail(
                400, "The request body must be an object.", protocol.CODE_BAD_REQUEST
            )
            return None
        return cast(dict[str, object], body)

    def do_GET(self) -> None:
        if not self._authorized():
            return
        parts = [part for part in self.path.split("?")[0].split("/") if part]
        jobs = self._server.jobs
        try:
            if parts == ["v1", "hello"]:
                self._send(200, jobs.hello())
            elif len(parts) == 3 and parts[:2] == ["v1", "jobs"]:
                self._send(200, jobs.status(parts[2]))
            else:
                self._fail(404, "Not found.", protocol.CODE_NOT_FOUND)
        except JobError as exc:
            self._fail(exc.status, str(exc), exc.code)

    def do_POST(self) -> None:
        if not self._authorized():
            return
        body = self._body()
        if body is None:
            return
        parts = [part for part in self.path.split("?")[0].split("/") if part]
        jobs = self._server.jobs
        try:
            if parts == ["v1", "jobs", "place"]:
                job = jobs.start_place(body)
                self._send(202, jobs.status(job.id))
            elif len(parts) == 4 and parts[:2] == ["v1", "jobs"]:
                job_id, action = parts[2], parts[3]
                if action == "cancel":
                    self._send(200, jobs.cancel(job_id))
                elif action == "undo":
                    self._send(200, jobs.undo(job_id, body))
                elif action == "finish":
                    job = jobs.start_finish(job_id, body)
                    self._send(202, jobs.status(job.id))
                else:
                    self._fail(404, "Not found.", protocol.CODE_NOT_FOUND)
            else:
                self._fail(404, "Not found.", protocol.CODE_NOT_FOUND)
        except JobError as exc:
            self._fail(exc.status, str(exc), exc.code)
        except Exception as exc:
            _log.exception("Request %s failed", self.path)
            self._fail(500, str(exc), protocol.CODE_INTERNAL)

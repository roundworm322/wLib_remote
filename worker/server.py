# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker's HTTP API: JSON in and out, a bearer token on every request.

    GET  /v1/hello                -> identity, served folders, archive tools
    POST /v1/jobs/place           -> {"id", ...status}; place_files() runs
    GET  /v1/jobs/<id>            -> status: state, stage, done, total, result/error
    POST /v1/jobs/<id>/cancel     -> status
    POST /v1/jobs/<id>/undo       -> {"kept_new"}; undo_placement()
    POST /v1/jobs/<id>/finish     -> status; finish_install() runs
    POST /v1/trash                -> {"accepted"}; deletes one .wlib-trash-<ns>
    POST /v1/locate               -> {"folder"}: the library folder holding a marker
    POST /v1/measure              -> {"bytes", "files", "skipped"} of one folder
    POST /v1/measure/cancel       -> {"cancelled"}; stops a measure by its "id"
    POST /v1/moves                -> status; copies (or checks) a game folder move
    GET  /v1/moves/<id>           -> status: state, done, total, temp, final, error
    POST /v1/moves/<id>/<action>  -> status; commit, revert, cancel
    POST /v1/moves/discard        -> {"accepted"}; removes a move's copy by name
    GET  /v1/installed            -> where the games in the library folders are
    POST /v1/installed            -> {"added"}; an app names games it installed
    GET  /v1/inbox                -> archives in the inbox folders
    POST /v1/inbox/inspect        -> what the install dialog reads from one
    GET  /v1/downloads            -> every download the worker has, from any device
    POST /v1/downloads            -> status; takes over a file-host link or a torrent
    POST /v1/downloads/<id>/<action> -> status; pause, resume, remove, and for
                                     torrents seed {"seed": bool}, stop_seeding
    POST /v1/mods                 -> status; runs one mod operation in a game folder
    GET  /v1/mods/<id>            -> status: state, done, total, result/error
    POST /v1/mods/<id>/cancel     -> status

Request bodies are never logged: they carry archive passwords, file-host
addresses, file-host sessions and torrents with the user's passkey.
"""

from __future__ import annotations

import hmac
import json
import logging
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar, cast, final, override

from core.remote import protocol
from worker import inbox, storage
from worker.downloads import Downloads
from worker.installed import Installed
from worker.common import JobError
from worker.jobs import JobManager
from worker.moves import Moves

_log = logging.getLogger("wlib.worker")

EXPIRE_EVERY_SECONDS = 2.0
# Connections served at once; more are closed at once. Every app polls with
# one request at a time per job, so this is far above normal use.
MAX_CONNECTIONS = 64
# A client that sends nothing for this long is dropped (before the token is
# even read), so idle connections cannot pile up.
IDLE_TIMEOUT_SECONDS = 30.0
# The TLS handshake, then each request's line, headers and body, must arrive
# within this, however slowly the bytes trickle in: a client cannot hold a
# connection slot by sending a byte now and then.
REQUEST_READ_SECONDS = 60.0


class WorkerServer(ThreadingHTTPServer):
    daemon_threads: bool = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        token: str,
        jobs: JobManager,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        if not token:
            raise ValueError("The worker needs a token.")
        self.token: bytes = token.encode("utf-8")
        self.jobs: JobManager = jobs
        self.downloads: Downloads = jobs.downloads
        self.installed: Installed = Installed(jobs.config)
        self.moves: Moves = Moves(jobs.config, jobs)
        self.measures: storage.Measures = storage.Measures(jobs.config)
        self._stop_expiry: threading.Event = threading.Event()
        self._slots: threading.BoundedSemaphore = threading.BoundedSemaphore(
            MAX_CONNECTIONS
        )
        super().__init__(address, _Handler)
        self.tls: bool = tls is not None
        if tls is not None:
            # The handshake runs in the connection's own thread (see
            # _Handler.setup), so a slow client cannot hold up accept().
            self.socket: socket.socket = tls.wrap_socket(
                self.socket, server_side=True, do_handshake_on_connect=False
            )
        threading.Thread(
            target=self._expire_loop, name="expire-jobs", daemon=True
        ).start()

    def _expire_loop(self) -> None:
        while not self._stop_expiry.wait(EXPIRE_EVERY_SECONDS):
            try:
                self.jobs.expire()
                self.moves.expire()
                self.downloads.tick()
            except Exception:
                _log.exception("Expiring jobs failed")

    @override
    def process_request(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: object,
    ) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    @override
    def process_request_thread(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: object,
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    @override
    def handle_error(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int] | str,
    ) -> None:
        # A failed TLS handshake or a dropped connection (a scanner, a
        # client that does not trust the certificate) is not a worker error.
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, ssl.SSLError | ConnectionError | TimeoutError):
            _log.debug("Connection from %s dropped: %s", client_address, exc)
            return
        _log.exception("Request from %s failed", client_address)

    @override
    def server_close(self) -> None:
        self._stop_expiry.set()
        super().server_close()


@final
class _Handler(BaseHTTPRequestHandler):
    server_version: str = "wlib-worker"
    sys_version: str = ""
    protocol_version: str = "HTTP/1.1"
    timeout: ClassVar[float | None] = IDLE_TIMEOUT_SECONDS

    @property
    def _server(self) -> WorkerServer:
        return cast(WorkerServer, self.server)

    _deadline: threading.Timer | None = None

    def _arm(self) -> None:
        self._disarm()
        self._deadline = threading.Timer(REQUEST_READ_SECONDS, self._drop)
        self._deadline.daemon = True
        self._deadline.start()

    def _disarm(self) -> None:
        if self._deadline is not None:
            self._deadline.cancel()
            self._deadline = None

    def _drop(self) -> None:
        try:
            cast(socket.socket, self.request).shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    @override
    def setup(self) -> None:
        connection = cast(object, self.request)
        if isinstance(connection, ssl.SSLSocket):
            connection.settimeout(self.timeout)
            self._arm()
            connection.do_handshake()
            self._disarm()
        super().setup()

    @override
    def handle_one_request(self) -> None:
        self._arm()
        try:
            super().handle_one_request()
        finally:
            self._disarm()

    @override
    def finish(self) -> None:
        self._disarm()
        super().finish()

    @override
    def log_message(self, format: str, *args: object) -> None:
        # Method and path only (the default also logs nothing from the body).
        # The apps read the download list every second: not worth a line.
        polling = self.command == "GET" and self.path == "/v1/downloads"
        level = logging.DEBUG if polling else logging.INFO
        _log.log(level, "%s %s", self.address_string(), format % args)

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
            # The body was not read: never parse it as the next request.
            self.close_connection = True
            self._fail(401, "A valid worker token is required.", "unauthorized")
        return ok

    def _body(self, limit: int) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > limit:
            self._fail(413, "The request body is too large.", protocol.CODE_BAD_REQUEST)
            self.close_connection = True
            return None
        raw = self.rfile.read(length) if length else b"{}"
        self._disarm()  # the request is in; handling it may take longer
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
        self._disarm()  # a GET has no body: the request is in
        if not self._authorized():
            return
        parts = [part for part in self.path.split("?")[0].split("/") if part]
        jobs = self._server.jobs
        try:
            if parts == ["v1", "hello"]:
                self._send(200, jobs.hello())
            elif len(parts) == 3 and parts[:2] == ["v1", "jobs"]:
                self._send(200, jobs.status(parts[2]))
            elif parts == ["v1", "installed"]:
                self._send(200, self._server.installed.listing())
            elif parts == ["v1", "inbox"]:
                self._send(200, inbox.list_archives(jobs.config))
            elif parts == ["v1", "downloads"]:
                self._send(200, self._server.downloads.listing())
            elif len(parts) == 3 and parts[:2] == ["v1", "mods"]:
                self._send(200, jobs.mods.status(parts[2]))
            elif len(parts) == 3 and parts[:2] == ["v1", "moves"]:
                self._send(200, self._server.moves.status(parts[2]))
            else:
                self._fail(404, "Not found.", protocol.CODE_NOT_FOUND)
        except JobError as exc:
            self._fail(exc.status, str(exc), exc.code)
        except Exception as exc:
            _log.error("Request %s failed: %s", self.path, type(exc).__name__)
            self._fail(500, "The worker failed; see its log.", protocol.CODE_INTERNAL)

    def _move_action(self, move_id: str, action: str) -> dict[str, object]:
        moves = self._server.moves
        if action == "commit":
            return moves.commit(move_id)
        if action == "revert":
            return moves.revert(move_id)
        if action == "cancel":
            return moves.cancel(move_id)
        raise JobError("Not found.", protocol.CODE_NOT_FOUND, 404)

    def do_POST(self) -> None:
        if not self._authorized():
            return
        parts = [part for part in self.path.split("?")[0].split("/") if part]
        body = self._body(
            protocol.MAX_TORRENT_BODY_BYTES
            if parts == ["v1", "downloads"]
            else protocol.MAX_BODY_BYTES
        )
        if body is None:
            return
        jobs = self._server.jobs
        downloads = self._server.downloads
        try:
            if parts == ["v1", "inbox", "inspect"]:
                self._send(200, inbox.inspect(jobs.config, downloads, body))
            elif parts == ["v1", "locate"]:
                self._send(200, jobs.locate(body))
            elif parts == ["v1", "installed"]:
                self._send(200, self._server.installed.add(body))
            elif parts == ["v1", "downloads"]:
                self._send(202, downloads.submit(body))
            elif len(parts) == 4 and parts[:2] == ["v1", "downloads"]:
                self._send(200, downloads.act(parts[2], parts[3], body))
            elif parts == ["v1", "mods"]:
                self._send(200, jobs.mods.start(body))
            elif len(parts) == 4 and parts[:2] == ["v1", "mods"]:
                if parts[3] != "cancel":
                    raise JobError("Not found.", protocol.CODE_NOT_FOUND, 404)
                self._send(200, jobs.mods.cancel(parts[2]))
            elif parts == ["v1", "trash"]:
                self._send(202, jobs.delete_trash(body))
            elif parts == ["v1", "measure"]:
                self._send(200, self._server.measures.measure(body))
            elif parts == ["v1", "measure", "cancel"]:
                self._send(200, self._server.measures.cancel(body))
            elif parts == ["v1", "moves"]:
                self._send(202, self._server.moves.start(body))
            elif parts == ["v1", "moves", "discard"]:
                self._send(202, self._server.moves.discard(body))
            elif len(parts) == 4 and parts[:2] == ["v1", "moves"]:
                self._send(200, self._move_action(parts[2], parts[3]))
            elif parts == ["v1", "jobs", "place"]:
                job = jobs.start_place(body)
                self._send(202, jobs.status(job.id))
            elif len(parts) == 4 and parts[:2] == ["v1", "jobs"]:
                job_id, action = parts[2], parts[3]
                if action == "cancel":
                    self._send(200, jobs.cancel(job_id))
                elif action == "recording":
                    self._send(200, jobs.recording(job_id))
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
            # No traceback: its frames could quote a file-host address.
            _log.error("Request %s failed: %s", self.path, type(exc).__name__)
            self._fail(500, "The worker failed; see its log.", protocol.CODE_INTERNAL)

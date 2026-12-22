# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker's HTTP API: JSON in and out, a bearer token on every request.

ROUTES at the end of this file lists every endpoint and the method of
JobManager, Downloads, Moves... that answers it; docs/remote-worker.md
describes what each one does.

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
from collections.abc import Callable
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
# With a valid token a body gets more time: a large .torrent over a slow uplink.
SLOWEST_BODY_BYTES = 32 * 1024

# Escaped in the log: a request line can hold terminal commands.
_CONTROL_CHARACTERS = {n: f"\\x{n:02x}" for n in (*range(32), *range(127, 160))}


class WorkerServer(ThreadingHTTPServer):
    daemon_threads: bool = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        token: str | Callable[[], str],
        jobs: JobManager,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        """`token`: the token, or a function that returns the current one
        ("" refuses every request; worker/pairing.TokenFile)."""
        if not token:
            raise ValueError("The worker needs a token.")
        if isinstance(token, str):
            fixed = token
            self.token: Callable[[], str] = lambda: fixed
        else:
            self.token = token
        self.jobs: JobManager = jobs
        self.downloads: Downloads = jobs.downloads
        self.installed: Installed = Installed(jobs.config)
        self.moves: Moves = Moves(jobs.config, jobs)
        self.measures: storage.Measures = storage.Measures(jobs.config)
        self._stop_expiry: threading.Event = threading.Event()
        self._slots: threading.BoundedSemaphore = threading.BoundedSemaphore(
            MAX_CONNECTIONS
        )
        if ":" in address[0]:
            self.address_family: int = socket.AF_INET6
        super().__init__(address, _Handler)
        if tls is not None:
            # The handshake runs in the connection's own thread (see
            # _Handler.setup), so a slow client cannot hold up accept().
            self.socket: socket.socket = tls.wrap_socket(
                self.socket, server_side=True, do_handshake_on_connect=False
            )

    @override
    def serve_forever(self, poll_interval: float = 0.5) -> None:
        # Not before: main() takes up the saved installs first.
        threading.Thread(
            target=self._expire_loop, name="expire-jobs", daemon=True
        ).start()
        super().serve_forever(poll_interval)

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
    # For the log when a connection ends before its first request.
    command: str = ""
    path: str = ""

    @property
    def _server(self) -> WorkerServer:
        return cast(WorkerServer, self.server)

    _deadline: threading.Timer | None = None

    def _arm(self, more: float = 0.0) -> None:
        self._disarm()
        self._deadline = threading.Timer(REQUEST_READ_SECONDS + more, self._drop)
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
            try:
                connection.do_handshake()
            finally:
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
        # The apps ask how far things are every second: not worth a line.
        level = logging.DEBUG if self.command == "GET" else logging.INFO
        line = (format % args).translate(_CONTROL_CHARACTERS)
        _log.log(level, "%s %s", self.address_string(), line)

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
        expected = self._server.token().encode("utf-8")
        ok = (
            bool(expected)
            and scheme.lower() == "bearer"
            and hmac.compare_digest(given.strip().encode("utf-8"), expected)
        )
        if not ok:
            # The body was not read: never parse it as the next request.
            self.close_connection = True
            self._fail(
                401, "A valid worker token is required.", protocol.CODE_UNAUTHORIZED
            )
        return ok

    def _body(self) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > protocol.MAX_BODY_BYTES:
            self._fail(413, "The request body is too large.", protocol.CODE_BAD_REQUEST)
            self.close_connection = True
            return None
        self._arm(length / SLOWEST_BODY_BYTES)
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
        if self._authorized():
            self._dispatch("GET", {})

    def do_POST(self) -> None:
        if not self._authorized():
            return
        body = self._body()
        if body is not None:
            self._dispatch("POST", body)

    def _dispatch(self, method: str, body: dict[str, object]) -> None:
        found = _route(method, _segments(self.path))
        if found is None:
            self._fail(404, "Not found.", protocol.CODE_NOT_FOUND)
            return
        status, handler, args = found
        try:
            answer = handler(self._server, args, body)
        except JobError as exc:
            self._fail(exc.status, str(exc), exc.code)
        except Exception as exc:
            # No traceback: its frames could quote a file-host address.
            _log.error("Request %s failed: %s", self.path, type(exc).__name__)
            self._fail(500, "The worker failed; see its log.", protocol.CODE_INTERNAL)
        else:
            self._send(status, answer)


def _segments(path: str) -> list[str]:
    return [part for part in path.split("?")[0].split("/") if part]


# Answers a request: (server, the path's "*" segments, the body) -> answer.
Handler = Callable[[WorkerServer, list[str], dict[str, object]], dict[str, object]]

# (method, path, status on success, handler). A "*" segment matches any one
# segment, which the handler gets in order. The first match wins.
ROUTES: tuple[tuple[str, str, int, Handler], ...] = (
    # Identity, served folders, archive tools, what it can download.
    ("GET", "/v1/hello", 200, lambda w, _a, _b: w.jobs.hello()),
    # Which served folder holds an app's marker file (core/remote/shares.py).
    ("POST", "/v1/locate", 200, lambda w, _a, b: w.jobs.locate(b)),
    # Installs: place, then finish or undo (worker/jobs.py).
    (
        "POST",
        "/v1/jobs/place",
        202,
        lambda w, _a, b: w.jobs.status(w.jobs.start_place(b).id),
    ),
    ("GET", "/v1/jobs/*", 200, lambda w, a, _b: w.jobs.status(a[0])),
    ("POST", "/v1/jobs/*/cancel", 200, lambda w, a, _b: w.jobs.cancel(a[0])),
    ("POST", "/v1/jobs/*/recording", 200, lambda w, a, _b: w.jobs.recording(a[0])),
    ("POST", "/v1/jobs/*/undo", 200, lambda w, a, b: w.jobs.undo(a[0], b)),
    (
        "POST",
        "/v1/jobs/*/finish",
        202,
        lambda w, a, b: w.jobs.status(w.jobs.start_finish(a[0], b).id),
    ),
    # Deletes one .wlib-trash-<ns> folder in the background.
    ("POST", "/v1/trash", 202, lambda w, _a, b: w.jobs.delete_trash(b)),
    # Disk use of one folder, for the Storage page (worker/storage.py).
    ("POST", "/v1/measure", 200, lambda w, _a, b: w.measures.measure(b)),
    ("POST", "/v1/measure/cancel", 200, lambda w, _a, b: w.measures.cancel(b)),
    # Game folder moves: copy (or check), then commit (worker/moves.py).
    ("POST", "/v1/moves", 202, lambda w, _a, b: w.moves.start(b)),
    ("POST", "/v1/moves/discard", 202, lambda w, _a, b: w.moves.discard(b)),
    ("GET", "/v1/moves/*", 200, lambda w, a, _b: w.moves.status(a[0])),
    ("POST", "/v1/moves/*/commit", 200, lambda w, a, _b: w.moves.commit(a[0])),
    ("POST", "/v1/moves/*/revert", 200, lambda w, a, _b: w.moves.revert(a[0])),
    ("POST", "/v1/moves/*/cancel", 200, lambda w, a, _b: w.moves.cancel(a[0])),
    # Where each device installed its games (worker/installed.py).
    ("GET", "/v1/installed", 200, lambda w, _a, _b: w.installed.listing()),
    ("POST", "/v1/installed", 200, lambda w, _a, b: w.installed.add(b)),
    # Archives in the inbox folders (worker/inbox.py).
    ("GET", "/v1/inbox", 200, lambda w, _a, _b: inbox.list_archives(w.jobs.config)),
    (
        "POST",
        "/v1/inbox/inspect",
        200,
        lambda w, _a, b: inbox.inspect(w.jobs.config, w.downloads, b),
    ),
    # Downloads the worker owns (worker/downloads.py). The actions are pause,
    # resume, remove, and for torrents seed {"seed": bool} and stop_seeding.
    ("GET", "/v1/downloads", 200, lambda w, _a, _b: w.downloads.listing()),
    ("POST", "/v1/downloads", 202, lambda w, _a, b: w.downloads.submit(b)),
    (
        "POST",
        "/v1/downloads/*/*",
        200,
        lambda w, a, b: w.downloads.act(a[0], a[1], b),
    ),
    # One core/game_mods.py operation in a game folder (worker/mods.py).
    ("POST", "/v1/mods", 200, lambda w, _a, b: w.jobs.mods.start(b)),
    ("GET", "/v1/mods/*", 200, lambda w, a, _b: w.jobs.mods.status(a[0])),
    ("POST", "/v1/mods/*/cancel", 200, lambda w, a, _b: w.jobs.mods.cancel(a[0])),
)


def _route(method: str, parts: list[str]) -> tuple[int, Handler, list[str]] | None:
    for wanted_method, path, status, handler in ROUTES:
        pattern = _segments(path)
        if wanted_method != method or len(pattern) != len(parts):
            continue
        if all(want in ("*", part) for want, part in zip(pattern, parts, strict=True)):
            args = [
                part for want, part in zip(pattern, parts, strict=True) if want == "*"
            ]
            return status, handler, args
    return None

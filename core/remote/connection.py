# SPDX-License-Identifier: GPL-3.0-or-later
"""The connection to a remote worker: JSON over http(s) with the token.

WorkerClient sends each request with the bearer token, checks the worker's
certificate against the pinned fingerprint (or, with none, the system's CAs),
never follows a redirect, and translates paths between this device's names
for the shared folders and the worker's (shares.py).
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from typing import cast, override

from core.remote import protocol, shares
from core.remote.protocol import WorkerError

REQUEST_TIMEOUT_SECONDS = 30.0


class _CertificateMismatch(OSError):
    def __init__(self, presented: str) -> None:
        super().__init__(f"the certificate's fingerprint is {presented}")


class _PinnedConnection(http.client.HTTPSConnection):
    pin: str = ""

    @override
    def connect(self) -> None:
        super().connect()
        sock = cast(ssl.SSLSocket, self.sock)
        presented = protocol.fingerprint(sock.getpeercert(binary_form=True) or b"")
        if not hmac.compare_digest(presented, self.pin):
            sock.close()
            raise _CertificateMismatch(presented)


def _unverified_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # The pinned fingerprint replaces the CA and host name checks.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class _PinnedHandler(urllib.request.HTTPSHandler):
    def __init__(self, pin: str) -> None:
        super().__init__(context=_unverified_context())
        self._pin: str = pin
        self._tls: ssl.SSLContext = _unverified_context()

    @override
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        pin = self._pin

        def connection(host: str, **kwargs: object) -> _PinnedConnection:
            conn = _PinnedConnection(host, **kwargs)  # pyright: ignore[reportArgumentType]
            conn.pin = pin
            return conn

        return self.do_open(connection, req, context=self._tls)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    # A redirect would carry the token to another address.
    @override
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def _opener(pin: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [
        # No proxies: the worker is on the LAN or the VPN.
        urllib.request.ProxyHandler({}),
        _NoRedirects(),
    ]
    if pin:
        handlers.append(_PinnedHandler(pin))
    return urllib.request.build_opener(*handlers)


def presented_fingerprint(url: str, timeout: float = 10.0) -> str:
    """The fingerprint of the certificate an https address presents, unchecked;
    "" when it cannot be read. Only for showing to the user to compare."""
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    try:
        with socket.create_connection(
            (parsed.hostname, parsed.port or 443), timeout=timeout
        ) as raw:
            with _unverified_context().wrap_socket(
                raw, server_hostname=parsed.hostname
            ) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ValueError):
        return ""
    return protocol.fingerprint(der) if der else ""


class WorkerClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        cert_sha256: str = "",
    ) -> None:
        invalid = f"The worker address is not valid: {url!r}."
        try:
            parsed = urllib.parse.urlsplit(url.strip())
        except ValueError as exc:  # Such as "https://[fd00::1:7841".
            raise WorkerError(invalid) from exc
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise WorkerError(invalid)
        pin = protocol.clean_fingerprint(cert_sha256)
        if pin is None:
            raise WorkerError(
                "The certificate fingerprint is not a SHA-256 fingerprint."
            )
        if pin and parsed.scheme != "https":
            raise WorkerError(
                "A certificate fingerprint is set: the worker address must start with https://."
            )
        self.base: str = f"{parsed.scheme}://{parsed.netloc}"
        self._token: str = token.strip()
        # Tells two configured workers apart without holding the token.
        self.token_key: str = hashlib.sha256(self._token.encode()).hexdigest()
        self.timeout: float = timeout
        self._opener: urllib.request.OpenerDirector = _opener(pin)
        # This device's library folders as the worker names them (shares.py).
        self.shares: shares.Pairs = ()

    def _call(
        self, method: str, path: str, body: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """One request, in this device's paths on this side."""
        sent = shares.to_worker(body, self.shares) if body is not None else None
        answer = self._send(method, path, cast(Mapping[str, object] | None, sent))
        return cast(dict[str, object], shares.from_worker(answer, self.shares))

    def _send(
        self, method: str, path: str, body: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        data = json.dumps(dict(body)).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with cast(
                http.client.HTTPResponse,
                self._opener.open(request, timeout=self.timeout),
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                payload = _json_object(exc.read())
            except (OSError, http.client.HTTPException):
                payload = {}
            said = shares.from_worker(payload.get("error"), self.shares)
            message = str(said or f"HTTP {exc.code}")
            code = str(payload.get("error_code") or "")
            if not code and exc.code in (502, 503, 504):
                # A reverse proxy's answer while the worker behind it is away.
                code = protocol.CODE_UNREACHABLE
            raise WorkerError(message, code) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # ValueError: a token or address that no request can carry.
            reason = cast(object, getattr(exc, "reason", exc))
            if isinstance(reason, _CertificateMismatch):
                raise WorkerError(
                    f"The remote worker at {self.base} presented a certificate"
                    + " that does not match the saved fingerprint.",
                    protocol.CODE_CERT_MISMATCH,
                ) from exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise WorkerError(
                    f"The remote worker at {self.base} presented a certificate"
                    + f" this device does not trust ({reason.verify_message})."
                    + " Paste the worker's connection code, which holds the"
                    + " fingerprint of its certificate.",
                    protocol.CODE_CERT_UNTRUSTED,
                ) from exc
            raise WorkerError(
                f"The remote worker at {self.base} could not be reached: {reason}",
                protocol.CODE_UNREACHABLE,
            ) from exc
        return _json_object(raw)

    def locate(self, marker: str) -> str:
        """The worker's library folder (or a folder in it) that holds the file
        `marker`, in its own paths; "" for none."""
        found = self._send("POST", "/v1/locate", {"name": marker}).get("folder")
        return found if isinstance(found, str) else ""

    def hello(self) -> dict[str, object]:
        """The worker's identity; WorkerError when it speaks another protocol.

        Its folders are in its own paths: hello() below gives this device's."""
        info = self._send("GET", "/v1/hello")
        mismatch = protocol.version_mismatch(info)
        if mismatch:
            raise WorkerError(
                f"The remote worker speaks {mismatch}. Update the worker or the app.",
                "version_mismatch",
            )
        return info

    def start_place(self, request: Mapping[str, object]) -> None:
        _ = self._call("POST", "/v1/jobs/place", request)

    def status(self, job_id: str) -> dict[str, object]:
        return self._call("GET", f"/v1/jobs/{urllib.parse.quote(job_id)}")

    def cancel(self, job_id: str) -> dict[str, object]:
        return self._call("POST", f"/v1/jobs/{urllib.parse.quote(job_id)}/cancel", {})

    def undo(
        self,
        job_id: str,
        library_updated: bool,
        new_default_exe: str,
        new_default_error: str | None,
        *,
        discard: bool = False,
    ) -> tuple[str, dict[str, object]]:
        """Undo a placed job; the folder its new version is still in, when it
        was renamed or could not go (`discard`: delete it), and what
        save_prefix_settings() has to write."""
        result = self._call(
            "POST",
            f"/v1/jobs/{urllib.parse.quote(job_id)}/undo",
            {
                "library_updated": library_updated,
                "new_default_exe": new_default_exe,
                "new_default_error": new_default_error,
                "discard": discard,
            },
        )
        return (
            str(result.get("kept_new") or ""),
            protocol.as_dict(result.get("prefix_settings")) or {},
        )

    def delete_trash(self, path: str) -> None:
        _ = self._call("POST", "/v1/trash", {"path": path})

    def recording(self, job_id: str) -> None:
        _ = self._call("POST", f"/v1/jobs/{urllib.parse.quote(job_id)}/recording", {})

    def start_finish(self, job_id: str, body: Mapping[str, object]) -> None:
        _ = self._call("POST", f"/v1/jobs/{urllib.parse.quote(job_id)}/finish", body)

    def measure(self, path: str, measure_id: str, scan: str) -> dict[str, object]:
        """{"bytes", "files", "skipped"}: the disk use of a folder it serves.

        `measure_id` lets cancel_measure() stop it; measures with one `scan`
        count a file with several hard links once."""
        return self._call(
            "POST", "/v1/measure", {"path": path, "id": measure_id, "scan": scan}
        )

    def cancel_measure(self, measure_id: str) -> None:
        _ = self._call("POST", "/v1/measure/cancel", {"id": measure_id})

    def start_move(self, source: str, target: str) -> dict[str, object]:
        """Move the game folder `source` into `target`; the move's status."""
        return self._call("POST", "/v1/moves", {"source": source, "target": target})

    def move_status(self, move_id: str) -> dict[str, object]:
        return self._call("GET", f"/v1/moves/{urllib.parse.quote(move_id)}")

    def move_action(self, move_id: str, action: str) -> dict[str, object]:
        """commit, revert or cancel a move; its status."""
        path = f"/v1/moves/{urllib.parse.quote(move_id)}/{action}"
        return self._call("POST", path, {})

    def discard_move(self, temp: str) -> None:
        _ = self._call("POST", "/v1/moves/discard", {"temp": temp})

    def inbox(self) -> dict[str, object]:
        return self._call("GET", "/v1/inbox")

    def inspect_archive(self, path: str, library_folder: str) -> dict[str, object]:
        return self._call(
            "POST",
            "/v1/inbox/inspect",
            {
                "path": path,
                "library_folder": library_folder,
                # Some single game files run on one system only.
                "platform": sys.platform,
            },
        )

    def installed(self) -> dict[str, object]:
        """Where the games in the worker's library folders are."""
        return self._call("GET", "/v1/installed")

    def add_installed(
        self, games: Sequence[Mapping[str, object]], *, replace: bool
    ) -> dict[str, object]:
        body = {"games": [dict(game) for game in games], "replace": replace}
        return self._call("POST", "/v1/installed", body)

    def downloads(self) -> dict[str, object]:
        """Every download the worker has."""
        return self._call("GET", "/v1/downloads")

    def submit_download(self, body: Mapping[str, object]) -> dict[str, object]:
        """Hand a resolved link or a torrent to the worker; its status."""
        return self._call("POST", "/v1/downloads", body)

    def download_action(
        self, job_id: str, action: str, body: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        path = f"/v1/downloads/{urllib.parse.quote(job_id)}/{action}"
        return self._call("POST", path, body or {})

    def start_mods(self, body: Mapping[str, object]) -> dict[str, object]:
        """Run one mod operation; its status, after a short wait for the end."""
        return self._call("POST", "/v1/mods", body)

    def mods_status(self, op_id: str) -> dict[str, object]:
        return self._call("GET", f"/v1/mods/{urllib.parse.quote(op_id)}")

    def cancel_mods(self, op_id: str) -> dict[str, object]:
        return self._call("POST", f"/v1/mods/{urllib.parse.quote(op_id)}/cancel", {})


def _json_object(raw: bytes) -> dict[str, object]:
    try:
        value = cast(object, json.loads(raw or b"{}"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}

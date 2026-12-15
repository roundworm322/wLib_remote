# SPDX-License-Identifier: GPL-3.0-or-later
"""The app's side of a remote install: the worker does the file work.

install_archive_remote() runs like core.archive_install.install_archive():
same arguments, same result, same exceptions. The library database stays
here; the worker places the files, and finishes or undoes them on request.

Settings (this device only; backups and sync leave them out):

    remote_worker_enabled  "true" to use a worker
    remote_worker_url      e.g. http://nas.lan:7841
    remote_worker_token    the worker's bearer token
    remote_worker_cert_sha256
                           the fingerprint of the worker's (self-signed)
                           https certificate; blank: the system's CAs decide
    remote_worker_folders  the folders the worker served when last reached
                           (JSON), so work outside them never waits on it
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import http.client
import json
import logging
import os
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, cast, override

from core import archive_install
from core.archive_install import (
    ArchiveInstallError,
    InstallContext,
    PlacedInstall,
    RecordedInstall,
    absolute_game_path,
    gather_install_context,
    in_torrent_area,
    install_archive,
    record_install,
)
from core.remote import pending, protocol, shares, upload
from core.remote.nfs_cache import refresh_folders
from core.remote.protocol import WorkerError, within

_log = logging.getLogger("wlib.remote")

SETTING_ENABLED = "remote_worker_enabled"
SETTING_URL = "remote_worker_url"
SETTING_TOKEN = "remote_worker_token"
SETTING_CERT = "remote_worker_cert_sha256"
SETTING_FOLDERS = "remote_worker_folders"
# Whether new downloads start on the worker unless the user picks this device.
SETTING_DOWNLOADS = "remote_worker_downloads"

POLL_SECONDS = 0.5
_active_lock = threading.Lock()
_active_jobs = 0
REQUEST_TIMEOUT_SECONDS = 30.0
# How long polling may fail in a row before the install gives up on the worker.
LOST_WORKER_SECONDS = 60.0


class _Opener(Protocol):
    def __call__(
        self, request: urllib.request.Request, timeout: float
    ) -> _Response: ...


class _Response(Protocol):
    status: int

    def read(self) -> bytes: ...
    def close(self) -> None: ...


class _CertificateMismatch(OSError):
    def __init__(self, presented: str) -> None:
        super().__init__(f"the certificate's fingerprint is {presented}")
        self.presented: str = presented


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


def _opener(pin: str) -> _Opener:
    handlers: list[urllib.request.BaseHandler] = [
        # No proxies: the worker is on the LAN or the VPN.
        urllib.request.ProxyHandler({}),
        _NoRedirects(),
    ]
    if pin:
        handlers.append(_PinnedHandler(pin))
    opener = urllib.request.build_opener(*handlers)

    def open_url(request: urllib.request.Request, timeout: float) -> _Response:
        return cast(_Response, opener.open(request, timeout=timeout))

    return open_url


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
        open_url: _Opener | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise WorkerError(f"The worker address is not valid: {url!r}.")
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
        self.https: bool = parsed.scheme == "https"
        self._token: str = token.strip()
        # Tells two configured workers apart without holding the token.
        self.token_key: str = hashlib.sha256(self._token.encode()).hexdigest()
        self._timeout: float = timeout
        self._open: _Opener = open_url or _opener(pin)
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
            response = self._open(request, self._timeout)
            try:
                raw = response.read()
            finally:
                response.close()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            payload = _json_object(raw)
            message = str(payload.get("error") or f"HTTP {exc.code}")
            raise WorkerError(message, str(payload.get("error_code") or "")) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = cast(object, getattr(exc, "reason", exc))
            if isinstance(reason, _CertificateMismatch):
                raise WorkerError(
                    f"The install worker at {self.base} presented a certificate"
                    + " that does not match the saved fingerprint.",
                    protocol.CODE_CERT_MISMATCH,
                ) from exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise WorkerError(
                    f"The install worker at {self.base} presented a certificate"
                    + f" this device does not trust ({reason.verify_message})."
                    + " For a self-signed certificate, enter the fingerprint"
                    + " the worker logs at startup.",
                    protocol.CODE_CERT_UNTRUSTED,
                ) from exc
            raise WorkerError(
                f"The install worker at {self.base} could not be reached: {reason}",
                protocol.CODE_UNREACHABLE,
            ) from exc
        return _json_object(raw)

    def locate(self, marker: str) -> str:
        """The worker's library folder (or a folder in it) that holds the file
        `marker`, in its own paths; "" for none."""
        found = self._send("POST", "/v1/locate", {"name": marker}).get("folder")
        return found if isinstance(found, str) else ""

    def hello(self) -> dict[str, object]:
        """The worker's identity; WorkerError when it runs another build.

        Its folders are in its own paths: hello() below gives this device's."""
        info = self._send("GET", "/v1/hello")
        mismatch = protocol.version_mismatch(info)
        if mismatch:
            raise WorkerError(
                f"The install worker runs {mismatch}. Update both to the same build.",
                "version_mismatch",
            )
        return info

    def start_place(self, request: Mapping[str, object]) -> str:
        status = self._call("POST", "/v1/jobs/place", request)
        job_id = str(status.get("id") or "")
        if not job_id:
            raise WorkerError("The install worker did not start the job.")
        return job_id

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
    ) -> str:
        result = self._call(
            "POST",
            f"/v1/jobs/{urllib.parse.quote(job_id)}/undo",
            {
                "library_updated": library_updated,
                "new_default_exe": new_default_exe,
                "new_default_error": new_default_error,
            },
        )
        return str(result.get("kept_new") or "")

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
            {"path": path, "library_folder": library_folder},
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
        """Every download the worker has, and what it can download."""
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


def _as_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in cast(dict[object, object], value).items()}


def configured_client(
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> WorkerClient | None:
    """The worker from this device's settings, or None when none is set up."""
    from core.database import get_setting

    try:
        if (get_setting(SETTING_ENABLED) or "").strip().lower() != "true":
            return None
        url = (get_setting(SETTING_URL) or "").strip()
        token = (get_setting(SETTING_TOKEN) or "").strip()
        cert = (get_setting(SETTING_CERT) or "").strip()
    except (OSError, sqlite3.Error):
        return None
    if not url or not token:
        return None
    try:
        client = WorkerClient(url, token, timeout=timeout, cert_sha256=cert)
    except WorkerError as exc:
        _log.error("%s", exc)
        return None
    client.shares = _known_shares()
    return client


def _known_shares() -> shares.Pairs:
    pairs = _remembered().get("shares")
    if not isinstance(pairs, list):
        return ()
    return tuple(
        (here, there)
        for pair in cast(list[object], pairs)
        if len(found := _str_list(pair)) == 2
        for here, there in [(found[0], found[1])]
    )


def _remembered() -> dict[str, object]:
    """What the worker said when last reached; {} when it never was."""
    from core.database import get_setting

    try:
        raw = get_setting(SETTING_FOLDERS) or ""
        return _as_object(cast(object, json.loads(raw))) if raw else {}
    except (OSError, sqlite3.Error, ValueError):
        return {}


def hello(client: WorkerClient) -> dict[str, object]:
    """client.hello() in this device's paths, remembering the worker's folders."""
    info = seen_from_here(client, client.hello())
    remember_folders(info)
    return info


def seen_from_here(
    client: WorkerClient, info: Mapping[str, object]
) -> dict[str, object]:
    """`info` with the worker's library folders as this device has them, and
    `client` translating to and from them."""
    from core.database import get_library_folders

    try:
        library, _default = get_library_folders()
    except (OSError, sqlite3.Error):
        library = []
    view = shares.look(
        client,
        served=_str_list(info.get("served_folders")),
        away=_str_list(info.get("unavailable_folders")),
        library=library,
        before=client.shares,
    )
    client.shares = view.pairs
    return {
        **info,
        "served_folders": view.served,
        "unavailable_folders": view.away,
        "other_folders": view.other,
        "shares": [list(pair) for pair in view.pairs],
    }


def remember_folders(info: Mapping[str, object]) -> None:
    from core.database import get_setting, update_setting

    value = json.dumps(
        {
            "served": _str_list(info.get("served_folders")),
            "inbox": _str_list(info.get("inbox")),
            # Configured there but away at the moment (a locked share).
            "away": _str_list(info.get("unavailable_folders")),
            # Here at the same path, but not the worker's when last compared.
            "other": _str_list(info.get("other_folders")),
            "shares": info.get("shares") or [],
            "downloads": downloads_offered(info),
        },
        sort_keys=True,
    )
    try:
        if get_setting(SETTING_FOLDERS) != value:
            update_setting(SETTING_FOLDERS, value)
    except (OSError, sqlite3.Error) as exc:
        _log.debug("Could not remember the worker's folders: %s", exc)


def known_folders() -> tuple[list[str], list[str]] | None:
    """(served, served + inbox) from the last time the worker was reached,
    or None when it never was."""
    value = _remembered()
    if not value:
        return None
    served = _str_list(value.get("served"))
    return served, [*served, *_str_list(value.get("inbox"))]


def library_roots() -> list[str] | None:
    """The folders whose games the worker looks after, whether or not they were
    there when it was last reached; None when it never was."""
    value = _remembered()
    if not value:
        return None
    return [*_str_list(value.get("served")), *_str_list(value.get("away"))]


def folders_to_compare() -> list[str]:
    """Folders here that were not the worker's, but may be after a mount."""
    return _str_list(_remembered().get("other"))


def lexically_within(path: str, roots: Sequence[str]) -> bool:
    """within() without resolving `roots`: with the worker away, its folders
    may be on an NFS mount that hangs when touched. `path` is resolved only
    when it is not plainly inside a root (then it is likely on this device)."""
    clean = [os.path.normpath(r) for r in roots if r and os.path.isabs(r)]

    def inside(candidate: str) -> bool:
        return any(
            candidate == root or candidate.startswith(root.rstrip(os.sep) + os.sep)
            for root in clean
        )

    if not path or not clean:
        return False
    plain = os.path.normpath(os.path.abspath(os.path.expanduser(path)))
    return inside(plain) or inside(os.path.realpath(plain))


def unreachable_but_unneeded(
    exc: WorkerError, *, readable: Sequence[str], served: Sequence[str] = ()
) -> bool:
    """Whether the worker could not be reached but the paths were outside its
    folders when it last was: then the work runs here.

    Any other failure (wrong token, another build, a certificate that does
    not match) is reported, never worked around."""
    if exc.code != protocol.CODE_UNREACHABLE:
        return False
    known = known_folders()
    if known is None:
        return False
    served_folders, readable_folders = known
    return not all(lexically_within(p, readable_folders) for p in readable) or not all(
        lexically_within(p, served_folders) for p in served
    )


def served_by(
    info: Mapping[str, object],
    *,
    archive_path: str,
    library_folder: str,
    context: InstallContext,
) -> bool:
    """Whether the worker that sent `info` can do this install."""
    folders = _str_list(info.get("served_folders"))
    readable = [*folders, *_str_list(info.get("inbox"))]
    if not within(library_folder, folders) or not within(archive_path, readable):
        return False
    game = context.game or {}
    paths = [str(game.get("exe_path") or "")]
    paths.extend(str(t.get("exe_path") or "") for t in context.targets)
    return all(not p.strip() or within(p, folders, strictly=True) for p in paths)


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in cast(list[object], value) if item]


def active() -> bool:
    """Whether an install on a worker is running in this process."""
    with _active_lock:
        return _active_jobs > 0


def _set_active(delta: int) -> None:
    global _active_jobs
    with _active_lock:
        _active_jobs += delta


class WorkerLost(ArchiveInstallError):
    """The worker stopped answering while this device waited on it."""


class InstallContinues(ArchiveInstallError):
    """The install goes on on the worker; this device finishes it later."""

    error_code: str = "install_continues_on_worker"

    def __init__(self, title: str) -> None:
        name = title.strip() or "The game"
        super().__init__(
            "The NAS stopped answering. The install goes on there, and wLib "
            + f"adds {name} to your library when it is done."
        )


class RetryLater(Exception):
    """The worker cannot be reached now: try this install again later."""


def _poll(
    client: WorkerClient,
    job_id: str,
    *,
    until: Sequence[str],
    progress_cb: Callable[[str], None] | None,
    bytes_cb: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    """Follow a job until it reaches one of `until` (or fails); its last status.

    Raises WorkerLost when the worker does not answer for LOST_WORKER_SECONDS
    (a laptop that sleeps does not count them: the clock stops with it).
    """
    last_stage = ""
    last_bytes: tuple[int, int] | None = None
    cancel_sent = False
    failing_since: float | None = None
    while True:
        if cancel is not None and cancel.is_set() and not cancel_sent:
            try:
                _ = client.cancel(job_id)
                cancel_sent = True
            except WorkerError as exc:
                _log.warning("Could not cancel worker job: %s", exc)
        try:
            status = client.status(job_id)
            failing_since = None
        except WorkerError as exc:
            now = time.monotonic()
            failing_since = failing_since or now
            if exc.code != "unreachable":
                raise ArchiveInstallError(
                    f"Lost the install worker: {exc} The install may not be complete."
                ) from exc
            if now - failing_since > LOST_WORKER_SECONDS:
                raise WorkerLost(str(exc)) from exc
            sleep(POLL_SECONDS)
            continue
        stage = str(status.get("stage") or "")
        if stage and stage != last_stage and progress_cb is not None:
            last_stage = stage
            try:
                progress_cb(stage)
            except Exception:
                pass
        done, total = status.get("done"), status.get("total")
        if (
            bytes_cb is not None
            and isinstance(done, int)
            and isinstance(total, int)
            and (done, total) != last_bytes
            and (done or total)
        ):
            last_bytes = (done, total)
            try:
                bytes_cb(done, total)
            except Exception:
                pass
        state = str(status.get("state") or "")
        if state == protocol.STATE_FAILED:
            protocol.raise_job_error(status)
        if state in until:
            return status
        sleep(POLL_SECONDS)


def install_archive_remote(
    client: WorkerClient,
    archive_path: str,
    *,
    library_folder: str,
    pattern: str,
    title: str,
    version: str = "",
    creator: str = "",
    engine: str = "",
    cover_image: str = "",
    tags: str | list[str] = "",
    rating: str = "",
    lc_url: str = "",
    lc_dismissed: str = "",
    screenshots: Sequence[str] = (),
    game_id: int | None = None,
    target_id: int | None = None,
    remove_old: bool = True,
    delete_archive: bool = False,
    progress_cb: Callable[[str], None] | None = None,
    bytes_cb: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
    source_kind: str = "archive",
    exe_relpath: str = "",
    password: str = "",
    after: Mapping[str, object] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """install_archive() with the file work on `client`'s worker.

    An archive on this device goes to the library folder's share first
    (core/remote/upload.py), then installs on the worker. Installs the worker
    cannot do (a torrent folder on this device, a previous version outside
    its folders) run here with install_archive(). Raises ArchiveInstallError
    when the worker is set up but unusable, and InstallContinues when it
    stopped answering after it took the install over: then core/remote/
    resume.py finishes the install later, and `after` (the caller's own
    data) goes to its on_installed hook.
    """

    def local() -> dict[str, object]:
        return install_archive(
            archive_path,
            library_folder=library_folder,
            pattern=pattern,
            title=title,
            version=version,
            creator=creator,
            engine=engine,
            cover_image=cover_image,
            tags=tags,
            rating=rating,
            lc_url=lc_url,
            lc_dismissed=lc_dismissed,
            screenshots=screenshots,
            game_id=game_id,
            target_id=target_id,
            remove_old=remove_old,
            delete_archive=delete_archive,
            progress_cb=progress_cb,
            bytes_cb=bytes_cb,
            cancel=cancel,
            source_kind=source_kind,
            exe_relpath=exe_relpath,
            password=password,
        )

    try:
        info = hello(client)
    except WorkerError as exc:
        if unreachable_but_unneeded(
            exc, readable=[archive_path], served=[library_folder]
        ):
            _log.info("The install worker does not serve these paths; installing here")
            return local()
        raise ArchiveInstallError(str(exc)) from exc
    context = gather_install_context(game_id, target_id)
    copy_parts: list[str] = []
    if not served_by(
        info,
        archive_path=archive_path,
        library_folder=library_folder,
        context=context,
    ):
        copy_parts = upload.parts_to_copy(
            info,
            archive_path=archive_path,
            library_folder=library_folder,
            context=context,
            source_kind=source_kind,
        )
        if not copy_parts:
            _log.info("The install worker does not serve these paths; installing here")
            return local()

    _set_active(1)
    try:
        copied: upload.CopiedArchive | None = None
        if copy_parts:
            copied = upload.copy_archive(
                copy_parts,
                library_folder,
                progress_cb=progress_cb,
                bytes_cb=bytes_cb,
                cancel=cancel,
            )
        return _run_remote(
            client,
            context,
            copied.archive if copied is not None else archive_path,
            copied=copied,
            library_folder=library_folder,
            pattern=pattern,
            title=title,
            version=version,
            creator=creator,
            engine=engine,
            record={
                "cover_image": cover_image,
                "tags": tags,
                "rating": rating,
                "lc_url": lc_url,
                "lc_dismissed": lc_dismissed,
                "screenshots": list(screenshots),
            },
            game_id=game_id,
            target_id=target_id,
            remove_old=remove_old,
            delete_archive=delete_archive,
            progress_cb=progress_cb,
            bytes_cb=bytes_cb,
            cancel=cancel,
            source_kind=source_kind,
            exe_relpath=exe_relpath,
            password=password,
            after=after,
            sleep=sleep,
        )
    finally:
        _set_active(-1)


def _run_remote(
    client: WorkerClient,
    context: InstallContext,
    archive_path: str,
    *,
    copied: upload.CopiedArchive | None,
    library_folder: str,
    pattern: str,
    title: str,
    version: str,
    creator: str,
    engine: str,
    record: dict[str, object],
    game_id: int | None,
    target_id: int | None,
    remove_old: bool,
    delete_archive: bool,
    progress_cb: Callable[[str], None] | None,
    bytes_cb: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    source_kind: str,
    exe_relpath: str,
    password: str,
    after: Mapping[str, object] | None,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    job_id = uuid.uuid4().hex
    entry = pending.PendingInstall(
        job=job_id,
        title=title,
        game_id=game_id,
        record=record,
        finish={
            "remove_old": remove_old,
            # A torrent's files go with the torrent, never here; a copied
            # archive goes with its folder on the worker.
            "delete_archive": delete_archive
            and copied is None
            and not in_torrent_area(archive_path),
        },
        after=dict(after or {}),
        originals=list(copied.originals) if copied is not None else [],
        delete_originals=delete_archive and copied is not None,
        sent=False,
    )
    # Remembered before it is asked for, so a crash right after the worker
    # took it leaves a job this device still follows; taken first, so the
    # background resume leaves it to this thread.
    _ = pending.claim(job_id)
    pending.save(entry)
    try:
        _ = client.start_place(
            {
                "id": job_id,
                "archive_path": archive_path,
                "library_folder": library_folder,
                "pattern": pattern,
                "title": title,
                "version": version,
                "creator": creator,
                "engine": engine,
                "game_id": game_id,
                "target_id": target_id,
                "source_kind": source_kind,
                "exe_relpath": exe_relpath,
                "password": password,
                "context": context.to_json(),
                "upload": copied.folder if copied is not None else "",
            }
        )
    except WorkerError as exc:
        pending.release(job_id)
        if exc.code == protocol.CODE_UNREACHABLE:
            # The worker may have taken it before the answer was lost:
            # resume.py follows the entry, or reports it was never started.
            if copied is not None:
                copied.hand_over()  # an unused copy is swept as a leftover
            raise InstallContinues(title) from exc
        pending.remove(job_id)
        if copied is not None:
            copied.discard()
        raise ArchiveInstallError(str(exc)) from exc
    except BaseException:
        pending.release(job_id)
        raise
    if copied is not None:
        # The worker keeps the copy alive now and removes it when the job ends.
        copied.hand_over()
    entry.sent = True
    pending.save(entry)
    try:
        try:
            status = _poll(
                client,
                job_id,
                until=(protocol.STATE_PLACED,),
                progress_cb=progress_cb,
                bytes_cb=bytes_cb,
                cancel=cancel,
                sleep=sleep,
            )
        except WorkerLost as exc:
            raise InstallContinues(title) from exc
        except BaseException:
            # Failed or cancelled on the worker: nothing is left to do.
            pending.remove(job_id)
            raise
        try:
            return complete_install(
                client, entry, status, progress_cb=progress_cb, sleep=sleep
            )
        except RetryLater as exc:
            raise InstallContinues(title) from exc
    finally:
        pending.release(job_id)


def _already_recorded(placed: PlacedInstall) -> RecordedInstall | None:
    """The database row an interrupted write already added for a new game."""
    from core.database import get_all_games

    if placed.game_id is not None or not placed.exe_path:
        return None
    wanted = os.path.normpath(placed.exe_path)
    for row in get_all_games():
        if os.path.normpath(absolute_game_path(row.get("exe_path"))) == wanted:
            try:
                found = int(str(row.get("id")))
            except (TypeError, ValueError):
                continue
            return RecordedInstall(
                game_id=found,
                exe_path=placed.exe_path,
                guard={"removable": False, "reason": ""},
                new_default_exe=wanted,
            )
    return None


def complete_install(
    client: WorkerClient,
    entry: pending.PendingInstall,
    status: Mapping[str, object],
    *,
    progress_cb: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    background: bool = False,
) -> dict[str, object]:
    """Write the database for a placed install and have the worker finish it.

    `status` is the job's status: placed, or (for an entry that was
    recorded before) finishing or done. Returns install_archive()'s result.
    Raises RetryLater when the worker cannot be reached before the database is
    written; after that this device reports the install as done, and
    `entry.reported` lets resume.py only follow the worker's clean-up.
    """
    job_id = entry.job
    state = str(status.get("state") or "")
    if entry.phase in (pending.PHASE_PLACING, pending.PHASE_RECORDING):
        if state != protocol.STATE_PLACED:
            pending.remove(job_id)
            raise ArchiveInstallError(
                "The NAS closed this install while wLib was away. Install it again."
            )
        placed = PlacedInstall.from_json(_as_object(status.get("result")))
        _see_folders(placed.library_folder, placed.destination)
        entry.placed = placed.to_json()
        recorded = (
            _already_recorded(placed)
            if entry.phase == pending.PHASE_RECORDING
            else None
        )
        if recorded is None:
            entry.phase = pending.PHASE_RECORDING
            pending.save(entry)
            try:
                # Tells the worker the database may name the new version
                # from now on, so its files are never undone under it.
                client.recording(job_id)
            except WorkerError as exc:
                if exc.code == protocol.CODE_UNREACHABLE:
                    raise RetryLater(str(exc)) from exc
                pending.remove(job_id)
                raise ArchiveInstallError(
                    f"The install worker refused the install: {exc}"
                ) from exc
            recorded = _record(client, entry, placed)
        entry.recorded = recorded.to_json()
        entry.phase = pending.PHASE_RECORDED
        pending.save(entry)
    else:
        placed = PlacedInstall.from_json(entry.placed or {})
        recorded = RecordedInstall.from_json(entry.recorded or {})

    finished: dict[str, object] = {}
    kept_reason = ""
    try:
        if state == protocol.STATE_PLACED:
            client.start_finish(
                job_id,
                {
                    "recorded": recorded.to_json(),
                    "remove_old": entry.finish.get("remove_old") is not False,
                    "delete_archive": entry.finish.get("delete_archive") is True,
                },
            )
        if state != protocol.STATE_DONE:
            status = _poll(
                client,
                job_id,
                until=(protocol.STATE_DONE,),
                progress_cb=progress_cb,
                bytes_cb=None,
                cancel=None,
                sleep=sleep,
            )
        finished = _as_object(status.get("result"))
        kept_reason = str(finished.get("kept_old_folder_reason") or "")
        pending.remove(job_id)
        _see_folders(placed.library_folder, os.path.dirname(recorded.exe_path))
    except (WorkerError, ArchiveInstallError) as exc:
        # The library already points at the new version; only the clean-up
        # after it is missing.
        lost = isinstance(exc, WorkerLost) or (
            isinstance(exc, WorkerError) and exc.code == protocol.CODE_UNREACHABLE
        )
        if lost and background:
            raise RetryLater(str(exc)) from exc
        _log.error("The worker could not finish the install: %s", exc)
        if lost:
            kept_reason = (
                "The NAS stopped answering; it removes the previous version "
                + "when it answers again."
            )
            entry.reported = True
            pending.save(entry)
        else:
            kept_reason = (
                f"The install worker could not clean up after the install: {exc}"
            )
            pending.remove(job_id)
    if entry.delete_originals and finished:
        _delete_originals(entry.originals)
    mods_moved = finished.get("mods_moved")
    mods_turned_off = finished.get("mods_turned_off")
    return {
        "success": True,
        "game_id": recorded.game_id,
        "exe_path": recorded.exe_path,
        "destination": placed.destination,
        "unmoved_targets": recorded.unmoved_targets,
        "kept_old_folder_reason": kept_reason,
        "removed_old": finished.get("removed_old") is True,
        "old_folder": placed.old_install,
        "needs_executable": placed.needs_executable,
        "mods_moved": mods_moved if isinstance(mods_moved, int) else 0,
        "mods_turned_off": mods_turned_off if isinstance(mods_turned_off, int) else 0,
    }


def _record(
    client: WorkerClient, entry: pending.PendingInstall, placed: PlacedInstall
) -> RecordedInstall:
    """record_install() for a placed job; undoes it on the worker when that fails."""
    job_id = entry.job

    def undo(updated: bool, exe: str, error: str | None) -> str:
        try:
            return client.undo(job_id, updated, exe, error)
        except WorkerError as exc:
            # Like a failed rename in undo_placement(): the error wins.
            raise OSError(
                f"The install worker could not undo the install: {exc}"
            ) from exc

    args = entry.record
    raw_tags = args.get("tags")
    raw_screens = args.get("screenshots")
    try:
        return record_install(
            placed,
            cover_image=str(args.get("cover_image") or ""),
            tags=[str(t) for t in cast(list[object], raw_tags)]
            if isinstance(raw_tags, list)
            else str(raw_tags or ""),
            rating=str(args.get("rating") or ""),
            lc_url=str(args.get("lc_url") or ""),
            lc_dismissed=str(args.get("lc_dismissed") or ""),
            screenshots=[str(s) for s in cast(list[object], raw_screens)]
            if isinstance(raw_screens, list)
            else [],
            undo=undo,
        )
    except BaseException:
        # record_install() undid the files (or the worker will, unrecorded).
        pending.remove(job_id)
        raise


def _delete_originals(parts: Sequence[str]) -> None:
    """Delete the archive this device copied to the NAS, as the user asked."""
    for part in parts:
        try:
            os.remove(part)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log.warning("Could not delete %s after the install: %s", part, exc)


InstallFn = Callable[..., dict[str, object]]


def _see_folders(library_folder: str, folder: str) -> None:
    """Let this device see what the worker put at `folder` (and above it)."""
    paths = [library_folder]
    current = folder
    while lexically_within(current, [library_folder]) and current not in paths:
        paths.append(current)
        current = os.path.dirname(current)
    refresh_folders(paths)


def installer(local: InstallFn) -> InstallFn:
    """install_archive_remote() when this device has a worker set up, else `local`.

    Both take `after` (see install_archive_remote()); `local` never sees it.
    """
    client = configured_client()
    if client is None:

        def run_local(
            *args: object, after: object = None, **kwargs: object
        ) -> dict[str, object]:
            del after
            return local(*args, **kwargs)

        return run_local
    return functools.partial(install_archive_remote, client)


def delete_trash_on_worker(trash: str) -> bool:
    """Hand a `.wlib-trash-<ns>` folder to the worker; False to delete it here.

    Runs on the background thread that would delete the folder.
    """
    try:
        client = configured_client()
    except Exception:
        return False
    if client is None:
        return False
    try:
        _ = hello(client)
        client.delete_trash(trash)
    except WorkerError as exc:
        _log.info("Deleting %s here: %s", trash, exc)
        return False
    return True


def install_trash_hook() -> None:
    """Let background deletes of old versions run on the worker when one is set up."""
    archive_install.remote_trash_delete = delete_trash_on_worker


# --- downloads -------------------------------------------------------------


def downloads_offered(info: Mapping[str, object]) -> dict[str, object]:
    """What the worker said it can download: {"folder", "hosts", "torrents"}."""
    offer = _as_object(info.get("downloads"))
    return {
        "folder": str(offer.get("folder") or ""),
        "hosts": _str_list(offer.get("hosts")),
        "torrents": offer.get("torrents") is True,
    }


def download_choice() -> dict[str, object]:
    """Whether a download can run on the worker, for the download picker.

    Asks the worker now (briefly); {"hosts": [], "torrents": False, ...} when
    none is set up or it does not answer, with the reason in "error".
    """
    from core.database import get_setting

    nothing: dict[str, object] = {"folder": "", "hosts": [], "torrents": False}
    client = configured_client(timeout=5)
    if client is None:
        return {**nothing, "configured": False, "default": False, "error": ""}
    default = (get_setting(SETTING_DOWNLOADS) or "true") == "true"
    try:
        offer, error = downloads_offered(hello(client)), ""
    except WorkerError as exc:
        offer, error = nothing, str(exc)
    return {**offer, "configured": True, "default": default, "error": error}


def runs_on_worker(wanted: object, host: str, *, torrent: bool = False) -> bool:
    """Where a new download runs: the user's choice, else the saved default.

    `wanted` True asks for the worker and raises WorkerError when it cannot
    take this download; False is this device. Anything else follows the
    setting, and only for what the worker offered when last reached.
    """
    from core.database import get_setting

    if wanted is False or configured_client() is None:
        if wanted is True:
            raise WorkerError("No install worker is set up.")
        return False
    if wanted is True:
        choice = download_choice()
        if choice["error"]:
            raise WorkerError(str(choice["error"]))
    else:
        if (get_setting(SETTING_DOWNLOADS) or "true") != "true":
            return False
        choice = _remembered_downloads()
    able = (
        choice.get("torrents") is True
        if torrent
        else host in _str_list(choice.get("hosts"))
    )
    if wanted is True and not able:
        raise WorkerError(
            "The NAS cannot download this one. Choose this device, or another mirror."
        )
    return able


def _remembered_downloads() -> dict[str, object]:
    return _as_object(_remembered().get("downloads"))


# --- inbox -----------------------------------------------------------------


def nas_archives(client: WorkerClient | None = None) -> dict[str, object]:
    """Archives waiting in the worker's inbox folders, for "Install from NAS"."""
    client = client or configured_client()
    if client is None:
        return {"success": False, "error": "No install worker is set up."}
    try:
        _ = hello(client)
        listing = client.inbox()
    except WorkerError as exc:
        return {"success": False, "error": str(exc)}
    return {"success": True, **listing}


def inspect_on_worker(
    path: str, library_folder: str, client: WorkerClient | None = None
) -> dict[str, object] | None:
    """The worker's reading of an archive this device cannot see; None when
    no worker serves it (the dialog then reports it missing as before)."""
    client = client or configured_client()
    if client is None:
        return None
    try:
        info = hello(client)
    except WorkerError as exc:
        if unreachable_but_unneeded(exc, readable=[path]):
            return None
        return {"success": False, "error": str(exc)}
    readable = [*_str_list(info.get("served_folders")), *_str_list(info.get("inbox"))]
    if not within(path, readable):
        return None
    try:
        return client.inspect_archive(path, library_folder)
    except WorkerError as exc:
        return {"success": False, "error": str(exc)}

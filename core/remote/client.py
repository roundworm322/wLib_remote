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
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, cast, override

from core import archive_install
from core.archive_install import (
    ArchiveInstallError,
    InstallContext,
    PlacedInstall,
    gather_install_context,
    in_torrent_area,
    install_archive,
    record_install,
)
from core.downloads.manager import RemoteDownload
from core.downloads.transfer import DownloadError, DownloadPaused
from core.remote import protocol
from core.remote.protocol import WorkerError, within

_log = logging.getLogger("wlib.remote")

SETTING_ENABLED = "remote_worker_enabled"
SETTING_URL = "remote_worker_url"
SETTING_TOKEN = "remote_worker_token"
SETTING_CERT = "remote_worker_cert_sha256"
SETTING_FOLDERS = "remote_worker_folders"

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
        self._timeout: float = timeout
        self._open: _Opener = open_url or _opener(pin)

    def _call(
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

    def hello(self) -> dict[str, object]:
        """The worker's identity; WorkerError when it runs another build."""
        info = self._call("GET", "/v1/hello")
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

    def inbox(self) -> dict[str, object]:
        return self._call("GET", "/v1/inbox")

    def inspect_archive(self, path: str, library_folder: str) -> dict[str, object]:
        return self._call(
            "POST",
            "/v1/inbox/inspect",
            {"path": path, "library_folder": library_folder},
        )

    def start_download(self, body: Mapping[str, object]) -> dict[str, object]:
        return self._call("POST", "/v1/downloads", body)

    def download(
        self, job_id: str, action: str = "", body: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """A download's status; with `action` (pause, cancel, rate), that request."""
        path = f"/v1/downloads/{urllib.parse.quote(job_id)}"
        if not action:
            return self._call("GET", path)
        return self._call("POST", f"{path}/{action}", body or {})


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


def configured_client() -> WorkerClient | None:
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
        return WorkerClient(url, token, cert_sha256=cert)
    except WorkerError as exc:
        _log.error("%s", exc)
        return None


def hello(client: WorkerClient) -> dict[str, object]:
    """client.hello(), remembering the folders the worker serves."""
    info = client.hello()
    remember_folders(info)
    return info


def remember_folders(info: Mapping[str, object]) -> None:
    from core.database import get_setting, update_setting

    value = json.dumps(
        {
            "served": _str_list(info.get("served_folders")),
            "inbox": _str_list(info.get("inbox")),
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
    from core.database import get_setting

    try:
        raw = get_setting(SETTING_FOLDERS) or ""
        value = _as_object(cast(object, json.loads(raw))) if raw else {}
    except (OSError, sqlite3.Error, ValueError):
        return None
    if not value:
        return None
    served = _str_list(value.get("served"))
    return served, [*served, *_str_list(value.get("inbox"))]


def _lexically_within(path: str, roots: Sequence[str]) -> bool:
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
    return not all(_lexically_within(p, readable_folders) for p in readable) or not all(
        _lexically_within(p, served_folders) for p in served
    )


def worker_serves(folder: str) -> bool:
    """Whether `folder` was in the worker's folders when it was last reached;
    True when it never was (then nothing is known to be safe)."""
    known = known_folders()
    return known is None or _lexically_within(folder, known[1])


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
    """Follow a job until it reaches one of `until` (or fails); its last status."""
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
            if exc.code != "unreachable" or now - failing_since > LOST_WORKER_SECONDS:
                raise ArchiveInstallError(
                    f"Lost the install worker: {exc} The install may not be complete."
                ) from exc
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
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """install_archive() with the file work on `client`'s worker.

    Installs the worker cannot do (a torrent folder, an archive or a previous
    version outside its folders) run here with install_archive().
    Raises ArchiveInstallError when the worker is set up but unusable.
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

    if source_kind != "archive":
        return local()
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
    if not served_by(
        info,
        archive_path=archive_path,
        library_folder=library_folder,
        context=context,
    ):
        _log.info("The install worker does not serve these paths; installing here")
        return local()

    _set_active(1)
    try:
        return _run_remote(
            client,
            context,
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
            exe_relpath=exe_relpath,
            password=password,
            sleep=sleep,
        )
    finally:
        _set_active(-1)


def _run_remote(
    client: WorkerClient,
    context: InstallContext,
    archive_path: str,
    *,
    library_folder: str,
    pattern: str,
    title: str,
    version: str,
    creator: str,
    engine: str,
    cover_image: str,
    tags: str | list[str],
    rating: str,
    lc_url: str,
    lc_dismissed: str,
    screenshots: Sequence[str],
    game_id: int | None,
    target_id: int | None,
    remove_old: bool,
    delete_archive: bool,
    progress_cb: Callable[[str], None] | None,
    bytes_cb: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    exe_relpath: str,
    password: str,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    try:
        job_id = client.start_place(
            {
                "archive_path": archive_path,
                "library_folder": library_folder,
                "pattern": pattern,
                "title": title,
                "version": version,
                "creator": creator,
                "engine": engine,
                "game_id": game_id,
                "target_id": target_id,
                "source_kind": "archive",
                "exe_relpath": exe_relpath,
                "password": password,
                "context": context.to_json(),
            }
        )
    except WorkerError as exc:
        raise ArchiveInstallError(str(exc)) from exc
    status = _poll(
        client,
        job_id,
        until=(protocol.STATE_PLACED,),
        progress_cb=progress_cb,
        bytes_cb=bytes_cb,
        cancel=cancel,
        sleep=sleep,
    )
    placed = PlacedInstall.from_json(_as_object(status.get("result")))

    def undo(updated: bool, exe: str, error: str | None) -> str:
        try:
            return client.undo(job_id, updated, exe, error)
        except WorkerError as exc:
            # Like a failed rename in undo_placement(): the error wins.
            raise OSError(
                f"The install worker could not undo the install: {exc}"
            ) from exc

    try:
        # Tells the worker the database may name the new version from now
        # on, so a lost app never gets its files undone under it.
        client.recording(job_id)
    except WorkerError as exc:
        try:
            _ = client.undo(job_id, False, "", None)
        except WorkerError:
            pass  # The worker undoes it itself after a while.
        raise ArchiveInstallError(
            f"Lost the install worker before the library was updated: {exc}"
        ) from exc
    recorded = record_install(
        placed,
        cover_image=cover_image,
        tags=tags,
        rating=rating,
        lc_url=lc_url,
        lc_dismissed=lc_dismissed,
        screenshots=screenshots,
        undo=undo,
    )
    try:
        client.start_finish(
            job_id,
            {
                "recorded": recorded.to_json(),
                "remove_old": remove_old,
                # A torrent's files go with the torrent, never here.
                "delete_archive": delete_archive and not in_torrent_area(archive_path),
            },
        )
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
        removed_old = finished.get("removed_old") is True
        mods_moved = finished.get("mods_moved")
        mods_turned_off = finished.get("mods_turned_off")
    except (WorkerError, ArchiveInstallError) as exc:
        # The library already points at the new version; only the clean-up
        # after it is missing.
        _log.error("The worker could not finish the install: %s", exc)
        kept_reason = f"The install worker could not clean up after the install: {exc}"
        removed_old = False
        mods_moved = mods_turned_off = 0
    return {
        "success": True,
        "game_id": recorded.game_id,
        "exe_path": recorded.exe_path,
        "destination": placed.destination,
        "unmoved_targets": recorded.unmoved_targets,
        "kept_old_folder_reason": kept_reason,
        "removed_old": removed_old,
        "old_folder": placed.old_install,
        "needs_executable": placed.needs_executable,
        "mods_moved": mods_moved if isinstance(mods_moved, int) else 0,
        "mods_turned_off": mods_turned_off if isinstance(mods_turned_off, int) else 0,
    }


InstallFn = Callable[..., dict[str, object]]


def installer(local: InstallFn) -> InstallFn:
    """install_archive_remote() when this device has a worker set up, else `local`."""
    client = configured_client()
    if client is None:
        return local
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


def transfer_on_worker(
    request: RemoteDownload,
    *,
    client: WorkerClient | None = None,
    sleep: Callable[[float], None] | None = None,
) -> Path | None:
    """Run a file-host transfer on the worker; None to run it here.

    The worker must serve the download folder. When it is set up but cannot
    be reached, the download fails rather than move the file through this
    device. Raises DownloadError or DownloadPaused like `transfer()`.
    """
    from core.downloads import credentials

    client = client or configured_client()
    if client is None:
        return None
    directory = str(request.directory)
    try:
        info = hello(client)
    except WorkerError as exc:
        if unreachable_but_unneeded(exc, readable=[directory]):
            return None
        raise DownloadError(f"{exc}") from exc
    hosts = _str_list(info.get("downloads"))
    readable = [*_str_list(info.get("served_folders")), *_str_list(info.get("inbox"))]
    if request.host not in hosts or not within(directory, readable):
        return None

    def wait(seconds: float) -> None:
        if sleep is not None:
            sleep(seconds)
        elif request.interrupt.is_set():
            time.sleep(seconds)  # stays set once pause or cancel was asked
        else:
            _ = request.interrupt.wait(seconds)

    rate = request.rate()
    body: dict[str, object] = {
        "id": request.job_id,
        "host": request.host,
        "url": request.url,
        "share_url": request.share_url,
        "user_agent": request.user_agent,
        "directory": directory,
        "rate": rate,
    }
    if request.host == "pixeldrain":
        body["pixeldrain_api_key"] = credentials.get(credentials.PIXELDRAIN_API_KEY)
    elif request.host == "mega":
        body["mega_session"] = credentials.get(credentials.MEGA_SESSION)
    if request.pause.is_set():
        raise DownloadPaused()
    if request.cancel.is_set():
        raise DownloadError("cancelled")
    try:
        status = client.start_download(body)
    except WorkerError as exc:
        raise DownloadError(
            f"The install worker did not start the download: {exc}"
        ) from exc
    _set_active(1)
    try:
        return _follow_download(client, request, status, rate, wait)
    finally:
        _set_active(-1)


def _follow_download(
    client: WorkerClient,
    request: RemoteDownload,
    status: dict[str, object],
    rate: float,
    wait: Callable[[float], None],
) -> Path:
    stop_sent = ""
    failing_since: float | None = None
    last_stage = ""
    while True:
        state = str(status.get("state") or "")
        stage = str(status.get("stage") or "")
        if stage and stage != last_stage and stage in ("downloading", "verifying"):
            last_stage = stage
            request.stage(stage)
        part = status.get("part_name")
        if isinstance(part, str) and part:
            request.part(part)
        done, total = status.get("bytes"), status.get("total")
        if isinstance(done, int) and not isinstance(done, bool):
            request.progress(done, total if isinstance(total, int) else None)
        if state == "done":
            path = str(status.get("archive_path") or "")
            if not path or not within(path, [str(request.directory)]):
                raise DownloadError("The install worker saved the file elsewhere")
            return Path(path)
        if state == "paused":
            raise DownloadPaused()
        if state == "cancelled":
            raise DownloadError("cancelled")
        if state == "failed":
            raise DownloadError(str(status.get("error") or "network error"))
        # Pause before cancel, as transfer() checks them: forget(keep_partial)
        # sets both and wants the partial file kept.
        action = (
            "pause"
            if request.pause.is_set()
            else "cancel"
            if request.cancel.is_set()
            else ""
        )
        try:
            if action and action != stop_sent:
                status = client.download(request.job_id, action)
                stop_sent = action
            else:
                wait(POLL_SECONDS)
                current = request.rate()
                if current != rate:
                    status = client.download(request.job_id, "rate", {"rate": current})
                    rate = current
                else:
                    status = client.download(request.job_id)
            failing_since = None
        except WorkerError as exc:
            if exc.code == protocol.CODE_NOT_FOUND:
                raise DownloadError(
                    "The install worker restarted; resume the download"
                ) from exc
            now = time.monotonic()
            failing_since = failing_since or now
            if exc.code != "unreachable" or now - failing_since > LOST_WORKER_SECONDS:
                raise DownloadError(f"Lost the install worker: {exc}") from exc
            wait(POLL_SECONDS)


def install_download_hook() -> None:
    """Let file-host downloads run on the worker when it serves their folder."""
    from core.downloads import manager

    manager.remote_transfer = transfer_on_worker
    manager.uses_worker = lambda: configured_client() is not None
    manager.worker_serves = worker_serves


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

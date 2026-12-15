# SPDX-License-Identifier: GPL-3.0-or-later
"""Start the install worker.

    python -m worker

Configuration comes from the environment (the token never from the command
line):

    WLIB_WORKER_TOKEN_FILE  file holding the bearer token (required)
    WLIB_WORKER_FOLDERS     library folders to serve, os.pathsep-separated,
                            as this machine names them (required)
    WLIB_WORKER_INBOX       further folders to read archives from (optional)
    WLIB_WORKER_DOWNLOADS   the folder downloads on the worker go into
                            (default: the first inbox folder; "off" for none)
    WLIB_WORKER_MAX_DOWNLOADS   file-host downloads at the same time (default 2)
    WLIB_WORKER_DOWNLOAD_LIMIT  KiB/s for file hosts and for torrents, each
                            (default 0: no limit)
    WLIB_WORKER_MOUNTS      mount points that must be mounted before the
                            folders below them are used (optional)
    WLIB_WORKER_BIND        address to listen on (default 127.0.0.1)
    WLIB_WORKER_PORT        port (default 7841)
    WLIB_WORKER_TLS_CERT    certificate (PEM) to serve https with (optional)
    WLIB_WORKER_TLS_KEY     its private key (PEM); both or neither

The worker never opens a library database: every app keeps its own and
sends what an install needs with the request.
"""

from __future__ import annotations

import logging
import os
import signal
import ssl
import sys
import tempfile
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from core.downloads.torrents import TorrentSupervisor

DEFAULT_PORT = 7841


def _guard_database() -> None:
    """Make any library database access fail loudly in this process."""
    import core.database as database

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("The install worker must not open a library database.")

    database.get_connection = refuse


def installed_folder(raw: str | None) -> str | None:
    """The WLIB_WORKER_INBOX_INSTALLED folder name; "" for keep; None if invalid."""
    value = (raw if raw is not None else "wlib-installed").strip()
    if value.lower() == "keep":
        return ""
    if (
        not value
        or value in (".", "..")
        or value.startswith(".")
        or "/" in value
        or "\\" in value
        or "\0" in value
    ):
        return None
    return value


def tls_context(cert: str, key: str) -> tuple[ssl.SSLContext, str]:
    """A server context for `cert` and `key`, and the certificate's fingerprint.

    Raises OSError or ssl.SSLError (or ValueError for a file without a
    certificate)."""
    from core.remote.protocol import fingerprint

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_RENEGOTIATION
    context.load_cert_chain(cert, key)
    with open(cert, encoding="ascii") as handle:
        pem = handle.read()
    begin, end = "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"
    start = pem.find(begin)
    if start < 0 or end not in pem[start:]:
        raise ValueError("no certificate in the file")
    # The first certificate (the server's), after any text or key before it.
    first = pem[start : pem.index(end, start) + len(end)]
    return context, fingerprint(ssl.PEM_cert_to_DER_cert(first))


def _number(name: str, default: int, low: int, high: int) -> int | None:
    """A whole number from the environment; None when it is not one in range."""
    try:
        value = int((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return None
    return value if low <= value <= high else None


def _torrent_engine() -> object:
    """The app's torrent supervisor, running its helper from this package."""
    import importlib.util

    if importlib.util.find_spec("libtorrent") is None:
        return None
    from core.downloads import torrents

    def command() -> tuple[list[str], dict[str, str]]:
        # The helper is this package again, wherever the worker was started.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return [sys.executable, "-m", "worker", "--torrent-helper"], {
            **os.environ,
            "PYTHONPATH": here,
        }

    limit = _number("WLIB_WORKER_DOWNLOAD_LIMIT", 0, 0, 10**9) or 0
    engine = torrents.TorrentSupervisor(
        command,
        options=lambda: {"download_kib": limit, "upload_kib": 0},
    )
    # The install code asks this module-level engine what is seeding.
    torrents.supervisor = engine
    return engine


def _stop_on_signals() -> None:
    """End like Ctrl+C on SIGTERM too. As a container's first process the
    worker would otherwise ignore it, and `docker stop` would wait and kill."""

    def stop(*_args: object) -> None:
        raise KeyboardInterrupt

    _ = signal.signal(signal.SIGTERM, stop)
    _ = signal.signal(signal.SIGINT, stop)


def _read_token(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read().strip()


def main(argv: list[str] | None = None) -> int:
    del argv
    _stop_on_signals()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log = logging.getLogger("wlib.worker")
    # core.database reads its data folder at import; keep it away from any
    # real one before core is imported.
    if not (os.environ.get("WLIB_DATA_DIR") or "").strip():
        os.environ["WLIB_DATA_DIR"] = tempfile.mkdtemp(prefix="wlib-worker-")

    from core.archive_install import archive_support_gaps
    from worker.common import WorkerConfig
    from worker.downloads import DEFAULT_ACTIVE, Downloads
    from worker.jobs import JobManager, configured_folders
    from worker.server import WorkerServer
    from core.remote.protocol import within

    token_file = (os.environ.get("WLIB_WORKER_TOKEN_FILE") or "").strip()
    if not token_file:
        log.error("Set WLIB_WORKER_TOKEN_FILE to the file holding the token.")
        return 2
    try:
        token = _read_token(token_file)
    except OSError as exc:
        log.error("Could not read the token file: %s", exc)
        return 2
    if len(token) < 32:
        log.error("The token must be at least 32 characters.")
        return 2
    folders = configured_folders(os.environ.get("WLIB_WORKER_FOLDERS") or "")
    if not folders:
        log.error("Set WLIB_WORKER_FOLDERS to the library folders to serve.")
        return 2
    inbox = configured_folders(os.environ.get("WLIB_WORKER_INBOX") or "")
    mounts = configured_folders(os.environ.get("WLIB_WORKER_MOUNTS") or "")
    roots = [f for f in [*folders, *inbox] if os.path.realpath(f) == os.sep]
    if roots:
        log.error("Serving the whole filesystem (/) is refused.")
        return 2
    try:
        depth = int(os.environ.get("WLIB_WORKER_INBOX_DEPTH") or 2)
    except ValueError:
        depth = 0
    if not 1 <= depth <= 8:
        log.error("WLIB_WORKER_INBOX_DEPTH must be a number from 1 to 8.")
        return 2
    installed = installed_folder(os.environ.get("WLIB_WORKER_INBOX_INSTALLED"))
    if installed is None:
        log.error(
            "WLIB_WORKER_INBOX_INSTALLED must be a folder name (no slashes) or 'keep'."
        )
        return 2
    raw_downloads = (os.environ.get("WLIB_WORKER_DOWNLOADS") or "").strip()
    if raw_downloads.lower() == "off":
        downloads_folder = ""
    elif raw_downloads:
        downloads_folder = os.path.abspath(raw_downloads)
        if any(within(downloads_folder, [f]) for f in folders):
            log.error("WLIB_WORKER_DOWNLOADS must not be inside a library folder.")
            return 2
        if downloads_folder not in inbox:
            inbox.append(downloads_folder)  # "From NAS" lists it too.
    else:
        downloads_folder = inbox[0] if inbox else ""
    max_downloads = _number("WLIB_WORKER_MAX_DOWNLOADS", DEFAULT_ACTIVE, 1, 10)
    limit = _number("WLIB_WORKER_DOWNLOAD_LIMIT", 0, 0, 10**9)
    if max_downloads is None or limit is None:
        log.error(
            "WLIB_WORKER_MAX_DOWNLOADS must be 1 to 10, and"
            + " WLIB_WORKER_DOWNLOAD_LIMIT a number of KiB/s."
        )
        return 2
    bind = (os.environ.get("WLIB_WORKER_BIND") or "127.0.0.1").strip()
    try:
        port = int(os.environ.get("WLIB_WORKER_PORT") or DEFAULT_PORT)
    except ValueError:
        log.error("WLIB_WORKER_PORT must be a number.")
        return 2

    cert = (os.environ.get("WLIB_WORKER_TLS_CERT") or "").strip()
    key = (os.environ.get("WLIB_WORKER_TLS_KEY") or "").strip()
    tls: ssl.SSLContext | None = None
    if cert or key:
        if not (cert and key):
            log.error(
                "Set both WLIB_WORKER_TLS_CERT and WLIB_WORKER_TLS_KEY, or neither."
            )
            return 2
        try:
            tls, cert_fingerprint = tls_context(cert, key)
        except (OSError, ssl.SSLError, ValueError) as exc:
            log.error("Could not load the TLS certificate and key: %s", exc)
            return 2
        log.info("Serving https; certificate SHA-256 fingerprint: %s", cert_fingerprint)
    else:
        log.warning(
            "Serving plain http: the token and archive passwords cross the"
            + " network readable. Set WLIB_WORKER_TLS_CERT and"
            + " WLIB_WORKER_TLS_KEY to serve https."
        )

    _guard_database()
    from core.downloads import roots

    config = WorkerConfig(
        folders=folders,
        inbox=inbox,
        inbox_depth=depth,
        installed_folder=installed,
        mounts=mounts,
        downloads=downloads_folder,
    )
    engine = cast("TorrentSupervisor | None", _torrent_engine())
    downloads = Downloads(
        config, torrents=engine, max_active=max_downloads, limit_kib=limit
    )
    roots.fixed_roots = downloads.roots
    jobs = JobManager(config, downloads=downloads)
    missing = jobs.config.unavailable()
    if missing:
        # A locked dataset or a share not mounted yet: those folders are
        # served from the first request after they appear.
        log.warning("Not available yet (served once they are): %s", ", ".join(missing))
    for gap in archive_support_gaps():
        log.warning("Cannot extract %s", gap)
    swept = jobs.sweep_trash()
    if swept:
        log.info("Deleting %s trash folders left from before", swept)
    server = WorkerServer((bind, port), token=token, jobs=jobs, tls=tls)
    log.info("wLib install worker on %s:%s for %s", bind, port, ", ".join(folders))
    if inbox:
        log.info("Inbox folders: %s", ", ".join(inbox))
    if downloads_folder:
        log.info(
            "Downloads go into %s (torrents: %s)",
            downloads_folder,
            "yes" if engine is not None else "no, libtorrent is missing",
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        jobs.mods.shutdown()
        downloads.shutdown()
        log.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

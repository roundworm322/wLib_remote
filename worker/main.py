# SPDX-License-Identifier: GPL-3.0-or-later
"""Start the remote worker.

    python -m worker             serve
    python -m worker code        print the connection code for the apps
    python -m worker code --new  replace the token, and with it the code

Configuration comes from the environment (the token never from the command
line):

    WLIB_WORKER_STATE       folder the worker keeps its own token and
                            certificate in (worker/pairing.py)
    WLIB_WORKER_ADDRESS     the address devices reach the worker at, for the
                            connection code (host or host:port)
    WLIB_WORKER_LOG_CODE    "false": do not log the code at the first start of
                            each container
    WLIB_WORKER_REDACT_LOGS "true": no paths, addresses, host names, links or
                            code in the log, so it can be shared (worker/redact.py)
    WLIB_WORKER_TOKEN_FILE  a token of one's own instead (no state needed)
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
    WLIB_WORKER_TLS_CERT    a certificate (PEM) of one's own to serve https
    WLIB_WORKER_TLS_KEY     with, and its private key; both or neither.
                            Without them and without a state folder: http,
                            which is refused on any address but loopback
    WLIB_WORKER_ALLOW_HTTP  "true": serve http on any address all the same,
                            for TLS done in front of the worker (a reverse
                            proxy) or a network that is trusted

The worker never opens a library database: every app keeps its own and
sends what an install needs with the request.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import signal
import ssl
import sys
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.downloads.torrents import TorrentSupervisor

DEFAULT_PORT = 7841
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _guard_database() -> None:
    """Make any library database access fail loudly in this process."""
    import core.database as database

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("The remote worker must not open a library database.")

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
    from worker.pairing import first_certificate

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_RENEGOTIATION
    context.load_cert_chain(cert, key)
    return context, fingerprint(ssl.PEM_cert_to_DER_cert(first_certificate(cert)))


def _number(name: str, default: int, low: int, high: int) -> int | None:
    """A whole number from the environment; None when it is not one in range."""
    try:
        value = int((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return None
    return value if low <= value <= high else None


def _yes(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _loopback(bind: str) -> bool:
    """Whether only this machine can reach `bind`."""
    if bind.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind.strip("[]")).is_loopback
    except ValueError:
        return False


def _torrent_engine(limit_kib: int) -> TorrentSupervisor | None:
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

    engine = torrents.TorrentSupervisor(
        command,
        options=lambda: {"download_kib": limit_kib, "upload_kib": 0},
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


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    # core.database reads its data folder at import; keep it away from any
    # real one before core is imported.
    if not (os.environ.get("WLIB_DATA_DIR") or "").strip():
        os.environ["WLIB_DATA_DIR"] = tempfile.mkdtemp(prefix="wlib-worker-")
    if args[:1] == ["code"]:
        from worker.pairing import code_command

        return code_command(args[1:], os.environ)
    if args:
        print("Usage: python -m worker [code [--new]]")
        return 2
    _stop_on_signals()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    from worker import redact

    if redact.enabled(os.environ):
        redact.install(os.environ, LOG_FORMAT)
    log = logging.getLogger("wlib.worker")

    from core.archive_install import archive_support_gaps
    from worker.common import UID_HINT, WorkerConfig, identity
    from worker.downloads import DEFAULT_ACTIVE, Downloads
    from worker.jobs import JobManager, configured_folders
    from worker.server import WorkerServer
    from core.remote.protocol import within
    from worker import pairing

    try:
        found = pairing.from_environment(os.environ)
        _ = pairing.read_token(found.token_path)
    except (pairing.SetupError, OSError, ValueError) as exc:
        log.error("No token or certificate: %s", exc)
        if isinstance(exc, PermissionError):
            log.error(
                "The worker runs as %s and cannot use its state folder: was the"
                + " uid changed? Remove the state volume, so that the worker makes"
                + " a new token and certificate, and paste the new connection code"
                + " into each app.",
                identity(),
            )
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
    depth = _number("WLIB_WORKER_INBOX_DEPTH", 2, 1, 8)
    if depth is None:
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
    port = _number("WLIB_WORKER_PORT", DEFAULT_PORT, 1, 65535)
    if port is None:
        log.error("WLIB_WORKER_PORT must be a number from 1 to 65535.")
        return 2

    tls: ssl.SSLContext | None = None
    if found.cert:
        try:
            tls, cert_fingerprint = tls_context(found.cert, found.key)
        except (OSError, ssl.SSLError, ValueError) as exc:
            log.error("Could not load the TLS certificate and key: %s", exc)
            return 2
        log.info("Serving https; certificate SHA-256 fingerprint: %s", cert_fingerprint)
    elif not _loopback(bind) and not _yes("WLIB_WORKER_ALLOW_HTTP"):
        log.error(
            "Refusing plain http on %s: the token, which can change the whole"
            + " library, would cross the network readable. Set WLIB_WORKER_STATE"
            + " to serve https, or WLIB_WORKER_ALLOW_HTTP=true when TLS is done"
            + " in front of the worker.",
            bind,
        )
        return 2
    else:
        log.warning(
            "Serving plain http: the token and archive passwords cross the"
            + " network readable. Set WLIB_WORKER_STATE to serve https."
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
    engine = _torrent_engine(limit)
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
    for problem in jobs.unwritable():
        log.error(
            "Cannot create files in %s: %s. Installs there will fail. %s",
            problem["folder"],
            problem["reason"],
            UID_HINT,
        )
    # Before anything saved is taken up: a second worker started by mistake
    # stops here, as the port is taken.
    server = WorkerServer(
        (bind, port), token=pairing.TokenFile(found.token_path), jobs=jobs, tls=tls
    )
    swept = jobs.sweep_trash()
    if swept:
        log.info("Deleting %s trash folders left from before", swept)
    jobs.load()
    log.info("wLib remote worker on %s:%s for %s", bind, port, ", ".join(folders))
    own_inbox = [f for f in inbox if f != downloads_folder]
    if own_inbox:
        log.info("Inbox folders: %s", ", ".join(own_inbox))
    if downloads_folder in missing:
        log.warning(
            "The downloads folder %s is not there, so downloads stay on the"
            + " devices until it is. With Docker, it needs a volume.",
            downloads_folder,
        )
    elif downloads_folder:
        log.info(
            "Downloads go into %s, and From NAS lists them (torrents: %s)",
            downloads_folder,
            "yes" if engine is not None else "no, libtorrent is missing",
        )
    pairing.log_code(os.environ, found)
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

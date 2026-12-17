# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker's token and certificate, and the connection code that carries
them to the apps.

With WLIB_WORKER_STATE set, the worker makes both itself on first start and
keeps them there:

    token     the bearer token (0600)
    tls.pem   a self-signed certificate and its private key (0600)

The connection code (core.remote.protocol.connection_code) holds the address
devices reach the worker at, the token and the certificate's fingerprint, so
a user pastes one string into each app. The worker logs it at the first
start of each container (a recreate drops the old container's log, and the
code with it; a restart keeps both), unless WLIB_WORKER_LOG_CODE is false or
WLIB_WORKER_REDACT_LOGS is true. `python -m worker code` prints
it again; `python -m worker code --new` replaces the token, and with it the
code: the running worker picks the new token up at the next request.

WLIB_WORKER_TOKEN_FILE and WLIB_WORKER_TLS_CERT / WLIB_WORKER_TLS_KEY still
bring a token or a certificate of one's own. Without a state folder and a
certificate the worker serves plain http, as before.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import secrets
import socket
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass

from core.remote import protocol

TOKEN_NAME = "token"
TLS_NAME = "tls.pem"
# Holds container_identity() once the log has shown a connection code with
# a usable address: a worker started with a wrong address logs it after the
# fix, and a new container logs it again.
SHOWN_NAME = "code-shown"

# Addresses that mean "every address of this machine": useless in a code.
_UNSPECIFIED = ("0.0.0.0", "::", "[::]")
_LOOPBACK = re.compile(r"^(127\.\d+\.\d+\.\d+|::1|\[::1\]|localhost)$", re.I)
MIN_TOKEN_LENGTH = 32

_log = logging.getLogger("wlib.worker")


class SetupError(Exception):
    """The environment does not say where the token or certificate is."""


@dataclass(frozen=True)
class Secrets:
    token_path: str
    # Both "" for plain http.
    cert: str
    key: str
    # The token was made just now (first start, or `code --new`).
    created: bool = False
    # The token is the worker's own, in its state folder: `code --new` may
    # replace it.
    own_token: bool = False


def _write_private(path: str, data: bytes) -> None:
    """Write `path` (mode 0600) in one step: readers see the old or the new file."""
    folder = os.path.dirname(path)
    fd, temp = tempfile.mkstemp(dir=folder, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            _ = handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _present(path: str) -> bool:
    """Whether `path` exists. Unlike os.path.exists, a folder this user may
    not look into raises PermissionError instead of reading as empty: a shell
    as another user must not make a new token next to the worker's."""
    try:
        _ = os.stat(path)
    except FileNotFoundError:
        return False
    return True


def new_token(state: str) -> str:
    """Make a new token in `state` and return it."""
    token = secrets.token_urlsafe(32)
    _write_private(os.path.join(state, TOKEN_NAME), (token + "\n").encode())
    return token


def _self_signed() -> bytes:
    """A new self-signed certificate and its key, in one PEM."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "wlib-worker")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        # The apps pin the fingerprint and do not check the dates.
        .not_valid_after(now + datetime.timedelta(days=100 * 365))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return key_pem + cert.public_bytes(serialization.Encoding.PEM)


def from_environment(environ: Mapping[str, str]) -> Secrets:
    """Where this worker's token and certificate are, making the ones it
    keeps in WLIB_WORKER_STATE when they are missing. Raises SetupError or
    OSError."""
    state = (environ.get("WLIB_WORKER_STATE") or "").strip()
    token_file = (environ.get("WLIB_WORKER_TOKEN_FILE") or "").strip()
    cert = (environ.get("WLIB_WORKER_TLS_CERT") or "").strip()
    key = (environ.get("WLIB_WORKER_TLS_KEY") or "").strip()
    if bool(cert) != bool(key):
        raise SetupError(
            "Set both WLIB_WORKER_TLS_CERT and WLIB_WORKER_TLS_KEY, or neither."
        )
    if not state and not token_file:
        raise SetupError(
            "Set WLIB_WORKER_STATE to a folder the worker can write"
            + " (it keeps its token and certificate there)."
        )
    if state:
        os.makedirs(state, mode=0o700, exist_ok=True)
    created = False
    if token_file:
        token_path = token_file
    else:
        token_path = os.path.join(state, TOKEN_NAME)
        if not _present(token_path):
            _ = new_token(state)
            created = True
    if not cert and state:
        cert = key = os.path.join(state, TLS_NAME)
        if not _present(cert):
            _write_private(cert, _self_signed())
    return Secrets(
        token_path=token_path,
        cert=cert,
        key=key,
        created=created,
        own_token=not token_file,
    )


def read_token(path: str) -> str:
    """The token in `path`; OSError or ValueError when there is no usable one."""
    with open(path, encoding="utf-8") as handle:
        token = handle.read().strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise ValueError(f"The token must be at least {MIN_TOKEN_LENGTH} characters.")
    return token


class TokenFile:
    """The token in a file, read again when the file changes, so a new token
    (`python -m worker code --new`) works without a restart. While the file
    cannot be read every request is refused."""

    def __init__(self, path: str) -> None:
        self.path: str = path
        self._lock: threading.Lock = threading.Lock()
        self._stamp: tuple[int, int, int] | None = None
        self._token: str = ""

    def __call__(self) -> str:
        try:
            info = os.stat(self.path)
        except OSError:
            return ""
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
        with self._lock:
            if stamp != self._stamp:
                try:
                    token = read_token(self.path)
                except (OSError, ValueError) as exc:
                    _log.error("Refusing every request: %s", exc)
                    token = ""
                if self._stamp is not None and token:
                    _log.info(
                        "The token changed; the old connection code no longer works."
                    )
                self._stamp, self._token = stamp, token
            return self._token


def _given_host(environ: Mapping[str, str]) -> str:
    """WLIB_WORKER_ADDRESS without scheme, path or port."""
    host = (environ.get("WLIB_WORKER_ADDRESS") or "").strip().rstrip("/")
    host = host.split("://", 1)[-1].split("/", 1)[0]
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return re.sub(r":\d+$", "", host) if host.count(":") == 1 else host


def address_problem(environ: Mapping[str, str]) -> str:
    """Why the address for the code is unusable or limited, or ""."""
    host = _given_host(environ)
    if host in _UNSPECIFIED:
        return (
            f"WLIB_WORKER_ADDRESS is {host}, which means every address of this"
            + " machine and cannot be reached from another device. Set it (in"
            + " .env) to this machine's LAN IP address, such as 192.168.1.20"
            + " (`hostname -I` lists them)."
        )
    if not address(environ, https=True):
        return (
            "WLIB_WORKER_ADDRESS is not set, so the connection code has no"
            + " address. Set it (in .env) to this machine's LAN IP address, or"
            + " enter the address in the apps as well."
        )
    if _LOOPBACK.match(host or (environ.get("WLIB_WORKER_BIND") or "").strip()):
        return (
            f"WLIB_WORKER_ADDRESS is {host}: only this machine can use the"
            + " connection code."
        )
    return ""


def address(environ: Mapping[str, str], https: bool) -> str:
    """The address devices reach the worker at, for the connection code:
    WLIB_WORKER_ADDRESS, else the address it listens on when that is one
    LAN address; "" when unknown or when it is 0.0.0.0."""
    host = (environ.get("WLIB_WORKER_ADDRESS") or "").strip().rstrip("/")
    host = host.split("://", 1)[-1]
    if _given_host(environ) in _UNSPECIFIED:
        return ""
    if not host:
        bind = (environ.get("WLIB_WORKER_BIND") or "").strip()
        if bind in ("", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"):
            return ""
        host = f"[{bind}]" if ":" in bind else bind
    if not re.search(r":\d+$", host):
        host += ":" + ((environ.get("WLIB_WORKER_PORT") or "").strip() or "7841")
    return ("https://" if https else "http://") + host


def first_certificate(path: str) -> str:
    """The first certificate (the server's) in a PEM file, after any text or
    key before it; ValueError when there is none."""
    with open(path, encoding="ascii") as handle:
        pem = handle.read()
    begin, end = "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"
    start = pem.find(begin)
    if start < 0 or end not in pem[start:]:
        raise ValueError("no certificate in the file")
    return pem[start : pem.index(end, start) + len(end)]


def pin(cert_path: str) -> str:
    """The fingerprint the apps pin: a self-signed certificate's; "" for one a
    CA signed, which the device's CAs check (and which renews)."""
    if not cert_path:
        return ""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(first_certificate(cert_path).encode())
    if cert.issuer != cert.subject:
        return ""
    return protocol.fingerprint(cert.public_bytes(serialization.Encoding.DER))


def code(environ: Mapping[str, str], found: Secrets) -> str:
    """The connection code for this worker."""
    return protocol.connection_code(
        address(environ, https=bool(found.cert)),
        read_token(found.token_path),
        pin(found.cert),
    )


def container_id(identity: str | None = None) -> str:
    """This container's short id, as `docker exec` takes it; "" outside one.
    Docker's and Podman's /etc/hostname sit in a folder named after it."""
    found = re.search(
        r"\b([0-9a-f]{64})\b", container_identity() if identity is None else identity
    )
    return found[1][:12] if found else ""


def print_hint() -> str:
    """How to print the code, with the command for this very container: a
    stack made by an app (Dockhand, Portainer) has no compose.yaml at hand
    for `docker compose exec`, and may not use the name compose.yaml sets."""
    short = container_id()
    if short:
        return (
            f"`docker exec {short} python -m worker code` on this machine prints"
            + " it (or `docker exec wlib-worker …` when the container has that name)"
        )
    return (
        "`python -m worker code` prints it (with Docker:"
        + " `docker exec wlib-worker python -m worker code`)"
    )


def container_identity(mountinfo: str = "/proc/self/mountinfo") -> str:
    """What is new when the container is made again, and the same when it
    only restarts: where its /etc/hostname comes from, which Docker and
    Podman keep in a folder named after the container's id (a path, so it
    starts with "/"). Without a container, this machine's name."""
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) > 4 and fields[4] == "/etc/hostname":
                    return fields[3]
    except OSError:
        pass
    return socket.gethostname()


def _shown_for(marker: str) -> str | None:
    """The container the code was last logged in; None when never."""
    try:
        with open(marker, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def log_code(environ: Mapping[str, str], found: Secrets) -> None:
    """At startup: the code until the log has shown it with a usable address
    in this container (unless hidden), and how to get it otherwise."""
    allowed = (environ.get("WLIB_WORKER_LOG_CODE") or "true").strip().lower() not in (
        "false",
        "0",
        "no",
        "off",
    )
    marker = os.path.join(os.path.dirname(found.token_path), SHOWN_NAME)
    identity = container_identity()
    container = identity.startswith("/")
    shown = _shown_for(marker) if found.own_token else None
    due = found.created or (found.own_token and shown != identity)
    problem = address_problem(environ)
    usable = bool(address(environ, https=bool(found.cert)))
    if problem and not usable:
        _log.error("%s", problem)
    elif problem:
        _log.warning("%s", problem)
    from worker.redact import enabled as redacting

    if redacting(environ):
        _log.info(
            "Connection code: not logged, as WLIB_WORKER_REDACT_LOGS is on; %s.",
            print_hint(),
        )
    elif allowed and due and usable:
        _log.info(
            "Connection code: paste it in wLib, Settings > Remote worker. Anyone"
            + " who has it and can reach this worker on the network can use it,"
            + " so keep it like a password. Logged at the first start%s only;"
            + " %s, and `code --new` makes a new one.",
            " of this container" if container else "",
            print_hint(),
        )
        _log.info("%s", code(environ, found))
        if found.own_token:
            try:
                _write_private(marker, (identity + "\n").encode())
            except OSError:
                pass
    elif allowed and due:
        _log.info(
            "Connection code: logged once the address is fixed; or %s.", print_hint()
        )
    elif allowed and shown is not None and container:
        _log.info(
            "Connection code: logged at the first start of this container;"
            + " %s. Recreating the container logs it again.",
            print_hint(),
        )
    elif allowed and shown is not None:
        _log.info("Connection code: logged at the first start; %s.", print_hint())
    else:
        _log.info("Connection code: %s.", print_hint())


def _other_user(environ: Mapping[str, str]) -> str:
    """Why this shell cannot read the worker's files, and what to run instead."""
    state = (environ.get("WLIB_WORKER_STATE") or "").strip()
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    me = f"{getuid()}:{getgid()}" if getuid and getgid else ""
    # The files' owner, not the folder's: a Docker volume's folder is root's.
    owner = ""
    if state:
        for path in (
            os.path.join(state, TOKEN_NAME),
            os.path.join(state, TLS_NAME),
            state,
        ):
            try:
                info = os.stat(path)
            except OSError:
                continue
            owner = f"{info.st_uid}:{info.st_gid}"
            break
    who = f"This shell runs as user {me}" if me else "This shell runs as another user"
    if me.startswith("0:"):
        who += " (root, which in this container cannot read other users' files)"
    whose = f"belong to user {owner}" if owner else "belong to the worker's user"
    target = owner or "WLIB_WORKER_UID:WLIB_WORKER_GID"
    name = container_id() or "wlib-worker"
    return (
        f"{who}, and the worker's token and certificate {whose}.\n"
        + "Run the command as the worker's user, on the machine Docker runs on\n"
        + "(docker exec uses the user the container was started with):\n"
        + f"    docker exec {name} python -m worker code\n"
        + f"In a console such as Portainer's or Dockhand's, set its user to {target} first."
    )


def code_command(args: list[str], environ: Mapping[str, str]) -> int:
    """`python -m worker code [--new]`: print the connection code."""
    if args not in ([], ["--new"]):
        print("Usage: python -m worker code [--new]")
        return 2
    try:
        found = from_environment(environ)
        if args == ["--new"]:
            if not found.own_token:
                print(
                    "The token comes from WLIB_WORKER_TOKEN_FILE: put a new one"
                    + " in that file instead."
                )
                return 2
            _ = new_token(os.path.dirname(found.token_path))
        text = code(environ, found)
    except PermissionError:
        print("Could not read the worker's token: permission denied.")
        print(_other_user(environ))
        return 2
    except (SetupError, OSError, ValueError) as exc:
        print(f"Could not make the connection code: {exc}")
        return 2
    if args == ["--new"]:
        print("New connection code. The old one no longer works; paste this one")
        print("into every device (wLib, Settings > Remote worker):")
    else:
        print("Connection code (wLib, Settings > Remote worker). Keep it secret:")
    print()
    print(text)
    print()
    problem = address_problem(environ)
    if problem:
        print(problem)
    return 0

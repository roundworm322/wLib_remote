# SPDX-License-Identifier: GPL-3.0-or-later
"""https between the app and the remote worker."""

import datetime
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import core.database as database
from core.api_mixins.remote_worker import RemoteWorkerMixin
from core.remote import connection as remote_connection
from core.remote import settings as remote_settings
from core.remote import protocol
from core.remote.connection import WorkerClient
from core.remote.protocol import WorkerError, clean_fingerprint
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.main import tls_context
from worker.server import WorkerServer

TOKEN = "s" * 40


def _certificate(folder, name="wlib-worker"):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_path = folder / f"{name}.crt"
    key_path = folder / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return (
        str(cert_path),
        str(key_path),
        protocol.fingerprint(cert.public_bytes(serialization.Encoding.DER)),
    )


@pytest.fixture(autouse=True)
def db():
    database.init_db()


@pytest.fixture
def tls_worker(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    cert, key, fingerprint = _certificate(tmp_path)
    context, logged = tls_context(cert, key)
    assert logged == fingerprint
    server = WorkerServer(
        ("127.0.0.1", 0),
        token=TOKEN,
        jobs=JobManager(WorkerConfig(folders=[str(lib)])),
        tls=context,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, fingerprint
    server.shutdown()
    server.server_close()


def _url(server, scheme="https"):
    host, port = server.server_address[:2]
    return f"{scheme}://{host}:{port}"


def test_pinned_certificate_is_accepted(tls_worker):
    server, fingerprint = tls_worker
    info = WorkerClient(_url(server), TOKEN, timeout=5, cert_sha256=fingerprint).hello()
    assert info["protocol"] == protocol.PROTOCOL_VERSION


def test_other_certificate_is_refused(tls_worker, tmp_path):
    server, _fingerprint = tls_worker
    _cert, _key, other = _certificate(tmp_path, "impostor")
    with pytest.raises(WorkerError) as caught:
        _ = WorkerClient(_url(server), TOKEN, timeout=5, cert_sha256=other).hello()
    assert caught.value.code == protocol.CODE_CERT_MISMATCH


def test_self_signed_certificate_without_a_pin_is_not_trusted(tls_worker):
    server, fingerprint = tls_worker
    with pytest.raises(WorkerError) as caught:
        _ = WorkerClient(_url(server), TOKEN, timeout=5).hello()
    assert caught.value.code == protocol.CODE_CERT_UNTRUSTED
    assert remote_connection.presented_fingerprint(_url(server)) == fingerprint


def test_plain_http_to_a_tls_worker_fails_cleanly(tls_worker):
    server, _fingerprint = tls_worker
    with pytest.raises(WorkerError) as caught:
        _ = WorkerClient(_url(server, "http"), TOKEN, timeout=5).hello()
    assert caught.value.code == protocol.CODE_UNREACHABLE
    # The worker still serves the next client.
    _ = WorkerClient(_url(server), TOKEN, timeout=5, cert_sha256=_fingerprint).hello()


def test_a_pin_needs_an_https_address():
    with pytest.raises(WorkerError):
        _ = WorkerClient("http://nas:7841", TOKEN, cert_sha256="ab" * 32)
    with pytest.raises(WorkerError):
        _ = WorkerClient("https://nas:7841", TOKEN, cert_sha256="not-a-fingerprint")


@pytest.mark.parametrize(
    "text",
    [
        "sha256 Fingerprint=" + ":".join(["ab"] * 32),
        "AB" * 32,
        " ".join(["Ab"] * 32),
    ],
)
def test_fingerprints_are_read_as_copied(text):
    assert clean_fingerprint(text) == ":".join(["AB"] * 32)


def test_redirects_are_not_followed(tmp_path):
    import http.server

    seen: list[str] = []

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization") or "")
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(WorkerError):
            _ = WorkerClient(_url(server, "http"), TOKEN, timeout=5).hello()
    finally:
        server.shutdown()
        server.server_close()
    assert len(seen) == 1


class _Bridge(RemoteWorkerMixin):
    def __init__(self) -> None:
        pass


def test_settings_test_shows_the_presented_fingerprint(tls_worker):
    server, fingerprint = tls_worker
    bridge = _Bridge()
    result = bridge.test_remote_worker({"url": _url(server), "token": TOKEN})
    assert result["success"] is False
    assert result["error_code"] == protocol.CODE_CERT_UNTRUSTED
    assert result["fingerprint"] == fingerprint
    # Entered by the user after comparing it with the worker's log:
    saved = bridge.save_remote_worker(
        {"url": _url(server), "token": TOKEN, "cert_sha256": fingerprint.lower()}
    )
    assert saved["cert_sha256"] == fingerprint
    tested = bridge.test_remote_worker({})
    assert tested["success"] is True and tested["https"] is True
    assert bridge.save_remote_worker({"enabled": True})["enabled"] is True
    client = remote_settings.configured_client()
    assert client is not None and client.https


def test_a_fingerprint_with_an_http_address_is_refused():
    bridge = _Bridge()
    result = bridge.save_remote_worker(
        {"url": "http://nas:7841", "cert_sha256": "ab" * 32}
    )
    assert result["success"] is False
    assert "https" in str(result["error"])


def test_worker_refuses_a_key_that_does_not_match(tmp_path):
    cert, _key, _fp = _certificate(tmp_path, "one")
    _cert, other_key, _fp2 = _certificate(tmp_path, "two")
    with pytest.raises(ssl.SSLError):
        _ = tls_context(cert, other_key)


def test_certificate_after_other_text_is_read(tmp_path):
    cert, key, fingerprint = _certificate(tmp_path)
    combined = tmp_path / "combined.pem"
    with open(key) as k, open(cert) as c:
        combined.write_text(
            "Bag Attributes\n    friendlyName: wlib\n" + k.read() + c.read()
        )
    _context, read = tls_context(str(combined), key)
    assert read == fingerprint


def test_a_typed_certificate_is_not_remembered_with_the_folders(tls_worker):
    server, fingerprint = tls_worker
    bridge = _Bridge()
    _ = bridge.save_remote_worker({"url": _url(server), "token": TOKEN})
    # Tested with a fingerprint typed but not saved: nothing is remembered.
    assert bridge.test_remote_worker({"cert_sha256": fingerprint})["success"] is True
    assert remote_settings.known_folders() is None

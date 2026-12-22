# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker's own token and certificate, and the connection code."""

import datetime
import logging
import os
import socket
import stat
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from core import database
from core.api_mixins.remote_worker import RemoteWorkerMixin
from core.remote import settings as remote_settings
from core.remote.connection import WorkerClient
from core.remote.protocol import (
    WorkerError,
    connection_code,
    read_connection_code,
)
from worker import pairing
from worker.common import WorkerConfig
from worker.jobs import JobManager
from worker.main import tls_context
from worker.server import WorkerServer

PIN = ":".join(["AB"] * 32)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_a_code_carries_address_token_and_fingerprint():
    code = connection_code("https://nas.lan:7841", "t" * 43, PIN)
    assert code.startswith("wlib-worker:")
    assert read_connection_code(code) == {
        "url": "https://nas.lan:7841",
        "token": "t" * 43,
        "cert_sha256": PIN,
    }
    # Wrapped or with spaces around it, as copied from a terminal.
    wrapped = " " + code[:30] + "\n" + code[30:] + "\n"
    assert read_connection_code(wrapped) == read_connection_code(code)


def test_a_code_without_address_or_certificate():
    fields = read_connection_code(connection_code("", "t" * 43, ""))
    assert fields == {"url": "", "token": "t" * 43, "cert_sha256": ""}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "t" * 43,
        "wlib-worker:",
        "wlib-worker:not base64!",
        "wlib-worker:" + "e30",  # {}
        connection_code("https://nas:7841", "", PIN),
        connection_code("https://nas:7841", "t" * 43, PIN).replace(
            "wlib-worker:", "other:"
        ),
    ],
)
def test_other_text_is_not_a_code(text):
    assert read_connection_code(text) is None


def test_the_worker_makes_its_token_and_certificate_once(tmp_path):
    state = tmp_path / "state"
    first = pairing.from_environment({"WLIB_WORKER_STATE": str(state)})
    assert first.created
    assert first.cert == first.key == str(state / pairing.TLS_NAME)
    token = pairing.read_token(first.token_path)
    assert len(token) >= pairing.MIN_TOKEN_LENGTH
    for name in (pairing.TOKEN_NAME, pairing.TLS_NAME):
        if os.name != "nt":  # Windows has no POSIX file modes
            assert _mode(state / name) == 0o600
    _context, fingerprint = tls_context(first.cert, first.key)
    assert pairing.pin(first.cert) == fingerprint

    again = pairing.from_environment({"WLIB_WORKER_STATE": str(state)})
    assert not again.created
    assert pairing.read_token(again.token_path) == token
    assert pairing.pin(again.cert) == fingerprint


def test_a_token_file_from_before_is_refused_with_where_to_put_it(tmp_path):
    environ = {
        "WLIB_WORKER_TOKEN_FILE": str(tmp_path / "token"),
        "WLIB_WORKER_STATE": str(tmp_path / "s"),
    }
    with pytest.raises(pairing.SetupError, match="no longer read") as caught:
        _ = pairing.from_environment(environ)
    assert str(tmp_path / "s" / pairing.TOKEN_NAME) in str(caught.value)
    assert not (tmp_path / "s").exists()


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"WLIB_WORKER_STATE": "/x", "WLIB_WORKER_TLS_CERT": "/c.pem"},
    ],
)
def test_setup_errors(environ):
    with pytest.raises(pairing.SetupError):
        _ = pairing.from_environment(environ)


def _ca_signed(folder):
    def key_name(cn):
        return ec.generate_private_key(ec.SECP256R1()), x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, cn)]
        )

    now = datetime.datetime.now(datetime.UTC)
    ca_key, ca_name = key_name("ca")
    leaf_key, leaf_name = key_name("nas.lan")
    cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(ca_key, hashes.SHA256())
    )
    path = folder / "leaf.crt"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(path)


def test_a_ca_signed_certificate_is_not_pinned(tmp_path):
    assert pairing.pin(_ca_signed(tmp_path)) == ""


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"WLIB_WORKER_ADDRESS": "192.168.1.5:7841"}, "https://192.168.1.5:7841"),
        (
            {"WLIB_WORKER_ADDRESS": "nas.lan", "WLIB_WORKER_PORT": "9000"},
            "https://nas.lan:9000",
        ),
        ({"WLIB_WORKER_ADDRESS": "http://nas.lan:7841/"}, "https://nas.lan:7841"),
        ({"WLIB_WORKER_BIND": "192.168.1.5"}, "https://192.168.1.5:7841"),
        ({"WLIB_WORKER_BIND": "fd00::5"}, "https://[fd00::5]:7841"),
        ({"WLIB_WORKER_BIND": "[fd00::5]"}, "https://[fd00::5]:7841"),
        ({"WLIB_WORKER_BIND": "[::]"}, ""),
        ({"WLIB_WORKER_BIND": "0.0.0.0"}, ""),
        ({"WLIB_WORKER_ADDRESS": "fd00::5"}, "https://[fd00::5]:7841"),
        ({"WLIB_WORKER_ADDRESS": "https://nas.lan/wlib"}, "https://nas.lan:7841"),
        ({"WLIB_WORKER_ADDRESS": "0.0.0.0"}, ""),
        ({"WLIB_WORKER_ADDRESS": "0.0.0.0:7841"}, ""),
        ({"WLIB_WORKER_ADDRESS": "[::]:7841"}, ""),
        ({"WLIB_WORKER_BIND": "127.0.0.1"}, ""),
        ({}, ""),
    ],
)
def test_the_address_in_the_code(environ, expected):
    assert pairing.address(environ) == expected


def test_a_changed_token_file_is_read_again(tmp_path):
    path = tmp_path / "token"
    path.write_text("a" * 40)
    token = pairing.TokenFile(str(path))
    assert token() == "a" * 40
    path.write_text("b" * 41)
    assert token() == "b" * 41
    path.write_text("short")
    assert token() == ""
    path.unlink()
    assert token() == ""


def test_the_code_command(tmp_path, capsys):
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "nas.lan"}
    assert pairing.code_command([], environ) == 0
    first = read_connection_code(capsys.readouterr().out.split("\n\n")[1])
    assert first is not None
    assert first["url"] == "https://nas.lan:7841"
    assert first["token"] == pairing.read_token(str(tmp_path / pairing.TOKEN_NAME))
    assert first["cert_sha256"] == pairing.pin(str(tmp_path / pairing.TLS_NAME))

    assert pairing.code_command(["--new"], environ) == 0
    output = capsys.readouterr().out
    assert "old one no longer works" in output
    second = read_connection_code(output.split("\n\n")[1])
    assert second is not None
    assert second["token"] != first["token"]
    assert second["cert_sha256"] == first["cert_sha256"]

    assert pairing.code_command(["--other"], environ) == 2


def _hidden_inside(monkeypatch, folder):
    """Files in `folder` refuse stat with EACCES, as a 0700 folder of another
    user does (root in the container has no capabilities to bypass it)."""
    real = os.stat

    def stat_(path, *args, **kwargs):
        if os.path.dirname(os.fspath(path)) == str(folder):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(pairing.os, "stat", stat_)


def test_another_user_gets_no_new_token(tmp_path, capsys, monkeypatch):
    """A console as root (or anyone but the worker's user) cannot see into
    the state folder: the command says whose it is, and makes no token."""
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "nas.lan"}
    assert pairing.code_command([], environ) == 0
    token = (tmp_path / pairing.TOKEN_NAME).read_text()
    _ = capsys.readouterr()

    _hidden_inside(monkeypatch, tmp_path)
    for args in ([], ["--new"]):
        assert pairing.code_command(args, environ) == 2
        output = capsys.readouterr().out
        assert "permission denied" in output
        assert "python -m worker code" in output
        assert "docker exec " in output
    monkeypatch.undo()
    assert (tmp_path / pairing.TOKEN_NAME).read_text() == token
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        pairing.TLS_NAME,
        pairing.TOKEN_NAME,
    ]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no uids")
def test_a_new_code_as_root_changes_nothing(tmp_path, capsys, monkeypatch):
    """The worker's user could not read a token root made."""
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_BIND": "192.168.1.5"}
    assert pairing.code_command([], environ) == 0
    token = (tmp_path / pairing.TOKEN_NAME).read_text()
    monkeypatch.setattr(os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)
    assert pairing.code_command(["--new"], environ) == 2
    assert "as the worker's user" in capsys.readouterr().out
    assert (tmp_path / pairing.TOKEN_NAME).read_text() == token


def test_the_code_is_logged_again_in_a_new_container(tmp_path, caplog, monkeypatch):
    """A restart keeps the container and its log: no code. A recreate (a new
    image, a changed setting) drops the old log: the code again."""
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "nas.lan"}
    first = "/var/lib/docker/containers/aaa/hostname"
    monkeypatch.setattr(pairing, "container_identity", lambda: first)
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" in caplog.text
    caplog.clear()
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" not in caplog.text
    assert "recreating it logs the code again" in caplog.text
    caplog.clear()
    second = "/var/lib/docker/containers/bbb/hostname"
    monkeypatch.setattr(pairing, "container_identity", lambda: second)
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" in caplog.text
    # A marker of a version that did not note the container: logged once.
    (tmp_path / pairing.SHOWN_NAME).write_text("")
    caplog.clear()
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" in caplog.text


def test_the_container_is_told_by_its_hostname_file(tmp_path):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "22 1 0:21 / / rw - overlay overlay rw\n"
        + "31 22 253:1 /var/lib/docker/containers/0123abc/hostname /etc/hostname"
        + " rw,relatime - ext4 /dev/sda1 rw\n"
    )
    assert (
        pairing.container_identity(str(mountinfo))
        == "/var/lib/docker/containers/0123abc/hostname"
    )
    mountinfo.write_text("22 1 0:21 / / rw - ext4 /dev/sda1 rw\n")
    assert pairing.container_identity(str(mountinfo)) == socket.gethostname()


def test_the_hint_names_this_container(monkeypatch):
    """`docker compose exec` needs the stack's compose.yaml at hand, which an
    app such as Dockhand keeps to itself: the hint names the container."""
    full = "564ce253f81da134154468543403fc8738bf58834eedda16008fe67b421f6642"
    docker = f"/var/lib/docker/containers/{full}/hostname"
    podman = f"/var/lib/containers/storage/overlay-containers/{full}/userdata/hostname"
    assert pairing.container_id(docker) == pairing.container_id(podman) == full[:12]
    assert pairing.container_id("nas") == ""
    monkeypatch.setattr(pairing, "container_identity", lambda: docker)
    assert f"`docker exec {full[:12]} python -m worker code`" in pairing.print_hint()
    monkeypatch.setattr(pairing, "container_identity", lambda: "nas")
    assert "`docker exec wlib-worker python -m worker code`" in pairing.print_hint()


def test_the_start_says_the_code_was_logged_before(tmp_path, caplog):
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "nas.lan"}
    pairing.log_code(environ, pairing.from_environment(environ))
    caplog.clear()
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "logged at the first start" in caplog.text


def test_the_code_is_logged_on_first_start_only(tmp_path, caplog):
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "nas.lan"}
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" in caplog.text
    caplog.clear()
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" not in caplog.text
    assert "python -m worker code" in caplog.text


def test_a_code_for_every_address_is_never_logged(tmp_path, caplog):
    """0.0.0.0, the Docker habit, reaches nothing from another device: the
    log says what to set, and shows the code at the start after the fix."""
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {
        "WLIB_WORKER_STATE": str(tmp_path),
        "WLIB_WORKER_ADDRESS": "0.0.0.0:7841",
    }
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" not in caplog.text
    assert "LAN IP address" in caplog.text
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    caplog.clear()
    fixed = {**environ, "WLIB_WORKER_ADDRESS": "192.168.1.20:7841"}
    pairing.log_code(fixed, pairing.from_environment(fixed))
    logged = read_connection_code(caplog.records[-1].getMessage())
    assert logged is not None
    assert logged["url"] == "https://192.168.1.20:7841"
    caplog.clear()
    pairing.log_code(fixed, pairing.from_environment(fixed))
    assert "wlib-worker:" not in caplog.text


def test_a_loopback_code_is_logged_with_a_warning(tmp_path, caplog):
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "127.0.0.1"}
    pairing.log_code(environ, pairing.from_environment(environ))
    assert "wlib-worker:" in caplog.text
    assert "only this machine" in caplog.text


def test_the_code_command_names_a_bad_address(tmp_path, capsys):
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_ADDRESS": "0.0.0.0"}
    assert pairing.code_command([], environ) == 0
    output = capsys.readouterr().out
    found = read_connection_code(output.split("\n\n")[1])
    assert found is not None
    assert found["url"] == ""
    assert "hostname -I" in output


def test_the_code_can_stay_out_of_the_log(tmp_path, caplog):
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {"WLIB_WORKER_STATE": str(tmp_path), "WLIB_WORKER_LOG_CODE": "false"}
    found = pairing.from_environment(environ)
    assert found.created
    pairing.log_code(environ, found)
    assert "wlib-worker:" not in caplog.text
    assert "WLIB_WORKER_ADDRESS is not set" in caplog.text


@pytest.fixture
def paired_worker(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    environ = {"WLIB_WORKER_STATE": str(tmp_path / "state")}
    found = pairing.from_environment(environ)
    context, _fingerprint = tls_context(found.cert, found.key)
    server = WorkerServer(
        ("127.0.0.1", 0),
        token=pairing.TokenFile(found.token_path),
        jobs=JobManager(WorkerConfig(folders=[str(lib)])),
        tls=context,
    )
    host, port = server.server_address[:2]
    environ["WLIB_WORKER_ADDRESS"] = f"{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield environ, found
    server.shutdown()
    server.server_close()


def _client(code):
    fields = read_connection_code(code)
    assert fields is not None
    return WorkerClient(
        fields["url"], fields["token"], timeout=5, cert_sha256=fields["cert_sha256"]
    )


def test_a_device_connects_with_the_code_until_it_is_replaced(paired_worker):
    environ, found = paired_worker
    old = pairing.code(environ, found)
    _ = _client(old).hello()
    _ = pairing.new_token(environ["WLIB_WORKER_STATE"])
    with pytest.raises(WorkerError):
        _ = _client(old).hello()
    _ = _client(pairing.code(environ, found)).hello()


class _Bridge(RemoteWorkerMixin):
    def __init__(self) -> None:  # ApiBase needs nothing for these methods
        pass


def test_the_settings_take_a_code():
    database.init_db()
    bridge = _Bridge()
    saved = bridge.save_remote_worker(
        {"code": connection_code("https://nas.lan:7841", "t" * 43, PIN)}
    )
    assert saved["success"] is True
    assert (saved["url"], saved["token_set"], saved["cert_sha256"]) == (
        "https://nas.lan:7841",
        True,
        PIN,
    )
    assert database.get_setting(remote_settings.SETTING_TOKEN) == "t" * 43
    assert "t" * 43 not in repr(saved)

    refused = bridge.save_remote_worker({"code": "t" * 43})
    assert refused["success"] is False
    assert "connection code" in str(refused["error"])


def test_a_code_without_address_keeps_the_one_entered():
    database.init_db()
    bridge = _Bridge()
    _ = bridge.save_remote_worker({"url": "http://nas.lan:7841"})
    saved = bridge.save_remote_worker({"code": connection_code("", "t" * 43, PIN)})
    assert saved["success"] is True
    # The worker has a certificate to pin, so https.
    assert saved["url"] == "https://nas.lan:7841"
    assert saved["cert_sha256"] == PIN

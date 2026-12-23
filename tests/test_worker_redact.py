# SPDX-License-Identifier: GPL-3.0-or-later
"""WLIB_WORKER_REDACT_LOGS: a worker log that can be shared as it is."""

import io
import logging
import os
import sys

import pytest

from worker import pairing, redact

ENV = {
    "WLIB_WORKER_FOLDERS": "/library:/library2",
    "WLIB_WORKER_DOWNLOADS": "/downloads",
    "WLIB_WORKER_STATE": "/state",
    "WLIB_WORKER_ADDRESS": "nas.lan:7841",
    "WLIB_WORKER_REDACT_LOGS": "true",
}
FINGERPRINT = ":".join(["0C"] * 32)

# The worker's paths and folder lists are POSIX ones.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the worker runs on Linux only"
)


@pytest.fixture
def lines():
    """Log through a redacting handler; returns a function giving its text."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        redact.RedactingFormatter("%(levelname)s %(message)s", redact.Redactor(ENV))
    )
    logger = logging.getLogger("wlib.worker.redact-test")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    yield logger, stream.getvalue
    logger.removeHandler(handler)


@pytest.mark.parametrize(
    ("message", "args", "expected"),
    [
        (
            "wLib remote worker on %s:%s for %s",
            ("0.0.0.0", 7841, "/library, /library2"),
            "wLib remote worker on 0.0.0.0:7841 for <library>, <library 2>",
        ),
        (
            "Could not put %s back after a failed move: %s",
            ("/downloads/My Game v1.0, Part 2.rar", "Permission denied"),
            "Could not put <downloads>/… back after a failed move: Permission denied",
        ),
        ("Not available yet: %s", ("/srv/other",), "Not available yet: <path>"),
        ("%s %s", ("192.168.1.30", '"GET /v1/hello HTTP/1.1" 200 -'), "<ip> "),
        ("Connection from %s dropped", (("fe80::1", 5555),), "('<ip>', 5555)"),
        ("%s", ("wlib-worker:eyJ2IjoxLCJ1cmwi",), "wlib-worker:<redacted>"),
        ("fingerprint: %s", (FINGERPRINT,), FINGERPRINT),
    ],
)
def test_arguments_are_redacted_whole(lines, message, args, expected):
    logger, text = lines
    logger.info(message, *args)
    assert expected in text()


def test_names_the_apps_code_logs_are_left_out():
    formatter = redact.RedactingFormatter("%(message)s", redact.Redactor(ENV))

    def text(name, message, *args):
        record = logging.LogRecord(name, 20, "", 0, message, args, None)
        return formatter.format(record)

    line = text("wlib.archive", "Renamed %d in %s: %s", 2, "Game.zip", "G/a:b -> G/a_b")
    assert line == "Renamed 2 in <name>: <name>"
    for name in ("Secret Game.7z", "Secret Game.7z.001", "Secret Game.zip.001"):
        assert text("wlib.archive", "No room for %s", name) == "No room for <name>"
    assert text("core.game_mods", "%s with 7-Zip %s", "x.rpy", "21.06") == (
        "<name> with 7-Zip 21.06"
    )


def test_an_operation_or_error_that_names_a_file_is_left_out():
    redactor = redact.Redactor(ENV)

    class Named(Exception):
        pass

    for message in ("Mods/Secret Girl.pak is missing.", "Secret Girl.pak is gone"):
        assert redactor.arg(Named(message), names=True) == "<Named>"
    # Its other text says what went wrong: kept, and searched for folders later.
    kept = Named("7-Zip stopped at /library/Secret Game with code 2")
    assert redactor.arg(kept, names=True) is kept
    assert redactor.arg(7, names=True) == 7


def test_free_text_is_searched_too(lines):
    logger, text = lines
    logger.error(
        "Failed: %s", OSError(13, "Permission denied", "/library/Secret Game/g.exe")
    )
    logger.info(
        "Fetching https://mega.nz/file/abc#KEY and magnet:?xt=urn:btih:1 from"
        + " http://nas.lan:7841/v1, 10.0.0.5 or 127.0.0.1; /home/alice/games"
    )
    out = text()
    assert "Secret" not in out and "'<library>/…'" in out
    assert "KEY" not in out and "https://mega.nz/<…>" in out
    assert "magnet:<…>" in out and "btih" not in out
    assert "nas.lan" not in out and "http://<host>:7841/<…>" in out
    assert "10.0.0.5" not in out and "127.0.0.1" in out
    assert "alice" not in out and "/home/<user>/games" in out


def test_tracebacks_keep_the_workers_own_files(lines):
    logger, text = lines
    try:
        open("/library/Secret Game/missing.exe")  # noqa: SIM115
    except OSError:
        logger.exception("Placing job %s failed", "j1")
    out = text()
    assert "Secret" not in out
    assert '"<wlib>/tests/test_worker_redact.py"' in out
    assert os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in out


def test_the_code_is_not_logged(tmp_path, caplog):
    caplog.set_level(logging.INFO, "wlib.worker")
    environ = {**ENV, "WLIB_WORKER_STATE": str(tmp_path)}
    found = pairing.from_environment(environ)
    pairing.log_code(environ, found)
    assert "wlib-worker:" not in caplog.text
    assert "WLIB_WORKER_REDACT_LOGS" in caplog.text
    # Shown at the first start without it.
    caplog.clear()
    pairing.log_code({**environ, "WLIB_WORKER_REDACT_LOGS": "false"}, found)
    assert "wlib-worker:" in caplog.text


@pytest.mark.parametrize(
    ("value", "on"), [("true", True), ("1", True), ("", False), ("false", False)]
)
def test_the_setting(value, on):
    assert redact.enabled({"WLIB_WORKER_REDACT_LOGS": value}) is on


def test_a_path_with_an_apostrophe_is_covered(lines):
    logger, text = lines
    logger.warning("Could not read %r", "/library/Eve's Secret/game.sh")
    assert "Secret" not in text()

# SPDX-License-Identifier: GPL-3.0-or-later
"""An extraction tool the system kills: 7-Zip prints no error then, so the
message must not be its banner."""

from __future__ import annotations

import subprocess
import sys

import pytest

import core.archive_install as ai
from core import unpack_memory

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="processes end by signals on POSIX only"
)

# 7-Zip's output up to the moment the out-of-memory killer ended it.
BANNER = """
7-Zip 25.01 (x64) : Copyright (c) 1999-2025 Igor Pavlov : 2025-08-03

 64-bit locale=C.UTF-8 Threads:6 OPEN_MAX:1024, ASM

Scanning the drive for archives:
1 file, 1286670229 bytes (1228 MiB)

Extracting archive: /mnt/fctemp/game.7z
"""


def _listing(method: str) -> str:
    return f"Path = game.7z\nType = 7z\nMethod = {method}\n\nPath = Game.exe\nMethod = {method}\n"


def _killed(returncode: int = -9) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["7z", "x"], returncode, BANNER, "")


def test_a_killed_seven_zip_says_memory_and_how_much():
    error = ai._killed_failure(  # pyright: ignore[reportPrivateUsage]
        _killed(), "Extraction failed", "/usr/bin/7z", 1536 << 20
    )
    assert error is not None
    message = str(error)
    assert "ran out of memory" in message and "SIGKILL" in message
    assert "about 1.5 GiB of memory" in message
    assert "Copyright" not in message


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("BCJ2 LZMA2:384m LZMA:20", "about 384 MiB"),
        ("LZMA:30", "about 1.0 GiB"),
        ("LZMA2:24", ""),  # 16 MiB: memory is not what failed
        ("Copy", ""),
    ],
)
def test_the_dictionary_sets_the_memory(method, expected):
    need = unpack_memory.dictionary_size(_listing(method))
    error = ai._killed_failure(  # pyright: ignore[reportPrivateUsage]
        _killed(), "Extraction failed", "7z", need
    )
    assert error is not None
    if expected:
        assert expected in str(error)
    else:
        assert "needs about" not in str(error)


def test_other_signals_and_exit_codes():
    error = ai._killed_failure(  # pyright: ignore[reportPrivateUsage]
        _killed(-15), "Extraction failed", "/usr/bin/7z", 0
    )
    assert str(error) == "Extraction failed: 7z was stopped (SIGTERM)."
    assert (
        ai._killed_failure(  # pyright: ignore[reportPrivateUsage]
            _killed(2), "Extraction failed", "7z", 0
        )
        is None
    )


def test_extraction_reports_the_kill(tmp_path, monkeypatch):
    archive = tmp_path / "game.7z"
    _ = archive.write_bytes(b"7z")

    def run(tool, args, env):
        return _killed()

    monkeypatch.setattr(ai, "_run_tool", run)

    def entries(tool, path, links, *, password, listing):
        listing.append(_listing("LZMA2:2g"))
        return ["Game.exe"]

    monkeypatch.setattr(ai, "list_tool_entries", entries)
    monkeypatch.setattr(unpack_memory, "measure", lambda *_: None)
    with pytest.raises(ai.ArchiveInstallError) as caught:
        _ = ai.extract_with_tool("7z", str(archive), str(tmp_path / "out"))
    assert "about 2.0 GiB of memory" in str(caught.value)

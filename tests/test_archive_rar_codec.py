# SPDX-License-Identifier: GPL-3.0-or-later
"""RAR archives and 7-Zip builds without the RAR codec."""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import core.archive_install as ai

FIXTURES = Path(__file__).parent / "fixtures" / "rar"
COMPRESSED = FIXTURES / "compressed-rar5.rar"
STORED = FIXTURES / "stored-rar5.rar"
DATA_SHA256 = "d01b2323b9f6a89e4ccfc230d648f05241a2464b4fe106ca724727b5c49d2812"

# `7z i` of Debian's 7zip with and without 7zip-rar, cut down. The formats
# list RAR either way; only the codecs tell.
_INFO_HEAD = """
7-Zip 23.01 (x64) : Copyright (c) 1999-2023 Igor Pavlov : 2023-06-20

Libs:
 0 : 23.01 : /usr/lib/7zip/7z.so

Formats:
 0 C...F..........c.a.m+.. w...0  7z       7z            7 z BC AF ' 1C
 0  ......................  Rar      rar r00   R a r ! 1A 07 00
 0  ......................  Rar5     rar r00   R a r ! 1A 07 01 00

Codecs:
 0  EDF  6F10701 7zAES
 0  ED     30101 LZMA
"""
_INFO_TAIL = """
Hashers:
      4        1 CRC32
"""
INFO_WITHOUT_RAR = _INFO_HEAD + _INFO_TAIL
INFO_WITH_RAR = (
    _INFO_HEAD
    + """ 1   D     40301 Rar1
 1   D     40303 Rar3
 1   D     40305 Rar5
"""
    + _INFO_TAIL
)
# p7zip 16.02 prints no Hashers section after the codecs.
INFO_P7ZIP_WITH_RAR = """
Codecs:
 0  ED     30101 LZMA
 1   D     40305 Rar5
"""


@pytest.fixture(autouse=True)
def _fresh_codec_cache(monkeypatch):
    monkeypatch.setattr(ai, "_RAR_CODEC_CACHE", {})


def _no_flatpak(monkeypatch):
    monkeypatch.setattr(ai, "is_flatpak", lambda: False)
    monkeypatch.setattr(ai, "_is_windows", lambda _p=None: False)


def _which(monkeypatch, mapping):
    monkeypatch.setattr(ai, "host_which", mapping.get)


def _rar_codec(monkeypatch, tools):
    monkeypatch.setattr(ai, "seven_zip_reads_rar", lambda tool: tool in tools)


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (INFO_WITHOUT_RAR, False),
        (INFO_WITH_RAR, True),
        (INFO_P7ZIP_WITH_RAR, True),
        ("", False),
    ],
)
def test_codecs_section_decides_rar(info, expected):
    assert ai._codecs_list_rar5(info) is expected


def test_codec_check_runs_seven_zip_once_per_tool(monkeypatch):
    calls = []

    def run_tool(tool, args, env):
        calls.append((tool, list(args)))
        return subprocess.CompletedProcess([tool, *args], 0, INFO_WITH_RAR, "")

    monkeypatch.setattr(ai, "_run_tool", run_tool)
    assert ai.seven_zip_reads_rar("/usr/bin/7z")
    assert ai.seven_zip_reads_rar("/usr/bin/7z")
    assert calls == [("/usr/bin/7z", ["i"])]


def test_codec_check_counts_a_tool_that_fails_to_run_as_without(monkeypatch):
    def run_tool(tool, args, env):
        raise OSError("gone")

    monkeypatch.setattr(ai, "_run_tool", run_tool)
    assert not ai.seven_zip_reads_rar("/usr/bin/7z")


def test_bundled_seven_zip_has_the_codec(monkeypatch):
    def run_tool(tool, args, env):
        raise AssertionError("not run")

    monkeypatch.setattr(ai, "_run_tool", run_tool)
    assert ai.seven_zip_reads_rar(ai.BUNDLED_7ZZ)


def test_rar_prefers_unrar_over_seven_zip_without_the_codec(monkeypatch):
    _no_flatpak(monkeypatch)
    _which(monkeypatch, {"7z": "/usr/bin/7z", "unrar": "/usr/bin/unrar"})
    _rar_codec(monkeypatch, set())
    assert ai.detect_archive_tool("/g/game.rar") == ("/usr/bin/unrar", None)


def test_rar_uses_the_first_seven_zip_with_the_codec(monkeypatch):
    _no_flatpak(monkeypatch)
    _which(
        monkeypatch,
        {"7zz": "/usr/bin/7zz", "7z": "/usr/bin/7z", "unrar": "/usr/bin/unrar"},
    )
    _rar_codec(monkeypatch, {"/usr/bin/7z"})
    assert ai.detect_archive_tool("/g/game.rar") == ("/usr/bin/7z", None)


def test_rar_falls_back_to_seven_zip_without_the_codec(monkeypatch, caplog):
    # It still unpacks RAR archives stored without compression.
    _no_flatpak(monkeypatch)
    _which(monkeypatch, {"7z": "/usr/bin/7z"})
    _rar_codec(monkeypatch, set())
    with caplog.at_level(logging.WARNING, logger="wlib.archive"):
        assert ai.detect_archive_tool("/g/game.rar") == ("/usr/bin/7z", None)
    assert "no RAR codec" in caplog.text


def test_rar_prefers_bsdtar_over_seven_zip_without_the_codec(monkeypatch):
    _no_flatpak(monkeypatch)
    _which(monkeypatch, {"7z": "/usr/bin/7z", "bsdtar": "/usr/bin/bsdtar"})
    _rar_codec(monkeypatch, set())
    assert ai.detect_archive_tool("/g/game.rar") == ("/usr/bin/bsdtar", None)


def test_password_rar_with_bsdtar_uses_seven_zip_without_the_codec(monkeypatch):
    _no_flatpak(monkeypatch)
    _which(monkeypatch, {"7z": "/usr/bin/7z", "bsdtar": "/usr/bin/bsdtar"})
    _rar_codec(monkeypatch, set())
    assert ai.detect_archive_tool("/g/game.rar", password="pw") == (
        "/usr/bin/7z",
        None,
    )


def test_seven_zip_archives_do_not_check_the_rar_codec(monkeypatch):
    _no_flatpak(monkeypatch)
    _which(monkeypatch, {"7z": "/usr/bin/7z", "unrar": "/usr/bin/unrar"})

    def no_check(_tool):
        raise AssertionError("not checked")

    monkeypatch.setattr(ai, "seven_zip_reads_rar", no_check)
    assert ai.detect_archive_tool("/g/game.7z") == ("/usr/bin/7z", None)


def test_rar_with_no_tool_names_unrar(monkeypatch):
    _no_flatpak(monkeypatch)
    _which(monkeypatch, {})
    tool, error = ai.detect_archive_tool("/g/game.rar")
    assert tool is None
    assert error is not None and "unrar" in error and "RAR support" in error


def _unsupported(count, kind="Rar5"):
    stderr = "\n".join(
        f"ERROR: Unsupported Method : Game/file{i}.txt" for i in range(count)
    )
    return subprocess.CompletedProcess(
        ["7z"], 2, f"Path = game.rar\nType = {kind}\n", stderr + "\n"
    )


def test_missing_rar_codec_error_is_one_short_line():
    message = str(ai._tool_failure(_unsupported(300), "Extraction failed"))
    assert "\n" not in message
    assert "file0" not in message
    assert "no RAR codec" in message and "300 files" in message
    assert "unrar" in message and "7zip-rar" in message


def test_missing_codec_error_for_one_file():
    message = str(ai._tool_failure(_unsupported(1), "Extraction failed"))
    assert "could not unpack 1 file." in message


def test_other_per_file_errors_are_counted_by_reason():
    completed = subprocess.CompletedProcess(
        ["7z"],
        2,
        "Type = 7z\n",
        "ERROR: CRC Failed : a.txt\nERROR: CRC Failed : b.txt\n"
        "ERROR: CRC Failed : c.txt\nERROR: Data Error : d.txt\n",
    )
    message = str(ai._tool_failure(completed, "Extraction failed"))
    assert message == (
        "Extraction failed (CRC Failed: a.txt and 2 more files; Data Error: d.txt)"
    )


def test_unsupported_method_outside_rar_keeps_the_tool_detail():
    message = str(ai._tool_failure(_unsupported(3, "7z"), "Extraction failed"))
    assert message == (
        "Extraction failed (Unsupported Method: Game/file0.txt and 2 more files)"
    )


def test_long_tool_output_is_cut():
    completed = subprocess.CompletedProcess(
        ["unrar"], 3, "", "\n".join(f"line {i}" for i in range(10))
    )
    message = str(ai._tool_failure(completed, "Extraction failed"))
    assert message == (
        "Extraction failed (line 0; line 1; line 2; line 3; 6 more lines)"
    )


def test_support_gaps_name_rar_without_unrar_or_codec(monkeypatch):
    _which(monkeypatch, {"7z": "/usr/bin/7z"})
    _rar_codec(monkeypatch, set())
    assert ai.archive_support_gaps() == [
        ".rar archives: install unrar, or the RAR codec for 7-Zip."
    ]


def test_support_gaps_empty_with_seven_zip_and_unrar(monkeypatch):
    _which(monkeypatch, {"7z": "/usr/bin/7z", "unrar": "/usr/bin/unrar"})
    _rar_codec(monkeypatch, set())
    assert ai.archive_support_gaps() == []


def test_support_gaps_without_any_tool(monkeypatch):
    _which(monkeypatch, {})
    gaps = ai.archive_support_gaps()
    assert len(gaps) == 2
    assert gaps[0].startswith(".7z archives") and gaps[1].startswith(".rar")


# -- real tools ----------------------------------------------------------


def _check_game(staging: Path):
    game = staging / "Game"
    assert (game / "game.sh").read_text() == "#!/bin/sh\necho hi\n"
    data = (game / "data.txt").read_bytes()
    assert hashlib.sha256(data).hexdigest() == DATA_SHA256


def _seven_zip():
    return shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")


def test_compressed_rar5_installs_with_the_tool_wlib_picks(tmp_path):
    tool, error = ai.detect_archive_tool(str(COMPRESSED), library_folder=str(tmp_path))
    if tool is None:
        pytest.skip(f"no RAR tool: {error}")
    seven_zip = "unrar" not in tool and "bsdtar" not in tool
    if seven_zip and not ai.seven_zip_reads_rar(tool):
        pytest.skip("only a 7-Zip without the RAR codec is installed")
    staging = tmp_path / "staging"
    ai.extract_archive(str(COMPRESSED), str(staging), library_folder=str(tmp_path))
    _check_game(staging)


@pytest.mark.parametrize("name", ["unrar", "bsdtar", "7z"])
def test_compressed_rar5_with_each_tool_that_reads_it(tmp_path, name):
    tool = shutil.which(name)
    if tool is None:
        pytest.skip(f"{name} is not installed")
    if name == "7z" and not ai.seven_zip_reads_rar(tool):
        pytest.skip("this 7z has no RAR codec")
    staging = tmp_path / "staging"
    _ = ai.extract_with_tool(tool, str(COMPRESSED), str(staging))
    _check_game(staging)


def test_seven_zip_without_the_codec_fails_compressed_rar5_briefly(tmp_path):
    tool = _seven_zip()
    if tool is None:
        pytest.skip("7-Zip is not installed")
    if ai.seven_zip_reads_rar(tool):
        pytest.skip("this 7-Zip has the RAR codec")
    with pytest.raises(ai.ArchiveInstallError) as failure:
        _ = ai.extract_with_tool(tool, str(COMPRESSED), str(tmp_path / "staging"))
    message = str(failure.value)
    assert "no RAR codec" in message and "\n" not in message


def test_stored_rar5_extracts_with_any_seven_zip(tmp_path):
    tool = _seven_zip()
    if tool is None:
        pytest.skip("7-Zip is not installed")
    staging = tmp_path / "staging"
    _ = ai.extract_with_tool(tool, str(STORED), str(staging))
    _check_game(staging)


@pytest.mark.skipif(sys.platform == "win32", reason="Debian's alternatives link")
def test_unrar_free_is_no_unrar(monkeypatch, tmp_path):
    tool = tmp_path / "unrar-free"
    tool.write_text("")
    (tmp_path / "unrar").symlink_to(tool)
    _which(
        monkeypatch,
        {"unrar": str(tmp_path / "unrar"), "bsdtar": "/usr/bin/bsdtar"},
    )
    assert ai.detect_archive_tool("/g/game.rar") == ("/usr/bin/bsdtar", None)
    assert any("rar" in gap for gap in ai.archive_support_gaps())

# SPDX-License-Identifier: GPL-3.0-or-later
"""Seeing the worker's changes through a network share."""

import os
import sys
import tempfile

import pytest

from core.remote.share_cache import slow_close_mounts, wait_until_seen


def test_waits_until_the_paths_are_seen(tmp_path):
    made = tmp_path / "Game"
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            made.mkdir()

    assert wait_until_seen([str(made), ""], sleep=sleep) is True
    assert len(slept) == 3


def test_gives_up_after_the_timeout(tmp_path, caplog):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    missing = str(tmp_path / "never")
    assert (
        wait_until_seen([missing], timeout=1, sleep=sleep, clock=lambda: now[0])
        is False
    )
    assert missing in caplog.text


MOUNTINFO = """\
22 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw
40 22 0:50 / /mnt/nas rw,relatime - cifs //nas/games rw,vers=3.1.1,cache=strict,actimeo=1,closetimeo=1
41 22 0:51 / /mnt/fast rw,relatime - cifs //nas/fast rw,vers=3.1.1,actimeo=1,closetimeo=0
42 22 0:52 / /mnt/nfs rw,relatime - nfs4 nas:/games rw,vers=4.2
43 22 0:53 / /mnt/old\\040games rw,relatime - smb3 //nas/old rw,closetimeo=5
"""


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads the Linux mount table"
)
def test_finds_smb_mounts_that_keep_closed_files_open(tmp_path):
    info = tmp_path / "mountinfo"
    info.write_text(MOUNTINFO)
    folders = [
        "/mnt/nas/Games",
        "/mnt/nas",
        "/mnt/fast/Games",
        "/mnt/nfs/Games",
        "/home/me/Games",
        "/mnt/old games/x",
        "/mnt/nasty",
    ]
    assert slow_close_mounts(folders, mountinfo=str(info)) == [
        "/mnt/nas/Games",
        "/mnt/nas",
        "/mnt/old games/x",
    ]


def test_without_mountinfo_nothing_is_named(tmp_path):
    assert slow_close_mounts(["/mnt/nas"], mountinfo=str(tmp_path / "none")) == []


@pytest.mark.parametrize("ended_by", ["listing", "change"])
def test_a_mount_that_remembers_a_missing_name_is_asked_again(
    tmp_path, monkeypatch, ended_by
):
    """An NFS mount whose listing has the folder while lstat() says it is not
    there, because it was asked for before the worker made it."""
    game = tmp_path / "Game"
    exe = game / "v2" / "index.html"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    forgot = []
    listdir, lexists, remove = os.listdir, os.path.lexists, os.remove

    def stale(path):
        return not forgot and str(path).startswith(str(exe.parent))

    def listed(path):
        if stale(path):
            raise FileNotFoundError(path)
        names = listdir(path)
        if ended_by == "listing" and str(path) == str(game):
            forgot.append(path)
        return names

    def removed(path):
        remove(path)
        if os.path.dirname(path) == str(game):
            forgot.append(path)

    monkeypatch.setattr(os, "listdir", listed)
    monkeypatch.setattr(os, "remove", removed)
    monkeypatch.setattr(os.path, "lexists", lambda p: not stale(p) and lexists(p))
    slept = []
    assert wait_until_seen([str(exe.parent), str(exe)], sleep=slept.append)
    assert slept == [] and len(forgot) >= 1
    assert listdir(game) == ["v2"]


def test_a_folder_that_is_really_missing_is_not_changed(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(tempfile, "mkstemp", lambda **_: pytest.fail("wrote a file"))

    def sleep(seconds):
        now[0] += seconds

    missing = str(tmp_path / "Game" / "v2")
    assert not wait_until_seen([missing], timeout=3, sleep=sleep, clock=lambda: now[0])

# SPDX-License-Identifier: GPL-3.0-or-later
import sys

if sys.argv[1:] == ["--torrent-helper"]:
    # The torrent engine's own process (core/downloads/torrents.py).
    from core.downloads.torrent_helper import run

    sys.exit(run())

from worker.main import main

sys.exit(main(sys.argv[1:]))

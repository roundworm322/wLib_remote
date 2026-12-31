# SPDX-License-Identifier: GPL-3.0-or-later
"""wLib's tests of mods in an update again, on a copy of the library (library_copies.py)."""

from library_copies import on_copies, only_installs
from test_game_mods_update import *  # noqa: F403

only_installs(globals())
installs_on_copies = on_copies("test_game_mods_update")

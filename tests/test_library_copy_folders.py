# SPDX-License-Identifier: GPL-3.0-or-later
"""wLib's tests of torrent folders again, on a copy of the library (library_copies.py)."""

from library_copies import on_copies, only_installs
from test_archive_install_folder import *  # noqa: F403

only_installs(globals())
installs_on_copies = on_copies("test_archive_install_folder")

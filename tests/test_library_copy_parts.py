# SPDX-License-Identifier: GPL-3.0-or-later
"""wLib's tests of parts and versions again, on a copy of the library (library_copies.py)."""

from library_copies import on_copies, only_installs
from test_archive_install_parts import *  # noqa: F403

only_installs(globals())
installs_on_copies = on_copies("test_archive_install_parts")

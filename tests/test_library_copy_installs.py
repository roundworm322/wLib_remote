# SPDX-License-Identifier: GPL-3.0-or-later
"""wLib's tests of installs again, on a copy of the library (library_copies.py)."""

from library_copies import on_copies, only_installs
from test_archive_install import *  # noqa: F403

# Not about installs through the library, or changes it while one runs, which
# test_library_copy.py has for the copy.
del test_permission_pass_repairs_special_bits_and_unreadable_files  # noqa: F821
del test_install_puts_only_a_new_game_in_collections  # noqa: F821

only_installs(globals())
installs_on_copies = on_copies("test_archive_install")

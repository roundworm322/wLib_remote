# SPDX-License-Identifier: GPL-3.0-or-later
"""Where the remote worker plugs into wLib's own modules.

wLib's modules that do the work do not import core/remote. A few of them have
a hook instead: a module-level callable (or object) that is None until
install() fills it in, when the
app starts (ApiBase.__init__). Each hook first asks whether the worker serves
the folder in question, and answers "not mine" (None or False) when no worker
is set up, when it does not serve that folder, or when it cannot be reached
for a folder outside the ones it served when last reached. The module then
does what it did before the worker existed.

    core/archive_install.py  remote_trash_delete  delete a .wlib-trash-* folder
                                                  on the worker
    core/storage_usage.py    remote_measure       measure a folder for the
                                                  Storage page on the worker
    core/game_files.py       remote_move          copy a game between two
                                                  served folders on the worker
                             remote_move_discard  remove a move copy that a
                                                  crash left behind
    core/mod_operations.py   remote_operations    the mod operations (an
                                                  object, not a callable):
                                                  core/remote/mods.py runs
                                                  each on the worker when it
                                                  serves the game folder
    core/downloads/roots.py  fixed_roots          set by worker/main.py only:
                                                  the worker has no settings
                                                  database for its roots

The other ways the worker joins in are ordinary calls, made where they are
needed (see docs/remote-worker.md):

- installs: core/api_mixins/downloads.py runs core/remote/installs.installer(),
  which is install_archive() unless a worker is set up;
- downloads: the download queue has one more worker kind, NAS_KIND
  (core/downloads/nas.py).
"""

from __future__ import annotations


def install() -> None:
    """Fill in every hook. Safe to call more than once."""
    from core import archive_install, game_files, mod_operations, storage_usage
    from core.remote import installs, mods, moves, storage

    archive_install.remote_trash_delete = installs.delete_trash_on_worker
    storage_usage.remote_measure = storage.measure_on_worker
    game_files.remote_move = moves.move_on_worker
    game_files.remote_move_discard = moves.discard_on_worker
    mod_operations.remote_operations = mods.OPERATIONS

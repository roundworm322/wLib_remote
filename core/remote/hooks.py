# SPDX-License-Identifier: GPL-3.0-or-later
"""Where the remote worker plugs into wLib's own modules.

wLib's modules that do the work ask find() for a function of core/remote. It
returns None until the app fills in `load` (ApiBase.__init__), and always in
the worker, which runs the same modules. Each function first asks whether the
worker serves the folder in question, and answers "not mine" (None or False)
when no worker is set up, when it does not serve that folder, or when it
cannot be reached for a folder outside the ones it served when last reached.
The module then does what it did before the worker existed.

    core/archive_install.py  delete_trash     delete a .wlib-trash-* folder on
                                              the worker
    core/storage_usage.py    measure          measure a folder for the Storage
                                              page on the worker
    core/game_files.py       serves_move      whether the worker would move a
                                              folder (and so measures it)
                             move             copy a game between two served
                                              folders on the worker
                             discard_move     remove a move copy that a crash
                                              left behind
    core/mod_operations.py   mod_operations   the mod operations (an object,
                                              not a function), which run on
                                              the worker when it serves the
                                              game folder

This module imports nothing, so those modules load as fast as before and are
in no import cycle with core/remote.

The other ways the worker joins in are ordinary calls, made where they are
needed (see docs/remote-worker.md):

- installs: core/api_mixins/downloads.py runs core/remote/installs.installer(),
  which is install_archive() unless a worker is set up;
- downloads: the download queue has one more worker kind, NAS_KIND
  (core/downloads/nas.py).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

# Returns the functions by name; called at the first use of one, not at start.
load: Callable[[], Mapping[str, object]] | None = None


def find(name: str) -> object | None:
    return load()[name] if load is not None else None

# SPDX-License-Identifier: GPL-3.0-or-later
"""Run wLib's own install tests the way the remote worker installs: each
install_archive() works on a copy of the library (core/remote/library_copy.py),
and the library gets only what it changed."""

import functools
import inspect
import json
import os
import sys

import pytest

import core.archive_install as ai
import core.database as database
from core.remote import library_copy


def only_installs(names):
    """Leave out the star-imported tests that install nothing."""
    for name, value in list(names.items()):
        if (
            name.startswith("test_")
            and inspect.isfunction(value)
            and value.__module__ != names["__name__"]
            and "install" not in inspect.getsource(value)
        ):
            del names[name]


def on_copies(source):
    """A fixture that does this for the tests of the module named `source`."""

    @pytest.fixture(autouse=True)
    def installs_on_copies(tmp_path_factory, monkeypatch):
        real = ai.install_archive
        signature = inspect.signature(real)

        @functools.wraps(real)
        def install(*args, **kwargs):
            try:
                given = signature.bind(*args, **kwargs).arguments
            except TypeError:
                given = None
            if given is None or not os.path.exists(database.DB_PATH):
                return real(*args, **kwargs)  # The test expects it to fail.
            game_id = given.get("game_id")
            path = str(tmp_path_factory.mktemp("copy") / "library.db")
            library = _sent(library_copy.export(game_id))
            library_copy.create(path, library, library["library_folders"])
            before = library_copy.read(path)
            with library_copy.opened(path):
                result = real(*args, **kwargs)
            changes = _sent(library_copy.diff(before, library_copy.read(path)))
            assert changes, "the install did not use the copy"
            ids = library_copy.apply(os.path.dirname(path), game_id, changes)
            return library_copy.renumbered(_sent(result), ids)

        monkeypatch.setattr(ai, "install_archive", install)
        module = sys.modules[source]
        if hasattr(module, "install_archive"):
            monkeypatch.setattr(module, "install_archive", install)

    return installs_on_copies


def _sent(value):
    return json.loads(json.dumps(value))

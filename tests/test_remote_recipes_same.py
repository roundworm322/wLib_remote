# SPDX-License-Identifier: GPL-3.0-or-later
"""The install recipe tests again, with the game served by a remote worker."""

import os

import pytest
from mods_worker import app_env, serving
from test_recipe_apply import *  # noqa: F403
from test_recipe_apply import env as _local_env


@pytest.fixture(name="env")
def env(tmp_path, monkeypatch):
    local = app_env(_local_env, tmp_path, monkeypatch)
    with serving([os.path.dirname(local[2])]) as jobs:
        yield local
        assert jobs.claims._held == {}

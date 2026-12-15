# SPDX-License-Identifier: GPL-3.0-or-later
"""The Mods tab's own tests again, with the library served by an install worker.

The tests of test_api_game_mods.py must pass unchanged: where the files are
renamed must not be visible to the app.
"""

import pytest
from mods_worker import serving
from test_api_game_mods import *  # noqa: F403
from test_api_game_mods import env as _local_env

# The repair runs in the background there (test_remote_mods.py).
del test_api_start_undoes_a_leftover_change  # noqa: F821


@pytest.fixture(name="env")
def env(tmp_path, monkeypatch):
    local = _local_env.__wrapped__(tmp_path, monkeypatch)
    with serving([local[1]]) as jobs:
        yield local
        assert jobs.mods._busy == {}

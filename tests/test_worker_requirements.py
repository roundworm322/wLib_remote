# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker image's requirements follow uv.lock."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_worker_requirements_match_the_lock():
    spec = importlib.util.spec_from_file_location(
        "worker_requirements", ROOT / "scripts" / "worker_requirements.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    expected = module.requirements((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert (ROOT / "worker" / "requirements.txt").read_text() == expected, (
        "Run: python scripts/worker_requirements.py"
    )

# SPDX-License-Identifier: GPL-3.0-or-later
"""The remote worker's route table (worker/server.py ROUTES)."""

import pytest

from worker.server import ROUTES, _route, _segments


def _found(method: str, path: str) -> tuple[int, list[str]] | None:
    found = _route(method, _segments(path))
    return None if found is None else (found[0], found[2])


def test_routes_are_unique():
    keys = [(method, path) for method, path, _status, _handler in ROUTES]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/v1/hello", (200, [])),
        ("GET", "/v1/hello?x=1", (200, [])),
        ("POST", "/v1/jobs/place", (202, [])),
        ("GET", "/v1/jobs/abc", (200, ["abc"])),
        ("POST", "/v1/jobs/abc/confirm", (200, ["abc"])),
        ("POST", "/v1/moves/discard", (202, [])),
        ("POST", "/v1/moves/m1/commit", (200, ["m1"])),
        ("POST", "/v1/downloads/d1/seed", (200, ["d1", "seed"])),
        ("POST", "/v1/mods/op/cancel", (200, ["op"])),
    ],
)
def test_requests_reach_their_route(method, path, expected):
    assert _found(method, path) == expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/hello"),  # wrong method
        ("GET", "/v1/jobs/abc/confirm"),
        ("POST", "/v1/jobs/abc/explode"),  # unknown action
        ("POST", "/v1/moves/m1/explode"),
        ("POST", "/v1/mods/op/start"),
        ("GET", "/v1"),
        ("GET", "/v2/hello"),
    ],
)
def test_other_requests_are_not_found(method, path):
    assert _found(method, path) is None

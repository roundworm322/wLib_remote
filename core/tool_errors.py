# SPDX-License-Identifier: GPL-3.0-or-later
"""The error output of an archive tool, short enough for a message."""

from __future__ import annotations

import re

# 7-Zip prints one "ERROR: <reason> : <member>" line for each failed member.
_MEMBER_ERROR_RE = re.compile(r"^ERROR:\s*(?P<reason>[^:]+?)\s+:\s+(?P<member>.+)$")
_TOOL_DETAIL_LINES = 4


def short_tool_detail(detail: str) -> str:
    """A tool's error output on one short line: per-member errors become one
    entry for each reason, with the first member and a count."""
    entries: list[tuple[str, list[str] | None]] = []
    reasons: dict[str, list[str]] = {}
    for line in detail.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _MEMBER_ERROR_RE.match(stripped)
        if match is None:
            entries.append((stripped, None))
            continue
        members = reasons.get(match["reason"])
        if members is None:
            members = reasons[match["reason"]] = []
            entries.append((match["reason"], members))
        members.append(match["member"])
    short: list[str] = []
    for text, members in entries:
        if members is None:
            short.append(text)
        elif len(members) == 1:
            short.append(f"{text}: {members[0]}")
        else:
            more = len(members) - 1
            files = "file" if more == 1 else "files"
            short.append(f"{text}: {members[0]} and {more} more {files}")
    if len(short) > _TOOL_DETAIL_LINES:
        rest = len(short) - _TOOL_DETAIL_LINES
        short = [*short[:_TOOL_DETAIL_LINES], f"{rest} more lines"]
    return "; ".join(short)

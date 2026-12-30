# SPDX-License-Identifier: GPL-3.0-or-later
"""Which archives this machine cannot extract, for the worker's log and hello."""

from __future__ import annotations

import importlib

from core import archive_install
from core.archive_formats import TAR_COMPRESSION_MODULES
from core.host_platform import host_which

# The answers of seven_zip_reads_rar(), by tool path.
_RAR_CODEC_CACHE: dict[str, bool] = {}


def seven_zip_reads_rar(tool: str) -> bool:
    """archive_install._seven_zip_unpacks_rar(), run once for each tool: the remote worker
    reports its tools with every hello."""
    if tool not in _RAR_CODEC_CACHE:
        _RAR_CODEC_CACHE[tool] = archive_install._seven_zip_unpacks_rar(tool)  # pyright: ignore[reportPrivateUsage]
    return _RAR_CODEC_CACHE[tool]


def _seven_zips() -> list[str]:
    """This machine's 7-Zip programs, the preferred one first."""
    return [found for name in ("7zz", "7z", "7za") if (found := host_which(name))]


def archive_support_gaps() -> list[str]:
    """The archives this machine cannot extract, one sentence each.

    The remote worker logs these when it starts and reports them to apps, so
    a missing tool shows before an install fails on it.
    """
    gaps: list[str] = []
    seven_zips = _seven_zips()
    if not seven_zips:
        seven_zip_gap = (
            ".7z archives, zips split into parts and zips with uncommon "
            "compression: install 7-Zip."
        )
        gaps.append(seven_zip_gap)
    unrar = archive_install._unrar()  # pyright: ignore[reportPrivateUsage]
    if not unrar and not any(seven_zip_reads_rar(tool) for tool in seven_zips):
        gaps.append(".rar archives: install unrar, or the RAR codec for 7-Zip.")
    for module in sorted(set(TAR_COMPRESSION_MODULES.values())):
        try:
            _ = importlib.import_module(module)
        except ImportError:
            gaps.append(f"tar archives compressed with {module}: Python lacks it.")
    return gaps

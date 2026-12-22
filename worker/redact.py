# SPDX-License-Identifier: GPL-3.0-or-later
"""WLIB_WORKER_REDACT_LOGS: a log that can be shared as it is.

With it on, the log names no file or folder, address, host name, download
link or connection code:

    paths       <library>/…, <inbox>/…, <downloads>/…, <state>/…, <path>
                (a game's folder or archive name says what is in the library)
    addresses   <ip> (loopback and 0.0.0.0 stay: they explain setup errors)
    host names  <host> (WLIB_WORKER_NAME, the host of WLIB_WORKER_ADDRESS)
    links       their site only: https://mega.nz/<…> (a link can hold a key)
    the code    not logged at all: `python -m worker code` prints it

Kept: times, levels, job and download ids, error reasons, the certificate
fingerprint (the apps show it too; it is no secret) and tracebacks, with the
worker's own files as <wlib>/core/… and Python's as <python>/….

Arguments are redacted before the message is put together, so a game folder
with spaces in its name goes whole; the finished line (tracebacks included)
is searched again for whatever came in an exception's text.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import sys
from collections.abc import Mapping
from typing import override

from worker.common import configured_folders


_ELLIPSIS = "…"
_CODE = re.compile(r"wlib-worker:[A-Za-z0-9_-]+")
_MAGNET = re.compile(r"""magnet:\?[^\s"'<>]*""", re.IGNORECASE)
_URL = re.compile(r"""\b((?:https?|wss?|ftp)://[^\s/"'<>?#]+)([^\s"'<>]*)""", re.I)
_QUOTED = re.compile(r"""(['"])(/(?:(?!\1)[^\n])*)\1""")
# A file name or relative path among the arguments of a log call.
_NAME = re.compile(r"[\\/]|\.[A-Za-z]\w{0,4}$")
# The same inside a longer text, once its absolute paths became labels.
_NAMED = re.compile(r"[\\/]|\.[A-Za-z]\w{0,4}\b")
_LABEL = re.compile(r"<[^<>]*>(?:/[^\s'\"]*)?")
_HOME = re.compile(r"(?<![\w./-])(/home|/Users)/[^/\s'\"]+")
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
# The end of a path in an exception's text, where no quotes mark it.
_TAIL = r"(?:/[^\n'\",;:]*)?"


def _ip(text: str) -> str:
    """`text` when it is no address, or one that says nothing about the network."""
    try:
        address = ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return text
    return text if address.is_loopback or address.is_unspecified else "<ip>"


def _numbered(label: str, folders: list[str]) -> list[tuple[str, str]]:
    return [
        (folder, f"<{label}>" if index == 0 else f"<{label} {index + 1}>")
        for index, folder in enumerate(folders)
    ]


class Redactor:
    """What this worker's log must not name, from its environment."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        data: list[tuple[str, str]] = []
        data += _numbered(
            "library", configured_folders(environ.get("WLIB_WORKER_FOLDERS", ""))
        )
        data += _numbered(
            "inbox", configured_folders(environ.get("WLIB_WORKER_INBOX", ""))
        )
        downloads = (environ.get("WLIB_WORKER_DOWNLOADS") or "").strip()
        if downloads.lower() != "off":
            data += _numbered("downloads", configured_folders(downloads))
        data += _numbered(
            "state", configured_folders(environ.get("WLIB_WORKER_STATE", ""))
        )
        data += _numbered(
            "mount", configured_folders(environ.get("WLIB_WORKER_MOUNTS", ""))
        )
        seen: set[str] = set()
        self._data: list[tuple[str, str]] = []
        for folder, label in sorted(data, key=lambda pair: -len(pair[0])):
            if folder not in seen and folder != "/":
                seen.add(folder)
                self._data.append((folder, label))
        # Code, not data: kept, under a name that hides where it is installed.
        code = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        own = [(code, "<wlib>")] + [
            (prefix.rstrip("/"), "<python>")
            for prefix in {sys.prefix, sys.base_prefix, sys.exec_prefix}
        ]
        self._code: list[tuple[str, str]] = sorted(
            [(p, label) for p, label in own if p and p != "/"],
            key=lambda pair: -len(pair[0]),
        )
        self._data_pattern: re.Pattern[str] | None = None
        if self._data:
            roots = "|".join(re.escape(folder) for folder, _ in self._data)
            self._data_pattern = re.compile(rf"(?<![\w./-])({roots})(?![\w.-]){_TAIL}")
        hosts: set[str] = set()
        for name in ("WLIB_WORKER_NAME", "WLIB_WORKER_ADDRESS"):
            host = (environ.get(name) or "").strip().split("://", 1)[-1]
            host = host.split("/", 1)[0]
            if host.count(":") == 1:
                host = host.split(":", 1)[0]
            if host and host.lower() != "localhost":
                try:
                    _ = ipaddress.ip_address(host.strip("[]"))
                except ValueError:
                    hosts.add(host)
        self._hosts: re.Pattern[str] | None = (
            re.compile(
                r"(?<![\w.-])("
                + "|".join(re.escape(h) for h in sorted(hosts, key=len, reverse=True))
                + r")(?![\w-])",
                re.IGNORECASE,
            )
            if hosts
            else None
        )

    def path(self, path: str) -> str:
        """An absolute path as the log may show it."""
        for root, label in self._code:
            if path == root or path.startswith(root + "/"):
                return label + path[len(root) :]
        for root, label in self._data:
            if path == root:
                return label
            if path.startswith(root + "/"):
                return f"{label}/{_ELLIPSIS}"
        return "<path>"

    def arg(self, value: object, names: bool = False) -> object:
        """One argument of a log call, redacted before it goes into the message;
        with `names` also file names and relative paths."""
        if isinstance(value, os.PathLike):
            value = os.fspath(value)
        if isinstance(value, tuple):
            items: tuple[object, ...] = value  # pyright: ignore[reportUnknownVariableType]
            return tuple(self.arg(item, names) for item in items)
        if not isinstance(value, str):
            # A mod operation or an error can name files of a game in its text.
            found = names and _NAMED.search(_LABEL.sub("", self.text(str(value))))
            return f"<{type(value).__name__}>" if found else value
        if _ip(value) != value:
            return "<ip>"
        if not value.startswith("/") or "\n" in value:
            return "<name>" if names and _NAME.search(value) else value
        # A list of folders (", ".join), unless one folder's name has ", /".
        parts = value.split(", ")
        if len(parts) > 1 and all(p.startswith("/") for p in parts):
            return ", ".join(self.path(p) for p in parts)
        return self.path(value)

    def text(self, text: str) -> str:
        """A finished log line, searched for what came in free text."""
        text = _CODE.sub("wlib-worker:<redacted>", text)
        text = _MAGNET.sub("magnet:<…>", text)
        text = _URL.sub(
            lambda m: m[1] + ("/<…>" if m[2] not in ("", "/") else ""), text
        )
        text = _QUOTED.sub(lambda m: m[1] + self.path(m[2]) + m[1], text)
        for root, label in self._code:
            text = re.sub(rf"(?<![\w./-]){re.escape(root)}(?=/)", label, text)
        if self._data_pattern is not None:
            labels = dict(self._data)
            text = self._data_pattern.sub(
                lambda m: labels[m[1]] + (f"/{_ELLIPSIS}" if m[0] != m[1] else ""),
                text,
            )
        text = _HOME.sub(r"\1/<user>", text)
        if self._hosts is not None:
            text = self._hosts.sub("<host>", text)
        return _IPV4.sub(lambda m: _ip(m[0]), text)


class RedactingFormatter(logging.Formatter):
    """A formatter whose lines go through a Redactor."""

    def __init__(self, fmt: str, redactor: Redactor) -> None:
        super().__init__(fmt)
        self._redactor: Redactor = redactor

    @override
    def format(self, record: logging.LogRecord) -> str:
        copy = logging.makeLogRecord(record.__dict__)
        args = copy.args
        # The app's own code logs archive entries and mod files by name.
        names = record.name.startswith(("core.", "wlib.archive"))
        if isinstance(args, tuple):
            copy.args = tuple(self._redactor.arg(a, names) for a in args)
        elif isinstance(args, Mapping):
            copy.args = {k: self._redactor.arg(v, names) for k, v in args.items()}
        # Another handler may have cached the traceback unredacted.
        copy.exc_text = None
        return self._redactor.text(super().format(copy))


def enabled(environ: Mapping[str, str]) -> bool:
    return (environ.get("WLIB_WORKER_REDACT_LOGS") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def install(environ: Mapping[str, str], fmt: str) -> None:
    """Redact every line the root logger's handlers write."""
    redactor = Redactor(environ)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(RedactingFormatter(fmt, redactor))

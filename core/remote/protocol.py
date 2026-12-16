# SPDX-License-Identifier: GPL-3.0-or-later
"""What the app and a remote worker send each other.

JSON over HTTP with a bearer token. The handshake (GET /v1/hello) compares
PROTOCOL_VERSION: an app and a worker that speak the same protocol work
together, whatever wLib version each is. Raise PROTOCOL_VERSION with every
change to a request or an answer that the other side would misread. Another
wLib version or build is only reported (build_note), so updating the apps
does not stop the worker until the protocol changes.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from typing import cast

from core.app_version import APP_VERSION
from core.archive_install import (
    ArchiveInstallError,
    ArchivePasswordRequired,
    ArchivePasswordWrong,
    InstallCancelled,
    NoLauncherChosenError,
)

PROTOCOL_VERSION = 1
# An empty file an app puts in a library folder to ask the worker where it is.
MARKER_PREFIX = ".wlib-marker-"
# The largest request body either side accepts.
MAX_BODY_BYTES = 1024 * 1024
# A new download can carry a .torrent (RPDL's reach 14 MiB), as base64.
MAX_TORRENT_BODY_BYTES = 20 * 1024 * 1024
COMMIT_ENV = "WLIB_BUILD_COMMIT"

# Job states (GET /v1/jobs/<id>).
STATE_PLACING = "placing"
STATE_PLACED = "placed"
STATE_FINISHING = "finishing"
STATE_DONE = "done"
STATE_UNDONE = "undone"
STATE_FAILED = "failed"
# Ended states: the job will not change again.
ENDED_STATES = frozenset({STATE_DONE, STATE_UNDONE, STATE_FAILED})

# Move job states (GET /v1/moves/<id>). A move copies (or, on one
# filesystem, only checks), then waits for the app to commit it.
MOVE_COPYING = "copying"
MOVE_READY = "ready"
MOVE_COMMITTED = "committed"
MOVE_REVERTED = "reverted"
MOVE_FAILED = "failed"
MOVE_CANCELLED = "cancelled"

# error_code values. The install errors match the codes the app's install
# dialog already handles.
CODE_CANCELLED = "install_cancelled"
CODE_NO_LAUNCHER = "no_launcher_chosen"
CODE_PASSWORD_REQUIRED = ArchivePasswordRequired.error_code
CODE_PASSWORD_WRONG = ArchivePasswordWrong.error_code
CODE_INSTALL_ERROR = "archive_install_error"
CODE_INTERNAL = "internal_error"
CODE_UNAUTHORIZED = "unauthorized"
CODE_BAD_REQUEST = "bad_request"
CODE_NOT_FOUND = "not_found"
CODE_PATH_REFUSED = "path_refused"
CODE_BUSY = "busy"
CODE_WRONG_STATE = "wrong_state"
CODE_UNDO_FAILED = "undo_failed"
CODE_ABANDONED = "abandoned"
# The worker stopped (a restart) in a step it cannot safely run again.
CODE_INTERRUPTED = "interrupted"
CODE_UNREACHABLE = "unreachable"
CODE_CERT_UNTRUSTED = "certificate_untrusted"
CODE_CERT_MISMATCH = "certificate_mismatch"


class WorkerError(Exception):
    """The worker could not be used: unreachable, refused or another build."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code: str = code


def fingerprint(der: bytes) -> str:
    """A certificate's SHA-256 fingerprint as `AB:CD:...` (as openssl shows it)."""
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def clean_fingerprint(text: str) -> str | None:
    """`text` as a fingerprint() string; "" for blank; None when it is not one.

    Takes colons, spaces or none, any letter case, and an optional
    `sha256` / `SHA256 Fingerprint=` prefix as copied from openssl.
    """
    value = text.strip()
    if not value:
        return ""
    value = re.sub(r"^(sha-?256)( fingerprint)?\s*[=:]?\s*", "", value, flags=re.I)
    hex_digits = re.sub(r"[\s:]", "", value)
    if not re.fullmatch(r"[0-9A-Fa-f]{64}", hex_digits):
        return None
    hex_digits = hex_digits.upper()
    return ":".join(hex_digits[i : i + 2] for i in range(0, 64, 2))


# A connection code: what an app needs to reach a worker, in one string to
# paste. It holds the token, so it is as secret as the token.
CONNECTION_CODE_PREFIX = "wlib-worker:"


def connection_code(url: str, token: str, cert_sha256: str) -> str:
    """The code for a worker at `url` ("" when unknown) with `token`, whose
    certificate the app pins to `cert_sha256` ("" for none)."""
    pin = (clean_fingerprint(cert_sha256) or "").replace(":", "")
    fields = {"v": 1, "url": url, "token": token, "cert": pin}
    data = json.dumps(fields, separators=(",", ":")).encode()
    return CONNECTION_CODE_PREFIX + base64.urlsafe_b64encode(data).decode().rstrip("=")


def read_connection_code(text: str) -> dict[str, str] | None:
    """{"url", "token", "cert_sha256"} from a connection_code(); None when
    `text` is not one."""
    value = re.sub(r"\s", "", text)
    if not value.startswith(CONNECTION_CODE_PREFIX):
        return None
    encoded = value[len(CONNECTION_CODE_PREFIX) :]
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        fields = as_dict(cast(object, json.loads(raw)))
    except ValueError:
        return None
    if fields is None or fields.get("v") != 1:
        return None
    url, token, pin = fields.get("url"), fields.get("token"), fields.get("cert")
    if not (isinstance(url, str) and isinstance(token, str) and isinstance(pin, str)):
        return None
    cert = clean_fingerprint(pin)
    if not token.strip() or cert is None:
        return None
    return {"url": url.strip(), "token": token.strip(), "cert_sha256": cert}


def build_commit() -> str:
    """The commit this build was made from ("" when unknown).

    WLIB_BUILD_COMMIT, else core/remote/BUILD_COMMIT (written into the
    worker image), else the HEAD of the git checkout it runs from (an app or
    worker started from source).
    """
    value = (os.environ.get(COMMIT_ENV) or "").strip()
    if value:
        return value
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "BUILD_COMMIT")
    try:
        with open(here, encoding="utf-8") as handle:
            value = handle.read().strip()
    except OSError:
        value = ""
    return value or _checkout_commit()


_SHA_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


@functools.cache
def _checkout_commit() -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return checkout_commit(root)


def checkout_commit(root: str) -> str:
    """HEAD of the git checkout at `root`, read from .git without git ("" if none)."""
    git = os.path.join(root, ".git")
    try:
        if os.path.isfile(git):  # a worktree or submodule: "gitdir: <path>"
            with open(git, encoding="utf-8") as handle:
                line = handle.read().strip()
            if not line.startswith("gitdir:"):
                return ""
            git = os.path.join(root, line[len("gitdir:") :].strip())
        common = git
        commondir = os.path.join(git, "commondir")
        if os.path.isfile(commondir):
            with open(commondir, encoding="utf-8") as handle:
                common = os.path.join(git, handle.read().strip())
        with open(os.path.join(git, "HEAD"), encoding="utf-8") as handle:
            head = handle.read().strip()
        if not head.startswith("ref:"):
            return head if _SHA_RE.fullmatch(head) else ""
        ref = head[len("ref:") :].strip()
        for base in (git, common):
            try:
                with open(os.path.join(base, *ref.split("/")), encoding="utf-8") as h:
                    sha = h.read().strip()
                return sha if _SHA_RE.fullmatch(sha) else ""
            except OSError:
                continue
        with open(os.path.join(common, "packed-refs"), encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref and _SHA_RE.fullmatch(parts[0]):
                    return parts[0]
    except OSError:
        pass
    return ""


def identity() -> dict[str, object]:
    return {
        "protocol": PROTOCOL_VERSION,
        "version": APP_VERSION,
        "commit": build_commit(),
    }


def version_mismatch(theirs: Mapping[str, object]) -> str:
    """Why the other side cannot be used: another protocol ("" when it can)."""
    if theirs.get("protocol") != PROTOCOL_VERSION:
        return (
            f"protocol {theirs.get('protocol')!r}, this app speaks {PROTOCOL_VERSION!r}"
        )
    return ""


def build_note(theirs: Mapping[str, object]) -> str:
    """The other side's wLib version or build when it differs from ours ("" when
    it is the same): they work together, but the user may want to update."""
    ours = identity()
    if theirs.get("version") != ours["version"]:
        return f"wLib {theirs.get('version')}, this app is {ours['version']}"
    their_commit = str(theirs.get("commit") or "")
    our_commit = str(ours["commit"] or "")
    if their_commit and our_commit and their_commit != our_commit:
        return f"build {their_commit[:12]}, this app is {our_commit[:12]}"
    return ""


def error_payload(exc: BaseException) -> dict[str, object]:
    """An exception from the install code as a job's error fields."""
    payload: dict[str, object] = {"error": str(exc)}
    if isinstance(exc, InstallCancelled):
        payload["error_code"] = CODE_CANCELLED
    elif isinstance(exc, NoLauncherChosenError):
        payload["error_code"] = CODE_NO_LAUNCHER
        payload["launch_candidates"] = list(exc.candidates)
    elif isinstance(exc, (ArchivePasswordRequired, ArchivePasswordWrong)):
        payload["error_code"] = exc.error_code
    elif isinstance(exc, ArchiveInstallError):
        payload["error_code"] = CODE_INSTALL_ERROR
    else:
        payload["error_code"] = CODE_INTERNAL
    return payload


def raise_job_error(payload: Mapping[str, object]) -> None:
    """Raise the install exception a job's error fields stand for."""
    message = str(payload.get("error") or "The remote worker reported an error.")
    code = str(payload.get("error_code") or "")
    if code == CODE_CANCELLED:
        raise InstallCancelled()
    if code == CODE_NO_LAUNCHER:
        raw = payload.get("launch_candidates")
        candidates = (
            [str(item) for item in cast(list[object], raw)]
            if isinstance(raw, list)
            else []
        )
        raise NoLauncherChosenError(candidates)
    if code == CODE_PASSWORD_REQUIRED:
        raise ArchivePasswordRequired(message)
    if code == CODE_PASSWORD_WRONG:
        raise ArchivePasswordWrong(message)
    raise ArchiveInstallError(message)


# --- reading JSON values ------------------------------------------------------
# Answers, records and remembered settings are JSON this code wrote, but a
# value of the wrong type falls back instead of failing the whole read.


def as_dict(value: object) -> dict[str, object] | None:
    """`value` as a dict with string keys; None when it is not a mapping."""
    if not isinstance(value, Mapping):
        return None
    return {str(k): v for k, v in cast(Mapping[object, object], value).items()}


def str_list(value: object, *, keep_empty: bool = False) -> list[str]:
    """`value` as a list of strings, empty ones left out unless `keep_empty`."""
    if not isinstance(value, list):
        return []
    items = cast(list[object], value)
    return [str(item) for item in items if keep_empty or item]


def as_int(value: object, default: int = 0) -> int:
    """`value` as a whole number when it is one (not a bool), else `default`."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return int(value)


# --- paths --------------------------------------------------------------------


def real(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def within(path: str, roots: Iterable[str], *, strictly: bool = False) -> bool:
    """Whether `path` (resolved) lies in one of `roots` (resolved).

    `strictly` refuses the roots themselves.
    """
    text = str(path or "")
    # A path is used as given: one that is relative, or that strip() would
    # change, could resolve here to another place than where it is used.
    if not text.strip() or text != text.strip():
        return False
    if not os.path.isabs(os.path.expanduser(text)):
        return False
    target = real(text)
    for root in roots:
        if not str(root or "").strip():
            continue
        base = real(root)
        if target == base:
            if not strictly:
                return True
            continue
        if target.startswith(base.rstrip(os.sep) + os.sep):
            return True
    return False

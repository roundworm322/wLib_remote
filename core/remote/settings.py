# SPDX-License-Identifier: GPL-3.0-or-later
"""This device's remote worker settings, and what the worker said when last
reached: the folders it serves, how they are named here, and what it can
download.

Settings (this device only; backups and sync leave them out):

    remote_worker_enabled  "true" to use a worker
    remote_worker_url      e.g. https://nas.lan:7841
    remote_worker_token    the worker's bearer token
    remote_worker_cert_sha256
                           the fingerprint of the worker's (self-signed)
                           https certificate; blank: the system's CAs decide
    remote_worker_folders  what the worker said when last reached (JSON), so
                           work outside its folders never waits on it
    remote_worker_downloads
                           whether new downloads start on the worker unless
                           the user picks this device
    background_local_installs
                           whether the install dialog offers Continue in
                           background for an install on this device
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from typing import cast

from core.remote import shares
from core.remote.connection import REQUEST_TIMEOUT_SECONDS, WorkerClient
from core.remote.protocol import WorkerError, as_dict, str_list

_log = logging.getLogger("wlib.remote")

SETTING_ENABLED = "remote_worker_enabled"
SETTING_URL = "remote_worker_url"
SETTING_TOKEN = "remote_worker_token"
SETTING_CERT = "remote_worker_cert_sha256"
SETTING_FOLDERS = "remote_worker_folders"
# Whether new downloads start on the worker unless the user picks this device.
SETTING_DOWNLOADS = "remote_worker_downloads"
# Whether the install dialog offers Continue in background for an install that
# runs on this device too (it always does for one on the worker).
SETTING_BACKGROUND_LOCAL = "background_local_installs"


# recent_hello() asks the worker for its folders again after this long.
HELLO_SECONDS = 30.0


def set_up() -> bool:
    """Whether this device has a worker turned on."""
    return configured_client() is not None


def configured_client(
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> WorkerClient | None:
    """The worker from this device's settings, or None when none is set up."""
    from core.database import get_setting

    try:
        if (get_setting(SETTING_ENABLED) or "").strip().lower() != "true":
            return None
        url = (get_setting(SETTING_URL) or "").strip()
        token = (get_setting(SETTING_TOKEN) or "").strip()
        cert = (get_setting(SETTING_CERT) or "").strip()
    except (OSError, sqlite3.Error):
        return None
    if not url or not token:
        return None
    try:
        client = WorkerClient(url, token, timeout=timeout, cert_sha256=cert)
    except WorkerError as exc:
        _log.error("%s", exc)
        return None
    client.shares = known_shares()
    return client


def known_shares() -> shares.Pairs:
    pairs = _remembered().get("shares")
    if not isinstance(pairs, list):
        return ()
    return tuple(
        (here, there)
        for pair in cast(list[object], pairs)
        if len(found := str_list(pair)) == 2
        for here, there in [(found[0], found[1])]
    )


def _remembered() -> dict[str, object]:
    """What the worker said when last reached; {} when it never was."""
    from core.database import get_setting

    try:
        raw = get_setting(SETTING_FOLDERS) or ""
        return as_dict(cast(object, json.loads(raw))) or {} if raw else {}
    except (OSError, sqlite3.Error, ValueError):
        return {}


def hello(client: WorkerClient) -> dict[str, object]:
    """client.hello() in this device's paths, remembering the worker's folders."""
    global _recent
    info = seen_from_here(client, client.hello())
    remember_folders(info)
    _recent = ((client.base, client.token_key), time.monotonic(), info)
    return info


# The last answer to hello(), and which worker gave it when.
_recent: tuple[tuple[str, str], float, dict[str, object]] | None = None


def recent_hello(client: WorkerClient) -> dict[str, object]:
    """hello(), asked again only after HELLO_SECONDS."""
    last = _recent
    if (
        last is not None
        and last[0] == (client.base, client.token_key)
        and time.monotonic() - last[1] < HELLO_SECONDS
    ):
        return last[2]
    return hello(client)


def forget_hello() -> None:
    global _recent
    _recent = None


def seen_from_here(
    client: WorkerClient, info: Mapping[str, object]
) -> dict[str, object]:
    """`info` with the worker's library folders as this device has them, and
    `client` translating to and from them."""
    from core.database import get_library_folders

    try:
        library, _default = get_library_folders()
    except (OSError, sqlite3.Error):
        library = []
    view = shares.look(
        client,
        served=str_list(info.get("served_folders")),
        away=str_list(info.get("unavailable_folders")),
        library=[os.path.expanduser(folder) for folder in library],
        before=client.shares,
    )
    client.shares = (
        *view.pairs,
        # An inbox has one path everywhere, but a link can lead there too.
        *(
            (folder, folder)
            for folder in str_list(info.get("inbox"))
            if not lexically_within(folder, [there for _, there in view.pairs])
        ),
    )
    return {
        **info,
        "served_folders": view.served,
        "unavailable_folders": view.away,
        "other_folders": view.other,
        "absent_folders": view.absent,
        "shares": [list(pair) for pair in client.shares],
        "downloads": shares.from_worker(info.get("downloads"), view.pairs),
    }


def remember_folders(info: Mapping[str, object]) -> None:
    from core.database import get_setting, update_setting

    value = json.dumps(
        {
            "served": str_list(info.get("served_folders")),
            "inbox": str_list(info.get("inbox")),
            # Configured there but away at the moment (a locked share).
            "away": str_list(info.get("unavailable_folders")),
            # Here at the same path, but not the worker's when last compared.
            "other": str_list(info.get("other_folders")),
            "shares": info.get("shares") or [],
            "downloads": downloads_offered(info),
        },
        sort_keys=True,
    )
    try:
        if get_setting(SETTING_FOLDERS) != value:
            update_setting(SETTING_FOLDERS, value)
    except (OSError, sqlite3.Error) as exc:
        _log.debug("Could not remember the worker's folders: %s", exc)


def known_folders() -> tuple[list[str], list[str]] | None:
    """(served, served + inbox) from the last time the worker was reached,
    or None when it never was."""
    value = _remembered()
    if not value:
        return None
    served = str_list(value.get("served"))
    return served, [*served, *str_list(value.get("inbox"))]


def library_roots() -> list[str] | None:
    """The folders whose games the worker looks after, whether or not they were
    there when it was last reached; None when it never was."""
    value = _remembered()
    if not value:
        return None
    return [*str_list(value.get("served")), *str_list(value.get("away"))]


def folders_to_compare() -> list[str]:
    """Folders here that were not the worker's, but may be after a mount."""
    return str_list(_remembered().get("other"))


def lexically_within(path: str, roots: Sequence[str]) -> bool:
    """within() without resolving `roots`: with the worker away, its folders
    may be on an NFS mount that hangs when touched. `path` is resolved only
    when it is not plainly inside a root (then it is likely on this device)."""
    clean = [
        os.path.normcase(os.path.normpath(r)) for r in roots if r and os.path.isabs(r)
    ]

    def inside(candidate: str) -> bool:
        return any(
            candidate == root or candidate.startswith(root.rstrip(os.sep) + os.sep)
            for root in clean
        )

    if not path or not clean:
        return False
    plain = os.path.normpath(os.path.abspath(os.path.expanduser(path)))
    return inside(os.path.normcase(plain)) or inside(
        os.path.normcase(os.path.realpath(plain))
    )


def outside_worker(*, readable: Sequence[str], served: Sequence[str] = ()) -> bool:
    """Whether the paths were outside the worker's folders when it was last
    reached. When the worker cannot be used (away, another protocol, a wrong
    token, a certificate that does not match), such work runs here; work in
    its folders fails with the reason. A device that never reached its
    worker cannot tell, and waits for it everywhere."""
    known = known_folders()
    if known is None:
        return False
    away = away_folders(str_list(_remembered().get("away")), known_shares())
    served_folders, readable_folders = ([*folders, *away] for folders in known)
    return not all(lexically_within(p, readable_folders) for p in readable) or not all(
        lexically_within(p, served_folders) for p in served
    )


def away_folders(unavailable: Sequence[str], pairs: shares.Pairs) -> list[str]:
    """The worker's library folders that are not there on the NAS now (a locked
    share), less those that only share their path with one of this device's."""
    return [here for here, _there in pairs if here in unavailable]


# --- downloads -------------------------------------------------------------


def downloads_offered(info: Mapping[str, object]) -> dict[str, object]:
    """What the worker said it can download: {"folder", "hosts", "torrents"}."""
    offer = as_dict(info.get("downloads")) or {}
    return {
        "folder": str(offer.get("folder") or ""),
        "hosts": str_list(offer.get("hosts")),
        "torrents": offer.get("torrents") is True,
    }


def _downloads_there(game_id: int | None) -> bool:
    """Whether a download goes to the worker when the user does not choose.

    Not for a game in a folder the worker does not serve (one not installed
    yet goes into the default library folder): the worker cannot install it,
    and its downloads folder need not be mounted here.
    """
    from core.database import get_game, get_setting

    if (get_setting(SETTING_DOWNLOADS) or "true") != "true":
        return False
    game = get_game(game_id) if game_id is not None else None
    place = str((game or {}).get("exe_path") or get_setting("library_folder") or "")
    return not place or not outside_worker(readable=(), served=[place])


def download_choice(game_id: int | None = None) -> dict[str, object]:
    """Whether a download can run on the worker, for the download picker.

    Asks the worker now (briefly); {"hosts": [], "torrents": False, ...} when
    none is set up or it does not answer, with the reason in "error".
    """
    nothing: dict[str, object] = {"folder": "", "hosts": [], "torrents": False}
    client = configured_client(timeout=5)
    if client is None:
        return {**nothing, "configured": False, "default": False, "error": ""}
    try:
        offer, error = downloads_offered(hello(client)), ""
    except WorkerError as exc:
        offer, error = nothing, str(exc)
    default = _downloads_there(game_id)
    return {**offer, "configured": True, "default": default, "error": error}


def runs_on_worker(
    wanted: object, host: str, *, game_id: int | None = None, torrent: bool = False
) -> bool:
    """Where a new download runs: the user's choice, else the default.

    `wanted` True asks for the worker and raises WorkerError when it cannot
    take this download; False is this device. Anything else is the default for
    the game, and only for what the worker offered when last reached.
    """
    if wanted is False or configured_client() is None:
        if wanted is True:
            raise WorkerError("No remote worker is set up.")
        return False
    if wanted is True:
        choice = download_choice()
        if choice["error"]:
            raise WorkerError(str(choice["error"]))
    else:
        if not _downloads_there(game_id):
            return False
        choice = _remembered_downloads()
    able = (
        choice.get("torrents") is True
        if torrent
        else host in str_list(choice.get("hosts"))
    )
    if wanted is True and not able:
        raise WorkerError(
            "The NAS cannot download this one. Choose this device, or another mirror."
        )
    return able


def in_worker_downloads(path: str) -> bool:
    """Whether `path` lies in the worker's downloads folder, which this device
    may have mounted too."""
    return lexically_within(path, [str(_remembered_downloads().get("folder") or "")])


def _remembered_downloads() -> dict[str, object]:
    return as_dict(_remembered().get("downloads")) or {}

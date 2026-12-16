# SPDX-License-Identifier: GPL-3.0-or-later
"""Bridge methods for the remote worker settings (core/remote).

The token never goes back to the page: get_remote_worker() only says
whether one is saved.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from core.api_mixins.base import ApiBase
from core.remote import connection as remote_connection
from core.remote import installs as remote_installs
from core.remote import settings as remote_settings
from core.remote import mods as remote_mods
from core.remote import storage as remote_storage
from core.remote.share_cache import slow_close_mounts
from core.remote.protocol import (
    CODE_CERT_MISMATCH,
    build_note,
    CODE_CERT_UNTRUSTED,
    WorkerError,
    as_dict,
    clean_fingerprint,
    read_connection_code,
    within,
)


def _clean_url(value: str) -> str:
    return value.strip().rstrip("/")


class RemoteWorkerMixin(ApiBase):
    def list_nas_archives(self) -> dict[str, object]:
        """Archives waiting in the remote worker's inbox folders."""
        return remote_installs.nas_archives()

    def get_nas_downloads(self, game_id: object = None) -> dict[str, object]:
        """Whether the download picker can offer the NAS, and the default.

        `mods`: whether it can for a mod of `game_id` too, which needs the
        game's mods to be changed there (core/remote/mods.py)."""
        return {
            "success": True,
            **remote_settings.download_choice(),
            "mods": self._mods_on_nas(game_id),
        }

    def get_remote_worker(self) -> dict[str, object]:
        from core.database import get_setting

        try:
            enabled = (get_setting(remote_settings.SETTING_ENABLED) or "") == "true"
            url = get_setting(remote_settings.SETTING_URL) or ""
            token = get_setting(remote_settings.SETTING_TOKEN) or ""
            cert = get_setting(remote_settings.SETTING_CERT) or ""
            downloads = get_setting(remote_settings.SETTING_DOWNLOADS) or "true"
            mods = get_setting(remote_mods.SETTING_MODS) or "true"
            background_local = (
                get_setting(remote_settings.SETTING_BACKGROUND_LOCAL) or "false"
            )
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "enabled": enabled,
            "downloads": downloads == "true",
            "mods": mods == "true",
            "background_local": background_local == "true",
            "url": url,
            "token_set": bool(token),
            "cert_sha256": cert,
        }

    def save_remote_worker(self, options: object = None) -> dict[str, object]:
        """Save {"enabled"?, "downloads"?, "mods"?, "background_local"?, "url"?, "token"?,
        "clear_token"?, "cert_sha256"?, "code"?}; others stay as they are.

        "code": a connection code (worker/pairing.py), which sets the token,
        the certificate fingerprint and, when it has one, the address."""
        from core.database import get_setting, update_settings

        if not isinstance(options, Mapping):
            return {"success": False, "error": "Invalid worker settings."}
        payload = cast(Mapping[str, object], options)
        if "code" in payload:
            raw_code = payload.get("code")
            fields = (
                read_connection_code(raw_code) if isinstance(raw_code, str) else None
            )
            if fields is None:
                return {
                    "success": False,
                    "error": "This is not a worker connection code. Copy all of it,"
                    + " from wlib-worker: to the end.",
                }
            if not fields["url"]:
                # No address in the code: keep the one entered, on https
                # when the worker has a certificate to pin.
                saved = get_setting(remote_settings.SETTING_URL) or ""
                if fields["cert_sha256"] and saved.lower().startswith("http://"):
                    fields["url"] = "https://" + saved[len("http://") :]
                else:
                    del fields["url"]
            payload = {**payload, **fields}
        values: dict[str, str] = {}
        if "url" in payload:
            raw_url = payload.get("url")
            if not isinstance(raw_url, str):
                return {"success": False, "error": "The worker address must be text."}
            url = _clean_url(raw_url)
            if url:
                try:
                    _ = remote_connection.WorkerClient(url, "-")
                except WorkerError as exc:
                    return {"success": False, "error": str(exc)}
            values[remote_settings.SETTING_URL] = url
            if url != (get_setting(remote_settings.SETTING_URL) or ""):
                # Another worker: its folders are learned at the next contact.
                values[remote_settings.SETTING_FOLDERS] = ""
        if payload.get("clear_token") is True:
            values[remote_settings.SETTING_TOKEN] = ""
        elif "token" in payload:
            raw_token = payload.get("token")
            if not isinstance(raw_token, str):
                return {"success": False, "error": "The token must be text."}
            if raw_token.strip():
                values[remote_settings.SETTING_TOKEN] = raw_token.strip()
        if "cert_sha256" in payload:
            raw_cert = payload.get("cert_sha256")
            cert = clean_fingerprint(raw_cert) if isinstance(raw_cert, str) else None
            if cert is None:
                return {
                    "success": False,
                    "error": "The certificate fingerprint is not a SHA-256 fingerprint.",
                }
            values[remote_settings.SETTING_CERT] = cert
        final_url = values.get(
            remote_settings.SETTING_URL, get_setting(remote_settings.SETTING_URL) or ""
        )
        final_cert = values.get(
            remote_settings.SETTING_CERT,
            get_setting(remote_settings.SETTING_CERT) or "",
        )
        if final_cert and final_url and not final_url.lower().startswith("https://"):
            return {
                "success": False,
                "error": "A certificate fingerprint needs an https:// worker address.",
            }
        if "downloads" in payload:
            values[remote_settings.SETTING_DOWNLOADS] = (
                "true" if payload.get("downloads") is True else "false"
            )
        if "mods" in payload:
            values[remote_mods.SETTING_MODS] = (
                "true" if payload.get("mods") is True else "false"
            )
        if "background_local" in payload:
            values[remote_settings.SETTING_BACKGROUND_LOCAL] = (
                "true" if payload.get("background_local") is True else "false"
            )
        if "enabled" in payload:
            enabled = payload.get("enabled") is True
            if enabled:
                url = values.get(
                    remote_settings.SETTING_URL,
                    get_setting(remote_settings.SETTING_URL) or "",
                )
                token = values.get(
                    remote_settings.SETTING_TOKEN,
                    get_setting(remote_settings.SETTING_TOKEN) or "",
                )
                if not url or not token:
                    return {
                        "success": False,
                        "error": "Enter the worker address and token first.",
                    }
            values[remote_settings.SETTING_ENABLED] = "true" if enabled else "false"
        try:
            if values:
                update_settings(values)
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        remote_storage.reset()
        remote_settings.forget_set_up()
        return self.get_remote_worker()

    def test_remote_worker(self, options: object = None) -> dict[str, object]:
        """Call the worker's hello with the given or the saved address and token.

        Returns its version, the folders it serves and which of this device's
        library folders it covers.
        """
        from core.database import get_library_folders, get_setting

        payload: Mapping[str, object] = (
            cast(Mapping[str, object], options) if isinstance(options, Mapping) else {}
        )
        raw_url = payload.get("url")
        raw_token = payload.get("token")
        raw_cert = payload.get("cert_sha256")
        url = _clean_url(raw_url) if isinstance(raw_url, str) else ""
        token = raw_token.strip() if isinstance(raw_token, str) else ""
        try:
            saved_url = get_setting(remote_settings.SETTING_URL) or ""
            # The saved token goes only to the saved address, never to one
            # typed but not saved.
            if not token and (not url or url == saved_url):
                token = get_setting(remote_settings.SETTING_TOKEN) or ""
            url = url or saved_url
            cert = (
                raw_cert
                if isinstance(raw_cert, str)
                else get_setting(remote_settings.SETTING_CERT) or ""
            )
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        if not url or not token:
            return {
                "success": False,
                "error": "Enter the worker address and token first.",
            }
        try:
            client = remote_connection.WorkerClient(
                url, token, timeout=10, cert_sha256=cert
            )
            info = remote_settings.seen_from_here(client, client.hello())
        except WorkerError as exc:
            result: dict[str, object] = {
                "success": False,
                "error": str(exc),
                "error_code": exc.code,
            }
            if exc.code in (CODE_CERT_UNTRUSTED, CODE_CERT_MISMATCH):
                # Shown to compare with the fingerprint in the worker's log;
                # never trusted without the user entering it.
                result["fingerprint"] = remote_connection.presented_fingerprint(url)
            return result
        if url == saved_url and clean_fingerprint(cert) == (
            get_setting(remote_settings.SETTING_CERT) or ""
        ):
            # Only what the saved settings reach is remembered.
            remote_settings.remember_folders(info)
        served = [
            str(item)
            for item in cast(list[object], info.get("served_folders") or [])
            if item
        ]
        try:
            folders, _default = get_library_folders()
        except OSError:
            folders = []
        unavailable = [
            str(item)
            for item in cast(list[object], info.get("unavailable_folders") or [])
            if item
        ]
        tools = info.get("tools")
        gaps = info.get("archive_gaps")
        # The worker's name for each, with this device's name when it has one.
        here_of = {there: here for here, there in cast(list[list[str]], info["shares"])}
        unwritable: list[dict[str, str]] = []
        for item in cast(list[object], info.get("unwritable_folders") or []):
            entry = as_dict(item)
            if entry is None:
                continue
            folder = str(entry.get("folder") or "")
            unwritable.append(
                {
                    "folder": folder,
                    "here": here_of.get(folder, ""),
                    "reason": str(entry.get("reason") or ""),
                }
            )
        on_worker = [f for f in folders if within(f, served)]
        return {
            "success": True,
            "https": url.lower().startswith("https://"),
            "version": str(info.get("version") or ""),
            # Another wLib version or build: it works, the user may update.
            "build_note": build_note(info),
            "commit": str(info.get("commit") or ""),
            "served_folders": served,
            "unavailable_folders": unavailable,
            # Folders the worker cannot create files in (it runs as another uid).
            "unwritable_folders": unwritable,
            "library_folders_served": on_worker,
            # SMB mounts that need closetimeo=0 (core/remote/share_cache.py).
            "slow_close_folders": slow_close_mounts(on_worker),
            "library_folders_renamed": [
                {"here": here, "there": there}
                for here, there in cast(list[list[str]], info["shares"])
                if here != there
            ],
            "library_folders_local": [
                f
                for f in folders
                if not within(f, served) and not within(f, unavailable)
            ],
            "tools": tools if isinstance(tools, dict) else {},
            "archive_gaps": [str(gap) for gap in cast(list[object], gaps) if gap]
            if isinstance(gaps, list)
            else [],
            "downloads": remote_settings.downloads_offered(info),
        }

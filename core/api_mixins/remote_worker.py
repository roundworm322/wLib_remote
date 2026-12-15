# SPDX-License-Identifier: GPL-3.0-or-later
"""Bridge methods for the install worker settings (core/remote).

The token never goes back to the page: get_remote_worker() only says
whether one is saved.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from core.api_mixins.base import ApiBase
from core.remote import client as remote_client
from core.remote import mods as remote_mods
from core.remote import moves as remote_moves
from core.remote import storage as remote_storage
from core.remote.protocol import (
    CODE_CERT_MISMATCH,
    CODE_CERT_UNTRUSTED,
    WorkerError,
    clean_fingerprint,
    within,
)


# Old versions and uninstalled games are deleted on the worker when it serves
# their library folder (the rename into trash still happens here, at once).
remote_client.install_trash_hook()
# The Storage page measures the worker's folders on the worker.
remote_storage.install_measure_hook()
# Games moved between the worker's folders are copied on the worker.
remote_moves.install_move_hooks()


def _clean_url(value: str) -> str:
    return value.strip().rstrip("/")


class RemoteWorkerMixin(ApiBase):
    def list_nas_archives(self) -> dict[str, object]:
        """Archives waiting in the install worker's inbox folders."""
        return remote_client.nas_archives()

    def get_nas_downloads(self, game_id: object = None) -> dict[str, object]:
        """Whether the download picker can offer the NAS, and the default.

        `mods`: whether it can for a mod of `game_id` too, which needs the
        game's mods to be changed there (core/remote/mods.py)."""
        return {
            "success": True,
            **remote_client.download_choice(),
            "mods": self._mods_on_nas(game_id),
        }

    def get_remote_worker(self) -> dict[str, object]:
        from core.database import get_setting

        try:
            enabled = (get_setting(remote_client.SETTING_ENABLED) or "") == "true"
            url = get_setting(remote_client.SETTING_URL) or ""
            token = get_setting(remote_client.SETTING_TOKEN) or ""
            cert = get_setting(remote_client.SETTING_CERT) or ""
            downloads = get_setting(remote_client.SETTING_DOWNLOADS) or "true"
            mods = get_setting(remote_mods.SETTING_MODS) or "true"
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "enabled": enabled,
            "downloads": downloads == "true",
            "mods": mods == "true",
            "url": url,
            "token_set": bool(token),
            "cert_sha256": cert,
        }

    def save_remote_worker(self, options: object = None) -> dict[str, object]:
        """Save {"enabled"?, "downloads"?, "mods"?, "url"?, "token"?,
        "clear_token"?, "cert_sha256"?};
        others stay as they are."""
        from core.database import get_setting, update_settings

        if not isinstance(options, Mapping):
            return {"success": False, "error": "Invalid worker settings."}
        payload = cast(Mapping[str, object], options)
        values: dict[str, str] = {}
        if "url" in payload:
            raw_url = payload.get("url")
            if not isinstance(raw_url, str):
                return {"success": False, "error": "The worker address must be text."}
            url = _clean_url(raw_url)
            if url:
                try:
                    _ = remote_client.WorkerClient(url, "-")
                except WorkerError as exc:
                    return {"success": False, "error": str(exc)}
            values[remote_client.SETTING_URL] = url
            if url != (get_setting(remote_client.SETTING_URL) or ""):
                # Another worker: its folders are learned at the next contact.
                values[remote_client.SETTING_FOLDERS] = ""
        if payload.get("clear_token") is True:
            values[remote_client.SETTING_TOKEN] = ""
        elif "token" in payload:
            raw_token = payload.get("token")
            if not isinstance(raw_token, str):
                return {"success": False, "error": "The token must be text."}
            if raw_token.strip():
                values[remote_client.SETTING_TOKEN] = raw_token.strip()
        if "cert_sha256" in payload:
            raw_cert = payload.get("cert_sha256")
            cert = clean_fingerprint(raw_cert) if isinstance(raw_cert, str) else None
            if cert is None:
                return {
                    "success": False,
                    "error": "The certificate fingerprint is not a SHA-256 fingerprint.",
                }
            values[remote_client.SETTING_CERT] = cert
        final_url = values.get(
            remote_client.SETTING_URL, get_setting(remote_client.SETTING_URL) or ""
        )
        final_cert = values.get(
            remote_client.SETTING_CERT, get_setting(remote_client.SETTING_CERT) or ""
        )
        if final_cert and final_url and not final_url.lower().startswith("https://"):
            return {
                "success": False,
                "error": "A certificate fingerprint needs an https:// worker address.",
            }
        if "downloads" in payload:
            values[remote_client.SETTING_DOWNLOADS] = (
                "true" if payload.get("downloads") is True else "false"
            )
        if "mods" in payload:
            values[remote_mods.SETTING_MODS] = (
                "true" if payload.get("mods") is True else "false"
            )
        if "enabled" in payload:
            enabled = payload.get("enabled") is True
            if enabled:
                url = values.get(
                    remote_client.SETTING_URL,
                    get_setting(remote_client.SETTING_URL) or "",
                )
                token = values.get(
                    remote_client.SETTING_TOKEN,
                    get_setting(remote_client.SETTING_TOKEN) or "",
                )
                if not url or not token:
                    return {
                        "success": False,
                        "error": "Enter the worker address and token first.",
                    }
            values[remote_client.SETTING_ENABLED] = "true" if enabled else "false"
        try:
            if values:
                update_settings(values)
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        remote_storage.reset()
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
            saved_url = get_setting(remote_client.SETTING_URL) or ""
            # The saved token goes only to the saved address, never to one
            # typed but not saved.
            if not token and (not url or url == saved_url):
                token = get_setting(remote_client.SETTING_TOKEN) or ""
            url = url or saved_url
            cert = (
                raw_cert
                if isinstance(raw_cert, str)
                else get_setting(remote_client.SETTING_CERT) or ""
            )
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        if not url or not token:
            return {
                "success": False,
                "error": "Enter the worker address and token first.",
            }
        try:
            client = remote_client.WorkerClient(
                url, token, timeout=10, cert_sha256=cert
            )
            info = remote_client.seen_from_here(client, client.hello())
        except WorkerError as exc:
            result: dict[str, object] = {
                "success": False,
                "error": str(exc),
                "error_code": exc.code,
            }
            if exc.code in (CODE_CERT_UNTRUSTED, CODE_CERT_MISMATCH):
                # Shown to compare with the fingerprint in the worker's log;
                # never trusted without the user entering it.
                result["fingerprint"] = remote_client.presented_fingerprint(url)
            return result
        if url == saved_url and clean_fingerprint(cert) == (
            get_setting(remote_client.SETTING_CERT) or ""
        ):
            # Only what the saved settings reach is remembered.
            remote_client.remember_folders(info)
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
        return {
            "success": True,
            "https": url.lower().startswith("https://"),
            "version": str(info.get("version") or ""),
            "commit": str(info.get("commit") or ""),
            "served_folders": served,
            "unavailable_folders": unavailable,
            "library_folders_served": [f for f in folders if within(f, served)],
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
            "downloads": remote_client.downloads_offered(info),
        }

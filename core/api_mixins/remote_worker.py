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
from core.remote.protocol import WorkerError, within


# Old versions and uninstalled games are deleted on the worker when it serves
# their library folder (the rename into trash still happens here, at once).
remote_client.install_trash_hook()
remote_client.install_download_hook()


def _clean_url(value: str) -> str:
    return value.strip().rstrip("/")


class RemoteWorkerMixin(ApiBase):
    def list_nas_archives(self) -> dict[str, object]:
        """Archives waiting in the install worker's inbox folders."""
        return remote_client.nas_archives()

    def get_remote_worker(self) -> dict[str, object]:
        from core.database import get_setting

        try:
            enabled = (get_setting(remote_client.SETTING_ENABLED) or "") == "true"
            url = get_setting(remote_client.SETTING_URL) or ""
            token = get_setting(remote_client.SETTING_TOKEN) or ""
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "enabled": enabled,
            "url": url,
            "token_set": bool(token),
        }

    def save_remote_worker(self, options: object = None) -> dict[str, object]:
        """Save {"enabled"?, "url"?, "token"?, "clear_token"?}; others stay as they are."""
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
        if payload.get("clear_token") is True:
            values[remote_client.SETTING_TOKEN] = ""
        elif "token" in payload:
            raw_token = payload.get("token")
            if not isinstance(raw_token, str):
                return {"success": False, "error": "The token must be text."}
            if raw_token.strip():
                values[remote_client.SETTING_TOKEN] = raw_token.strip()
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
        url = _clean_url(raw_url) if isinstance(raw_url, str) else ""
        token = raw_token.strip() if isinstance(raw_token, str) else ""
        try:
            saved_url = get_setting(remote_client.SETTING_URL) or ""
            # The saved token goes only to the saved address, never to one
            # typed but not saved.
            if not token and (not url or url == saved_url):
                token = get_setting(remote_client.SETTING_TOKEN) or ""
            url = url or saved_url
        except OSError as exc:
            return {"success": False, "error": str(exc)}
        if not url or not token:
            return {
                "success": False,
                "error": "Enter the worker address and token first.",
            }
        try:
            info = remote_client.WorkerClient(url, token, timeout=10).hello()
        except WorkerError as exc:
            return {"success": False, "error": str(exc), "error_code": exc.code}
        served = [
            str(item)
            for item in cast(list[object], info.get("served_folders") or [])
            if item
        ]
        try:
            folders, _default = get_library_folders()
        except OSError:
            folders = []
        tools = info.get("tools")
        return {
            "success": True,
            "version": str(info.get("version") or ""),
            "commit": str(info.get("commit") or ""),
            "served_folders": served,
            "library_folders_served": [f for f in folders if within(f, served)],
            "library_folders_local": [f for f in folders if not within(f, served)],
            "tools": tools if isinstance(tools, dict) else {},
        }

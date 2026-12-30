# SPDX-License-Identifier: GPL-3.0-or-later
"""What the remote worker adds to wLib's own bridge methods.

Each method here extends the one of the same name, so wLib's mixins do not
know of the worker: installs that go on in the background, downloads and mods
on the NAS, and the games that other devices installed there. The file work
itself goes through core/remote/file_worker.py.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast, override

from core import database
from core.bridge_exposure import python_only
from core.api_mixins.downloads import DownloadsMixin
from core.api_mixins.settings import SettingsMixin
from core.file_worker import set_file_worker
from core.remote.file_worker import RemoteFileWorker

if TYPE_CHECKING:
    from webview import Window

    from core.downloads.manager import DownloadManager
    from core.downloads.nas import NasWorker
    from core.downloads.queue import Worker
    from core.remote.pending import PendingInstall


def _links_of_game(game_id: int) -> dict[str, str]:
    """The thread links that name a game on every device."""
    game = database.get_game(game_id) or {}
    return {key: str(game.get(key) or "") for key in ("f95_url", "lc_url")}


def install_message(done: str, result: Mapping[str, object]) -> str:
    """`done` and what else the user should know about a finished install."""
    message = done
    if result.get("needs_executable"):
        message += " No launch file was found: choose it in the game's settings."
    off = result.get("mods_turned_off")
    if isinstance(off, int) and off:
        message += f" Mods turned off: {off}. Turn them on again in the Mods tab."
    added = result.get("added_files_kept")
    if isinstance(added, int) and added:
        message += (
            f" Added files copied: {added}. They are in the Mods tab as "
            + f"“{result.get('added_files_mod')}”, turned off."
        )
    if result.get("kept_old_folder_reason"):
        message += f" Old folder kept: {result['kept_old_folder_reason']}"
    if result.get("cover_error"):
        message += f" It has no local cover. {result['cover_error']}"
    return message


def _game_by_links(game: Mapping[str, object]) -> int | None:
    """This device's game with the same thread, for a download from another one."""
    for key, find in (
        ("f95_url", database.find_game_by_f95_url),
        ("lc_url", database.find_game_by_lc_url),
    ):
        url = game.get(key)
        found = find(url) if isinstance(url, str) and url else None
        if found is not None and isinstance(found.get("id"), int):
            return cast(int, found["id"])
    return None


class RemoteWorkMixin(DownloadsMixin, SettingsMixin):
    _CANCELLABLE_INSTALL_STAGES: frozenset[str] = (
        DownloadsMixin._CANCELLABLE_INSTALL_STAGES
        # An archive on this device going to the NAS (core/remote/upload.py).
        | {"copying to the NAS"}
    )

    # The thread running install_archive(), and whether its dialog was closed
    # to let it go on in the background.
    _archive_install_thread: int | None = None
    _archive_install_background: bool = False
    # The running install's game title, for the background list.
    _archive_install_title: str = ""
    # Set in _extra_download_workers(), before the app starts.
    _nas_downloads: NasWorker  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def _before_start(self) -> None:
        super()._before_start()
        set_file_worker(RemoteFileWorker())

    @override
    def _after_start(self) -> None:
        super()._after_start()
        self._find_games_on_nas()

    @override
    @python_only
    def set_window(self, window: Window | None) -> None:
        super().set_window(window)
        if window is not None:
            self._resume_nas_installs()  # Now their results can be shown.

    @override
    def _on_sync_pull(self) -> None:
        super()._on_sync_pull()
        self._find_games_on_nas()

    # --- downloads --------------------------------------------------------

    @override
    def _extra_download_workers(
        self, download_manager: DownloadManager
    ) -> Sequence[Worker]:
        self._nas_downloads = self._build_nas_downloads(download_manager)
        return (*super()._extra_download_workers(download_manager), self._nas_downloads)

    def _build_nas_downloads(self, download_manager: DownloadManager) -> NasWorker:
        """Downloads that the remote worker owns (core/downloads/nas.py)."""
        from core.downloads.nas import NasWorker
        from core.remote.settings import configured_client

        return NasWorker(
            download_manager,
            configured_client,
            relink=self._update_downloads.relink,
            fetch_for=self._rpdl_fetch,
            game_for=_game_by_links,
            links_for=_links_of_game,
        )

    @override
    def start_mod_download(
        self,
        game_id: object = None,
        link_id: object = None,
        replaces: object = None,
        on_nas: object = None,
        allow_network_once: object = False,
    ) -> dict[str, object]:
        """A mod only goes to the NAS when the game's mods are changed there:
        the archive would otherwise have to come back here."""
        there = self._mods_on_nas(game_id)
        if on_nas is True and not there:
            return {
                "success": False,
                "error": "This game's mods are changed on this device. Choose this device.",
            }
        return super().start_mod_download(
            game_id, link_id, replaces, on_nas if there else False, allow_network_once
        )

    @override
    def get_download_queue(self, include_history: object = False) -> dict[str, object]:
        result = super().get_download_queue(include_history)
        seeding = result.get("seeding")
        if isinstance(seeding, list):
            cast(list[object], seeding).extend(self._nas_downloads.seeding())
        return result

    @override
    def answer_seed_prompt(
        self, job_id: object = None, seed: object = None, remember: object = None
    ) -> dict[str, object]:
        if (
            isinstance(job_id, str)
            and isinstance(seed, bool)
            and self._nas_downloads.answer_seed(job_id, seed)
        ):
            if remember is True:
                from core.downloads import seeding, torrent_settings

                database.update_setting(
                    torrent_settings.SEED_MODE_KEY,
                    seeding.MODE_ALWAYS if seed else seeding.MODE_NEVER,
                )
            return {"success": True}
        return super().answer_seed_prompt(job_id, seed, remember)

    @override
    def stop_seeding(self, job_id: object = None) -> dict[str, object]:
        if isinstance(job_id, str) and self._nas_downloads.stop_seeding(job_id):
            return {"success": True}
        return super().stop_seeding(job_id)

    # --- installs ---------------------------------------------------------

    @override
    def install_archive(
        self, options: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """The dialog can be closed while it runs (background_archive_install());
        then a desktop notification says how it ended."""
        response = super().install_archive(options)
        with self._status_lock:
            mine = self._archive_install_thread == threading.get_ident()
            background = mine and self._archive_install_background
            if mine:
                self._archive_install_thread = None
                self._archive_install_background = False
        if mine and (
            response.get("success")
            or response.get("error_code") == "install_continues_on_worker"
        ):
            from core.remote import resume

            # The NAS goes on with the install, or still has to remove the
            # old version.
            resume.start()
        if background:
            title = ""
            if isinstance(options, Mapping):
                title = str(options.get("title") or "")
            self._report_background_install(title.strip() or "A game", response)
        return response

    @override
    def _archive_install_begins(self, title: str) -> None:
        self._archive_install_thread = threading.get_ident()
        self._archive_install_background = False
        self._archive_install_title = title

    @override
    def get_archive_install_status(self) -> dict[str, object]:
        from core.remote.installs import active

        return {**super().get_archive_install_status(), "on_worker": active()}

    @override
    def _after_archive_install(
        self, result: Mapping[str, object], after: Mapping[str, object]
    ) -> int | None:
        installed_id = super()._after_archive_install(result, after)
        from core.remote.settings import set_up

        if installed_id is not None and set_up():
            from core.remote.installed import share_game

            threading.Thread(
                target=share_game, args=(installed_id,), daemon=True
            ).start()
        return installed_id

    @override
    def _game_files_busy_reason(
        self, game_id: int, *, ignore_move: bool = False
    ) -> str | None:
        reason = super()._game_files_busy_reason(game_id, ignore_move=ignore_move)
        if reason is None and self._nas_install_running(game_id):
            return (
                "This game is being updated on the NAS. Wait for the install to finish."
            )
        return reason

    def background_archive_install(self) -> dict[str, object]:
        """The install dialog was closed while the install runs: say how it
        ends with a desktop notification."""
        with self._status_lock:
            if not self._archive_install_status.get("running"):
                return {
                    "success": False,
                    "error": "No install is running.",
                    "error_code": "not_running",
                }
            self._archive_install_background = True
        return {"success": True}

    def get_background_installs(self) -> dict[str, object]:
        """The installs running while no dialog shows them: one whose dialog
        was closed, and those the NAS goes on with (core/remote/resume.py).

        Each has `id`, `title`, `game_id`, `on_nas`, `stage`, `done`, `total`
        `waiting` (it cannot go on now) and `reason` (why; blank when the NAS
        does not answer)."""
        from core.remote import installs as remote_installs
        from core.remote import pending, resume
        from core.remote.settings import set_up as worker_set_up

        installs: list[dict[str, object]] = []
        with self._status_lock:
            status = dict(self._archive_install_status)
            dialog_thread = self._archive_install_thread
            if self._archive_install_background and status.get("running"):
                installs.append(
                    {
                        "id": "device",
                        "title": self._archive_install_title,
                        "game_id": self._archive_install_game_id,
                        "on_nas": remote_installs.active(),
                        "stage": str(status.get("stage") or ""),
                        "done": status.get("done") or 0,
                        "total": status.get("total") or 0,
                        "waiting": False,
                        "reason": "",
                    }
                )
        try:
            # With the worker turned off nothing follows them.
            waiting_on_nas = pending.entries() if worker_set_up() else []
        except Exception:
            waiting_on_nas = []
        for entry in waiting_on_nas:
            # The dialog's own install: the dialog, or the entry above, shows it.
            if dialog_thread is not None and pending.claimed_by(entry.job) == (
                dialog_thread
            ):
                continue
            known = resume.progress(entry.job)
            installs.append(
                {
                    "id": entry.job,
                    "title": entry.title,
                    "game_id": entry.game_id,
                    "on_nas": True,
                    "stage": str(known.get("stage") or ""),
                    "done": known.get("done") or 0,
                    "total": known.get("total") or 0,
                    "waiting": known.get("waiting") is True,
                    "reason": str(known.get("reason") or ""),
                }
            )
        return {"success": True, "installs": installs}

    @staticmethod
    def _report_background_install(title: str, response: Mapping[str, object]) -> None:
        from core.desktop_notify import send_notification

        if response.get("success"):
            send_notification(
                f"{title} is installed",
                install_message("The install is done.", response),
            )
            return
        code = response.get("error_code")
        if code in ("install_continues_on_worker", "install_cancelled"):
            # The NAS reports it when it is done; a cancel needs no message.
            return
        send_notification(
            f"{title} was not installed",
            str(response.get("error") or "The install failed."),
        )

    def _resume_nas_installs(self) -> None:
        """Finish the NAS installs the install dialog stopped waiting for
        (the app was closed, or the NAS did not answer for a while)."""
        from core.remote import resume

        resume.on_installed = self._nas_install_finished
        resume.on_failed = self._nas_install_failed
        try:
            resume.start()
        except Exception as exc:
            print(f"[wLib] Could not resume the installs on the NAS: {exc}")

    def _nas_install_finished(
        self, entry: PendingInstall, result: dict[str, object]
    ) -> None:
        from core.desktop_notify import send_notification

        installed_id = self._after_archive_install(result, entry.after)
        if installed_id is not None:
            cover_error = self._save_dropped_cover(installed_id, entry.after)
            result = {**result, "cover_error": cover_error}
        title = entry.title or "A game"
        message = install_message("The install on the NAS is done.", result)
        send_notification(f"{title} is installed", message)
        self._post_ui_event(
            "wlib-background-install",
            {"title": title, "ok": True, "message": message},
        )

    def _nas_install_failed(self, entry: PendingInstall, message: str) -> None:
        from core.desktop_notify import send_notification

        title = entry.title or "A game"
        send_notification(f"{title} was not installed", message)
        self._post_ui_event(
            "wlib-background-install", {"title": title, "ok": False, "message": message}
        )

    @staticmethod
    def _nas_install_running(game_id: int) -> bool:
        """Whether an install the NAS goes on with (core/remote/resume.py)
        replaces this game's files."""
        from core.remote import pending, settings

        # With the worker turned off nothing follows them, or ends the wait.
        try:
            return settings.set_up() and any(
                entry.game_id == game_id for entry in pending.entries()
            )
        except Exception:
            return False

    # --- games and mods on the NAS ----------------------------------------

    def _find_games_on_nas(self) -> None:
        """Link games other devices installed on the NAS, in the background."""
        from core.remote.settings import configured_client

        if configured_client() is None:
            return

        def run() -> None:
            from core.remote.installed import sync_installed

            try:
                if sync_installed():
                    self._refresh_synced_library()
            except Exception as exc:
                print(f"[wLib] Could not read the games on the NAS: {exc}")

        threading.Thread(target=run, name="wlib-nas-games", daemon=True).start()

    def _mods_on_nas(self, game_id: object) -> bool:
        """Whether the remote worker changes this game's mods."""
        from core.database import get_game
        from core.mod_operations import mod_operations

        wanted = self._coerce_db_id(game_id)
        row = get_game(wanted) if wanted is not None else None
        exe_path = str((row or {}).get("exe_path") or "").strip()
        return bool(exe_path) and mod_operations().on_worker(
            os.path.dirname(os.path.abspath(os.path.expanduser(exe_path)))
        )

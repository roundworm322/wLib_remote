# SPDX-License-Identifier: GPL-3.0-or-later
"""Queue rows for downloads the remote worker owns.

This device only does what needs it: resolving the link (browser extension)
or fetching the `.torrent` (RPDL sign-in). It then hands the download over,
and the worker finishes it with or without this device. A row here mirrors
the worker's state, and rows appear for downloads other devices handed over.

Every call to the worker runs on a thread of this module, never inside the
queue's lock, so a worker that does not answer cannot freeze the app.
"""

from __future__ import annotations

import base64
import contextvars
import threading
import time
from collections.abc import Callable, Mapping
from typing import Protocol, cast, final

from core.downloads import credentials, failures, roots, torrent_settings
from core.downloads.manager import DownloadManager, Resolve
from core.downloads.queue import (
    PHASE_DONE,
    PHASE_FAILED,
    PHASE_NEEDS_USER,
    PHASE_PREPARED,
    PHASE_PREPARING,
    PHASE_RUNNING,
    PHASE_STOPPED,
    QueueJob,
    WorkerState,
)
from core.downloads.workers import (
    _TORRENT_DETAIL_KEYS,  # pyright: ignore[reportPrivateUsage]
    LINK_FAILURES,
    HostContext,
    TorrentContext,
)
from core.remote.protocol import CODE_UNREACHABLE, as_int

ACTIVE_POLL_SECONDS = 1.0
IDLE_POLL_SECONDS = 10.0
# Nobody looked at the downloads for this long: stop asking the worker.
IDLE_STOP_SECONDS = 30.0
MSG_UNREACHABLE = "The NAS does not answer; the download goes on there"
MSG_NOT_SENT = "wLib closed before the NAS had the torrent"
MSG_OFF = "The remote worker is turned off in Settings"

_PHASES = {
    "queued": PHASE_PREPARED,
    "running": PHASE_RUNNING,
    "paused": PHASE_STOPPED,
    "done": PHASE_DONE,
    "failed": PHASE_FAILED,
}
# This row's own bookkeeping, which other devices have no use for.
_PRIVATE_SOURCE = ("engine", "sent", "adopted")


NAS_KIND = "nas"


class NasClient(Protocol):
    def downloads(self) -> dict[str, object]: ...
    def submit_download(self, body: Mapping[str, object]) -> dict[str, object]: ...
    def download_action(
        self, job_id: str, action: str, body: Mapping[str, object] | None = None
    ) -> dict[str, object]: ...


def _reason(exc: Exception) -> str:
    if getattr(exc, "code", "") == CODE_UNREACHABLE:
        return MSG_UNREACHABLE
    return str(exc) or type(exc).__name__


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _items(value: object) -> dict[str, dict[str, object]]:
    if not isinstance(value, list):
        return {}
    return {
        _text(cast(dict[str, object], item).get("id")): cast(dict[str, object], item)
        for item in cast(list[object], value)
        if isinstance(item, dict)
    }


def _account(host: str) -> dict[str, object]:
    """This device's account at `host`, for a request to the worker."""
    if host == "pixeldrain":
        key = credentials.get(credentials.PIXELDRAIN_API_KEY)
        return {"pixeldrain_api_key": key}
    if host == "mega":
        return {"mega_session": credentials.get(credentials.MEGA_SESSION)}
    return {}


def _left(item: Mapping[str, object]) -> bool:
    """Whether a torrent is only listed until it stops seeding."""
    return bool(item.get("installed") or item.get("queue_removed"))


@final
class NasWorker:
    kind = NAS_KIND
    in_download_root = False
    runs_elsewhere = True

    def __init__(
        self,
        manager: DownloadManager,
        client: Callable[[], NasClient | None],
        *,
        relink: Callable[[QueueJob, bool], Resolve] | None = None,
        fetch_for: Callable[[int], Callable[[], bytes]] | None = None,
        game_for: Callable[[Mapping[str, object]], int | None] = lambda _: None,
        links_for: Callable[[int], Mapping[str, str]] = lambda _: {},
        clock: Callable[[], float] = time.monotonic,
        run_thread: bool = True,
    ) -> None:
        self._manager = manager
        self._client = client
        self._relink = relink
        self._fetch_for = fetch_for
        self._game_for = game_for
        self._links_for = links_for
        self._clock = clock
        self._run_thread = run_thread
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, object]] = {}
        # When the list was asked for (0: never), and why it last failed.
        self._listed_at = 0.0
        self._error = ""
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._wanted_at = 0.0
        # Actions on their way: what the row should already say.
        self._pending: dict[str, str] = {}
        # Downloads being prepared or handed over here: id -> failure ("" none).
        self._sending: dict[str, str] = {}
        self._resolving: set[str] = set()
        self._sent_at: dict[str, float] = {}
        # Every id that had a row in this session, so a list read just before
        # a row was removed does not bring it back.
        self._known: set[str] = set()

    # --- the worker's list ------------------------------------------------

    def _want_list(self) -> None:
        with self._lock:
            self._wanted_at = self._clock()
            if not self._run_thread or self._thread is not None:
                return
            if self._client() is None:  # Only reads the settings.
                self._items, self._error, self._listed_at = {}, MSG_OFF, 0.0
                return
            self._thread = threading.Thread(
                target=self._loop, name="wlib-nas-downloads", daemon=True
            )
            self._thread.start()

    def _loop(self) -> None:
        while True:
            self.read_list()
            with self._lock:
                if self._clock() - self._wanted_at > IDLE_STOP_SECONDS:
                    self._thread = None
                    return
                busy = bool(self._pending) or any(
                    item.get("state") in ("queued", "running")
                    or item.get("seed_state") == "seeding"
                    for item in self._items.values()
                )
            _ = self._wake.wait(ACTIVE_POLL_SECONDS if busy else IDLE_POLL_SECONDS)
            self._wake.clear()

    def read_list(self) -> None:
        """Ask the worker once. Never called with the queue's lock held."""
        asked = self._clock()
        client = self._client()
        if client is None:
            with self._lock:
                self._items, self._error, self._listed_at = {}, MSG_OFF, 0.0
            return
        try:
            items = _items(client.downloads().get("downloads"))
        except Exception as exc:
            with self._lock:
                self._error = _reason(exc)
            return
        with self._lock:
            self._items, self._error, self._listed_at = items, "", asked

    def _act(
        self, job_id: str, action: str, expect: str = "", **body: object
    ) -> threading.Thread:
        def run() -> None:
            failed = ""
            try:
                client = self._client()
                if client is None:
                    raise RuntimeError(MSG_OFF)
                status = client.download_action(job_id, action, body)
            except Exception as exc:
                status, failed = {}, _reason(exc)
            with self._lock:
                _ = self._pending.pop(job_id, None)
                if failed:
                    self._error = failed
                    if action == "remove":
                        # Still there: its row comes back, to remove it again.
                        self._known.discard(job_id)
                elif status.get("state") == "removed":
                    _ = self._items.pop(job_id, None)
                elif status:
                    self._items[job_id] = status
            self._wake.set()

        with self._lock:
            if expect:
                self._pending[job_id] = expect
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    # --- handing over -----------------------------------------------------

    def _submit(self, job: QueueJob, extra: Mapping[str, object]) -> None:
        """Give the download to the worker. Runs on its own thread."""
        client = self._client()
        if client is None:
            raise RuntimeError(MSG_OFF)
        body: dict[str, object] = {
            "id": job.id,
            "engine": job.source.get("engine"),
            "host": _text(job.source.get("host")),
            "game": {
                "title": job.title,
                "version": job.version,
                **self._links_for(job.game_id),
            },
            "source": {
                key: value
                for key, value in job.source.items()
                if key not in _PRIVATE_SOURCE
            },
            **extra,
        }
        status = client.submit_download(body)
        with self._lock:
            wanted = self._sending.pop(job.id, None) is not None
            if wanted:
                self._items[job.id] = status
                self._sent_at[job.id] = self._clock()
        if not wanted:  # Removed here while it was sent.
            _ = self._act(job.id, "remove")
        self._wake.set()

    def _in_background(self, job: QueueJob, work: Callable[[], None]) -> None:
        def run() -> None:
            try:
                work()
            except Exception as exc:
                with self._lock:
                    wanted = job.id in self._sending
                    if wanted:
                        self._sending[job.id] = str(exc) or type(exc).__name__
                if not wanted:  # Removed here; the worker may have it even so.
                    _ = self._act(job.id, "remove")

        with self._lock:
            self._sending[job.id] = ""
        # The copy keeps a one-time network approval (explicit_network_scope).
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(run,), daemon=True).start()

    def _host_body(self, job: QueueJob) -> dict[str, object]:
        link = self._manager.handoff(job.id)
        _ = self._manager.forget(job.id)
        if link is None:
            raise RuntimeError("Download link is unavailable; reload the picker")
        return {**link, **_account(_text(job.source.get("host")))}

    def prepare(self, job: QueueJob, context: object) -> None:
        self._known.add(job.id)
        user_action, job.user_action = job.user_action, False
        if job.source.get("engine") == "torrent":
            fetch = context.fetch if isinstance(context, TorrentContext) else None
            if fetch is None and self._fetch_for is not None:
                fetch = self._fetch_for(as_int(job.source.get("rpdl_id")))
            if fetch is None:
                raise RuntimeError("Torrent downloads are unavailable in this build")
            wanted = fetch

            def send() -> None:
                data = base64.b64encode(wanted()).decode("ascii")
                seed = {
                    "mode": torrent_settings.seed_mode(),
                    "ratio": torrent_settings.seed_ratio(),
                    "hours": torrent_settings.seed_hours(),
                }
                self._submit(job, {"torrent": data, "seed": seed})

            self._in_background(job, send)
            return
        resolve = context.resolve if isinstance(context, HostContext) else None
        if resolve is None:
            relink = self._relink
            if relink is None:
                raise RuntimeError("Download link is unavailable; reload the picker")
            again = relink

            def later(
                progress: Callable[[str], None], cancel: threading.Event
            ) -> dict[str, object]:
                return again(job, user_action)(progress, cancel)

            resolve = later
        with self._lock:
            _ = self._sending.pop(job.id, None)
            self._resolving.add(job.id)
        self._manager.add(
            job.id,
            job.game_id,
            _text(job.source.get("host")),
            directory=roots.default_root(),
        )
        self._manager.drop_address(job.id)
        self._manager.prepare(job.id, resolve)

    def start(self, job: QueueJob) -> None:
        """Continue on the worker; hand it over again when it needs a new link."""
        with self._lock:
            held = self._items.get(job.id)
        if (held is None and not job.source.get("sent")) or (
            held is not None
            and held.get("state") == "failed"
            and (
                failures.classify(_text(held.get("error"))) in LINK_FAILURES
                # A torrent that failed before its folder was made.
                or (held.get("engine") == "torrent" and not held.get("can_continue"))
            )
        ):
            self.prepare(job, None)
            return
        with self._lock:
            # The worker has it: an attempt to hand it over again that failed
            # here no longer counts.
            self._resolving.discard(job.id)
            if self._sending.get(job.id):
                del self._sending[job.id]
        # The account as it is now: the user may have signed in since.
        account = _account(_text(job.source.get("host")))
        _ = self._act(job.id, "resume", expect="queued", **account)

    def stop(self, job: QueueJob) -> None:
        _ = self._act(job.id, "pause", expect="paused")

    def remove(self, job: QueueJob, *, keep_partial: bool = False) -> None:
        with self._lock:
            # A hand-over that failed here may still have reached the worker,
            # and snapshot() may not have marked a new one as sent yet.
            tried = self._sending.pop(job.id, "") or job.id in self._items
            self._resolving.discard(job.id)
        _ = self._manager.forget(job.id)
        if job.source.get("sent") or tried:
            _ = self._act(job.id, "remove", keep_partial=keep_partial)

    def forget(self, job: QueueJob) -> None:
        del job

    # --- reading ----------------------------------------------------------

    def snapshot(self, job: QueueJob) -> WorkerState:
        self._want_list()
        local = self._local_state(job)
        if local is not None:
            return local
        with self._lock:
            item = self._items.get(job.id)
            if item is not None and _left(item):
                item = None
            pending = self._pending.get(job.id, "")
            # A list asked for before the hand-over cannot hold the download.
            listed = self._listed_at > self._sent_at.get(job.id, 0.0)
            error = self._error
        if item is None:
            details: dict[str, object] = dict(job.details)
            # The worker never had one that waits for its hand-over.
            if listed and not error and job.source.get("sent"):
                details["gone"] = True
            elif error:
                details["hint"] = error
            phase = {
                "ready": PHASE_DONE,
                "running": PHASE_RUNNING,
                "paused": PHASE_STOPPED,
                "attention": PHASE_FAILED,
            }.get(job.state, PHASE_PREPARED)
            return WorkerState(
                phase,
                error=job.error_text,
                bytes_done=job.bytes_done,
                bytes_total=job.bytes_total,
                can_continue=job.can_continue,
                details=details,
            )
        if not job.source.get("sent"):
            job.source["sent"] = True
        details = {key: item[key] for key in _TORRENT_DETAIL_KEYS if key in item}
        if error and item.get("state") in ("queued", "running"):
            details["hint"] = error
        total = as_int(item.get("total"))
        failure = _text(item.get("error"))
        if (
            failures.classify(failure) == failures.REMOVED
            and job.source.get("f95_handoff") is True
        ):
            failure = failures.MSG_NEEDS_BROWSER  # The link ran out, not the file.
        return WorkerState(
            _PHASES.get(pending or _text(item.get("state")), PHASE_PREPARED),
            error=failure,
            bytes_done=as_int(item.get("bytes")),
            bytes_total=total or None,
            speed=0.0 if error or pending else float(as_int(item.get("speed"))),
            can_continue=item.get("can_continue") is not False,
            details=details,
        )

    def _local_state(self, job: QueueJob) -> WorkerState | None:
        """The part before the hand-over, which runs on this device."""
        with self._lock:
            resolving = job.id in self._resolving
            sending = self._sending.get(job.id)
            state = self._items.get(job.id, {}).get("state")
            if sending and state in ("queued", "running", "done"):
                # Only the answer to the hand-over was lost.
                del self._sending[job.id]
                sending = None
        if resolving:
            found = self._manager.snapshot(job.id) or {}
            outcome = found.get("outcome")
            if outcome == "prepared":
                with self._lock:
                    self._resolving.discard(job.id)
                self._in_background(
                    job, lambda: self._submit(job, self._host_body(job))
                )
                return WorkerState(PHASE_PREPARING)
            if outcome == "needs_user":
                return WorkerState(PHASE_NEEDS_USER)
            if outcome in ("failed", "stopped"):
                return WorkerState(
                    PHASE_FAILED, error=_text(found.get("error")) or "cancelled"
                )
            return WorkerState(PHASE_PREPARING)
        if sending is None:
            return None
        if sending:
            return WorkerState(PHASE_FAILED, error=sending)
        return WorkerState(PHASE_PREPARING)

    def restore(self, job: QueueJob) -> bool:
        self._known.add(job.id)
        if not job.source.get("sent"):
            # wLib closed before the hand-over: nothing runs anywhere.
            with self._lock:
                self._sending[job.id] = (
                    MSG_NOT_SENT
                    if job.source.get("engine") == "torrent"
                    else failures.MSG_NEEDS_BROWSER
                )
        return True

    def unclaimed(self, claimed: set[str]) -> list[QueueJob]:
        self._want_list()  # Another device may add one at any time.
        with self._lock:
            if not self._listed_at:
                return []
            items = [
                item
                for job_id, item in self._items.items()
                if job_id not in claimed
                and job_id not in self._known
                and not _left(item)
            ]
        found: list[QueueJob] = []
        for item in items:
            game = cast(Mapping[str, object], item.get("game") or {})
            game_id = self._game_for(game)
            if game_id is None:
                continue  # Not in this device's library (yet).
            job_id = _text(item.get("id"))
            self._known.add(job_id)
            source = item.get("source")
            found.append(
                QueueJob(
                    id=job_id,
                    kind=NAS_KIND,
                    game_id=game_id,
                    title=_text(game.get("title")),
                    version=_text(game.get("version")),
                    source={
                        **(
                            cast(dict[str, object], source)
                            if isinstance(source, dict)
                            else {}
                        ),
                        "host": _text(item.get("host")),
                        "engine": _text(item.get("engine")),
                        "sent": True,
                        "adopted": True,  # The other device shows its dialog.
                    },
                    created_at=float(as_int(item.get("created"))),
                )
            )
        return found

    def seeding(self) -> list[dict[str, object]]:
        """The worker's seeding torrents, in the shape of the local ones."""
        with self._lock:
            items = [
                item
                for item in self._items.values()
                if item.get("seed_state") == "seeding"
            ]
        return [
            {
                **item,
                "job_id": item.get("id"),
                "kind": "torrent",
                "on_nas": True,
                "title": cast(Mapping[str, object], item.get("game") or {}).get(
                    "title", ""
                ),
            }
            for item in items
        ]

    def holds(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._items

    def answer_seed(self, job_id: str, seed: bool) -> bool:
        if not self.holds(job_id):
            return False
        _ = self._act(job_id, "seed", seed=seed)
        return True

    def stop_seeding(self, job_id: str) -> bool:
        if not self.holds(job_id):
            return False
        _ = self._act(job_id, "stop_seeding")
        return True

    def installed(self, job_id: str) -> None:
        """Take an installed download off the worker's list; its files stay."""
        if self.holds(job_id):
            _ = self._act(job_id, "installed")

    def set_speed_share(self, kib: int, limited: bool) -> None:
        del kib, limited  # The worker has its own limit.

    def cleanup(self, jobs: list[QueueJob]) -> None:
        del jobs

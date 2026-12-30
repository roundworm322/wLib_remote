# Remote Worker

The remote worker is an optional service that runs next to a library kept on a NAS (or any server). It does the work that is slow over a network share and fast on the machine that holds the storage: extracting and installing archives, deleting old versions, moving games between library folders, changing mods, measuring folders for the Storage page, and file-host and RPDL torrent downloads. The app on each device keeps its own library database and tells the worker what to do; game files do not cross the network.

Without a worker set up nothing changes: every question below is answered "not here" and wLib does what it did before. Setup, configuration and the user-facing behavior are in [worker/README.md](../worker/README.md). This page is for people working on the code. How much faster the actions are, measured against wLib alone with the library on NFS, is in [Remote worker benchmarks](remote-worker-benchmarks.md).

## Words used in the code

- **Device** or **app**: one wLib app, with its own library database.
- **Worker**: the `python -m worker` process (`worker/`), usually in a container on the NAS. It never opens a library database (`worker/main.py` makes `get_connection` raise).
- **NAS**: the word the interface uses for wherever the worker runs. Names that face the bridge or the user say `nas` (`on_nas`, `NAS_KIND`, `nas-installs.json`, `NasWorker`); the code behind them says `worker` or `remote`. Both mean the same thing.
- **Served folder**: a library folder the worker was given in `WLIB_WORKER_FOLDERS` and that is there now. Besides these, the worker only writes in its inbox, downloads and state folders.
- **Inbox folder**: a folder on the worker's machine that archives arrive in (`WLIB_WORKER_INBOX`); the worker reads archives from it and need not be mounted on any device.
- **Share pairs**: a served folder can have another path on each device. `core/remote/shares.py` finds out which of this device's folders are the worker's by putting an empty `.wlib-marker-*` file there and asking the worker where it sees it; `WorkerClient` then translates every path in requests and answers.

## Code map

| Where | What |
|-------|------|
| `core/remote/protocol.py` | Shared by both sides: protocol version, job states, error codes, build check, connection codes, JSON readers, `within()` path checks |
| `core/remote/connection.py` | `WorkerClient`: JSON over http(s) with the token, certificate pinning, no redirects, path translation |
| `core/remote/settings.py` | The device's worker settings (`configured_client()`, `set_up()`), what the worker said when last reached (`hello()`, `known_folders()`, `outside_worker()`), and where a new download runs |
| `core/remote/installs.py` | `installer()` and `install_archive_remote()`: an install whose file work runs on the worker; the inbox helpers |
| `core/file_worker.py` | wLib's side: `FileWorker`, the questions wLib asks before file work, each answered "not here" |
| `core/remote/file_worker.py` | `RemoteFileWorker`: the same questions answered by the worker; imports each function at its first use |
| `core/remote/api.py` | `RemoteApi`: the bridge that `main.py` starts, `core.api.Api` with the worker's methods in front |
| `core/api_mixins/remote_work.py` | `RemoteWorkMixin`: the methods of wLib's bridge that the worker extends, and installs that go on in the background |
| `core/remote/shares.py` | Which folders are the worker's and what it calls them |
| `core/remote/upload.py` | Copies an archive that is on this device to the library share, for the worker to install |
| `core/remote/pending.py`, `core/remote/resume.py` | Installs that outlive the install dialog: the list of them, and the background thread that finishes them |
| `core/remote/mods.py` | `WorkerModOperations`: the mod operations of `core/mod_operations.py`, run on the worker for its games |
| `core/remote/moves.py`, `core/remote/storage.py` | What `RemoteFileWorker` does for `move`, `serves_move`, `discard_move` and `measure` |
| `core/remote/installed.py` | Finds games other devices installed on the NAS |
| `core/remote/share_cache.py` | Makes an NFS or SMB mount show what the worker changed: refreshes folders (`statx` with `AT_STATX_FORCE_SYNC`), waits until new paths are seen, and finds SMB mounts that need `closetimeo=0` |
| `core/downloads/nas.py` | `NasWorker`: the download queue's worker kind for downloads the worker owns |
| `core/api_mixins/remote_worker.py` | Bridge methods: settings, *Test connection*, the NAS archive list, the download picker |
| `worker/main.py`, `worker/server.py` | Configuration from the environment, the HTTP server and its route table (`ROUTES`) |
| `worker/pairing.py` | The worker's own token and self-signed certificate, and the connection code (`python -m worker code [--new]`) that carries the address, token and fingerprint to the apps |
| `worker/redact.py` | `WLIB_WORKER_REDACT_LOGS`: a log formatter that redacts each argument of a log call (paths to `<library>/…`, addresses to `<ip>`) before the message is put together, then searches the finished line, tracebacks included, for paths, links, host names and connection codes in free text |
| `worker/jobs.py` | Install jobs: place, then finish or undo; saved so they survive a worker restart |
| `worker/downloads.py`, `worker/inbox.py`, `worker/installed.py`, `worker/mods.py`, `worker/moves.py`, `worker/storage.py` | One module for each kind of work in the table above |
| `worker/common.py` | `WorkerConfig`, `Claims` (what running jobs hold) and request-body checks |
| `ui/src/components/RemoteWorkerSettings.vue` | Settings → Remote worker |
| `ui/src/components/modals/InstallArchiveModal.vue`, `UpdateDownloadModal.vue` | *From NAS*, *Downloaded by: The NAS / This device* |
| `ui/src/composables/useBackgroundInstalls.ts` | Installs that run while no dialog shows them |

## Where it joins wLib's own code

wLib's own modules do not import the worker, and wLib runs without it: `core.api.Api` starts with nothing of `core/remote` loaded. The worker extends wLib from the outside, at three connection points. `tests/test_remote_api.py` checks this: no module in `core/` imports the worker except the worker's own files, and a start of the plain `Api` loads none of them.

**1. `file_worker()`, for file work.** `core/file_worker.py` has one class, `FileWorker`, with a method for each question wLib asks before slow file work. The base class answers "not here" to each, so wLib does the work itself. `RemoteFileWorker` answers for the worker. The module imports nothing of wLib.

| Method | Asked by | Without a worker |
|--------|----------|------------------|
| `install()` | `DownloadsMixin.install_archive()` | runs `install_archive()` here |
| `inspect_archive()`, `inspect_download()`, `unpacks_in()` | `DownloadsMixin.inspect_archive()` | the archive is read here |
| `takes_download()` | `start_rpdl_download()`, `UpdateDownloads` | `host` or `torrent` on this device |
| `delete_trash()` | `core/archive_install.py` | deleted here |
| `serves_move()`, `move()`, `discard_move()` | `core/game_files.py` | moved here |
| `measure()` | `core/storage_usage.py` | measured here |
| `mod_operations()` | `core/mod_operations.py` | `ModOperations`, this device's |

**2. The bridge.** `RemoteApi(RemoteWorkerMixin, Api)` puts the worker's methods in front of wLib's. A method that has a name of wLib's extends it: it is marked `@override` and calls `super()`, and the test above fails on one without the mark. wLib keeps its rule that a name is defined in only one class of `Api` ([Backend Systems](backend.md)); only the subclass may extend. `ApiBase` and `DownloadsMixin` have five small methods that do nothing, or little, for such a subclass: `_before_start()`, `_after_start()`, `_extra_download_workers()`, `_archive_install_begins()` and `_after_archive_install()`. The last is the after-install work (links, thread states, metadata, refresh), shared by the dialog's install and by installs that `resume.py` finishes later.

**3. The download queue.** `NasWorker` is one more `core.downloads.queue.Worker`, of kind `nas`. The queue asks each worker kind two questions instead of naming kinds: `in_download_root` (false for `browser` and `nas`) and `runs_elsewhere` (true for `nas`: its rows use no slot, speed share or hold here, follow what the worker reports, and start and pause go straight to the worker). See [Backend Systems](backend.md#download-queue-coredownloadsqueuepy).

Mods: `core/api_mixins/mods.py` and `core/recipe_apply.py` call every mod operation through `mod_operations()`. `WorkerModOperations` (`core/remote/mods.py`) runs each operation on the worker when it serves the game folder (`on_worker(root)`) and locally otherwise. See [Game Mods](game-mods.md#games-on-a-nas).

The worker process itself (`worker/`) keeps the plain `FileWorker`, so it never hands work to itself. It sets one more value, `fixed_roots` in `core/downloads/roots.py`, since it has no settings database.

**Changes to wLib's own modules that the worker needs.**

- `core/archive_install.py`: `install_archive()` is split into steps that can run on two machines: `gather_install_context()` reads the database, `place_files()` does the file work up to the new version being in place, `record_install()` writes the database, and `finish_install()` (or `undo_placement()`) does the file work after it. `InstallContext`, `PlacedInstall` and `RecordedInstall` carry what passes between them and round-trip through JSON. The data classes are in `core/install_steps.py`. A file step is marked `@file_step`: inside it, `get_game()`, `list_game_launch_targets()` and `get_library_folders()` of that module answer from the step's context, and from the database anywhere else. The helpers that need the library (`old_install_root()`, `version_destination()`, `part_destination()` and others) therefore keep wLib's own signatures and text. Two parts of an install span the steps: `InstallPrefixes` (a Wine prefix in the replaced folder) and `InstallFiles` (files the user added), whose `to_json()` goes into `PlacedInstall`; their last part runs in `finish_install()` and can run again after a worker restart. `install_archive()` still runs the four steps in order on the device; `install_result()` builds its result for both kinds of install.
- `core/archive_install.py`: `InstallContext` carries the install mode, and `prune_versions()` drops kept versions over the limit after the install, on the device: it works from the library's version targets, and the folders go through `FileWorker.delete_trash()` like any other.
- `core/archive_install.py`: a staging folder is marked live with `<staging>.alive`, touched every minute by `StagingHeartbeat` (`core/staging_alive.py`). `cleanup_stale_staging()` leaves a folder touched in the last 15 minutes by the share's own clock (`share_now()`), since another device or the worker may be extracting into it.
- `core/game_files.py`: `RenameRecord.copy` and `_settle_copy()` for a move whose copy was made on the worker; `MoveOutcome` status `"here"` and `first_warning` for a move that ran here because the worker was away.
- `core/downloads/torrents.py`: `SeedPolicy`, the seeding rules of each torrent on the worker (the device that added it chose them). `DownloadManager.handoff()` gives a resolved link to hand over. `mega.probe()` takes a session.
- `core/storage_usage.py`: `MeasureBudget.remote_scan` names a scan so the worker counts a hard-linked file once per scan.
- `core/game_mods.py`: `recover_pending_changes(skip=...)` leaves the worker's games to it; `core/game_scan.py` skips `.wlib-worker` folders.

Two changes in the fork do not need a worker and work on any device: *Continue in background* in the install dialog (`background_archive_install()`, `get_background_installs()`) and the RAR codec check (`seven_zip_reads_rar()` and `archive_support_gaps()` in `worker/archive_tools.py`, `short_tool_detail()` in `core/tool_errors.py`).

**Local only.** The worker's address is on your own network, so installs, mods, moves and Storage use it whatever the network policy says. A download on the NAS is an internet transfer you start: under **Local only** starting, resuming or retrying one asks for the same one-time approval as a download on the device, and `NasWorker` carries that approval into the thread that hands the download over. A download the worker already has goes on there. The worker process has no settings, so `worker/main.py` registers an open policy for the code it shares with the app.

## Merging a new wLib version

Most of the worker is in files that wLib does not have, so git never reports a conflict in them. What is left to do for each version:

1. **Merge the tag.** Conflicts can appear in the modules listed above, mostly in `core/archive_install.py`, where `install_archive()` is one long function in wLib and four steps here. Code that was moved keeps wLib's order and names: take wLib's change and put it in the step that now holds those lines.
2. **Look for new file work.** A new wLib feature that reads or writes a game folder works at once, but over the network share. Running it on the worker needs a method in `FileWorker`.
3. **Look for new database reads in the file steps.** Code under `place_files()` or `finish_install()` cannot open the library: the worker's `get_connection` raises. Read the value in `gather_install_context()` and carry it in `InstallContext`.
4. **Raise `PROTOCOL_VERSION`** when `InstallContext`, `PlacedInstall` or `RecordedInstall` get a field that an older worker would misread.
5. **Run the checks.** `tests/test_remote_api.py` fails when wLib code imports the worker. `tests/test_remote_mods_same.py` and `tests/test_remote_recipes_same.py` run wLib's own tests with the files on a worker.

## Where work runs

Every piece of work asks the same question: does the worker serve every folder this touches?

1. `settings.hello()` calls `GET /v1/hello`, refuses a worker of another `PROTOCOL_VERSION` (another wLib version is only noted: `build_note()`), and translates its folders into this device's paths (`seen_from_here()`). What it said is remembered in the `remote_worker_folders` setting.
2. If the worker serves every folder involved (for an install: the library folder, the archive or an inbox, and the previous version's launch files), the work goes to the worker. If it serves the library folder but the archive is a file on this device, `upload.py` copies the archive into a `.wlib-staging-upload-*` folder in the library folder first. Otherwise the work runs on the device.
3. If the worker cannot be used (it does not answer, speaks another protocol, refuses the token, or presents another certificate), `outside_worker()` compares the paths with the folders it served when it was last reached, without touching them (`lexically_within()`: an NFS mount can hang while its server is away). Paths outside those folders run on the device; installs and mod changes inside them fail with the reason, while deletes and Storage measures run on the device. Moves do too when the worker does not answer, with a warning that it is slower; any other refusal fails the move. On a device that never reached its worker every install fails with the reason, and the other work runs on the device.

## An install, step by step

1. The app reads `gather_install_context()` and calls `hello`.
2. It writes the job to its own list (`pending.save()`, phase `placing`) before it asks, so a crash or a lost answer never leaves a job it does not know, then posts `POST /v1/jobs/place` with a job id it made, and its own `sys.platform`: the worker picks the launch file for the device's system (a Ren'Py game's `.exe` for a Windows device, its `.sh` for a Linux one), not for its own.
3. The worker claims the game's folders (`worker.common.Claims`: a second install or move of the same game gets `409 busy`), saves the job in `.wlib-worker/installs/<id>.json` in the served folder, and runs `place_files()`. The app polls `GET /v1/jobs/<id>` into the dialog's progress; cancel is `POST /v1/jobs/<id>/cancel`.
4. When the job is `placed`, the app posts `/recording` (phase `recording`), runs `record_install()`, and on failure has the worker undo the placement (`/undo`).
5. Phase `recorded`: the app posts `/finish`. The worker runs `finish_install()`: the game's Wine prefix, its mods and the files the user added into the new version, the old version removed, the archive deleted when asked. The settings of a prefix that could not move come back as `prefix_settings`, and the app writes them (`save_prefix_settings()`), as it saves the entries of added RPG Maker plugins before the placement (`save_added_rpgm_plugins()`).

If the dialog stops waiting (the app closes, or the worker does not answer for 60 seconds), `install_archive` returns `error_code: "install_continues_on_worker"` and `core/remote/resume.py` follows the job in the background, at the next start too, and finishes it with `complete_install()`, as the dialog would. The worker never stops a job because nobody polls it: a placed job waits 7 days for its app, then closes it safely (undone if the app never started recording, else finished without removing anything). After a worker restart a job that was extracting starts over (one with an archive password fails, since the password was not saved), one that was moving files into place is reported as interrupted, and one that was finishing finishes.

## Protocol

JSON over HTTPS (the worker serves nothing else; the app also accepts an `http://` address, which the tests use) with `Authorization: Bearer <token>` on every request. A device gets the address, the token and the certificate fingerprint to pin from one connection code: `wlib-worker:` and base64url JSON `{"v": 1, "url", "token", "cert"}` (`connection_code()` and `read_connection_code()` in `protocol.py`). Request bodies are at most 20 MiB: a new download can carry a `.torrent`. Errors are `{"error", "error_code"}`; the install errors keep the codes the install dialog already handles (`install_cancelled`, `no_launcher_chosen`, `archive_password_required`, `archive_password_wrong`). `PROTOCOL_VERSION` in `core/remote/protocol.py` goes up with every change that an older worker or app would misread. It is 3 since wLib 2.1 (installs that add a part, install a single game file or carry added files and Wine prefixes; 2 came with wLib 2.0); a worker and an app of different protocols refuse each other, so update both.

The route table is `ROUTES` in `worker/server.py`:

| Endpoint | Does |
|----------|------|
| `GET /v1/hello` | Identity, served, inbox and unavailable folders, archive tools, what it can download |
| `POST /v1/locate` | Which served folder holds a marker file |
| `POST /v1/jobs/place`, `GET /v1/jobs/<id>` | Start an install; its state, stage, bytes, result or error |
| `POST /v1/jobs/<id>/cancel`, `/recording`, `/undo`, `/finish` | The steps of an install above |
| `POST /v1/trash` | Delete one `.wlib-trash-<ns>` folder inside a served folder |
| `POST /v1/measure`, `/v1/measure/cancel` | Disk use of one folder; stops after 9 minutes |
| `POST /v1/moves`, `GET /v1/moves/<id>` | Copy (or, on one filesystem there, check) a game folder move |
| `POST /v1/moves/<id>/commit`, `/revert`, `/cancel`; `POST /v1/moves/discard` | Finish, undo or drop a move; remove a copy a crash left |
| `GET`/`POST /v1/installed` | Where each device installed its games |
| `GET /v1/inbox`, `POST /v1/inbox/inspect` | Archives in the inbox folders, and what the install dialog reads from one |
| `GET`/`POST /v1/downloads`, `POST /v1/downloads/<id>/<action>` | Downloads the worker owns; pause, resume, remove, installed, seed, stop_seeding |
| `POST /v1/mods`, `GET /v1/mods/<id>`, `POST /v1/mods/<id>/cancel` | One mod operation in a game folder |

## Files on disk

| Where | File | What |
|-------|------|------|
| Device settings (device-local, never synced) | `remote_worker_enabled`, `_url`, `_token`, `_cert_sha256`, `_downloads` | The worker's address, token and switches |
| | `remote_worker_folders` | What the worker served when last reached |
| Device data folder | `nas-installs.json` (0600) | Installs handed to the worker and not finished here yet (`pending.py`) |
| | `game-file-jobs.json` | Move records, with `copy: true` for a copy made on the worker |
| Worker state folder (`WLIB_WORKER_STATE`) | `token`, `tls.pem`, `code-shown` (0600) | The worker's token, and its self-signed certificate with the key. The worker reads `token` again when it changes, so `code --new` needs no restart. `code-shown` names the container that logged the connection code, so it is logged once per container |
| Library folder | `.wlib-worker/installs/<id>.json` (worker's user only) | The worker's install jobs; never the archive password |
| | `.wlib-installed.json` | Where devices installed their games (`worker/installed.py`) |
| | `.wlib-staging-*.alive` | A staging folder in use; `.wlib-staging-upload-*` holds a copied archive |
| | `.wlib-marker-*` | Empty, for a moment, while a device finds its folders |
| Worker downloads folder | `wLib downloads/`, `.wlib-jobs/`, `torrents/` | Downloads, one private record each, the torrent engine's folders |

## Trying it without a NAS

A worker and the app can run on one machine against two local folders. That is enough to work on every feature except the NFS and SMB caching (`share_cache.py`).

1. Make a library folder and an inbox folder, with an archive to install in the inbox:

   ```bash
   mkdir -p ~/wlib-worker-test/library ~/wlib-worker-test/inbox ~/wlib-worker-test/state
   ```

2. Start the worker from the repository root. It listens on loopback, makes its token and certificate in the state folder and logs the connection code:

   ```bash
   WLIB_WORKER_ADDRESS=127.0.0.1 WLIB_WORKER_STATE=~/wlib-worker-test/state WLIB_WORKER_FOLDERS=~/wlib-worker-test/library WLIB_WORKER_INBOX=~/wlib-worker-test/inbox WLIB_WORKER_DOWNLOADS=off uv run python -m worker
   ```

   `uv run python -m worker code` (with the same `WLIB_WORKER_ADDRESS` and `WLIB_WORKER_STATE`) prints the code again.

3. Start the app with a data folder of its own, so the test does not touch your library:

   ```bash
   WLIB_DATA_DIR=~/wlib-worker-test/app DEV_MODE=1 uv run python main.py
   ```

4. In Settings → Library folders, add `~/wlib-worker-test/library`. In Settings → Remote worker, paste the code: the app tests the connection, turns *Use the remote worker* on and lists the library folder as served.
5. Install the archive with *From NAS* in the install dialog, then update it, move it, add a mod and look at the Storage page. The worker's log shows each job.

The device and the worker see the folder at the same path here. To try path translation (`shares.py`), give the app another path to the same folder, for example with `sudo mount --bind ~/wlib-worker-test/library /mnt/wlib-library`, and add `/mnt/wlib-library` as the library folder instead. To try the fallback, stop the worker: installs into another library folder run on the device, and installs into the served one fail with the reason.

## Tests

The worker tests start a real worker on `127.0.0.1` against temporary folders.

- `tests/test_remote_worker.py`: installs through a worker, refusals, cancel, undo, trash.
- `tests/test_remote_resume.py`: installs that outlive the dialog, archives copied to the NAS.
- `tests/test_remote_shares.py`, `tests/test_remote_tls.py`: path translation; https and certificate pinning.
- `tests/test_remote_moves.py`, `tests/test_remote_storage.py`, `tests/test_remote_inbox.py`, `tests/test_nas_installed.py`, `tests/test_nas_downloads.py`: one each for moves, the Storage page, inbox folders, install locations and downloads.
- `tests/test_remote_mods.py`; `tests/test_remote_mods_same.py` and `tests/test_remote_recipes_same.py` run the Mods tab and recipe tests again with the library served by a worker (`tests/mods_worker.py`).
- `tests/test_worker_routes.py`: the route table. `tests/test_api_remote_worker.py`: the settings bridge. `tests/test_worker_pairing.py`: the token, certificate and connection code. `tests/test_worker_redact.py`: the redacted log. `tests/test_worker_requirements.py`: `worker/requirements.txt` matches `uv.lock`.
- CI: `.github/workflows/remote-worker.yml` builds the image, starts it, and checks the connection code and the token refusal.
- `tests/test_archive_install_split.py`, `tests/test_archive_rar_codec.py`, `tests/test_install_background.py`: the install split, the RAR codec check, *Continue in background*.
- UI: `tests/remote_worker_ui_check.js` and `tests/background_installs_ui_check.js` (browser mocks `?mock-worker` and `?mock-installs`, see [Frontend](frontend.md)).

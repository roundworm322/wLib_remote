# wLib install worker

Runs the file side of archive installs (extraction, the move into place,
mods, save carry-over, removal of the old version) on a machine next to the
library's storage. Each wLib app keeps its own library database and only
sends instructions; no game data crosses the app's network link.

## How an install runs

1. The app reads what the install needs from its database
   (`gather_install_context()`) and calls `GET /v1/hello`. It refuses a
   worker that runs another protocol, wLib version or build commit.
2. If the worker serves the library folder, the archive's folder and the
   previous version's folder, the app posts `POST /v1/jobs/place`; otherwise
   the install runs in the app as before.
3. The worker runs `place_files()`. The app polls `GET /v1/jobs/<id>` into
   the install dialog's progress; cancel goes to `POST /v1/jobs/<id>/cancel`.
4. The app writes its database (`record_install()`). If that fails it calls
   `POST /v1/jobs/<id>/undo`, which puts the previous version back.
5. The app posts `POST /v1/jobs/<id>/finish`: mods into the new version,
   the old version removed, the archive deleted when asked.

Errors keep the app's own error codes (`install_cancelled`,
`no_launcher_chosen`, `archive_password_required`, `archive_password_wrong`),
so the install dialog behaves as for a local install.

## Downloads

File-host downloads (Pixeldrain, MEGA, Buzzheavier) whose download folder
the worker serves (a library folder or a `WLIB_WORKER_INBOX` folder) are
fetched by the worker:

1. The app resolves the link as before: a masked F95/LewdCorner link goes
   through the browser extension on the device, which yields the file-host
   address.
2. The app posts `POST /v1/downloads` with that address, the download
   folder, the speed limit and this device's Pixeldrain key or MEGA session
   (only for that host). The worker fetches the file with the app's own host
   code, into the same folder and under the same names as the app would.
3. The app polls `GET /v1/downloads/<id>` into its queue (the row says
   *on NAS*). Pause (`/pause`) keeps the resumable partial file; cancel
   (`/cancel`) deletes it; a changed speed limit goes to `/rate`.
4. The finished archive is in a folder the worker serves, so its install
   runs on the worker too.

When the worker is set up but does not answer, the download fails rather
than pass the file through the device. A download nobody polls for two
minutes pauses; the app's next start continues it. Torrents (RPDL) and
DLsite downloads still run in the app.

Each download has its own speed limit, so two downloads from one device can
use twice that device's limit.

## File Centipede inbox

Folders in `WLIB_WORKER_INBOX` (File Centipede's `temp/`) need not be
mounted on any device. The install dialog's **From NAS** button lists their
archives (`GET /v1/inbox`: the inbox folders and one level of subfolders,
each multi-part archive once). Picking one reads it on the worker
(`POST /v1/inbox/inspect`: parts, format, extraction tool); title, version
and destination come from the app's database as for any archive. The
install itself is an ordinary worker install.

After the install the worker moves the archive, with every part, into
`wlib-installed/` inside its inbox folder, so the list shows only what is
left to install (a second set with the same names goes into a dated
subfolder). That needs write access to the inbox folder; on a read-only
mount the archive stays where it is. Ticking *Delete the archive* in the
dialog deletes it instead.

## Deletes

Removing a game or an old version renames its folder in the app at once
(`.wlib-trash-<number>` next to it, so the library looks right immediately).
The slow recursive delete is then offered to the worker with
`POST /v1/trash {"path": ...}`; when the worker is off or does not serve the
folder, the app deletes it itself, as before. The worker accepts only folders
with wLib's trash name, directly inside a served folder, and not links. It
also finishes trash left over from before it last stopped.

## Requirements

- Every device mounts the library at the **same path** as the worker
  (`/mnt/warm`). Paths are never translated.
- The worker and every app are built from the same commit.
- Files the worker creates must be writable by every device. Extraction
  keeps the archive's modes and adds owner write only, so group write is not
  enough: squash every device to one uid on the NFS export
  (`all_squash,anonuid=<uid>,anongid=<gid>`) and run the worker as that uid.

## Configuration

| Variable | Meaning |
| --- | --- |
| `WLIB_WORKER_TOKEN_FILE` | File with the bearer token, at least 32 characters (required) |
| `WLIB_WORKER_FOLDERS` | Library folders to serve, `:`-separated (required) |
| `WLIB_WORKER_INBOX` | Further folders to read archives from and download into (the apps' download folder) |
| `WLIB_WORKER_BIND` | Listen address (image default `0.0.0.0`; publish the port on one LAN address only) |
| `WLIB_WORKER_PORT` | Port (default `7841`) |

In each app: Settings → Install worker (address `http://192.168.1.10:7841`,
the token, then *Test connection*). These settings stay on the device:
backups and library sync do not include them.

## Safety

- Every request needs the token (constant-time compare). Request bodies,
  which can carry archive passwords, are never logged.
- Every path is resolved (`realpath`) and must lie in a served folder (or
  the inbox, for archives): the library folder, the archive, the previous
  version's launch files, the folders it removes and the archive parts it
  deletes. Links inside archives are checked as in the app.
- One install at a time per library folder (`409 busy` for the others). A
  place job nobody polls for two minutes is cancelled.
- The worker never opens a library database (`get_connection` raises).
- Downloads go only to served folders and only from the three file hosts;
  the file-host address must belong to the named host. Addresses, keys and
  sessions arrive in request bodies and are never logged.

## Build and run

```bash
docker build -f worker/Dockerfile --build-arg WLIB_BUILD_COMMIT="$(git rev-parse HEAD)" -t local/wlib-worker:"$(git rev-parse --short HEAD)" .
```

See `compose.example.yaml`. Without Docker: `python -m worker` from the
repository root, with the variables above.

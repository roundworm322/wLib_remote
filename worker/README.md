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
| `WLIB_WORKER_INBOX` | Further folders to read archives from |
| `WLIB_WORKER_BIND` | Listen address (image default `0.0.0.0`; publish the port on one LAN address only) |
| `WLIB_WORKER_PORT` | Port (default `7841`) |

In each app (Settings UI comes with stage 3; until then, in the database's
`settings` table): `remote_worker_enabled` = `true`, `remote_worker_url` =
`http://192.168.1.10:7841`, `remote_worker_token`. These settings stay on the
device: backups and library sync do not include them.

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

## Build and run

```bash
docker build -f worker/Dockerfile --build-arg WLIB_BUILD_COMMIT="$(git rev-parse HEAD)" -t local/wlib-worker:"$(git rev-parse --short HEAD)" .
```

See `compose.example.yaml`. Without Docker: `python -m worker` from the
repository root, with the variables above.

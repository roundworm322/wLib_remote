# wLib install worker

For a library on a NAS (or any server) that devices mount over NFS: the
worker runs next to the storage and does the heavy file work there:
downloads, archive extraction, installs and updates, deletes. Each wLib app
keeps its own library database and only sends instructions, so no game data
crosses the device's network link.

Without a worker set up, wLib works as before. Everything machine-specific
is configured, not built in: the worker's folders, address and owner in its
compose `.env`, and the worker's address and token in each app's settings.

## Set up

1. **Storage.** Export the library over NFS and mount it at the **same
   path** on every device (`/mnt/games`, say). Squash every device to one
   uid on the export (`all_squash,anonuid=<uid>,anongid=<gid>`); the worker
   runs as that uid (see Requirements).
2. **Image.** On a machine with Docker, at the commit the apps are built
   from:

   ```bash
   docker build -f worker/Dockerfile --build-arg WLIB_BUILD_COMMIT="$(git rev-parse HEAD)" -t local/wlib-worker:"$(git rev-parse --short HEAD)" .
   ```

3. **Worker.** On the machine that holds the library, put
   `compose.example.yaml` (as `compose.yaml`) and `env.example` (as `.env`)
   in one folder, fill in `.env`, create the token file (the compose file
   says how) and run `docker compose up -d`.
4. **https (recommended).** Without it the token and archive passwords
   cross the network readable. Make a self-signed certificate next to the
   compose file:

   ```bash
   openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj "/CN=wlib-worker" -keyout wlib_worker_tls.key -out wlib_worker_tls.crt
   ```

   Give both files to the worker's uid (`chown <uid>:<gid>`, key mode 0400),
   uncomment the TLS volume in the compose file and set `WLIB_TLS_HOST_DIR`,
   `WLIB_TLS_CERT` and `WLIB_TLS_KEY` in `.env`. The worker logs the
   certificate's SHA-256 fingerprint at startup (`docker compose logs`); it
   is also `openssl x509 -in wlib_worker_tls.crt -noout -fingerprint -sha256`.
5. **Apps.** In each app: Settings → Install worker: the worker's address
   (`https://<address>:7841`, or `http://` without step 4), the token and,
   for a self-signed certificate, its fingerprint; then *Test connection*,
   which lists the library folders the worker serves. These settings stay
   on the device: backups and library sync do not include them.
6. **Downloads (optional).** Set the app's download folder to a folder the
   worker serves (inside the library, or an inbox folder) so downloads run
   on the worker too.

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

Each device remembers which folders the worker served the last time it
answered. When the worker cannot be reached, work in those folders fails with
a clear message (it never falls back to moving the archive through the
device), and work anywhere else runs on the device as if no worker were set
up. A device that has never reached its worker waits for it everywhere. Any
other refusal (a wrong token, another build, a certificate that does not
match) is always reported, never worked around.

Several devices may install into one shared library at the same time: an
install marks its `.wlib-staging-*` folder live (`<folder>.alive`, touched
every minute), and the cleanup of leftovers from crashed installs leaves
folders touched in the last 15 minutes (by the share's own clock) alone.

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
   *Downloading on NAS*). Pause (`/pause`) keeps the resumable partial file; cancel
   (`/cancel`) deletes it; a changed speed limit goes to `/rate`.
4. The finished archive is in a folder the worker serves, so its install
   runs on the worker too.

When the worker is set up but does not answer, a download into one of its
folders fails rather than pass the file through the device. A download
nobody polls for two minutes pauses; the app's next start continues it.
Torrents (RPDL) and DLsite downloads still run in the app.

Partial files (`*.part`) in a folder the worker serves may belong to a paused
download on any device, so the app's cleanup leaves them there for 30 days
after their last write. Finished archives older than seven days
are still cleaned up as before.

Each download has its own speed limit, so two downloads from one device can
use twice that device's limit.

## Inbox folders

An inbox folder is any folder on the worker's machine that archives arrive
in, typically a download manager's output folder (JDownloader, File
Centipede, a browser's download folder on the NAS...). Inbox folders
(`WLIB_WORKER_INBOX`) need not be mounted on any device. The install
dialog's **From NAS** button lists their archives (`GET /v1/inbox`: each
inbox folder and `WLIB_WORKER_INBOX_DEPTH` levels below it, each multi-part
archive once). Picking one reads it on the worker
(`POST /v1/inbox/inspect`: parts, format, extraction tool); title, version
and destination come from the app's database as for any archive. The
install itself is an ordinary worker install.

After the install the worker moves the archive, with every part, into the
`WLIB_WORKER_INBOX_INSTALLED` folder inside its inbox folder
(`wlib-installed/` by default; `keep` leaves it in place), so the list shows
only what is left to install (a second set with the same names goes into a
dated subfolder). That needs write access to the inbox folder; on a
read-only mount the archive stays where it is. Ticking *Delete the archive* in the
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

- Every device mounts the library at the **same path** as the worker.
  Paths are never translated.
- The worker and every app are built from the same commit. The worker
  image records it at build time; an app or worker run from a git checkout
  reads the checkout's HEAD (uncommitted changes are not seen); a packaged
  app reports none, and then only the wLib version is compared.
- Files the worker creates must be writable by every device. Extraction
  keeps the archive's modes and adds owner write only, so group write is not
  enough: every device must reach the files as one uid, and the worker runs
  as that uid. Either every device already uses the same uid (and gid) and
  the export does not squash it, or the export squashes every device to one
  (`all_squash,anonuid=<uid>,anongid=<gid>`).
- An inbox folder written by another program (a download manager running
  as its own user) needs read access for the worker, and write access to
  move installed archives: give the worker that folder's group as a
  supplementary group (`group_add` in compose, `SupplementaryGroups=` in
  systemd), with the folder group-writable. Files the download manager
  writes must be group-readable.

## Configuration

| Variable | Meaning |
| --- | --- |
| `WLIB_WORKER_TOKEN_FILE` | File with the bearer token, at least 32 characters (required) |
| `WLIB_WORKER_FOLDERS` | Library folders to serve, `:`-separated (required). A folder that is not there (a locked or unmounted share) is not served, and is served from the first request after it appears |
| `WLIB_WORKER_INBOX` | Inbox folders: archives to install with *From NAS*, and download folders outside the library, `:`-separated |
| `WLIB_WORKER_INBOX_DEPTH` | Folder levels of an inbox folder listed (default `2`: its files and one level of subfolders) |
| `WLIB_WORKER_INBOX_INSTALLED` | Folder inside an inbox folder that installed archives move into (default `wlib-installed`), or `keep` |
| `WLIB_WORKER_MOUNTS` | Mount points, `:`-separated, that must be mounted before folders at or below them are served: an encrypted dataset or automount whose bare mount point folder exists while it is locked, where writing would fill the wrong disk (optional) |
| `WLIB_WORKER_BIND` | Listen address (image default `0.0.0.0`; publish the port on one LAN address only) |
| `WLIB_WORKER_PORT` | Port (default `7841`) |
| `WLIB_WORKER_TLS_CERT` | Certificate (PEM) to serve https with; set with `WLIB_WORKER_TLS_KEY`, or neither for plain http |
| `WLIB_WORKER_TLS_KEY` | Its private key (PEM) |

With Docker, set these through `.env` (see `env.example`); the compose file
maps them.

## Safety

- Every request needs the token (constant-time compare). Request bodies,
  which can carry archive passwords, are never logged.
- With a certificate the worker serves https only (TLS 1.2 or later). The
  app checks the certificate against the fingerprint saved in its settings
  (or, with none saved, against the device's trusted CAs and the host
  name), never follows redirects, and refuses a fingerprint with an
  `http://` address. *Test connection* shows the fingerprint a worker
  presents when it does not match, to compare with the worker's log; it is
  never saved without the user entering it.
- Every path is resolved (`realpath`) and must lie in a served folder (or
  the inbox, for archives): the library folder, the archive, the previous
  version's launch files, the folders it removes and the archive parts it
  deletes. Links inside archives are checked as in the app.
- Connections are capped (64), idle ones closed after 30 seconds, and the
  TLS handshake and each request must arrive within 60 seconds however
  slowly they trickle in. Keep the port on the LAN: the cap is shared by
  every client.
- One install at a time per library folder (`409 busy` for the others). A
  place job nobody polls for two minutes is cancelled.
- The worker never opens a library database (`get_connection` raises).
- Downloads go only to served folders and only from the three file hosts;
  the file-host address must belong to the named host. Addresses, keys and
  sessions arrive in request bodies and are never logged.

## Without Docker

`python -m worker` from a checkout of the same commit as the apps (Python
3.12 or later; besides the standard library it needs only `cryptography`,
for MEGA downloads, which the distribution's package provides; plus
`7zz`/`7z` and `unrar` for 7z and rar archives), with the variables above.
Run it as the library's uid, never as root. `wlib-worker.service.example`
is a systemd unit with restrictions close to the container's.

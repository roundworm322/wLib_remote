# wLib install worker

For a library on a NAS (or any server). What is expensive on a laptop and
cheap next to the storage runs there: downloads, archive extraction, installs,
updates and deletes. The devices only say what to do, so no game data crosses
their network link, and a download goes on when the laptop sleeps.

| Job | Runs on the worker |
| --- | --- |
| Installing or updating from an archive on the NAS | always, for library folders the worker serves |
| Installing from an archive on the device (DLsite, a browser download...) | the device copies the archive to the library share, the worker extracts it there |
| Moving a game between library folders | when the worker serves both |
| Measuring game folders for the Storage page | for folders the worker serves |
| Pixeldrain, MEGA and Buzzheavier downloads | when the user picks *The NAS* (per download; the default is a setting) |
| RPDL torrents, with their seeding | the same |
| Adding, turning on or off, ordering and removing mods, and install recipes | for games in a library folder the worker serves (a setting turns it off) |
| Archives any other program puts on the NAS | *From NAS* in the install dialog |
| Deleting old versions and removed games | always, for library folders the worker serves |

DLsite downloads stay on the device (a DLsite archive then installs like
any archive on the device). Without a worker set up, wLib
works as before, and with one the user can still download to the device.

Everything machine-specific is configured, not built in: the worker's
folders, address and owner in its compose `.env`, and the worker's address
and token in each app's settings.

## Set up

1. **Storage.** Share the library with every device (NFS is what is tested)
   and add it in wLib as a library folder. Its path may differ between the
   worker and the devices. On NFS, squash every device to one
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
   which lists the library folders the worker serves (and says so while
   *Install on the NAS* is still off). These settings stay on the device:
   backups and library sync do not include them.
6. **Downloads (optional).** Give the worker an inbox folder (or set
   `WLIB_WORKER_DOWNLOADS`): its downloads go into `wLib downloads` inside
   it. No device needs that folder mounted.

## More than one device

Every device with the library mounted, wLib and the worker's address and token
works on the same games:

- **Downloads** belong to the worker, so each device lists them, whichever
  started them, for the games in its own library.
- **Installed games:** the worker keeps a small index in each library folder
  (`.wlib-installed.json`) of where games are. At start and after a library
  sync, a device links the games it knows but has no working launch file for.
  A game that launches now is never changed.
- **The game list itself** (titles, notes, play state) comes from wLib's own
  library sync.

Away from home, a VPN that reaches the NAS is enough: the share and the
worker's port. Managing the library needs little bandwidth; playing reads the
game's files over the link.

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

An archive on the device (not in a served or inbox folder) is first copied,
through the device's own mount of the library share, into a hidden
`.wlib-staging-upload-*` folder in the library folder; the copy shows as
*copying to the NAS* with a percent and can be cancelled. The worker then
installs from it as from an inbox archive, and removes the copy when the job
ends however it ends (a failed or cancelled copy is removed by the device).
*Delete the archive* deletes the device's original once the install is done.

### Installs outlive the device

The worker writes each install job to
`<library folder>/.wlib-worker/installs/<id>.json` (readable by the worker's
user only; never the archive password), and the device keeps its own list
(`nas-installs.json` in its data folder). The device names the job (`"id"`
in the place request) and writes its list before it asks, so a crash or a
lost answer never leaves a job it does not know. So an install goes on when
the laptop sleeps, the app is closed or crashes, or the worker restarts:

- The worker never stops a job because nobody polls it. A job whose files are
  placed waits for its app for 7 days (counted from the app's last request,
  also across worker restarts), then is closed: the new version stays, the
  old one is kept.
- After a worker restart, a job that was extracting starts over (one with an
  archive password is reported instead, as the password was not saved); one that was
  moving files into place is reported as interrupted (the library folder is
  left as it was found); one waiting for its app waits again; one finishing
  finishes.
- When the app is closed, or loses the worker mid-install, the dialog says the
  install goes on on the NAS. When the app runs again (and while it runs) it
  writes the library entry, finishes the job and shows a notification;
  ended jobs are forgotten after 7 days.
- *Continue in background* in the install dialog closes it while the install
  runs (on the NAS or on the device): the library can be used meanwhile, the
  game being updated stays locked, and a notification says how it ended.

One install or move per game at a time: the previous version's folders and
the title in its library folder are held, so a second install of the same
game gets `409 busy`, while other games install in parallel.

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

The device does only what needs it: it resolves the link (a masked F95 or
LewdCorner link goes through its browser extension) or fetches the `.torrent`
(it has the RPDL sign-in). It then hands the download over with
`POST /v1/downloads`, and the worker owns it:

- The download dialog offers *Download on: The NAS / This device* when the
  worker can take the picked mirror or torrent. When the worker is set up but
  does not answer or runs another build, the dialog says the download runs on
  this device and why.
- It finishes with no app running, and continues after a worker restart.
- It retries network errors itself. A link that expired needs the device
  again: the row says so, and *Retry* resolves a new one.
- `GET /v1/downloads` lists all of them for every device. Their rows use none
  of the device's download slots, speed limit or pause while a game runs.
- A finished archive or torrent installs like anything else in an inbox
  folder, on the worker.

Files are in `<downloads folder>/wLib downloads/`: archives and partial files,
private records in `.wlib-jobs/`, and torrents in `torrents/`. Something may
clean that folder at any time (a nightly job, the user): a download whose
record is gone leaves every device's list.

Torrents use the app's own engine, in a process of its own. Each keeps the
seeding rules (ask, always or never; ratio; hours) of the device that added
it. They leave from the worker's address. Peers reach it only if the machine
lets them; without that, torrents still download over outgoing connections.

## Mods

Turning a mod on or off renames each of its files, and each rename checks both
paths first. Over a network share that is several round trips per file: a mod
of 350 files took about 15 seconds at 3 ms and over a minute at 25 ms, and 1 to
2 seconds on the worker.

- The game's folder decides. Mods of a game in a library folder the worker
  serves are changed there; mods of a game on the device's own drive never
  are. *Change mods on the NAS* in Settings turns it off.
- A mod file or folder on the device crosses the network as one file and is
  unpacked on the worker. One in an inbox folder is read where it is. "Get mod
  from thread" offers the NAS for these games.
- `POST /v1/mods` runs one operation of `core/game_mods.py`, with the same mod
  list, journal and repair. The app makes the operation's id, so asking again
  after a lost answer never runs it twice.
- One device at a time changes a game, and none while an install replaces it.
  Without the worker the mod list still opens, but nothing is changed from the
  device: it could interleave with a change the worker is running.
- A stopping worker lets a running change finish. One cut off by a crash is
  undone when the mods are next opened, or at the next start of the app that
  asked for it.
- After a change the app asks the server for the changed folders again
  (`core/remote/nfs_cache.py`). An NFS mount could otherwise show the old files
  for as long as its `actimeo`.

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

## Moves

Two NFS exports are two filesystems to a device, so moving a game between
library folders used to copy every byte through it. When the worker serves
both folders the device posts `POST /v1/moves {"source", "target"}` and the
worker copies the game into `<target>/.wlib-move-<number>` next to its disks
(or, when both are one filesystem there, only renames). The device shows the
progress and then commits (`POST /v1/moves/<id>/commit`): the copy (or the
folder) gets its final name, the library points at it, and the old folder
goes to the trash. If the library cannot take the new place, `revert` puts
everything back. The device records the copy's name first; a copy left by a
crash is removed with `POST /v1/moves/discard` on the next start (kept for a
later start while the worker is away). The device records the move itself
before the commit too: when the commit's answer is lost it asks the worker
how the move stands, and if the worker stays away, its next start keeps the
folder the library names and deletes the other. A move whose device stopped
asking about it for 10 minutes is dropped (a running copy is cancelled), so
it holds neither the game nor disk space. When the worker cannot be reached,
the move runs on the device as before, and its result warns that it was
slower.

## Storage page

The Storage page measures a folder in a served or inbox folder on the worker
(`POST /v1/measure {"path", "id", "scan"}`: bytes, files, skipped), one stat
per file on its own disk instead of one network round trip each. A cancelled
scan stops the walk (`POST /v1/measure/cancel {"id"}`), and a walk stops by
itself after 9 minutes (the device then measures that folder). The measures
of one scan share the files they saw, so a file with several hard links
counts once. A worker that does not answer is left alone for five minutes,
and the device measures meanwhile.

## Deletes

Removing a game or an old version renames its folder in the app at once
(`.wlib-trash-<number>` next to it, so the library looks right immediately).
The slow recursive delete is then offered to the worker with
`POST /v1/trash {"path": ...}`; when the worker is off or does not serve the
folder, the app deletes it itself, as before. The worker accepts only folders
with wLib's trash name, directly inside a served folder, and not links. It
also finishes trash left over from before it last stopped.

## Requirements

- The library folder is the same storage on both sides; its path does not
  matter. At each contact the app puts an empty `.wlib-marker-*` file in its
  library folders, asks the worker where it sees it (`POST /v1/locate`) and
  deletes it. Paths are then translated in every request and answer
  (`core/remote/shares.py`). *Test connection* shows folders with another path.
- A folder that only has the same path as one of the worker's, such as a local
  `/mnt/games`, is recognised that way and is never touched by the worker. On
  a share this device cannot write to, where no marker fits, wLib's own
  network share detection (`is_network_filesystem()`) decides.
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
- The worker extracts every archive the apps do: zip and tar with Python,
  7z and split zips with 7-Zip, rar with 7-Zip's RAR codec or unrar. The
  image (Debian 13) installs `7zip`, `7zip-rar` and `unrar`, and its build
  stops if one is missing. Debian's `7zip` alone has no RAR codec: `7z x`
  then fails every compressed RAR member with "Unsupported Method". wLib
  uses a 7-Zip for rar only when `7z i` lists the `Rar5` codec, and unrar
  otherwise. A worker without a tool logs "Cannot extract ..." at start, and
  *Test connection* shows it.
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
| `WLIB_WORKER_FOLDERS` | Library folders to serve, `:`-separated (required). A folder that is not there is not served until it appears |
| `WLIB_WORKER_INBOX` | Inbox folders: archives to install with *From NAS*, `:`-separated |
| `WLIB_WORKER_DOWNLOADS` | Folder the worker downloads into, outside the library (default: the first inbox folder; `off`: no downloads on the worker) |
| `WLIB_WORKER_MAX_DOWNLOADS` | File-host downloads at the same time, 1 to 10 (default `2`); torrents do not count |
| `WLIB_WORKER_DOWNLOAD_LIMIT` | KiB/s for the file hosts together, and for the torrents together (default `0`: no limit) |
| `WLIB_WORKER_INBOX_DEPTH` | Folder levels of an inbox folder listed (default `2`: its files and one level of subfolders) |
| `WLIB_WORKER_INBOX_INSTALLED` | Folder inside an inbox folder that installed archives move into (default `wlib-installed`), or `keep` |
| `WLIB_WORKER_MOUNTS` | Optional, for storage that can be absent while the worker runs (an encrypted dataset, an automount): mount points, `:`-separated, that must be mounted before folders at or below them are used, so nothing is written to the bare folder. Most setups leave it empty |
| `WLIB_WORKER_BIND` | Listen address (image default `0.0.0.0`; publish the port on one LAN address only) |
| `WLIB_WORKER_PORT` | Port (default `7841`) |
| `WLIB_WORKER_TLS_CERT` | Certificate (PEM) to serve https with; set with `WLIB_WORKER_TLS_KEY`, or neither for plain http |
| `WLIB_WORKER_TLS_KEY` | Its private key (PEM) |

With Docker, set these through `.env` (see `env.example`); the compose file
maps them.

## Safety

- Every request needs the token (constant-time compare). Request bodies,
  which can carry archive passwords, are never logged.
- The torrents' files hold the user's RPDL passkey and the records the
  file-host links: both are readable by the worker's user only. Links are
  dropped from a record when the file is there. Accounts (a Pixeldrain key, a
  MEGA session) are used from memory and never written.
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
- One install or move at a time per game (`409 busy` for another of the
  same game). Job records in `.wlib-worker/` are private to the worker's user.
- The worker never opens a library database (`get_connection` raises).
- Downloads go only into the worker's downloads folder and only from the three
  file hosts and from torrents. The file-host address must belong to the named
  host. None of it is logged.

## Without Docker

`python -m worker` from a checkout of the same commit as the apps (Python
3.12 or later; besides the standard library it needs `cryptography` for MEGA
and `libtorrent` 2.x for RPDL, which without it stays on the devices; plus
`7z` for 7z archives and split zips, and `unrar` or 7-Zip's RAR codec, such
as Debian's `7zip-rar`, for rar archives), with the variables above.
Run it as the library's uid, never as root. `wlib-worker.service.example`
is a systemd unit with restrictions close to the container's.

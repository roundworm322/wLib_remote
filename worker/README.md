# wLib remote worker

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

How it works inside, for people working on the code, is in
[docs/remote-worker.md](../docs/remote-worker.md).

## Set up

1. **Storage.** Share the library with every device over NFS or SMB and add
   it in wLib as a library folder. Its path may differ between the worker and
   the devices. Every device must reach the files as the uid the worker runs
   as (see Requirements):
   - **NFS:** squash every device to that uid on the export
     (`all_squash,anonuid=<uid>,anongid=<gid>`).
   - **SMB (Samba):** in the share, `force user` and `force group` set to
     that user and group, with `create mask = 0664` and
     `directory mask = 0775`. On a Linux device, mount the share with the
     option `closetimeo=0` (for example `vers=3.1.1,closetimeo=0` in
     `/etc/fstab`): by default the mount keeps a closed file open on the
     server for a second, and a file reopened in that second after an update
     on the NAS reads the old version. *Test connection* names a mount
     without it.
   - **iSCSI** does not fit: a disk on it can be mounted by one machine at a
     time, so the NAS and the devices cannot both reach the files. Run the
     worker on the machine that mounts it and share it from there instead.
2. **Image.** On a machine with Docker, from a checkout of wLib (the same
   version as the apps is best; any version that speaks the same protocol
   works):

   ```bash
   docker build -f worker/Dockerfile --build-arg WLIB_BUILD_COMMIT="$(git rev-parse HEAD)" -t local/wlib-worker:"$(git rev-parse --short HEAD)" .
   ```

3. **Worker.** On the machine that holds the library, put
   `compose.example.yaml` (as `compose.yaml`) and `env.example` (as `.env`)
   in one folder, fill in `.env` and run `docker compose up -d`.
4. **Connection code.** On first start the worker makes its own token and
   https certificate (kept in the `wlib-worker-state` volume) and logs a
   connection code: see `docker compose logs wlib-worker`. The code holds the
   worker's address, its token and its certificate's fingerprint. Anyone
   with it who can also reach the worker on your network can use it, so
   keep it like a password.
   - `docker compose exec wlib-worker python -m worker code` prints it again.
   - `docker compose exec wlib-worker python -m worker code --new` makes a
     new token, and so a new code, when the old one got somewhere it should
     not be (a log you shared, a chat). The old code stops working at once,
     with no restart; paste the new one on each device.
   - `WLIB_LOG_CODE=false` in `.env` keeps the code out of the log. Set it
     before the first start, or run `code --new` after setting it.
5. **Apps.** In each app: Settings → Remote worker, paste the code into
   *Connection code*. The app fills in the address, the token and the
   certificate, then tests the connection: it lists the library folders the
   worker serves (and says so while *Use the remote worker* is still off).
   These settings stay on the device: backups and library sync do not
   include them.

   A token or certificate of your own (one a CA signed, say) still works:
   set `WLIB_WORKER_TOKEN_FILE`, or `WLIB_WORKER_TLS_CERT` and
   `WLIB_WORKER_TLS_KEY`, and mount the files. The code pins only a
   self-signed certificate; the devices check a CA-signed one against their
   trusted CAs. *Enter by hand* in the app takes the token and fingerprint
   one by one.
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

## Installs

An install from an archive in a served or inbox folder runs on the worker.
An archive on the device (DLsite, a browser download...) is first copied,
through the device's own mount of the library share, into a hidden
`.wlib-staging-upload-*` folder in the library folder; the copy shows as
*copying to the NAS* with a percent and can be cancelled. *Delete the
archive* deletes the device's original once the install is done.

An install goes on when the laptop sleeps, the app is closed or crashes, or
the worker restarts:

- The worker never stops an install because nobody asks about it. An install
  whose files are placed waits 7 days for its app to write the library
  entry, then the worker closes it: the new version stays, the old one is
  kept.
- After a worker restart, an install that was extracting starts over (one
  with an archive password is reported instead, as the password is never
  saved); one that was moving files into place is reported as interrupted,
  with the library folder left as it was found.
- When the app is closed, or loses the worker mid-install, the dialog says
  the install goes on on the NAS. When the app runs again (and while it
  runs) it writes the library entry, finishes the install and shows a
  notification.
- *Continue in background* in the install dialog closes it while the install
  runs (on the NAS or on the device): the library can be used meanwhile, the
  game being updated stays locked, and a notification says how it ended.

One install or move per game runs at a time (a second one is refused as
busy), while other games install in parallel, from any number of devices.

Each device remembers which folders the worker served the last time it
answered. When the worker cannot be used (it does not answer, speaks
another protocol, refuses the token, or presents another certificate), work
in those folders fails with the reason (it never falls back to moving the
archive through the device), and work anywhere else runs on the device as if
no worker were set up. A device that has never reached its worker waits for
it everywhere.

## Downloads

The device does only what needs it: it resolves the link (a masked F95 or
LewdCorner link goes through its browser extension) or fetches the `.torrent`
(it has the RPDL sign-in). It then hands the download over, and the worker
owns it:

- The download dialog offers *Downloaded by: The NAS / This device* when the
  worker can take the picked mirror or torrent. The NAS downloads into its
  downloads folder (below); this device into its own download folder. When the worker is set up but
  cannot be used, the dialog says the download runs on this device and why.
- It finishes with no app running, and continues after a worker restart.
- It retries network errors itself. A link that expired needs the device
  again: the row says so, and *Retry* resolves a new one.
- Every device lists all of them. Their rows use none of the device's
  download slots, speed limit or pause while a game runs.
- A finished archive or torrent installs like anything else in an inbox
  folder, on the worker.

Files are in `<downloads folder>/wLib downloads/`: archives and partial files,
private records in `.wlib-jobs/`, and torrents in `torrents/`. Something may
clean that folder at any time (a nightly job, the user): a download whose
record is gone leaves every device's list.

Torrents use the app's own engine, in a process of its own, and seed on the
worker, not on the device: the device can sleep or be off. Each keeps the
seeding rules (ask, always or never; ratio; hours) of the device that added
it. A torrent that a device downloads itself seeds on that device, as without
a worker. They leave from the worker's address. Peers reach it only if the machine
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
- One device at a time changes a game, and none while an install replaces it.
  Without the worker the mod list still opens, but nothing is changed from the
  device: it could interleave with a change the worker is running.
- A stopping worker lets a running change finish. One cut off by a crash is
  undone when the mods are next opened, or at the next start of the app that
  asked for it.

## Inbox folders

An inbox folder is any folder on the worker's machine that archives arrive
in, typically a download manager's output folder (JDownloader, File
Centipede, a browser's download folder on the NAS...). Inbox folders
(`WLIB_WORKER_INBOX`) need not be mounted on any device. The install
dialog's **From NAS** button lists their archives (each inbox folder and
`WLIB_WORKER_INBOX_DEPTH` levels below it, each multi-part archive once).
Picking one reads it on the worker; title, version and destination come from
the app's database as for any archive. The
install itself is an ordinary worker install.

After the install the worker moves the archive, with every part, into the
`WLIB_WORKER_INBOX_INSTALLED` folder inside its inbox folder
(`wlib-installed/` by default; `keep` leaves it in place), so the list shows
only what is left to install (a second set with the same names goes into a
dated subfolder). That needs write access to the inbox folder; on a
read-only mount the archive stays where it is. Ticking *Delete the archive* in the
dialog deletes it instead.

## Moves, deletes and the Storage page

- **Moves.** Two shares are two filesystems to a device, so moving a game
  between library folders would copy every byte through it. When the worker
  serves both folders it copies next to its disks instead (or, when both are
  one filesystem there, only renames), and the library points at the new
  folder only once it is complete. A crash on either side leaves the game in
  one place: the next start removes the other copy. When the worker cannot
  be reached, the move runs on the device as before, and its result warns
  that it was slower.
- **Deletes.** Removing a game or an old version renames its folder at once
  (`.wlib-trash-<number>` next to it, so the library looks right
  immediately); the slow delete then runs on the worker when it serves the
  folder, and on the device otherwise.
- **Storage page.** Folders the worker serves are measured on the worker, one
  stat per file on its own disk instead of one network round trip each. A
  worker that does not answer is left alone for five minutes, and the device
  measures meanwhile.

## Requirements

- The library folder is the same storage on both sides; its path does not
  matter. At each contact the app puts an empty `.wlib-marker-*` file in its
  library folders, asks the worker where it sees it and deletes it.
  *Test connection* shows folders with another path.
- A folder that only has the same path as one of the worker's, such as a local
  `/mnt/games`, is recognised that way and is never touched by the worker. On
  a share this device cannot write to, where no marker fits, wLib's own
  network share detection decides.
- The worker and the apps speak the same protocol (`PROTOCOL_VERSION`). It
  changes only when what they send each other changes, and a release that
  changes it says so: update the worker with the apps then. Another wLib
  version or build is fine otherwise; *Test connection* names it.
- Files the worker creates must be writable by every device. Extraction
  keeps the archive's modes and adds owner write only, so group write is not
  enough: every device must reach the files as one uid, and the worker runs
  as that uid. Either every device already uses the same uid (and gid) and
  the export does not squash it, or the export squashes every device to one
  (`all_squash,anonuid=<uid>,anongid=<gid>`); on SMB, `force user` and
  `force group` do the same. Without them, what a device writes to the share
  (an archive it copies there, a game it installs while the worker is away)
  belongs to that device's login, and the worker cannot update or delete it.
- Tested over NFS, and over SMB 3.1.1 from a Linux device (kernel 6.8,
  Samba 4.19): pairing, installs from the device and the NAS, updates, moves
  between shares and deletes. Windows devices are not tested on a real
  Windows machine; the code paths were reviewed and unit-tested for it:
  - A mapped drive (`Z:\`, `Z:\Games`) and a UNC path (`\\nas\games`)
    both work as the library folder, and Windows paths are matched without
    case, as Windows does.
  - Use one form for a library: add the folder as `Z:\Games` and pick
    archives under `Z:\`, or use `\\nas\games` for both. An archive picked
    through *Network* while the library is a mapped drive is not recognised
    as the worker's, and its install fails with the worker's refusal; *From
    NAS* is not affected.
  - Windows' SMB client remembers for 5 seconds that a path was missing, and
    lists a folder from a 10-second cache. wLib waits up to 12 seconds for
    each path the worker made; the library view can take a few seconds more
    to show a game that another device or the worker added.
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
| `WLIB_WORKER_STATE` | Folder the worker keeps its own token and certificate in, made on first start (the compose file sets `/state`). Without it, `WLIB_WORKER_TOKEN_FILE` is required and the worker serves plain http unless it has a certificate; plain http is refused on any address but loopback |
| `WLIB_WORKER_ADDRESS` | The address devices reach the worker at (`host` or `host:port`), for the connection code. Default: `WLIB_WORKER_BIND` when that is one LAN address |
| `WLIB_WORKER_LOG_CODE` | `false`: do not log the connection code on first start (default `true`) |
| `WLIB_WORKER_TOKEN_FILE` | A token file of your own instead, at least 32 characters. The worker reads it again when it changes |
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
| `WLIB_WORKER_TLS_CERT` | A certificate (PEM) of your own to serve https with, instead of the worker's; set with `WLIB_WORKER_TLS_KEY` |
| `WLIB_WORKER_TLS_KEY` | Its private key (PEM) |
| `WLIB_WORKER_ALLOW_HTTP` | `true`: serve plain http on a LAN address all the same, when TLS is done in front of the worker (a reverse proxy). Default `false` |

With Docker, set these through `.env` (see `env.example`); the compose file
maps them.

## Safety

- **The token is the key to the whole library.** Whoever has it (or the
  connection code, which carries it) *and* can reach the worker's port can
  install, update, move and delete any game in the served folders, change
  their mods, and start downloads on the worker. The token alone does
  nothing from the internet: the worker listens only where you publish its
  port (one LAN address in the compose file; never forward it on a router).
  So a leaked code matters to anyone on your network, or anyone who gets
  into it. Treat it like a password: paste it only into wLib, and make a
  new one with `code --new` if it got anywhere else. Every device shares the
  one token.
- Every request needs the token (constant-time compare). Request bodies,
  which can carry archive passwords, are never logged.
- The token is 256 random bits. It and the certificate's private key are
  files only the worker's user can read. The connection code carries the
  token, so it is logged only on the first start (and not at all with
  `WLIB_WORKER_LOG_CODE=false`); `code --new` replaces the token, and the
  running worker refuses the old one from the next request.
- The torrents' files hold the user's RPDL passkey and the records the
  file-host links: both are readable by the worker's user only. Links are
  dropped from a record when the file is there. Accounts (a Pixeldrain key, a
  MEGA session) are used from memory and never written.
- With a certificate (its own or yours) the worker serves https only
  (TLS 1.2 or later). Without one it refuses to listen on anything but
  loopback, unless `WLIB_WORKER_ALLOW_HTTP=true` says TLS is done in front
  of it. The app checks the certificate against the
  fingerprint from the connection code (or, with none, against the device's
  trusted CAs and the host name), never follows redirects, and refuses a
  fingerprint with an `http://` address. *Test connection* shows the
  fingerprint a worker presents when it does not match; the app never saves
  it by itself.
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

`python -m worker` from a checkout of wLib (Python
3.12 or later; besides the standard library it needs `cryptography` for MEGA
and `libtorrent` 2.x for RPDL, which without it stays on the devices; plus
`7z` for 7z archives and split zips, and `unrar` or 7-Zip's RAR codec, such
as Debian's `7zip-rar`, for rar archives), with the variables above.
Run it as the library's uid, never as root. `wlib-worker.service.example`
is a systemd unit with restrictions close to the container's.

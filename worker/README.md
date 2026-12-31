# wLib remote worker

For a game library on a NAS or a home server. Over a network share, every
file of a game crosses the network, often several times. The remote worker is
a small service next to the storage that does that work there: archive
extraction, installs, updates, deletes, moves, mods and downloads. The app on
each device only says what to do, so no game data crosses its network link,
and a download goes on while the laptop sleeps.

Without a worker set up, wLib works as before. With one, every device can
still install and download on its own.

- [Quick start](#quick-start) gets it running with Docker.
- [Storage and permissions](#storage-and-permissions) is the part that
  needs care: NFS or SMB, and one owner for every file.
- [Troubleshooting](#troubleshooting) lists what the log and wLib say, and
  what to do about it.
- [Settings](#settings) lists every setting.
- [What runs on the worker](#what-runs-on-the-worker) explains each feature.

How it works inside, for people working on the code, is in
[docs/remote-worker.md](../docs/remote-worker.md).

## Quick start

You need:

- a NAS or server that holds the library and runs Docker with Compose (x86_64);
- the library shared with your devices over NFS or SMB, set up as in
  [Storage and permissions](#storage-and-permissions);
- on each device, wLib with the remote worker (from
  [Releases](https://github.com/roundworm322/wLib_remote/releases)), with
  the share added as a library folder.

1. **Get the two files.** On the NAS, make a new folder and save these two
   files in it. Every setting in them is commented, so you can read what
   they do first:

   - `compose.yaml`, the container: its folders, its port and its limits.
     Nothing in it needs editing, unless you add library folders or an inbox.<br>
     https://raw.githubusercontent.com/roundworm322/wLib_remote/master/worker/compose.example.yaml
   - `.env`, your settings (the name starts with a dot).<br>
     https://raw.githubusercontent.com/roundworm322/wLib_remote/master/worker/env.example

2. **Fill in `.env`.** Four values are required:

   | Setting | What to put | How to find it |
   | --- | --- | --- |
   | `WLIB_WORKER_UID`, `WLIB_WORKER_GID` | The numeric user and group that own the library files | `stat -c '%u %g' /path/to/library` on the NAS |
   | `WLIB_WORKER_ADDRESS` | The NAS's IP address on your network, such as `192.168.1.20` | `hostname -I` on the NAS, or your router's list of devices |
   | `WLIB_LIBRARY_HOST_PATH` | The library folder on the NAS: the folder your devices mount | |

   The rest can stay as it is; [Settings](#settings) explains each one.
   Downloads on the NAS work out of the box, into a Docker volume.

3. **Start it.**

   ```bash
   docker compose up -d
   ```

   ```bash
   docker compose logs
   ```

   The log ends with a connection code, `wlib-worker:…`. An `ERROR` line
   says what to fix (see [Troubleshooting](#troubleshooting)): change `.env`
   and run `docker compose up -d` again.

4. **Connect each device.** In wLib, **Settings > Remote worker**, paste the
   code into *Connection code*. wLib tests the connection, turns *Use the
   remote worker* on, and lists the library folders the worker serves and
   anything that needs fixing.

In **Portainer, Dockge or a NAS's own container app** (Synology Container
Manager, Unraid, TrueNAS), create a stack from `compose.example.yaml` and
enter the values of `env.example` as its environment variables; there is no
`.env` file to make.

## Storage and permissions

The worker and the devices must reach the same files, and every file must
stay writable for all of them. The library's path does not matter: it may be
`/volume1/games` on the NAS, `/mnt/nas/games` on one device and `Z:\Games`
on another. wLib finds out which of its folders are the worker's by putting
a small marker file in them and asking the worker where it sees it.

**One owner for every file.** Extraction keeps an archive's file modes and
adds write access for the owner only, so group write is not enough. Every
device must reach the files as one user, and the worker runs as that user
(`WLIB_WORKER_UID` and `WLIB_WORKER_GID`):

- **NFS:** squash every device to that user on the export:
  `all_squash,anonuid=<uid>,anongid=<gid>`. Without it, what a device
  writes (an archive it copies to the share, a game it installs while the
  worker is away) belongs to that device's login, and the worker cannot
  update or delete it. If every device already uses the same uid and gid
  and the export does not squash them, that works too.
- **SMB (Samba):** in the share, `force user` and `force group` set to that
  user and group, with `create mask = 0664` and `directory mask = 0775`. On
  a Linux device, mount the share with the option `closetimeo=0` (for
  example `vers=3.1.1,closetimeo=0` in `/etc/fstab`): by default the mount
  keeps a closed file open on the server for a second, and a file reopened
  in that second after an update on the NAS reads the old version. *Test
  connection* names a mount without it.
- **iSCSI** does not fit: a disk on it can be mounted by one machine at a
  time, so the NAS and the devices cannot both reach the files. Run the
  worker on the machine that mounts it and share it from there.

The worker checks that it can create files in each library folder: at start
(an `ERROR` line in the log) and in *Test connection*.

A folder that only has the same path as one of the worker's, such as a
local `/mnt/games`, is recognised as not the worker's, and the worker never
touches it. On a share this device cannot write to, where no marker fits,
wLib's own network share detection decides.

**Windows devices** work with a mapped drive (`Z:\`, `Z:\Games`) or a UNC
path (`\\nas\games`) as the library folder; paths are matched without case,
as Windows does. An archive picked through another name of the share that
wLib cannot match (an IP address, for example) installs too, but is copied
through the device first; *From NAS* is not affected. Windows' SMB client remembers for 5 seconds that
a path was missing and lists a folder from a 10-second cache: wLib waits up
to 12 seconds for each path the worker made, and a game another device or
the worker added can take a few seconds to show. Windows devices are not
tested on a real Windows machine yet; the code paths were reviewed and
unit-tested for it.

**Away from home**, a VPN that reaches the NAS is enough: the share and the
worker's port. Managing the library needs little bandwidth; playing reads
the game's files over the link.

## Connecting the apps

On first start the worker makes its own token and https certificate (kept in
the `wlib-worker-state` volume) and logs a connection code. The code holds
the worker's address, its token and its certificate's fingerprint, which the
apps pin. Keep it like a password (see [Safety](#safety)).

The code is logged again at the first start of each new container: after
`docker compose up -d` with a new image or a changed setting, after
`docker compose up -d --force-recreate`, or after recreating the container
in an app such as Portainer or Dockhand. A restart keeps the container and
its log, so the code is not logged again.

- `docker exec wlib-worker python -m worker code`, run on the NAS, prints
  the code at any time. `wlib-worker` is the container's name from the
  compose file; a stack made from an older compose file has another name
  (`docker ps` lists it), and the log's *Connection code* line gives the
  command with this container's id. It must run as the worker's user, which
  `docker exec` does by itself; in an app's container console (Portainer,
  Dockhand), set the user to `WLIB_WORKER_UID:WLIB_WORKER_GID` first.
- `docker exec wlib-worker python -m worker code --new` makes a new
  token, and so a new code, when the old one got somewhere it should not be
  (a log you shared, a chat). The old code stops working at once, with no
  restart; paste the new one on each device.
- `WLIB_WORKER_LOG_CODE=false` keeps the code out of the log. If the log
  already showed it, run `code --new` after setting it.
- Removing the `wlib-worker-state` volume makes a new token and certificate:
  every device then needs the new code.

These settings stay on the device: backups and library sync do not include
them. *Enter by hand* in the app takes the address, token and fingerprint one
by one.

A certificate of your own (one a CA signed, say) also works: set
`WLIB_WORKER_TLS_CERT` and `WLIB_WORKER_TLS_KEY`, and mount the files into the
container. The code pins only a self-signed certificate; the devices check a
CA-signed one against their trusted CAs, so also set `WLIB_WORKER_NAME` to a
name in the certificate. Restart the worker after renewing it.

Behind a reverse proxy, point the proxy at the worker's https address and use
*Enter by hand* on the devices, with the proxy's address and the token. Leave
the fingerprint empty when a CA signed the proxy's certificate; the
connection code holds the worker's own address and fingerprint.

## Troubleshooting

To ask for help with a log, set `WLIB_WORKER_REDACT_LOGS=true` in `.env`,
run `docker compose up -d`, and post `docker compose logs`. Your game names,
folders, addresses and links are taken out (see [Settings](#settings)).

**When starting, or in `docker compose logs`**

| You see | What to do |
| --- | --- |
| `required variable WLIB_… is missing a value` | Fill in that value in `.env`, next to `compose.yaml` (in Portainer and similar apps: in the stack's environment variables). |
| `bind source path does not exist` | `WLIB_LIBRARY_HOST_PATH` (or the inbox path) is not a folder on the NAS. Check the path: Docker does not create these folders. |
| `invalid IP address: nas.lan` | `WLIB_WORKER_ADDRESS` must be an IP address. To put a name in the connection code, set `WLIB_WORKER_NAME` as well. |
| `denied` or `not found` when Docker pulls `ghcr.io/…/wlib-worker` | The image is not published, or not public, yet. [Build it yourself](#building-the-image). |
| `ERROR … WLIB_WORKER_ADDRESS is 0.0.0.0` | Set `WLIB_WORKER_ADDRESS` to the NAS's IP address. The code is logged at the next start. |
| `ERROR … Cannot create files in /library: Permission denied (owned by uid 0, gid 0; the worker runs as uid 1000, gid 1000)` | The worker runs as another user than the library's owner. Set `WLIB_WORKER_UID` and `WLIB_WORKER_GID` to the owner's numbers (`stat -c '%u %g' /path/to/library`), then `docker compose up -d`. The state volume belongs to the first user, so remove it as well (next row). If downloads already ran on the NAS, also remove the volume that ends in `wlib-worker-downloads`, or give the folder in `WLIB_DOWNLOADS_HOST_PATH` to the new user (`chown -R`). The worker's own `.wlib-worker` folder in each library folder belongs to the first user too: `chown -R` it, or delete it when no install is running. If the owner is root, give the library to the user your devices write as instead. |
| `ERROR … No token or certificate: … Permission denied: '/state/token'` | `WLIB_WORKER_UID` was changed after the first start, and the token and certificate belong to the old one. Run `docker compose down`, remove the state volume (`docker volume ls` shows its name, which ends in `wlib-worker-state`; `docker volume rm <name>`) and start again. Each device then needs the new connection code. |
| No connection code in the log | It is logged at the first start of each container, not at a restart, and never with `WLIB_WORKER_REDACT_LOGS=true`. Recreate the container (`docker compose up -d --force-recreate`, or recreate it in your container app), or run `docker exec wlib-worker python -m worker code` on the NAS. |
| `no configuration file provided: not found` from `docker compose exec` | `docker compose` needs the folder that holds the stack's `compose.yaml`, which apps such as Dockhand keep to themselves. Use `docker exec wlib-worker python -m worker code` instead, from anywhere on the NAS. |
| `python -m worker code` says *permission denied* | The shell runs as another user than the worker, often root in a container console (Portainer, Dockhand, Dockge, Docker Desktop). Root cannot read the worker's files there, because the container drops root's privileges. Run `docker exec wlib-worker python -m worker code` on the NAS, which uses the worker's user, or set the console's user to `WLIB_WORKER_UID:WLIB_WORKER_GID` first. |
| `The downloads folder /downloads is not there` | `WLIB_WORKER_DOWNLOADS` names a folder with no volume. Keep the compose file's `/downloads` volume, or set `WLIB_WORKER_DOWNLOADS=off`. |
| `Cannot extract …` | The image misses an archive tool. The published image has all of them; build your own from `worker/Dockerfile`. |

**In wLib, Settings > Remote worker > Test connection**

| You see | What to do |
| --- | --- |
| *The remote worker at … could not be reached* | The device cannot reach the NAS's port: check the IP address, the NAS's firewall, and that the container runs (`docker compose ps`). `curl -k https://<NAS IP>:7841/v1/hello` from the device answering `A valid worker token is required` means it is reachable. |
| *… presented a certificate that does not match the saved fingerprint* | The worker was set up again (its state volume was removed), or the address is another machine's. Paste the worker's current code. |
| *A valid worker token is required* | The token changed (`code --new`). Paste the new code. |
| *The remote worker speaks …* | The worker and the app speak different protocols: update the older one (see [Versions](#versions)). |
| *The worker serves none of your library folders* | The device's library folder is not the share the worker serves, or the device cannot write to it. Check the mount and the squashing in [Storage and permissions](#storage-and-permissions). |
| *The worker cannot create files in …* | As `Cannot create files` above: `WLIB_WORKER_UID` and `WLIB_WORKER_GID`. |
| *Mount … with the option closetimeo=0* | A Linux SMB mount without that option; see [Storage and permissions](#storage-and-permissions). |
| *Use the remote worker is off* | Turn it on above; until then installs, downloads and mods run on this device. |
| *The worker has no downloads folder* | `WLIB_WORKER_DOWNLOADS=off` is set, or the downloads folder has no volume. |

**Later**

- An install fails with *The worker runs as uid … and has no access there*:
  the worker's user is not the files' owner. Files a device wrote as its own
  login (no squashing) cause this too.
- A game another device installed does not show as installed: devices link
  such games at start and after a library sync. Open wLib again, or sync.
  Only games with an F95Zone or LewdCorner thread can be linked; set the
  launch file of others by hand.
- A device shows a game or folder as it was before a change on the NAS: on a
  Linux SMB mount, see `closetimeo=0`; on Windows, wait a few seconds.
- An install fails with *Not enough memory to unpack this archive: it needs
  about …*: 7-Zip needs at least as much memory as the archive's compression
  dictionary (large repacks use 1 GiB or more), and the NAS, or the
  container's memory limit, has less free, swap included. The worker checks
  this before it unpacks anything. When memory is short it tells 7-Zip to
  use fewer threads, down to one, which is slower but needs little more than
  the dictionary, and an extraction that would not fit next to another waits
  for it. Check `free -h` on the NAS and any memory limit on the container
  (`docker stats`), stop what else uses memory, raise the limit, or install
  that archive on a device with more memory.
- An install fails with *the system stopped 7z before it finished
  (SIGKILL), most likely because the machine ran out of memory*: something
  else took the memory while 7-Zip ran. As above.

## Settings

Set them in `.env`, or in the stack's environment variables. The compose
file passes every one to the worker. Settings marked *compose* exist only in
the compose file. Without Docker, see the last rows and
[Without Docker](#without-docker).

| Setting | Default | Meaning |
| --- | --- | --- |
| `WLIB_WORKER_UID`, `WLIB_WORKER_GID` | required | *Compose.* The numeric user and group the worker runs as: the library's owner. |
| `WLIB_WORKER_ADDRESS` | required | The NAS's IP address, an IPv6 one in square brackets (`[fd00::5]`). Docker publishes the port on it only, and it goes into the connection code. Without Docker: the address (`host` or `host:port`) for the code; by default the listen address, when that is one LAN address. |
| `WLIB_LIBRARY_HOST_PATH` | required | *Compose.* The library folder on the NAS, mounted at `/library`. |
| `WLIB_WORKER_IMAGE` | `ghcr.io/roundworm322/wlib-worker:latest` | *Compose.* The image: a version such as `…:2.1.1`, or [one you built](#building-the-image). |
| `WLIB_WORKER_PORT` | `7841` | The port the devices use. |
| `WLIB_WORKER_NAME` | the IP address | *Compose.* A name the devices reach the NAS by (`nas.lan`), for the connection code. |
| `WLIB_WORKER_FOLDERS` | `/library` | Library folders as the worker sees them, `:`-separated. For more than one, add a volume for each in `compose.yaml`. A folder that is not there is not served until it appears. Without Docker: required. |
| `WLIB_DOWNLOADS_HOST_PATH` | a Docker volume | *Compose.* Where the worker's downloads go on the NAS, mounted at `/downloads`. The devices do not need it mounted. |
| `WLIB_WORKER_DOWNLOADS` | `/downloads` | The worker's downloads folder, outside the library folders; `off` keeps every download on the devices. *From NAS* lists the archives it downloaded from file hosts. Without Docker the default is the first inbox folder. |
| `WLIB_WORKER_MAX_DOWNLOADS` | `2` | File-host downloads at the same time, 1 to 10; torrents do not count. |
| `WLIB_WORKER_DOWNLOAD_LIMIT` | `0` | KiB/s for the file hosts together, and for the torrents together; `0` is no limit. |
| `WLIB_INBOX_HOST_PATH` | none | *Compose.* An [inbox folder](#inbox-folders) on the NAS, mounted at `/inbox`. Also remove the `#` of its volume lines in `compose.yaml`. |
| `WLIB_WORKER_INBOX` | none | Inbox folders as the worker sees them (`/inbox`), `:`-separated. |
| `WLIB_WORKER_INBOX_DEPTH` | `2` | Folder levels of an inbox folder listed: `1` is only its files, `2` adds one level of subfolders. |
| `WLIB_WORKER_INBOX_INSTALLED` | `wlib-installed` | The folder inside an inbox folder that installed archives move into, or `keep`. |
| `WLIB_WORKER_LOG_CODE` | `true` | `false`: the connection code is never logged. |
| `WLIB_WORKER_REDACT_LOGS` | `false` | `true`: a log you can post as it is. Folders and files show as `<library>/…`, `<downloads>/…` or `<path>`, IP addresses as `<ip>`, the NAS's name as `<host>`, and download links as their site alone. The connection code is never logged. Kept: times, job and download ids, error reasons and the certificate fingerprint, which is no secret. |
| `WLIB_WORKER_MOUNTS` | none | Only for storage that can be absent while the worker runs (an encrypted dataset, an automount): mount points, `:`-separated, that must be mounted before folders at or below them are used, so nothing is written to the bare folder. [How to set it up](#storage-that-is-unlocked-or-mounted-later). |
| `WLIB_WORKER_TLS_CERT`, `WLIB_WORKER_TLS_KEY` | none | A certificate and its private key (PEM) of your own to serve https with; mount them too. |
| `WLIB_WORKER_STATE` | `/state` in the compose file | Without Docker: the folder the worker keeps its token and certificate in, made on first start. Required. |
| `WLIB_WORKER_BIND` | `0.0.0.0` in the image | Without Docker: the address to listen on (default `127.0.0.1`). Use one LAN address. |

### Storage that is unlocked or mounted later

A container sees only what was mounted when it started. For an encrypted
dataset or a share that the NAS mounts afterwards, in `compose.yaml`:

1. Bind the folder *above* its mount point, and let later mounts through:

   ```yaml
      - type: bind
        source: /mnt/tank
        target: /library
        bind: { create_host_path: false, propagation: rslave }
   ```

2. In `.env`, name the mount point inside the container, and the library
   folder in it: `WLIB_WORKER_MOUNTS=/library/games` and
   `WLIB_WORKER_FOLDERS=/library/games`.

A bound folder itself (`/library` here) always counts as mounted, so naming it
in `WLIB_WORKER_MOUNTS` protects nothing. If Docker answers that the path is
*not a shared or slave mount*, the NAS does not pass later mounts on: restart
the container after unlocking the storage instead.

## Building the image

Each release of this fork publishes the image. To build one yourself, on any
x86_64 machine with Docker, from a checkout of this repository (the same
version as the apps is best; any version that speaks the same protocol
works):

```bash
docker build -f worker/Dockerfile -t local/wlib-worker:dev .
```

Then set `WLIB_WORKER_IMAGE=local/wlib-worker:dev` in `.env` and run
`docker compose up -d`.

The image is Debian 13 with Python 3.12, wLib's `core/`, and `cryptography`
and `libtorrent` at the versions and hashes the app's lock file pins. It
extracts every archive the apps do: zip and tar with Python, 7z and split
zips with 7-Zip, rar with 7-Zip's RAR codec (`7zip-rar`). Debian's
`7zip` alone has no RAR codec, so `7z x` fails every compressed RAR member
with "Unsupported Method"; the build stops if a tool is missing. It is
x86_64 only, like wLib's own builds: the app's lock file pins `libtorrent`
and `cryptography` for x86_64 and Windows only.

## What runs on the worker

| Job | Runs on the worker |
| --- | --- |
| Installing or updating from an archive on the NAS | always, for library folders the worker serves |
| Installing from an archive on the device (DLsite, a browser download…) | the device copies the archive to the library share, the worker extracts it there |
| Moving a game between library folders | when the worker serves both |
| Measuring game folders for the Storage page | for folders the worker serves |
| Pixeldrain, MEGA and Buzzheavier downloads | when the user picks *The NAS* (per download; the default is a setting) |
| RPDL torrents, with their seeding | the same |
| Adding, turning on or off, ordering and removing mods, and install recipes | for games in a library folder the worker serves |
| Archives any other program puts on the NAS | *From NAS* in the install dialog |
| Deleting old versions and removed games | always, for library folders the worker serves |

DLsite downloads stay on the device (a DLsite archive then installs like any
archive on the device).

### Installs

An install from an archive in a served or inbox folder runs on the worker.
An archive on the device (DLsite, a browser download…) is first copied,
through the device's own mount of the library share, into a hidden
`.wlib-staging-upload-*` folder in the library folder; the copy shows as
*copying to the NAS* with a percent and can be cancelled. *Delete the
archive* deletes the device's original once the install is done.

An install goes on when the laptop sleeps, the app is closed or crashes, or
the worker restarts:

- The worker never stops an install because nobody asks about it. An
  update's previous version stays until the app has written the new one into
  its library. An install whose files are placed waits 7 days for that; then
  it ends, and both versions stay in the library folder.
- After a worker restart, an install that was extracting starts over (one
  with an archive password is reported instead, as the password is never
  saved). One that was moving files into place is finished when the new
  version was complete, and its previous version is then kept; otherwise it
  is reported as interrupted: look in the library folder, since the previous
  version can be there under a name with `.wlib-old-`.
- Cancelling works until the new version is moved into place. After that the
  install completes.
- When the app is closed, or loses the worker mid-install, the dialog says
  the install goes on on the NAS. When the app runs again (and while it
  runs) it writes the library entry, finishes the install and shows a
  notification.
- *Continue in background* in the install dialog closes it while an install
  on the NAS runs: the library can be used meanwhile, the game being updated
  stays locked, and a notification says how it ended. For installs on the
  device it shows only with *Continue in background for installs on this
  device* on in Settings.

One install or move per game runs at a time (a second one is refused as
busy), while other games install in parallel, from any number of devices.

Each device remembers which folders the worker served the last time it
answered. When the worker cannot be used (it does not answer, speaks another
protocol, refuses the token, or presents another certificate), installs and
mod changes in those folders fail with the reason (they never fall back to
moving the archive through the device), deletes and the Storage page
[run on the device](#moves-deletes-and-the-storage-page), as do moves when the
worker does not answer (for the other reasons they fail), and work anywhere
else runs there as if no worker were set up. A device that has never reached its worker installs
nothing until it does, or until the worker is turned off in its settings.

### Downloads

The device does only what needs it: it resolves the link (a masked F95 or
LewdCorner link goes through its browser extension) or fetches the `.torrent`
(it has the RPDL sign-in). It then hands the download over, and the worker
owns it:

- The download dialog offers *Downloaded by: The NAS / This device* when the
  worker can take the picked mirror or torrent. The NAS downloads into its
  downloads folder; this device into its own download folder. When the
  worker is set up but cannot be used, the dialog says the download runs on
  this device and why.
- A game in a library folder the worker does not serve is downloaded by this
  device unless you choose the NAS, which could not install it.
- It finishes with no app running, and continues after a worker restart.
- It retries network errors itself. A link that expired needs the device
  again: the row says so, and *Retry* resolves a new one.
- Every device lists the downloads of games in its own library, whichever
  device started them. Their rows use none of the device's
  download slots, speed limit or pause while a game runs.
- A finished download installs from its row on the Downloads page, on the
  worker; *From NAS* also lists the archives from file hosts, not torrents.
- With **Local only** on (Settings → Sources), starting or resuming one asks
  first, as for a download on the device. One the worker already has goes on.

Files are in `<downloads folder>/wLib downloads/`: archives and partial
files, private records in `.wlib-jobs/`, and torrents in `torrents/`.
Something may clean that folder at any time (a nightly job, the user): a
download whose record is gone leaves every device's list.

Torrents use the app's own engine, in a process of its own, and seed on the
worker, not on the device: the device can sleep or be off. Each keeps the
seeding rules (ask, always or never; ratio; hours) of the device that added
it. A torrent that a device downloads itself seeds on that device, as
without a worker. They leave from the worker's address. Peers reach it only
if the machine lets them; without that, torrents still download over
outgoing connections.

### Mods

Turning a mod on or off renames each of its files, and each rename checks
both paths first. Over a network share that is several round trips per file:
a mod of 350 files took about 15 seconds at 3 ms and over a minute at 25 ms,
and 1 to 2 seconds on the worker.

- The game's folder decides. Mods of a game in a library folder the worker
  serves are changed there; mods of a game on the device's own drive never
  are.
- A mod file or folder on the device crosses the network as one file and is
  unpacked on the worker. One in an inbox folder is read where it is. "Get
  mod from thread" offers the NAS for these games.
- One device at a time changes a game, and none while an install replaces
  it. Without the worker the mod list still opens, but nothing is changed
  from the device: it could interleave with a change the worker is running.
- A stopping worker lets a running change finish. One cut off by a crash is
  undone when the mods are next opened, or at the next start of the app that
  asked for it.

### Inbox folders

An inbox folder is any folder on the NAS that archives arrive in, typically
a download manager's output folder (JDownloader, File Centipede, a browser's
download folder on the NAS…). It need not be mounted on any device. The
install dialog's **From NAS** button lists its archives (the folder and
`WLIB_WORKER_INBOX_DEPTH` levels below it, each multi-part archive once) and
the games that are one file (`.exe`, `.swf`, `.jar`, `.AppImage`) directly in it.
Picking one reads it on the worker; title, version and destination come from
the app's database as for any archive.

To add one with Docker, set `WLIB_INBOX_HOST_PATH` and
`WLIB_WORKER_INBOX=/inbox` in `.env`, and remove the `#` of the inbox volume
lines in `compose.yaml`.

After the install the worker moves the archive, with every part, into the
`WLIB_WORKER_INBOX_INSTALLED` folder inside its inbox folder
(`wlib-installed/` by default; `keep` leaves it in place), so the list shows
only what is left to install (a second set with the same names goes into a
dated subfolder). That needs write access to the inbox folder; on a
read-only mount the archive stays where it is. Ticking *Delete the archive*
in the dialog deletes it instead.

A folder written by another program (a download manager running as its own
user) needs read access for the worker, and write access to move installed
archives: give the worker that folder's group as a supplementary group
(`group_add` in compose, `SupplementaryGroups=` in systemd), with the folder
group-writable. Files the download manager writes must be group-readable.

### Moves, deletes and the Storage page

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
- **Storage page.** Folders the worker serves are measured on the worker,
  one stat per file on its own disk instead of one network round trip each.
  A worker that does not answer is left alone for five minutes, and the
  device measures meanwhile.

### More than one device

Every device with the library mounted, wLib and the connection code works on
the same games:

- **Downloads** belong to the worker, so each device lists them, whichever
  started them, for the games in its own library.
- **Installed games:** the worker keeps a small index in each library folder
  (`.wlib-installed.json`) of where games are. At start and after a library
  sync, a device links the games it knows but has no working launch file
  for. A game that launches now is never changed. Games are recognised by
  their F95Zone or LewdCorner thread, so one from another store is not linked.
- **The game list itself** (titles, notes, play state) comes from wLib's own
  library sync.

## Versions

The worker and the apps must speak the same protocol (`PROTOCOL_VERSION`).
It changes only when what they send each other changes, and a release that
changes it needs the worker and the apps updated together. The last such
release is the one after 2.1.1. Another wLib
version is fine otherwise; *Test connection* names it. To update the worker,
in the folder of `compose.yaml` (`up` alone keeps the image it has):

```bash
docker compose pull && docker compose up -d
```

Tested over NFS, and over SMB 3.1.1 from a Linux device (kernel 6.8, Samba
4.19): pairing, installs from the device and the NAS, updates, moves between
shares and deletes.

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
- For an install the app sends the worker the arguments of that install and
  what it needs from the library: the game's own entry (title, tags, links,
  versions, folders), the general settings, and the folders of other games.
  Your notes, play time, launch commands, accounts and tokens are not sent.
- Every request needs the token (constant-time compare). Request bodies,
  which can carry archive passwords, are never logged.
- The token is 256 random bits. It and the certificate's private key are
  files only the worker's user can read. The connection code carries the
  token, so it is logged only at the first start of each container (and not
  at all with `WLIB_WORKER_LOG_CODE=false` or
  `WLIB_WORKER_REDACT_LOGS=true`); `code --new` replaces the token, and the
  running worker refuses the old one from the next request.
- The torrents' files hold the user's RPDL passkey and the records the
  file-host links: both are readable by the worker's user only. Links are
  dropped from a record when the file is there; an archive's password stays
  in it until the download is installed or removed. Accounts (a Pixeldrain key,
  a MEGA session) are used from memory and never written.
- The worker serves https only (TLS 1.2 or later), with its own certificate
  or yours. The app checks the certificate against the fingerprint from the
  connection code (or, with none, against the device's trusted CAs and the
  host name), never follows redirects, and refuses a fingerprint with an
  `http://` address. *Test connection* shows the fingerprint a worker
  presents when it does not match; the app never saves it by itself.
- Every path is resolved (`realpath`) and must lie in a served folder (or
  the inbox, for archives): the library folder, the archive, the previous
  version's launch files, the folders it removes and the archive parts it
  deletes. Links inside archives are checked as in the app.
- Connections are capped (64), idle ones closed after 30 seconds, and the
  TLS handshake and each request must arrive within 60 seconds however
  slowly they trickle in (longer for a large body with a valid token). Keep the port on the LAN: the cap is shared by
  every client.
- The container runs read-only, with no capabilities and no new privileges,
  as the library's user, never as root.
- One install or move at a time per game (`409 busy` for another of the
  same game). Job records in `.wlib-worker/` are private to the worker's
  user.
- The worker never opens a library database (`get_connection` raises).
- Downloads go only into the worker's downloads folder and only from the
  three file hosts and from torrents. The file-host address must belong to
  the named host. None of it is logged.

## Without Docker

`python -m worker` from a checkout of this repository (Python 3.12 or later;
besides the standard library it needs `cryptography`, and `libtorrent` 2.x
for RPDL, which without it stays on the devices; plus `7z`
for 7z archives and split zips, and `unrar` or 7-Zip's RAR codec, such as
Debian's `7zip-rar`, for rar archives), with the variables from
[Settings](#settings) that are not marked *compose*: at least
`WLIB_WORKER_STATE`, `WLIB_WORKER_FOLDERS` and `WLIB_WORKER_BIND`. Run it as the library's user, never as root.
`wlib-worker.service.example` is a systemd unit with restrictions close to
the container's.

<p align="center">
  <img src="docs/readme/wordmark.svg" alt="wLib" width="196">
</p>

<p align="center">
  <strong>wLib with a remote worker, for a game library on a NAS</strong><br>
  Installs, updates, mods and downloads run next to the storage, not over the network.
</p>

<p align="center">
  <a href="https://github.com/roundworm322/wLib_remote/releases/latest"><strong>Download</strong></a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#features">Features</a> ·
  <a href="worker/README.md">Worker guide</a> ·
  <a href="#how-it-relates-to-wlib">How it relates to wLib</a> ·
  <a href="https://github.com/kirin-3/wLib#readme">wLib's own README</a>
</p>

<p align="center">
  A fork of <a href="https://github.com/kirin-3/wLib">kirin-3/wLib</a> · GPL-3.0-or-later · App for Linux and Windows · Worker in Docker or systemd · Storage over NFS or SMB
</p>

This is [wLib](https://github.com/kirin-3/wLib), the open-source game manager for Linux and Windows that keeps your games from F95Zone, LewdCorner, DLsite, Steam, itch.io and other sites in one library, with one addition: an optional **remote worker** for a library kept on a NAS or a home server.

Over a network share every file of a game crosses the network, often several times: the archive comes in, its files go out, the old version is read and deleted, and a mod rename checks both paths for each file. The remote worker is a small service that runs on the machine that holds the storage and does that work there. The app on each device keeps its own library and tells the worker what to do; game files do not cross the network.

Without a worker set up, nothing changes: everything works as in wLib.

**Highlights**

- **Installs at disk speed.** Archives extract on the NAS, the old version is removed there, and your saves and mods move across as usual. An archive on your device is copied to the share once, as one file.
- **One library, many devices.** Every device uses the same worker and the same games. A game one device installs shows up as installed on the others, with its launch file (games with an F95Zone or LewdCorner thread).
- **Downloads on the NAS.** Pixeldrain, MEGA, Buzzheavier and RPDL torrents can download straight onto the NAS, while your device sleeps or is off, and torrents seed there.
- **Mods without the wait.** Turning a mod on or off renames its files on the NAS instead of over the network.
- **Set up with one code.** Fill in four values, start the container, and paste the connection code it logs into wLib. The worker makes its own token and https certificate.
- **Measured.** With the library on NFS between two emulated machines, installs, updates and moves returned 2.5–4.5× sooner than in wLib alone, and the deletes wLib leaves for the background finished 5–12× sooner. Only an archive copied from the device still crosses the network. The [benchmarks](docs/remote-worker-benchmarks.md), taken before wLib 2.0.0, give the setup and its limits.
- **Safe when the NAS is away.** Work outside the NAS's folders never waits for it, and an install that loses the NAS finishes by itself when it comes back.

## Quick start

You need a NAS or home server that holds the game library, shares it with your devices over NFS or SMB, and runs Docker.

**1. The app.** Download wLib with the remote worker from the [Releases](https://github.com/roundworm322/wLib_remote/releases) page, in the same formats as wLib: AppImage, deb, rpm, Flatpak or tar.gz for Linux, MSI or portable ZIP for Windows. It replaces wLib and keeps its library (on Windows, uninstall a wLib of the same version first); without a worker it works exactly like wLib, less sync through Google Drive. Add the library share as a library folder (**Settings > Library**).

**2. The worker.** On the NAS, make a new folder and save these two files in it. Open each link to read the file first; every setting in them is commented.

- **`compose.yaml`**, the container: which folders it gets, and the one port it opens. Nothing in it needs editing.<br>
  https://raw.githubusercontent.com/roundworm322/wLib_remote/master/worker/compose.example.yaml
- **`.env`**, your settings (the name starts with a dot).<br>
  https://raw.githubusercontent.com/roundworm322/wLib_remote/master/worker/env.example

Fill in the required values at the top of `.env`, for example:

```ini
WLIB_WORKER_UID=1000
WLIB_WORKER_GID=1000
WLIB_WORKER_ADDRESS=192.168.1.20
WLIB_LIBRARY_HOST_PATH=/mnt/tank/games
```

| Required | What to put |
| --- | --- |
| `WLIB_WORKER_UID`, `WLIB_WORKER_GID` | The user and group that own the library files, as numbers: `stat -c '%u %g' /path/to/library` on the NAS prints them. The worker runs as this user. |
| `WLIB_WORKER_ADDRESS` | The NAS's IP address on your home network. The worker is reachable on this address only. |
| `WLIB_LIBRARY_HOST_PATH` | The library folder on the NAS: the one your devices mount. It must exist. |

The rest is optional and can stay as it is:

| Optional | Default | What it does |
| --- | --- | --- |
| `WLIB_WORKER_PORT` | `7841` | The port the devices use. |
| `WLIB_WORKER_NAME` | the IP address | A name for the NAS, such as `nas.lan`, to use in the connection code. |
| `WLIB_DOWNLOADS_HOST_PATH` | a Docker volume | The folder on the NAS for downloads that run there. Make it first, owned by the user above. |
| `WLIB_WORKER_DOWNLOADS` | on | `off` keeps every download on the devices. |
| `WLIB_WORKER_MAX_DOWNLOADS`, `WLIB_WORKER_DOWNLOAD_LIMIT` | `2`, no limit | File-host downloads at a time, and a speed limit in KiB/s. |
| `WLIB_INBOX_HOST_PATH`, `WLIB_WORKER_INBOX` | none | A folder where another program puts archives, to install with **From NAS**. Also needs four lines uncommented in `compose.yaml`. |
| `WLIB_WORKER_LOG_CODE` | `true` | `false` keeps the connection code out of the log. |
| `WLIB_WORKER_REDACT_LOGS` | `false` | `true` leaves names, paths, addresses and the code out of the log, so you can share it. |

The worker guide explains [every setting](worker/README.md#settings). Then start it, in the same folder:

```bash
docker compose up -d
```

**3. Connect.** `docker compose logs` shows a connection code (`wlib-worker:…`). Paste it in wLib, **Settings > Remote worker > Connection code**. wLib tests the connection, turns the worker on and lists the library folders it serves; a problem, such as a library the worker cannot write to, shows there with the fix.

Every device in the house does step 3 with the same code. The [worker guide](worker/README.md) covers SMB, more folders, downloads into a folder of your own, Portainer and NAS container apps, running without Docker, and what to do when something does not work.

## Features

### Remote worker

- Install a new game or an update from an archive on your device, in a folder of the NAS, or in one of its **inbox folders** (a download manager's output folder), with **From NAS** in the install dialog.
- Everything the install dialog does stays the same: password-protected and multi-part archives, launch file choice, save carry-over, mods kept across updates, a build added as another version, the old version kept or removed.
- Close the dialog or the app at any point: the install goes on on the NAS, and wLib adds the game to your library when it is done, at the next start too.
- Move games between library folders on the NAS (a rename when they are on one filesystem), delete old versions, and measure folders for the **Storage** page there.
- Works over **NFS** and **SMB**, with the library at another path on each device: wLib finds out which of its folders are the NAS's by itself. *Test connection* lists them and names an SMB mount that needs `closetimeo=0`.

### Downloads

- **Downloaded by: The NAS / This device** in the download dialog, with a default in Settings; a game in a library folder on the device itself is downloaded by the device unless you choose otherwise. The NAS downloads into its own downloads folder; this device into its own.
- File hosts (Pixeldrain, MEGA, Buzzheavier) and RPDL torrents run on the NAS and install there from the **Downloads** page; **From NAS** lists the archives from file hosts too. Torrents keep seeding by the rules you chose.
- The **Downloads** page shows them with the others: pause, resume, remove and retry, from any device.

### More than one device

- One worker serves every device. Each keeps its own library database; sync works as in wLib.
- Games other devices installed on the NAS are found at start and after a sync, with their launch files.
- One install, move or mod change per game runs at a time, whichever device asked; other games install in parallel.

### Also without a worker

Two changes help on any device, with or without a NAS:

- **Continue in background** in the install dialog: the install goes on while you use the rest of wLib, the game being updated stays locked, and a notification says how it ended. Installs on the NAS always offer it, once the archive is there; for installs on the device, turn on **Continue in background for installs on this device** in **Settings > Remote worker**.
- **RAR check:** wLib uses a 7-Zip for `.rar` only when it has the RAR codec, and unrar otherwise, so a 7-Zip without it no longer fails every compressed RAR file.

### Security

- Every request needs the worker's token (256 random bits); the connection code carries it with the address and the certificate's fingerprint, which the app pins.
- The worker serves https only, with its own certificate.
- It only writes inside the library, inbox and downloads folders you give it (and its own state folder), never opens a library database, and never logs a request body, so archive passwords and accounts stay out of its logs.
- The token is the key to the whole library for anyone who can also reach the worker on your network. The worker listens only on your LAN (never forward its port), so a leaked code is not a way in from the internet; still keep it like a password, and make a new one with `docker exec wlib-worker python -m worker code --new` if it got anywhere else. The [privacy policy](PRIVACY.md) lists what goes to the worker and what it keeps.

## How it relates to wLib

This repository follows [kirin-3/wLib](https://github.com/kirin-3/wLib) and is meant to be offered back to it. All of wLib's features are here, unchanged: the library, Discover, updates and downloads, saves, mods and tools, launching through Wine or Proton, the Steam Deck mode, and sync, except through Google Drive: that needs a key only wLib's own builds have, so use a folder or Dropbox. [wLib's own README](https://github.com/kirin-3/wLib#readme) and [user guide](https://github.com/kirin-3/wLib/wiki) describe them.

- The worker joins wLib's code at a few hooks, and a device without a worker runs wLib's own code paths ([where it joins](docs/remote-worker.md#where-it-joins-wlibs-own-code)).
- The app and the worker only need to speak the same protocol version; any wLib version that does works with any worker.
- Releases are numbered on from the wLib release they are based on (1.3.1 was this fork's, on wLib 1.3.0; this one is on wLib 2.0.0), are built by wLib's own release workflow, and update themselves from this repository's releases. They ship wLib's signed browser extension, unchanged.

## Building from source

You need Python 3.12, Node.js 22.12 or newer, and Git.

```bash
git clone https://github.com/roundworm322/wLib_remote.git
cd wLib_remote
cd ui && npm ci && npm run build && cd ..
./wlib.sh
```

On Windows, follow [wLib's steps](https://github.com/kirin-3/wLib#building-from-source) in this repository's folder. To build the worker image yourself, see [Building the image](worker/README.md#building-the-image) in the worker guide.

## License

wLib and the remote worker are licensed under the [GNU General Public License v3.0 or later](LICENSE). The [privacy policy](PRIVACY.md) explains what wLib and the worker store and send.

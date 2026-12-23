# Remote worker benchmarks

How long the common library actions take with the game library on an NFS share, in wLib as it is (vanilla, upstream `af3498e`) and with the remote worker (fork, `039b689`). Both builds are from before wLib 2.0.0, which was not measured again. The two machines are emulated, so the numbers show how the two compare, not how fast either is on real hardware: read [Limitations](#limitations) before quoting them.

## Results

Times in seconds: **median (min–max) of 3 runs** per variant, interleaved (vanilla, fork, vanilla, …).

- **Call** is what the user waits for: from the app call until it returns.
- **Until done** runs from the same start until the NAS's disk shows no trash, staging or move leftovers, so it includes background work after the call: deleting old versions, removed games, and the source copy of a move.
- **Network** is the bytes in and out of the device's network interface from the call until done: NFS traffic plus worker requests.

| Action | Call, vanilla | Call, worker | Speedup | Until done, vanilla | Until done, worker | Speedup | Network, vanilla | Network, worker |
|---|---|---|---|---|---|---|---|---|
| 1. Install, archive on the device | 58.8 (54.6–74.4) | 23.5 (22.6–28.0) | **2.5×** | 58.8 | 23.7 | 2.5× | 317 MB | 285 MB |
| 2. Install, archive on the NAS (*From NAS*) | 70.8 (65.8–82.5) | 17.3 (16.9–17.5) | **4.1×** | 70.8 | 17.4 | 4.1× | 602 MB | 0.1 MB |
| 3. Update to a new version (archive on the NAS) | 74.0 (73.8–83.9) | 19.9 (18.3–20.6) | **3.7×** | 105.9 (102.1–121.4) | 19.9 (18.3–20.6) | 5.3× | 606 MB | 0.2 MB |
| 4a. Delete a game (first share) | 0.5 (0.4–0.7) | 0.5 (0.5–0.5) | same | 34.4 (32.6–36.1) | 2.9 (2.8–3.2) | **11.9×** | 2.2 MB | <0.1 MB |
| 4b. Delete a game (second share) | 0.5 (0.5–0.6) | 0.5 (0.5–0.5) | same | 30.5 (28.9–33.0) | 4.0 (3.4–4.0) | **7.7×** | 2.2 MB | 0.1 MB |
| 5. Move between library folders on two shares | 54.0 (49.2–59.7) | 11.9 (10.3–12.3) | **4.5×** | 90.8 (85.6–97.3) | 14.6 (13.0–14.7) | 6.2× | 633 MB | 0.1 MB |
| 6. Storage page measure, 10,030 files | 7.5 (6.7–8.1) | 2.3 (2.1–2.7) | **3.2×** | – | – | – | 2.6 MB | <0.1 MB |

What each row shows:

1. **Install from the device.** Vanilla extracts on the device and writes 308 MB in 2,010 files over NFS. The worker path copies the 284 MB archive to the share as one file, and the worker extracts it next to the disk. About the same number of bytes cross the link, but as one sequential file instead of thousands of create, write, close and attribute round trips.
2. **Install from the NAS.** Vanilla reads the archive over NFS and writes every extracted file back (602 MB both ways). The worker reads it from its inbox folder: only requests cross the link.
3. **Update.** With the default folder pattern `{creator}/{title}/{version}` the new version goes to a new folder and the old one is removed. Vanilla returns once the new version is in place and the old one is renamed to trash, then deletes it over NFS in the background (about 32 s more). The worker removes the old version before the call returns, and is still faster.
4. **Delete.** Both rename the game folder aside and return in about half a second, so the user waits the same. The delete runs in the background: over NFS from the device (vanilla) or on the NAS (worker). The difference is how long the device, the link and the NAS stay busy.
5. **Move.** The two library folders are on two disks of the NAS, exported separately. The worker copies disk to disk on the NAS; vanilla reads every byte to the device and writes it back. Both delete the source copy in the background. On one NAS filesystem the worker would only rename (not measured).
6. **Measure.** The Storage page's folder measure on the second library folder: the moved game plus 8,000 small files, with caches dropped on both machines first. Vanilla stats each file over NFS; the worker's time includes its `hello`, the request and one status poll.

Every install was checked on the NAS (not timed): 2,010 files for version 1.0, 2,030 for 2.0, and the measure counted 10,030 files in every run.

## Setup

**Machines.** Two QEMU virtual machines, both under TCG emulation (no KVM was available), with 2 vCPUs and 3 GiB of RAM each and the Ubuntu 6.8 kernel. The host had 4 vCPUs (Xeon, 2.1 GHz) and 15 GB of RAM.

- **NAS** (10.10.0.2): two virtio disks with ext4, at `/srv/a` and `/srv/b`, exported by the kernel NFS server with 8 threads as `rw,sync,no_subtree_check,all_squash,anonuid=1000,anongid=1000`, as the [worker guide](../worker/README.md) suggests. The worker runs there as uid 1000 with its own token and self-signed certificate (so https with certificate pinning, as with the Docker image), serving `/srv/a/games` and `/srv/b/games`, with `/srv/a/downloads` as its inbox. It ran during the vanilla runs too, idle.
- **Device** (10.10.0.3): its own disk for the archive and wLib's data folder, and both exports mounted with `mount -t nfs4 -o vers=4.2` and default options (the kernel chose `rsize=wsize=524288,hard,proto=tcp`). The library folders are `/mnt/nas-a/games` and `/mnt/nas-b/games`: different paths from the worker's, so the app had to match them by their marker files, as it does on a real setup.
- **Network**: a Linux bridge with one virtio-net tap per machine, shaped inside each machine with `tc qdisc netem delay 250us rate 1gbit` (0.5 ms added round trip, 1 Gbit/s each way).

**Measured link**, before the runs:

| | Shaped (used) | Unshaped |
|---|---|---|
| TCP ping-pong round trip (median, p10–p90) | 2.4 ms (2.1–2.9) | 1.8 ms (1.4–2.4) |
| ICMP ping, min / avg | 2.9 / 4.0 ms | 2.0 / 3.0 ms |
| iperf3, device to NAS / NAS to device | 740 / 753 Mbit/s | 891 Mbit/s |

The emulated network stacks add 1–2 ms by themselves, so the effective round trip was 2.5–4 ms: several times a wired home LAN (about 0.3–0.5 ms).

**Workload.** A synthetic game, loosely shaped like a Ren'Py release: a few large packed archives and many small files. Both versions are **zip archives with Deflate at level 6** (every entry compressed, no stored entries, no password, one part), made with Python's `zipfile`. The random data is incompressible, so most of the archive is barely smaller than the game, as with real games whose images and audio are already compressed.

Version 1.0 (`BenchGame-1.0.zip`):

| Files | Count | Size each | Total | In the zip | Content |
|---|---|---|---|---|---|
| `Game/game/archive*.rpa` | 7 | 64, 48, 32, 32, 24, 16 and 16 MiB | 243.3 MB | 243.3 MB | random bytes, incompressible |
| `Game/game/data*/sub*/file*.dat`, text | 1,000 | 1–64 KiB, uniform | 32.7 MB | 8.5 MB | words, compresses to 26 % |
| `Game/game/data*/sub*/file*.dat`, random | 1,000 | 1–64 KiB, uniform | 32.0 MB | 32.0 MB | random bytes, incompressible |
| `Game/Game.exe` | 1 | 195 KiB | 0.2 MB | 0.2 MB | random bytes after an `MZ` header |
| `Game/game.sh`, `Game/version.txt` | 2 | under 100 bytes | – | – | text |
| **Total** | **2,010** | | **308.2 MB** | **284.3 MB** | |

- The 2,000 small files spread evenly over the sizes: 500 of 1–16 KiB, 525 of 16–32 KiB, 512 of 32–48 KiB and 463 of 48–64 KiB.
- They sit in 280 folders, `Game/game/data00/sub0` to `Game/game/data39/sub6`, about 7 files to a folder.

Version 2.0 (`BenchGame-2.0.zip`), an ordinary update of the same game: the same layout with 200 small text files (every tenth file) and the 64 MiB archive rewritten, and 20 new files of 6–59 KiB in `Game/game/new/`. In all: 2,030 files, 308.5 MB, a 284.7 MB zip.

For the Storage page measure the second share also held 8,000 random files of 0.5–16 KiB (about 68 MB, uniform sizes) in 50 folders, next to the moved game: 10,030 files in all.

**What ran.** One driver ran the same sequence with either checkout, calling the functions the UI's bridge calls, with the same arguments:

- installs and the update: `install_archive()` (vanilla), and the fork's install entry point, which sends it to the worker, with the fork's settings filled from the worker's connection code and its hooks installed as the app does at start. An archive on the NAS was passed by its share path to vanilla and by the worker's path to the fork, as *From NAS* does;
- delete: `game_files.run_uninstall([id], backup=False, remove_from_library=False)`;
- move: `game_files.run_move_job(MoveJob(id, "/mnt/nas-b/games"), …)`;
- measure: the Storage page's measure of the second library folder.

Before each timed step: `sync` and `drop_caches` on both machines, then 1 s idle. "Until done" was polled every 0.1 s through a small control server on the NAS, whose traffic is a few KB per step.

Not timed: a warm-up install and delete of a tiny archive in each process (imports, the first worker request), the fork's one *Test connection*, the app's work after an install (links, metadata), which is the same code in both, and the install dialog's archive inspection.

Each run: install from the device (game A) → delete A → install from the NAS (game B 1.0) → update B to 2.0 → move B to the second share → measure the second library folder → delete B.

## With less latency

One more run per variant with the 0.25 ms netem delay removed and the rate limit kept. The round trip fell only from about 2.4 to 2.0 ms, because most of it comes from the emulation itself.

| Action | Call, vanilla | Call, worker | Speedup | Until done, vanilla | Until done, worker | Speedup |
|---|---|---|---|---|---|---|
| 1. Install, archive on the device | 101.6 | 31.2 | 3.3× | 101.7 | 31.4 | 3.2× |
| 2. Install, archive on the NAS | 96.8 | 23.4 | 4.1× | 96.8 | 23.4 | 4.1× |
| 3. Update | 83.5 | 26.2 | 3.2× | 114.7 | 26.3 | 4.4× |
| 4a. Delete (first share) | 0.7 | 0.5 | same | 45.8 | 3.7 | 12.3× |
| 4b. Delete (second share) | 0.5 | 0.5 | same | 32.0 | 4.0 | 8.1× |
| 5. Move between shares | 62.2 | 14.0 | 4.5× | 102.9 | 16.9 | 6.1× |
| 6. Storage page measure | 7.6 | 3.1 | 2.4× | – | – | – |

Both variants were slower than in the main runs: the host had just restarted, its caches were cold, and iperf3 gave only 560–620 Mbit/s. Compare the ratios, not the times. The ratios stay in the main runs' range, because the round trip the emulation adds (about 2 ms) is the larger part and this setup cannot go below it. The ratios at a real 0.3–0.5 ms are therefore not measured; they would be lower for the actions bound by latency (deletes, the measure, the small files of installs).

## Limitations

- **Latency is higher than on a real LAN, which favours the worker.** Each round trip took 2.5–4 ms instead of about 0.5 ms. Vanilla pays round trips per file (creates, writes, closes, stats, removes); the worker pays them per request. On a wired LAN vanilla's small-file work (deletes, measures, the small files of an install) would be faster than here, so the speedups for those are an upper bound. The large files (243 MB of the 308 MB) are limited by bandwidth and less affected.
- **Emulated CPUs.** Both machines run under TCG, so CPU work (decompression, Python, NFS, TLS) is several times slower than on real hardware, equally on both. Real hardware makes both variants much faster, and makes the network a larger part of vanilla's time. A NAS CPU is often slower than a desktop's; here they are the same, which favours the worker a little.
- **Fast NAS disks.** The NAS disks are files on the host's SSD and page cache, faster than the hard disks in many NAS boxes. That favours the worker, which works on those disks; vanilla is limited by the link. Dropping the machines' caches does not drop the host's.
- **Bandwidth** reached about 750 Mbit/s, not quite 1 Gbit/s, which slightly slows vanilla's bulk transfers and the fork's archive copy in row 1.
- **The app call only**: no dialog, no progress polling by the UI, no work after the install. The fork's own install status poll (every 0.5 s) is included.
- **Moves** were measured only between two disks; on one filesystem the worker's move would be a rename.
- **Noise.** The host ran both machines and was almost fully used. The first vanilla run was the slowest in several steps (row 1: 74 s against 55–59 s), probably cold host caches; the medians barely move. The fork's ranges are narrow.
- **Not measured**: adding a mod, SMB, Windows devices, several devices at once, archives other than zip, and downloads.
- **Builds.** The fork commit measured, `039b689`, and the wLib it is compared with are based on wLib 1.3.0. Since then wLib 2.0.0 changed how it installs and extracts, and the worker had many fixes, so the numbers of a 2.0.0 build differ.

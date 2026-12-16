# RAR5 test archives

Both hold the same two files:

- `Game/game.sh`: `#!/bin/sh` and `echo hi` (18 bytes);
- `Game/data.txt`: 17620 bytes of random words, made with Python's
  `random.seed(7)` (SHA-256 `d01b2323b9f6a89e4ccfc230d648f05241a2464b4fe106ca724727b5c49d2812`).

They were made with RARLAB's `rar` 7:

```bash
rar a -ma5 -m3 compressed-rar5.rar Game
rar a -ma5 -m0 stored-rar5.rar Game
```

In `compressed-rar5.rar`, `data.txt` is compressed (method m3), so only a tool
with the RAR codec can unpack it: unrar, bsdtar, or a 7-Zip that lists `Rar5`
under "Codecs:" in `7z i`. A 7-Zip without the codec (Debian's 7zip without
7zip-rar) fails it with "Unsupported Method". `stored-rar5.rar` has no
compression, and any 7-Zip unpacks it.

# SPDX-License-Identifier: GPL-3.0-or-later
# wLib install worker. Build from the repository root, at the same commit as
# the apps that use it:
#
#   docker build -f worker/Dockerfile \
#     --build-arg WLIB_BUILD_COMMIT="$(git rev-parse HEAD)" \
#     -t local/wlib-worker:"$(git rev-parse --short HEAD)" .
#
# Python standard library, wLib's core/, cryptography (MEGA downloads
# decrypt with it) and libtorrent: no Qt, no UI.
# Debian 13 (trixie): the first release with the 7zip-rar package.
FROM python:3.12-slim-trixie

# Every archive wLib installs: Python reads zip and tar (gzip, bzip2, xz).
# Debian's 7zip reads 7z, zips split into parts and the zip methods Python
# lacks, but it is built without the RAR codec: "7z x" fails each compressed
# RAR member with "Unsupported Method". 7zip-rar adds that codec, and unrar
# is there as well; both are in Debian's non-free component.
RUN . /etc/os-release \
    && echo "deb http://deb.debian.org/debian ${VERSION_CODENAME} non-free" \
        > /etc/apt/sources.list.d/non-free.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends 7zip 7zip-rar unrar \
    && rm -rf /var/lib/apt/lists/*

# The versions uv.lock pins for the app (libtorrent: RPDL torrents).
RUN pip install --no-cache-dir "cryptography==50.0.2" "libtorrent==2.1.1"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WLIB_DATA_DIR=/tmp/wlib \
    WLIB_WORKER_BIND=0.0.0.0 \
    WLIB_WORKER_PORT=7841

WORKDIR /app
COPY core/ /app/core/
COPY worker/ /app/worker/
ARG WLIB_BUILD_COMMIT=""
# The build stops when the image cannot extract an archive wLib installs.
RUN printf '%s\n' "${WLIB_BUILD_COMMIT}" > /app/core/remote/BUILD_COMMIT \
    && python -m compileall -q /app/core /app/worker \
    && WLIB_DATA_DIR=/tmp/wlib-build-check python -c "import sys; \
from core.archive_install import archive_support_gaps as gaps; \
print(*gaps(), sep='\n', file=sys.stderr); sys.exit(1 if gaps() else 0)" \
    && rm -rf /tmp/wlib-build-check

USER 65534:65534
EXPOSE 7841
CMD ["python", "-m", "worker"]

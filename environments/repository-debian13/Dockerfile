# SPDX-License-Identifier: GPL-3.0-or-later
FROM debian:trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 reprepro dpkg-dev ca-certificates gpgv \
    && rm -rf /var/lib/apt/lists/*

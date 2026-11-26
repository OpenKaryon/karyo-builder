# SPDX-License-Identifier: GPL-3.0-or-later
FROM debian:trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake ninja-build python3 dpkg-dev \
    librsvg2-bin fonts-dejavu-core ca-certificates \
    && rm -rf /var/lib/apt/lists/*

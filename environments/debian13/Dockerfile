FROM debian:trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake ninja-build python3 dpkg-dev \
    qt6-base-dev qt6-base-dev-tools \
    && rm -rf /var/lib/apt/lists/*

# SVG is needed by the separately packaged desktop icon integration.
RUN apt-get update && apt-get install -y --no-install-recommends qt6-svg-dev \
    && rm -rf /var/lib/apt/lists/*

# Standalone session development and isolated headless acceptance tools.
RUN apt-get update && apt-get install -y --no-install-recommends \
    qt6-wayland qt6-wayland-dev qt6-wayland-private-dev qt6-base-private-dev \
    libpam0g-dev liblightdm-gobject-dev liblayershellqtinterface-dev libpolkit-qt6-1-dev qt6-l10n-tools \
    labwc dbus-daemon wayland-utils wtype grim procps \
    && rm -rf /var/lib/apt/lists/*

# Native application libraries (no private SDK or bundled QTermWidget).
RUN apt-get update && apt-get install -y --no-install-recommends \
    libqtermwidget-dev qt6-multimedia-dev qt6-pdf-dev libarchive-dev libvncserver-dev \
    && rm -rf /var/lib/apt/lists/*

# QTermWidget's exported CMake target references the utf8proc linker file.
RUN apt-get update && apt-get install -y --no-install-recommends libutf8proc-dev \
    && rm -rf /var/lib/apt/lists/*

# Integration tests exercise encrypted ZIP/7z/RAR through distribution engines.
# This is a build/test image; runtime packages do not rewrite host APT sources.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends 7zip 7zip-rar libarchive-tools \
    && rm -rf /var/lib/apt/lists/*

# Karyo DE and the Rust programs of Builder need Rust 1.85 or later and
# compile offline against distribution crates. DE supports the rustix release of each
# base, 0.38 here. CARGO_HOME stays outside every source tree.
ENV CARGO_HOME=/opt/karyo-cargo
RUN apt-get update && apt-get install -y --no-install-recommends \
    cargo rustc librust-regex-syntax-dev librust-rustix-dev librust-sha2-dev librust-x11rb-dev \
    librust-flate2-dev librust-serde-dev librust-serde-derive-dev librust-serde-json-dev \
    librust-libc-dev librust-yaml-rust2-dev \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p "$CARGO_HOME" \
    && printf '%s\n' '[source.crates-io]' 'replace-with = "debian"' '' \
        '[source.debian]' 'directory = "/usr/share/cargo/registry"' > "$CARGO_HOME/config.toml"

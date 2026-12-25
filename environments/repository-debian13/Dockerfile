# SPDX-License-Identifier: GPL-3.0-or-later
# The runner is compiled offline against distribution crates. Neither the compiler
# nor the sources reach the SDK image.
FROM debian:trixie AS runner
ENV CARGO_HOME=/opt/karyo-cargo
RUN apt-get update && apt-get install -y --no-install-recommends \
    cargo rustc librust-serde-dev librust-serde-derive-dev librust-serde-json-dev librust-sha2-dev \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p "$CARGO_HOME" \
    && printf '%s\n' '[source.crates-io]' 'replace-with = "debian"' '' \
        '[source.debian]' 'directory = "/usr/share/cargo/registry"' > "$CARGO_HOME/config.toml"
WORKDIR /opt/karyo-apt-index
COPY Cargo.toml ./
COPY src ./src
RUN cargo build --release --offline

FROM debian:trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 reprepro dpkg-dev ca-certificates gpgv \
    && rm -rf /var/lib/apt/lists/*
COPY --from=runner /opt/karyo-apt-index/target/release/karyo-apt-index /usr/local/bin/karyo-apt-index

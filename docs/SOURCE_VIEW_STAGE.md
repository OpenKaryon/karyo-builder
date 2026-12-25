# Source view stage

Some upstream trees contain separately licensed optional components alongside
their open-source application. Preserve the exact original snapshot, then use
an explicit source-view recipe for a companion export. This operation neither
patches upstream code nor rebuilds/repackages its binary.

```json
{
  "schema": 1,
  "snapshot_manifest_sha256": "<exact completed snapshot manifest SHA256>",
  "exclude_directories": ["separately_licensed_component"],
  "reason": "Source companion for the selected open-source variant"
}
```

```sh
karyo-builder source-view view.json --snapshot out/snapshot --output out/views
```

The completed source-snapshot manifest and archive hashes must match. Exclusions
name canonical relative directories and match whole path components, without
globs, overlapping prefixes or implicit empty matches. A retained symlink into
an excluded directory stops export instead of silently producing a broken view.
The operation streams a new archive and records retained member hashes/modes,
the original archive/manifest identity, the policy and exporter hash. Retained
source bytes are unchanged, the original snapshot is untouched and no upstream
script is executed. Failure results remain separate from complete outputs.

Selection is supplied by the distribution after reviewing actual upstream
license boundaries. Builder does not infer licenses, decide redistribution
rights, assert compilation readiness or prove reproduction of a binary. The
manifest explicitly records no build execution and no license verdict. Keep
upstream copyright/license files and build instructions with the selected tree.

## Archive filter

`rust/source-view` implements the archive part of this stage in Rust: gzip and
tar input, exclusions, PAX headers, member hashes and the symlink check. Every
installation of Builder contains the program. There is no other exporter.

Python keeps the rest of the stage: recipe validation, identity checks before and
after the export, gzip output, independent verification, the manifest and
publication. The program reads the open snapshot archive from standard input and
returns an uncompressed tar stream. Python compresses that stream in the records
that `tarfile` writes, because gzip output can also depend on the size of each
write. The program unpacks nothing, uses no network and needs no extra privileges.

Builder accepts a result only if the process succeeded, read exactly the archive
named by the snapshot manifest and returned the bytes that it reported. Python's
`tarfile` then reads the new archive. It must find exactly the reported members,
none of them excluded, and write the same tar stream again. Python also repeats
the symlink check. This cannot reveal a member that the program lost or changed on
the way; the comparisons below test for that. Any other outcome stops the export
and leaves the partial archive in `.failed-source-view-*`.

The manifest entry `archive_filter` holds the program version, the interface
schema and the SHA256 of the executable and of its Python adapter. Views without
this entry were exported by an earlier version of Builder in Python.

### Build and install

An installation from a checkout or sdist compiles this program and the
[recipe program](RECIPE_MODEL.md) with Cargo and Rust 1.85 or later. Cargo works
offline, so the crates must already be available. Debian 13 packages all of them.
They keep their upstream MIT or Apache-2.0 licenses and are not copied into this
repository. One configuration file outside the checkout selects them:

```sh
apt-get install cargo python3-venv librust-flate2-dev librust-libc-dev \
  librust-rustix-dev librust-serde-dev librust-serde-derive-dev \
  librust-serde-json-dev librust-sha2-dev librust-yaml-rust2-dev
export CARGO_HOME=/var/tmp/karyo-cargo
mkdir -p "$CARGO_HOME"
cat > "$CARGO_HOME/config.toml" <<'EOF'
[source.crates-io]
replace-with = "debian"

[source.debian]
directory = "/usr/share/cargo/registry"
EOF
python3 -m venv .venv
.venv/bin/python -m pip install .
```

pip may still download setuptools for the build. An installed Builder needs no other
Python package; PyYAML is only the optional `test` extra. The images from
`environments/debian13` and `environments/ubuntu2604` already contain Cargo, the
crates and this configuration. Rebuild older images, which lack `yaml-rust2`.

The build leaves the crates unchanged. Intermediate files go to `build/`, and those
of Cargo to `CARGO_TARGET_DIR` if it is set. A wheel contains the finished programs and
needs neither Cargo nor the crates. Its tag names the platform, for example
`py3-none-linux_x86_64`, but not the C library, so use a wheel on the distribution
release that built it. An editable install puts the programs into
`src/karyo_builder/`. Repeat the installation after changing a crate, and do not
commit those files.

Install and run Builder on Linux; Debian 13 and Ubuntu 26.04 are the tested hosts. The
programs do not build without Unix. An installation on such a host lacks them, and this
stage and all commands that read a distribution YAML are unavailable there.

### Select another program

One variable replaces the packaged program, for example to test another build:

```sh
KARYO_SOURCE_VIEW_FILTER=/absolute/path/to/karyo-source-view \
  karyo-builder source-view view.json --snapshot out/snapshot --output out/views
```

It must hold the absolute path of an executable file. Any other value, including an
empty one, is an error before anything is written. So is a missing packaged
program. Builder never searches `PATH` and has nothing to fall back to.

### Accepted archives

The program accepts the format that `source-snapshot` writes: one gzip stream with
a POSIX ustar/PAX archive of regular files, directories and symlinks, UTF-8 text
and the PAX fields `path`, `linkpath`, `uname`, `gname`, `uid`, `gid`, `size` and
`mtime` in whole seconds. It refuses anything else. Python's `tarfile` is more
lenient: it reads other compressions and tar variants, keeps unknown PAX records,
accepts unusual spellings of paths and silently ends an archive at a damaged later
header.

A view should have exactly the bytes that `tarfile` writes for the retained
members. Treat that as a tested property of one installation, not as a general
promise: run the comparisons below on each kind of host, and again after any change
of Python, the crates or the program.

### Interface and tests

```text
karyo-source-view --request FILE --report FILE < source.tar.gz > view.tar
```

The JSON request contains `schema`, `exclude_directories` and `external_symlinks`.
The JSON report is written last, after a complete view. Exit status 65 means a
refused snapshot, 64 an unsupported request and 74 an input or output error.
Any incompatible change needs a new schema number in the program and its adapter.

Run the tests in the build environment above, with `git`, `python3-pip`,
`python3-setuptools` and `python3-yaml` installed and in a writable checkout. The
first command puts both programs into the checkout, like an editable install:

```sh
python3 setup.py build_ext --inplace
export PYTHONPATH=src
python3 -m unittest discover -s tests -p 'test_source_view*.py' -v
python3 -m unittest discover -s tests -p test_packaging.py -v
CARGO_TARGET_DIR=/var/tmp/karyo-target \
  cargo test --offline --manifest-path rust/source-view/Cargo.toml
```

To test an installed Builder instead, use its Python and omit the first two lines.
All these tests ignore `KARYO_SOURCE_VIEW_FILTER`.

`test_source_view.py` covers the contract of the stage. `test_source_view_filter.py`
compares complete views byte for byte with the archive that `tarfile` writes for the
retained members: archives from the real snapshot stage, including every single and
paired exclusion of a tree with linked, long and Unicode paths, header limits for
names, targets, owners and times, and block and record boundaries. It also covers
the refusal of unsupported input and, with a shell stand-in, failed processes and
untrue reports. `test_packaging.py` builds the sdist, the wheel and an editable
install without network access, then exports views, reads a distribution recipe,
exports synthetic seeds and copies a package input with the results. PyYAML is blocked
for the last two. It is skipped if pip, setuptools or Cargo is absent. `cargo test` creates
`rust/source-view/Cargo.lock`, which builds of Builder ignore.

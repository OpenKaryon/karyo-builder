# Native image input inventory

The actual completed Debian 13 amd64 live-build workspace was inspected in its
dedicated QEMU guest. The package database was read from the shipped SquashFS,
not from a mutable chroot. All 676 installed package/version/architecture
identities matched exact retained DEB bytes from native caches or the selected
signed archive. There were 56 additional build inputs and 12 cached APT metadata
objects. No package payload or maintainer script was executed by the audit.

The receipt records the generator hash, native report hash and native tool
versions. The image runner now writes this report and binds its hash into the
manifest; it refuses missing evidence or different bytes under one binary
identity. That runner integration has not yet completed a new full image build.
The standalone native audit and four existing image contract cases passed.

Cache references contain stage and binary filename, or a relative archive path.
APT metadata references retain only role and content hash, since their original
filenames can encode an absolute build path. These are exact observed inputs,
not a promise that future mutable mirrors reproduce the same image bytes.
Actual graphical boot and installation remain separate acceptance gates.

# Authenticated APT inputs

`repository-fetch` captures exact packages from an explicit reviewed catalog.
It does not install on the build host and does not change host APT sources.
Run it in the separate Linux build environment with root, gnupg, apt and dpkg:

```sh
karyo-builder repository-fetch catalog.json --key-directory keys \
  --cache /srv/package-cache --output /srv/captures/packages
```

The low-level schema-1 catalog contains `architecture` and `repositories`.
Every repository declares `id`, HTTPS `uri`, `suite`, `components`, distinct
`source_file`, `key_file`, installed `/usr/share/keyrings/` `keyring`, public-key
`key_sha256`, complete uppercase primary `fingerprint`, and permitted `packages`.
No provider, private service, personal path or distribution composition is built
into this mechanism. Catalogs and keys are caller inputs, not Builder defaults.

APT uses independent lists, status, preferences and cache. Explicit Signed-By
keys authenticate indexes. The declared package scope is allowed at priority
500; other packages from the vendor origins have priority -1. Captures contain
the original index data and logs plus `capture.json` with exact package URLs,
versions, architectures, SHA256 and byte counts. Package control identity is
also checked. A package blob cache is optional: cached bytes are rehashed and
matched to the freshly authenticated index before reuse.

`--confidential` requires the native `acl` tools. It grants only the sandbox UID
temporary named traversal access to the fresh capture root; ordinary users do
not receive access. Trusted key/index parents remain root-owned. The named ACL
is removed after success or failure and the retained root must be 0700. Use a
detached staging parent accessible to `_apt`, such as `/var/tmp`; do not open
private project or secret-input ancestors to the sandbox. This retains normal
APT sandboxing rather than changing `APT::Sandbox::User`.

Callers bind a retained capture using its exact manifest SHA256. A changed or
incomplete cohort cannot replace an approved input. This stage captures the
declared packages, not every Debian dependency; native image resolution still
owns the complete installed dependency closure.

The Python `install` operation generates deb822 installed-system sources and
scoped preferences in a payload root. It preserves conflicting existing files
and creates no permanent version holds. This output is separate from build-time
repository configuration; an image should install the frozen input cohort using
its reviewed installation-media archive, then retain online sources for normal
updates after installation. Private declarations, authentication and private
distribution settings remain outside the public source tree.

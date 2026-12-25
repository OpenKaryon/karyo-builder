# Repository stage

The repository stage accepts exact local Debian binaries and source-package
closures and prepares an unsigned APT snapshot. A separate signing command
uses an explicitly selected local GnuPG home and key. Neither operation
publishes to a server or installs an input package on the build host.

## Inputs

The first target is Debian 13/trixie, amd64. A recipe contains exactly schema,
codename, component, architecture, origin, label and inputs. Each input has a
path relative to the recipe (or an explicit absolute path) and lowercase SHA256.
Use actual recorded hashes; this illustrative recipe needs real artifacts:

```json
{
  "schema": 1,
  "codename": "trixie",
  "component": "main",
  "architecture": "amd64",
  "origin": "Karyo",
  "label": "Karyo",
  "inputs": [
    {"path": "../artifacts/example_1.0_all.deb", "sha256": "REPLACE_WITH_ACTUAL_SHA256"}
  ]
}
```

The placeholder deliberately fails validation. Inputs need distinct canonical
basenames, unchanged regular files and matching hashes. Binaries are parsed by
native dpkg-deb and target amd64 or all by default. Optional
`"foreign_architectures": ["i386"]` adds a separate native i386 index while
keeping the primary target amd64. Each package/architecture occurs once;
coexisting architectures of one package must select the same version. This
does not replace APT/dpkg dependency, Multi-Arch or shared-file checks.

A DSC must include its complete explicitly supplied archive closure. DSC names,
sizes and SHA256 fields must match the captured archives. The existing source
control parser handles plain and clearsigned control files; that parsing does
not establish upstream PGP authentication. Input authenticity depends on the
operator's reviewed recipe/checksums and applicable native import checks.

## Unsigned preparation

```sh
docker build -t karyo-builder-repository:trixie environments/repository-debian13
karyo-builder repository repository.json --image karyo-builder-repository:trixie --output out/repositories
```

SDK preparation downloads declared distribution tools and installs the runner
`/usr/local/bin/karyo-apt-index`, a Rust program, into the image. Builder starts
exactly this file and copies no program or script from the host. **Rebuild the
SDK image when you update Builder from a version with a Python runner:** an older
image has no such file, so the command fails with status 127 and the reason in
`build.log`. There is no fallback.

The actual repository operation runs without networking, with one CPU, a 768 MiB
memory limit and read-only captured inputs. It invokes native reprepro for
binary/source import, index export, repository checks and pool verification. It
does not execute input package maintainer scripts. Private repository
databases/configuration stay in the disposable container; exported APT data is
under repository/.

After the container has succeeded, the `karyo-recipe` program of the installed
Builder [checks the results](RECIPE_MODEL.md#unsigned-repositories). It refuses
links, signatures and incomplete records, hashes every file, and writes
manifest.json and SHA256SUMS. In a checkout, build the program first with
`python3 setup.py build_ext --inplace`.

The SDK tag resolves to an immutable image ID. Input basenames/hashes, parsed
binary identities, native tool/environment inventory, runner identity and index
hashes are recorded. Private host paths are omitted from the resolved recipe.
The manifest distinguishes two identities:

- `environment.image_id` is the image that Docker has resolved and started.
- `runner_sha256` is the hash of the runner executable, as it reports itself in
  `environment.json`. Earlier versions recorded the hash of a Python script here.
  Builder checks only the form of this value. Trust in it depends on the image, so
  use an SDK image that you have built yourself.

Output is karyo-repository-<job>/ with repository/, manifest.json, SHA256SUMS
and logs. Success means native unsigned index generation passed. The manifest
explicitly records signatures absent and APT installation not run. It is not
an authenticated publishable release and is not silently marked trusted=yes.
A failed stage retains its partial inputs/logs under a failed result name,
without manifest.json and SHA256SUMS.

## Separate signing

```sh
karyo-builder repository-sign out/repositories/karyo-repository-<job> \
  --output out/signed --gnupg-home /path/to/operator-keyring \
  --key FULL_SIGNING_KEY_FINGERPRINT
```

This operation uses an already installed local gpg executable (or explicit
--gpg). Select the full primary/signing fingerprint and an existing GnuPG home.
An already unlocked local agent may provide the signing operation; unattended
signing does not prompt for a passphrase. A locked/unavailable key fails rather
than creating a replacement. Release key management remains external.

The command verifies the complete unsigned APT inventory before copying it,
creates InRelease and Release.gpg, checks both signatures against the selected
key, and exports only the public archive-keyring.gpg. Private keys are neither
copied into a build SDK nor written into the result. Signing output and the
key home must remain separate.

`karyo-recipe` controls this process, too. Python only starts gpg and writes the
final records; the Rust program decides whether each result is acceptable. This
includes the exported key: gpg reads archive-keyring.gpg back with `--show-keys`,
and the program refuses the result unless the file is public key material with the
selected fingerprint. Signing therefore needs the installed program, but no SDK
image.

Output is karyo-signed-repository-<job>/ with the signed APT tree, captured
unsigned-manifest.json, signing manifest and checksums. The signing record
binds the original manifest, signer identities, selected key, actual
signature identities and resulting files. `signer_sha256` is still the hash of
the Python adapter `repository_sign.py`, and `native_signer_sha256` is the hash
of the `karyo-recipe` executable. The original unsigned snapshot stays
unchanged. Signature creation does not imply an APT install or dependency
closure pass; those are separately recorded acceptance results.

Release validity defaults to a rolling seven-day snapshot. A recipe may select
`"validity": {"kind": "rolling", "days": 7}` explicitly (1–365 days), or select
`"validity": {"kind": "installation-media"}` for an immutable archive bound to
an installation image. The latter omits the optional Valid-Until field from
that archive's signed Release; it changes no APT freshness setting and does not
affect the Debian security/update sources. Repository signatures, complete input
hashes and public-key validity still apply. An online rolling publication must
use the rolling policy; a release image requires the explicit media policy.
QA preview images may continue to use their bounded rolling snapshot.

A consumer installs the selected public key in its keyring and references it
with Signed-By. Publication/channel promotion and distro keyring packages are
later integration tasks. Index signatures and the complete file manifest must
remain intact when caching or reducing an installation image.

## Ordinary acceptance

Run with PYTHONPATH=src in a source checkout or an installed Builder. Both need
`karyo-recipe` beside the modules. The acceptance driver also runs it inside the
Debian 13 container, so build it on Debian 13; a program from a newer distribution
may not start there. The driver checks this first, and compares `runner_sha256`
with the runner in the image.

```sh
python -m unittest discover -s tests -p test_repository_recipe.py
python -m unittest discover -s tests -p test_native_repository.py
python tests/acceptance/check-repository.py --image karyo-builder-repository:trixie --output out/repository-acceptance
# Same genuine APT lifecycle with explicit installation-media metadata:
python tests/acceptance/check-repository.py --image karyo-builder-repository:trixie --media --output out/repository-media-acceptance
```

The driver creates genuine native DEBs and a native source package, calls both
production stages, then performs signed file-repository APT install, upgrade,
source-index lookup and purge in an owned disposable Debian container. It uses
only a temporary QA key in that container's volatile signing context. It checks
that a modified conffile survives upgrade and unrelated user data retains its
identity, permissions and contents. Signature checking is never disabled.
The captured container is removed on success; a failed case retains its exact
identity and logs for bounded investigation. No GUI/boot/installed-VM result is
inferred from this container acceptance.

Observed results: [native repository acceptance](VALIDATION_REPOSITORY_STAGE.md).

The two explicit validity policies have separate [native acceptance](VALIDATION_ARCHIVE_VALIDITY.md).


Static hosting preparation is a separate [publication stage](PUBLICATION_STAGE.md).
It verifies the selected publisher, preserves old clients and produces a local
site without uploading or generating a release key.

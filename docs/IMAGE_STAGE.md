# Native image stage

Optional additional configuration is described in
[configuration overlays](CONFIGURATION_OVERLAYS.md). The default uses only
the selected committed configuration.

The initial image command requires root inside a separately provisioned Debian
13 amd64 VM. It uses that guest kernel for live-build mounts and chroots. It
rejects a container and records virtualization, kernel and native tool packages.
Provision the guest with live-build, debootstrap, xorriso, squashfs-tools,
dosfstools, mtools, GRUB BIOS/EFI tooling, GnuPG, gpgv, Git and Python 3.12 or newer.
The caller supplies the VM lifecycle and resource limits. Package build stages
continue to use their existing isolated containers.

```sh
sudo karyo-builder image /inputs/standard_preview.json \
  --configuration /inputs/karyo-linux --revision HEAD \
  --repository /inputs/signed-snapshot \
  --repository-manifest-sha256 CAPTURED_MANIFEST_SHA256 \
  --work-root /var/lib/karyo-build/work --output /var/lib/karyo-build/artifacts
```

The JSON recipe selects trixie/amd64, explicit mirrors, literal package names,
archive areas, boot arguments and a configuration directory in the selected Git
tree. HEAD is resolved once; Git archive supplies committed includes and hooks.
These are trusted distribution configuration and executable build hooks, not
untrusted data. A source checkout is never used as a mounted work directory.

The signed repository must match an explicitly selected manifest hash and the
complete captured artifact inventory. Native gpgv verifies InRelease and the
detached Release signature. live-build imports the exact public key, uses
Signed-By and bind-mounts the captured file archive through its normal archive
machinery. No unsigned packages.chroot path or signature bypass is used. The
image carries the same repository/public key with a Deb822 file-based runtime
source supplied only through includes.chroot. It is deliberately not an
archives/*.list.binary: live-build also applies those to a temporary installer
bootstrap root that has no embedded payload archive. Thus
no build-machine path or invented online update service becomes that source.
The caller must trust its selected repository/key and respect its expiry.

The command requests a GRUB BIOS/EFI hybrid image with the stock Debian kernel.
It preserves the image, complete build log, package lists/live-build sidecars,
boot catalog, recipe, captured configuration revision and repository manifest
binding. SHA256SUMS covers all result files. The manifest says built, not
boot-accepted. Actual BIOS/UEFI boots, installer, Secure Boot and upgrade are
separate observations. Network mirrors remain mutable; actual selected package
versions are recorded and this stage makes no bit-reproducibility claim.

After native live-build completes, resolved_inputs.json binds every package in
the shipped SquashFS database to its exact retained DEB hash, size and native
cache or selected-archive reference. Missing evidence or conflicting bytes for
one package/version/architecture fail the job. Additional build-only binaries
and cached APT metadata hashes are recorded separately. Metadata filenames that
encode operator paths are omitted. The image manifest binds the report hash;
the per-job workspace retains the original inputs for inspection.

Native package/index caches are enabled within each fresh job workspace, so
live-build can reuse its own inputs across chroot, installer and binary phases.
They are not a cross-job cache, and Builder makes no cache-validity claim for
another source/recipe. Downloaded APT lists are removed from the shipped rootfs;
the explicitly captured signed archive keeps its own pool, indexes and signatures.
Default Debian source indexes are not downloaded for a binary image; matching
source publication remains a separate repository/source-stage responsibility.

Workspaces are fresh and deliberately retained on success and failure. A failed
live-build may leave guest mounts; inspect mount identities and use the native
live-build cleanup workflow before deleting anything. Builder never recursively
deletes a failed chroot. No existing image is overwritten.

The original controller checkpoint passed four contract cases and inspected
the actual Debian 13 live-build configuration: per-job package/index caches,
APT signature checks and omitted ordinary shipped APT lists. Later native
distribution integration produced both edition ISOs through this same command.
Their exact manifests, source mappings, signed artifacts and BIOS/UEFI live and
offline-install observations are recorded in the
[distribution QA report](https://github.com/OpenKaryon/karyo-linux/blob/main/docs/QA_REPORT.md).
That evidence belongs to its captured recipes and source revisions; contract
tests or a successful build alone still do not qualify another image.

Captured configuration may also provide live-build's ordinary bootloaders
template directory. It is copied after lb config with the same committed
revision/archive binding as includes.chroot and hooks. This permits native
GRUB presentation without replacing live-build's kernel/initrd generator or
introducing a distribution-specific bootloader stage. The initial supported
hybrid remains grub-pc plus grub-efi; callers own their trusted templates and
must validate genuine image generation and both firmware boots.

Completed images also carry size_report.json, bound by the manifest and output
checksums. It measures ISO/SquashFS bytes, enumerates generated live boot assets,
lists the largest regular paths and ranks installed packages by native declared
Installed-Size. Firmware, kernel modules, documentation and the carried offline
archive have separate logical path totals. Package count must agree with the
exact binary input inventory. No extraction or mutation of the rootfs is needed.

Regular pathname bytes can count a hard-linked object more than once and omit
directory metadata, sparse allocation and filesystem overhead. Package metadata
does not measure compressed contribution. These fields are deliberately labeled;
neither their sum nor ISO size is presented as installed filesystem allocation.

VALIDATION_IMAGE_SIZE.json records the native generator against the retained
775-package installer preview. Its exact ISO identity and package count matched;
the report measured 658657280 ISO bytes, 585822208 SquashFS bytes and
1527663551 logical regular-path bytes. The focused image contract/listing/package
tests passed. The next genuine image with this Builder revision must still
exercise automatic result publication; the earlier ISO is unchanged.

Captured configuration may also supply the native rootfs directory, including
rootfs/excludes. live-build applies that file during mksquashfs after its final
APT archive operations. This can omit binary APT caches from the shipped root
without disabling or deleting retained per-job caches and without excluding the
explicit signed offline archive. Callers own their literal exclusion list and
must verify actual complete-image contents independently.


## Secondary package architecture

An image recipe may opt into `"foreign_architectures": ["i386"]` and literal
package selectors such as `libwine:i386=10.0~repack-6+karyo4`. Undeclared foreign
selectors fail before building. Boot, kernel and debootstrap remain amd64.
Builder completes the normal native bootstrap, invokes `dpkg --add-architecture`
only within that fresh chroot, then resumes normal `lb build` and signed APT.
No host foreign architecture, Wine prefix or engine rebuild is created. Input
and size inventories retain package/version/architecture separately, including
same-name libraries from both architectures. Existing amd64-only recipes keep
their original native build sequence. Native repository/coinstallation and
whole-image runtime acceptance remain distinct gates.


[Native observations](VALIDATION_MULTIARCH.json) record separate amd64/i386
indexes, signed APT coinstallation/upgrade, shared-file retention when removing
one architecture, final purge and preserved non-package data in an offline
512 MiB disposable Debian container. All 94 existing Builder unit cases pass.
This does not accept the image-stage bootstrap branch or an application engine;
those gates require the final fresh image and its ordinary runtime observations.


## Exact package versions and native lists

The selected recipe remains an exact APT selector list, including qualified
architectures and epoch-bearing versions. Builder records package_plan.json and
its hash, queues plain package/architecture names for live-build, and puts the
exact-version choices in karyo-versions.pref.chroot. Each exact pin rejects all
other versions, so a missing selected input fails instead of taking an arbitrary
new candidate. Native chroot_archives installs these build-only preferences
before package installation and removes them during its normal cleanup. They
do not become an installed-system update policy.

This avoids native Discover_package_architectures interpreting the version
suffix in package:architecture=version as an architecture. Epoch-bearing versions
are also retained exactly in the APT preferences rather than embedded in the list.
The original selected versions and architectures are retained; no live-build
fork or compatibility-engine patch is used. The final shipped package inventory
must independently match the original recipe. Fresh-image native acceptance
remains separate from contract and APT-plan checks.


The amd64 live-build invocation explicitly requests `--uefi-secure-boot enable`.
Missing signed live-loader inputs must fail the build rather than depend on the
tool's automatic policy. Debian still supplies and signs shim, GRUB and the
kernel; Builder does not create an image signing key or enroll firmware keys.
This setting qualifies no runtime by itself. The exact ISO must separately boot
with Secure Boot enabled, and the distribution installer must preserve the
signed chain on its installed ESP, including its fallback path.

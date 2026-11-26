# Native image stage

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

Initial validation: four contract cases pass on the controller. The actual
Debian 13 live-build configuration accepts per-job index/package caches with
APT security enabled and shipped APT/source lists disabled; generated config
values were inspected. A complete image with that refined policy and real live
boots remain separate pending observations at this checkpoint.

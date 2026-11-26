# Native repository stage acceptance

The new repository and repository-sign commands pass ordinary Debian 13
container acceptance. Five focused host cases cover exact input capture,
complete DSC closure, missing input/checksum reporting and platform-independent
artifact ordering. The [evidence index](VALIDATION_REPOSITORY_STAGE.json)
records exact SDK, source/log and resulting manifest hashes.

The native driver creates two genuine architecture-all DEBs and a 3.0-native
source package through dpkg-deb/dpkg-source. Each repository snapshot contains
one binary version plus the exact DSC/archive closure. Reprepro imports,
exports and checks both snapshots in a network-disabled container.

A separate disposable consumer generates its own temporary signing key in a
volatile context. The actual signing command validates each unsigned snapshot,
creates and verifies InRelease and detached Release signatures, exports the
public key and binds the original manifest and signer source identity. Private
keys never enter the result or build image.

Ordinary APT consumes the first file repository through an explicit Signed-By
keyring and installs version 1.0-1. After switching to the second signed
snapshot it upgrades to 1.1-1. The new package payload appears, an edited
conffile remains intact and separate user data keeps the same inode, ownership,
permissions and content. A source-index lookup succeeds. Purge removes the
package/conffile while retaining that user data; dpkg audit is clean.
No trusted=yes, unsigned-repository permission or signature bypass is used.
The captured consumer container and its temporary signing context are retired.

The first controller omitted Docker's stdin flag and prepared no fixture; it
never reached package operations. The next run exposed a real portability bug:
Windows and Linux Path sorting disagree on uppercase Release versus lowercase
subdirectories. Canonical relative-path ordering and order-independent reading
of the captured manifest fix this without changing payloads. A targeted held
case then passes, followed by a complete clean run. After provenance receipt
binding is added, the final complete run also passes. These preparation and
before/after records remain local, not hidden behind an all-tests assertion.

This accepts local repository generation, separate signing and the named
native APT lifecycle. It does not implement mirror acquisition, publication,
channel promotion, complete edition dependency closure, installer-media expiry
policy, an installed-system VM or ISO construction. Release metadata currently
has seven-day validity; the image/media stage needs its own explicit policy
without a global APT validity bypass. Existing compatibility engines are not
rebuilt or tested by this stage.

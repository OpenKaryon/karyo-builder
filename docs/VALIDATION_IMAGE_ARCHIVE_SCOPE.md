# Native image archive scope

The first full native image attempt completed its DE root filesystem, then
failed in live-build's temporary installer bootstrap root: a list.binary entry
referenced /opt/karyo/archive, which exists only in the final includes payload.
This was a failed image build, not a bootable artifact.

The runtime Deb822 source now belongs to includes.chroot beside its captured
archive and scoped public key. The build-only file source still uses the normal
live-build bind/key machinery. No runtime entry is injected into the temporary
bootstrap root through archives/*.list.binary.

A bounded diagnostic on the retained native temporary root removed the original
inapplicable runtime entry and replayed the actual chroot_archives removal
stage. It passed with normal APT signature verification. The original failed
build log remains retained. This verifies the observed failure mechanism and
native cleanup path; a fresh full image build and actual boot remain required.

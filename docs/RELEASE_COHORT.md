# Check a release cohort

Run this preflight in Debian with the public desktop recipes and the distribution
checkout at the revisions intended for the release. Both image editions must
resolve to the same package versions. The check uses Debian version ordering for
local package dependencies, including optional components.

    karyo-builder check-cohort --recipes examples --recipes ../karyo-linux/packages \
      --image ../karyo-linux/images/standard.json --image ../karyo-linux/images/workstation.json

To check what a network client can retrieve, also pass --index with each
uncompressed Packages file from the network channel. Authenticate InRelease
with the channel keyring and verify the corresponding SHA256 and length before
using each index. Do not mix the offline media index into a network check.
The report distinguishes recipe-only runs from comparisons against indexes.

This is a preflight, not a dependency solver or signature verifier. Before
publishing, build from recorded source revisions, match binary digests against
the build manifests, resolve both editions against the selected Debian snapshot
and the candidate channel in isolation, then exercise installation and upgrades.
Image construction independently checks the installed package database.

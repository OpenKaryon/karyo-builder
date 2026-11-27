# Cold desktop package cohort

The nine profiles package recipes use revision `0.1.3-2` together, including
their exact internal dependencies. This makes the cold-network fix an APT
upgrade from the previous `0.1.3-1` cohort. Recipes continue to resolve the DE
source HEAD once at build start.

Both Debian 13 and Ubuntu 26.04.1 SDKs built these packages from DE
`2ea40edc0140616f78f13a3c8a5af3cfa0b15604` using the ordinary package-set stage
with its complete profiles CTest selection. Both manifests record
`ctest: passed`, `ctest_scope: all` and `dpkg_deb: passed`. The profiles model
suite has 598 cases with four environment-specific skips on each SDK. Artifact
hashes and captured SDK identities are in the accompanying JSON receipt.

The DE's native cold-network fixture separately passed on both disposable
native bases: initially empty private DNS, later attachment without replacing
namespace/resolver identities, interrupted barrier-removal recovery, neighboring
Work preservation and scoped cleanup. See the DE cold-network document for its
precise local-endpoint scope. A package build does not establish actual offline
graphical live login or acceptance of a rebuilt distribution image.


## Runtime unit ordering update

Runtime package revision `0.1.3-3` changes only the cold-start unit ordering.
It retains exact dependencies on the `0.1.3-2` host and session packages because
their API is unchanged. Other cohort packages need no binary replacement for
this unit-only fix. Both SDKs rebuilt that component with complete profiles
CTest passing; both native bases parsed the configured unit successfully with
systemd-analyze. No service activation or offline graphical boot is inferred
from that parse. The accompanying cold-unit receipt captures source and hashes.


## Physical DNS persistence after cold attachment

The updated recipes advance accounts and its exact-dependent profile cohort to
`0.1.3-5`, with runtime `0.1.3-6`. They continue to capture DE HEAD once at build
start. The ordinary Debian package-set stage built all nine components from DE
`54edad9436a5355913a7bc7b4b955bd35ab24a38`. Seven selected functional CTest targets
passed; this is explicitly a selected scope, not an entire-suite claim.
All DEB and manifest hashes were checked, and an independent extraction of the
accounts DEB matched the three actual fixed Python modules byte for byte.

The native source cold/NM/WireGuard regression separately passed on Debian 13
and Ubuntu 26.04.1, including applied DNS/search recovery and Work preservation.
An Ubuntu package SDK was not rebuilt for this Debian distribution. Exact package
hashes, SDK identity and limits are in `VALIDATION_UPLINK_DNS_PACKAGE.json`.
Signed-APT installation and new Standard/Workstation image acceptance remain
separate gates; the original image10 failure is preserved.

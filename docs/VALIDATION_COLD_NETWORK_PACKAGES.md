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

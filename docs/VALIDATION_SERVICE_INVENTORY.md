# Related-service inventory package checkpoint

The accounts component owns the shared profile Python modules. This change
therefore advances karyo-profile-accounts to 0.1.3-6 and rebuilds the complete
nine-package closure with matching exact dependencies. Changing only the
runtime metapackage would not ship the new service verification code.

The [receipt](VALIDATION_SERVICE_INVENTORY.json) records native Debian 13 and
Ubuntu 26.04 package builds from the same committed DE revision. All nine
DEBs on each base passed native control inspection, exact dependency checks
and readback of the two changed Python modules from the accounts payload.
The source archive digest is identical across both builds.

The DE source checkpoint separately records 27 selected lifecycle tests per
base and actual unchanged LightDM/PAM entry to Home on both native bases.
Builds deliberately do not rerun CTest or reclassify the source overlay as a
package installation. Existing signed package and image cohorts are unchanged.

## Installed update and restart selection

The original signed Debian upgrade changed exactly the six already installed
components and reached Home after explicit maintenance. The three absent
optional components remained absent; no unrelated packages, user data or
PAM/LightDM configuration changed. Both archive signatures were independently
verified with public-only material, and native APT verification remained enabled.

The corresponding Ubuntu install exposed automatic needrestart post-hook
restarts of two stateful services. Installation completed, but its preservation
guard failed, so target entry was not accepted. Earlier guards also stopped on
two fixture assumptions: optional packages absent and auxiliary gpgv unavailable
on Debian. These failures are retained rather than reported as passes.

The host and runtime follow-up packages own exact per-service selections and
register them as conffiles. Native Debian/Ubuntu component staging, Perl loading
and DEB readback pass. A fresh original-installed Ubuntu copy then completed
ordinary signed APT, actual deferral of both services, unchanged service PID/start
identities and preserved global needrestart configuration and APT hook. Explicit
maintenance with no live desktop was followed by native Home entry. No source
overlay or profiler was used in that follow-up.

The receipt distinguishes the original Debian cohort, failed Ubuntu case and
new two-package policy producer. It does not accept the policy's installed
Debian upgrade, live-family VPN traffic during updates, arbitrary library
upgrades or a new ISO. The image cohort must advance separately.

# Remote desktop package checkpoint

The Debian 13 and Ubuntu 26.04 build environments include `libvncserver-dev`,
which supplies the stock LibVNCClient headers and library. The viewer does not
vendor an upstream implementation. `examples/remote.json` selects the
`remote-runtime` component and `karyo-remote` application target:

```sh
karyo-builder package examples/remote.json --output out/remote --build-only
```

This target selection deliberately records `ctest: not-run` and
`ctest_scope: none`. The DE's separate `remote-vnc-session` and
`remote-vnc-native-window` gates exercise actual RFB frames/input, cancellation,
connection failure/reconnect and reversible window/temporary-desktop behavior.
Those native gates pass on both bases, including ordinary UID 1000 execution.
The matching compositor publishes `karyo-temporary-desktop-v1`; other sessions
can still use the ordinary viewer window without temporary-desktop controls.

## Native package observations

The tested application and shell source tree is retained unchanged by
`c4b14a7`. Original package manifests preserve the pre-squash local
revision. A local
Builder package set selects their explicit targets from this same immutable
source export, with one compiler job and no build network. Local operator
recipe copies narrow the shell target without changing the general shell
recipe's default full build behavior. Both bases produce native archives,
automatic shared-library dependencies, checksums and immutable input manifests.

The native package versions are `karyo-remote` 0.1.0-1 and `karyo-shell`
0.1.0-4. The session bundle advances to 0.1.0-5 to select that exact shell.
Remote explicitly depends on the native Qt Wayland/SVG support, CA certificates
and LibVNCClient 0.9.15 or newer. Automatically discovered dependencies retain
the corresponding base's native Qt/private-ABI relationships.

On each base, a separate runtime container installs both generated DEBs,
checks ELF dependency closure and the desktop entry, opens the actual installed
viewer form under UID 1000 in the native headless compositor, closes it normally
with exit status zero, and purges the payload. The archive contains its license
and provenance; minimal Ubuntu container dpkg policy may exclude documentation
at installation. Runtime plugin and CA packages are explicitly installed in
the runtime test layer rather than assumed to be build dependencies.

Builder's source-package stage also builds the matching compositor packages:
Debian `0.8.3-1+karyo13` and Ubuntu `0.9.3-1+karyo10`. Each retains the ordered,
checksummed upstream source/patch inputs, native upstream checks, buildinfo and
changes records. Installing those DEBs with the corresponding downstream
wlroots library and rerunning the ordinary UID 1000 native viewer/desktop gates
passes on both bases. The session-bundle 0.1.0-5 archive is also built natively
for both targets; it changes the exact shell dependency, not session behavior.

These observations establish package installation/startup/removal. The complete
RFB and mode-transition scenarios belong to the separate source-native gates,
not the build-only manifest. They do not establish Tailscale admission, VPN/DNS
isolation, a new installed ISO or archive publication. All artifacts remain
local at this checkpoint.


## Workspace service package cohort

The optional stock-service implementation is carried by `karyo-profile-accounts`
0.1.3-9. Its exact dependents advance together: clipboard/password-sync 0.1.3-9,
host/session/LightDM/networkd 0.1.3-10 and runtime 0.1.3-12. Existing owner-sudo's
minimum account dependency remains satisfied; its unchanged payload is not
rebuilt under an unchanged version. The login PAM module and session-entry
binary are unchanged.

One immutable DE source revision produces all eight native archives on each
base with `--build-only`; manifests retain that explicit CTest scope. Separate
functional models pass on both Python bases. Disposable native guests exercise
two no-login stock daemons, ordinary operator selection, captured journal
restoration and daemon crash/reopen without changing the neighbor's direct
DNS/TCP/UDP. A real-PAM fixture also passes the normal application scope,
production helper/dispatcher, polkit self-authentication and session teardown.
These observations do not establish tailnet admission or encrypted VPN traffic.

A separate runtime-container gate installs/removes the actual accounts archive
on each base and checks its installed stock alias, fixed helper, polkit policy
and Python modules. Exact dependency closure for the remaining seven archives
is inspected as a cohort; that metadata check is not a new installed-image
acceptance claim. The packages are local and unpublished.

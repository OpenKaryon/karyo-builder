# One distribution YAML

Schema 1 describes the composition without embedding a private preset in Builder.
The operator-facing inputs are `distro.yaml`, an optional explicit `secrets.yaml`,
and an optional `packages/` directory. Generated locks, source captures, internal
recipes and overlays belong to a separate retained build workspace.

## Available stages

`karyo-builder validate distro.yaml` performs bounded, data-only YAML parsing and
strict structural validation without downloading, installing or signing anything.
`karyo-builder plan distro.yaml --output /srv/work/plan.json` can retain a new
0600 JSON plan; its file values and public-key bodies are redacted. Default stdout
contains only counts. This initial plan explicitly records `base_resolved: false`:
it is not a package lock or a completed native build.

Fetch/prepare/runtime compilation is the next stage; validate/plan alone do not
claim to create accounts, populate homes, encrypt files or generate a working ISO.
Existing low-level package/repository/image commands remain supported.

## Fields

- `schema: 1`; `confidential` defaults to true.
- `system`: logical build name, quoted version, Debian `trixie`/`amd64`, base Git
  repository/reference/image recipe, optional kernel modules, masked service or
  socket names and the supported additional `i386` architecture.
- `packages`: extra system package selectors and relative local-DEB directory.
- `repositories`: caller-selected HTTPS sources with suite/components, package
  scope and one public-key input (HTTPS URL, armored text or base64 binary), full
  fingerprint, and optional hash. Installed source/keyring names can be explicit.
- `users`: one person binds to the account created by the installer. Additional
  people declare distinct account names and an optional administrator role.
- Each user's `workspaces` declares a stable ID/title, optional child account
  name, package/application selection and a list of ordinary `desktops`.
  Workspaces get independent existing DE contexts; desktops within one workspace
  share it. The main workspace uses its login account and login-manager lifecycle.
- Child workspace protection is `none`, `home` or `separate`; home encryption is
  `none` or `fscrypt`. fscrypt requires a separate password, entered at installed
  setup rather than embedded in media. `on_leave` is `keep` or `close`.
- `files`: a declared user/workspace, relative home target, and one text, JSON or
  explicit secret-field reference. Secret fields can be encoded as text or JSON.
- `extensions`: declared workspace, package, installed handler ID and explicitly
  provisioned input target. There are no arbitrary executable or shell fields.
- `output`: optional complete public signing-key fingerprint. Signing credentials
  remain in the external signing context, never in the composition or payload.

Unknown fields, duplicate mappings/IDs/destinations, conflicting package versions,
unsupported policy combinations and links to undeclared workspaces are rejected.
The YAML parser also rejects anchors, aliases and explicit object tags; errors
omit values. PyYAML >=6.0.2,<7 is the only added host parser dependency; its upstream
MIT license remains unchanged. Runtime application consumes generated data, not YAML.

Package installation is system-wide. Per-workspace selections define the union
to install and the application visibility/data policy, not separate dpkg databases
or a promise to prevent execution of every package binary. Imported application
state must use supported package handlers; do not clone machine/device identities.

The example uses a neutral placeholder base source and no real credentials or
service composition. A private profile, secret values, internal endpoints and
provider-specific declarations must not be copied into public examples or tests.

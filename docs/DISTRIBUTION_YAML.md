# One distribution YAML

Schema 1 describes the composition without embedding a private preset in Builder.
The operator-facing inputs are `distro.yaml`, an optional explicit `secrets.yaml`,
and an optional `packages/` directory. Generated locks, source captures, internal
recipes and overlays belong to a separate retained build workspace.

## Values and account names

Unquoted numbers use JSON syntax, including exponents such as `1e-07`.
Times such as `22:30`, dates, codes with leading zeros such as `0755`,
hexadecimal literals and numbers with underscores stay strings. Quote
numeric labels and identifiers to preserve their spelling. Only lowercase
`true` and `false` become booleans. Nonfinite numeric values are rejected.
Supply binary repository keys as a single line of standard base64 without
whitespace or a trailing newline.

Explicit and generated login names must be distinct from the target
release's base system accounts. Validation cannot predict accounts created
by additional packages or names chosen later in the installer.

## Available stages

`karyo-builder validate distro.yaml` performs bounded, data-only YAML parsing and
strict structural validation without downloading, installing or signing anything.
`karyo-builder plan distro.yaml --output /srv/work/plan.json` can retain a new
0600 JSON plan; its file values and public-key bodies are redacted. Default stdout
contains only counts. This initial plan explicitly records `base_resolved: false`:
it is not a package lock or a completed native build. Validation comes first, and
an existing plan file is never replaced.

`karyo-builder fetch distro.yaml --output /srv/work/inputs --cache /srv/cache/debs`
runs as root in the separate Linux build environment. It resolves the base ref
once, retains a shallow source repository and exact export, captures local Debian
packages/source closures and authenticates declared repository packages. Optional
`--base-checkout` explicitly selects local development sources and is recorded.
The completed `capture.json` digest selects the input cohort for preparation.
The output of `fetch` and the workspace of `build` must be new names. An existing file,
directory or link, even a dangling one, is refused before anything is captured. Links
in the parent path are resolved.

`karyo-builder prepare distro.yaml --inputs /srv/work/inputs
--inputs-sha256 <digest> --secrets /srv/private/secrets.yaml --output /srv/work/prepared`
creates the internal image/repository recipes and root-private composition overlay.
The optional secrets argument only checks the file and the references under `files`,
before anything is created. It does not check VPN launch inventories. Omit it on
build hosts.
Preparation takes place in a private `.karyo-prepare-*` directory beside the output,
which gets its final name only when it is complete. An existing name is never replaced,
and a link with this name, even a dangling one, is not followed. The parent directory must
be under the operator's control: no other user may rename or replace entries in it.
A failure or an interrupt from the keyboard removes the private directory. After a power
loss, remove such a leftover yourself. The parent must support `renameat2` as below.
The overlay contains literal text and JSON, so never use literal values for
credentials. Confidential file references become numbered external slots with
no secret values or hashes on the medium. Public recipes reject these slots.

On a separate trusted Linux system run the following command as root with the
same composition and an unused destination name on separate protected storage.
The parent directory must already exist and be under the operator's control.
Export validates all fields before writing private staging files. A failure or an
interrupt from the keyboard removes these files and publishes nothing. Publication
requires Linux support for `renameat2` with `RENAME_NOREPLACE`. Existing names,
including empty directories, are preserved. After a power loss, check this
protected storage for leftover `.karyo-seeds-*` directories before reuse.

    karyo-builder export-seeds distro.yaml --secrets /srv/private/secrets.yaml --output /run/seeds

This explicit export contains plaintext selected files. Keep it outside Git,
build trees, media, backups and logs. Transfer securely to a private volatile
directory on the installed system and pass --seed-directory to the composition
command. The binding checks plan identity, not authenticity. Use trusted storage
and remove the export after provisioning. Never distribute it with an ISO.

Both stages retain closed 0700 work directories and print counts rather than
configuration data. Fetch uses an isolated APT state and the normal `_apt` sandbox;
its detached staging root temporarily grants only that account traversal, removed
before retention. Install the native `acl` tools for this confidential capture.

The build workspace stays private even with a restrictive operator umask.
Generated ordinary image directories use mode 0755, while the composition plan
and selected payload stay below a 0700 directory with 0600 files. This prevents
live-build from making shared system directories inaccessible to desktop users.

Keep the capture directory and build workspace outside the local package
directory. A distribution must select a single version of each package across
architectures. Enable i386 in the base recipe or in `system.foreign_architectures`
before including i386 binaries. Builder checks the effective architecture list
after reading the base and before contacting declared package repositories.

Local `packages/` can contain DEBs and their complete DSC source closures. Supplied
files become signed installation-media archive inputs in the later repository
stage; Builder does not silently replace a base pin. Declared APT scopes capture
their selected binaries, not their full Debian dependency closure or upstream
source releases. Native image resolution records those dependencies separately.

The private `capture.json` lists selected packages without a captured binary
in `deferred_packages`. An exact version pin can still require a download.
For an offline build, review this list before preparation and include required
packages such as `karyo-profile-encryption` in `packages.require_local`.
This list covers direct selections only. Conflicting binary inputs, including
duplicate copies of a version, stop capture with a private
`conflicting-inputs.json` listing the conflicting files and versions.

`packages.require_local` declares mandatory local package selectors. Missing or
wrong versions stop capture before contacting vendor repositories and are listed
in a private `missing-inputs.json`. `packages.snapshots` can select an existing
signed Builder snapshot stored in a named subdirectory of packages: each entry
provides its `directory` and reviewed `manifest_sha256`. Signature verification,
the complete pool and DSC closures are retained. Snapshot binaries are available
to the solver; unrelated binaries are not automatically added to the install set.

The generated runtime plan requires the compatible `karyo-linux-composition`
package in the captured cohort before preparing the workspace plan. Runtime
application and the final signed repository/image stages are separate from
fetch/prepare; generating plans does not create accounts or claim an installable
ISO. Existing low-level package/repository/image commands remain supported. All
prepared jobs are kept private, including a nonconfidential composition, until an
explicitly classified build path selects the artifact policy.

`karyo-builder build distro.yaml --workspace /srv/private/job --sdk-image <sdk>
--gnupg-home <external-context> --work-root /srv/native-live --output /srv/images`
runs the same capture/preparation stages, creates and signs the media archive and
delegates image construction to the existing native VM gate. The configuration
must name its public signing fingerprint. Optional secrets/cache/base-checkout
arguments have the same meaning as above. Signing credentials are never copied;
the operator supplies an already available signing context. The source commit and
confidential classification are bound to preflight and cannot change mid-job.

The [recipe program](RECIPE_MODEL.md#build-control) controls this build. It refuses
overlapping or unsuitable paths first, creates the workspace with mode 0700 and requests
each stage only after it has checked the previous one. The repository and signing stages
must each leave exactly one complete result, which must not be a link and must have a
[plain ASCII name](RECIPE_MODEL.md#build-control). After a failure or an interrupt, no
later stage starts, and the workspace stays for inspection:

| Below the workspace | Contents |
| --- | --- |
| `inputs/` | the capture |
| `prepared/` | the internal recipes, the overlay and the source repository |
| `unsigned/`, `signed/` | the repository snapshots, and failed attempts as `.failed-*` |

A build cannot continue in an existing workspace. Select a new name for the next attempt,
and remove old workspaces yourself. The stages have no time limit.

Tests of the whole workflow replace the stages with synthetic doubles: this frontend's
development checks do not construct an ISO or claim image/installer acceptance.

## Recipe program

All of these commands read and validate the recipe with `karyo-recipe`, a Linux
program built from [`rust/recipe-model`](RECIPE_MODEL.md) and installed inside the
Python package. In a checkout, `python3 setup.py build_ext --inplace` puts it
there. Builder runs only this file: neither `PATH` nor a variable selects another
one, and nothing falls back to Python if it is missing or fails.

`validate` and `plan` print the summary of the program. Builder accepts only the
exact documented line of counts and discards any other output, also if the program
reports success. The other commands receive
the normalized recipe together with the exact bytes that were validated, so the
recorded digest always belongs to that recipe. This data passes through an unnamed
socket between the two processes, never through arguments, variables, temporary
files or logs. The program refuses to write it anywhere else. Builder limits its
size and waits at most two minutes.

A recipe that breaks a rule is reported with a fixed message, which contains
positions but no values or paths. Every other failure is reported as `distribution
input or output is unavailable`. If the selected files are accessible, check that
the installation contains `karyo-recipe`.

### Secrets

The same program reads the secrets file for `prepare --secrets` and `export-seeds`.
It must be a regular file of at most 1 MiB with one link and no permissions for its
group and other users. The program reads it once and checks every selected field
before it answers:

- A text field must be a string. A JSON field can have any value and is written with
  sorted keys, exact integers and an indent of two spaces.
- Each payload has at most 1 MiB, and each launch inventory at most 64 KiB.

For `prepare`, Builder sends the selected field names through an unnamed socket as above,
and the program returns only that all fields are valid. For `export-seeds`, the program
reads the recipe itself, writes one payload at a time and then `binding.json` to the
private staging directory, and returns only the number of files. Secret values therefore
never reach the Python process. Arguments contain only paths. Builder has the program
publish the directory only after the export has succeeded. It waits at most two minutes
for each of these steps.

Builder shows a refusal only if it is one of its known fixed messages, which name
neither the field nor a value. Any other failure of the program is reported as
unavailable input or output. No command prints a secret or falls back to Python.

### Reference

`karyo_builder/distribution_recipe.py` keeps the Python validation only as a
reference for tests. `tests/test_native_recipe_cli.py` compares the output, plans,
messages and loaded recipes with it. Both refuse the same recipes in the following
cases, but the message of the program differs deliberately:

| Cause | Message | Reason |
| --- | --- | --- |
| An integer of more than 4300 digits | `YAML integer exceeds its limit` | Python suggests raising a limit of its interpreter, which does not affect the program |
| More than 50000 YAML tokens | `YAML input exceeds its token limit` | Python reports unsupported aliases, anchors or tags instead |
| A URL that cannot be split | `Distribution URL is malformed` | Python can quote the URL, including a password |

## Fields

- `schema: 1`; `confidential` defaults to true.
- `system`: logical build name, quoted version, Debian `trixie`/`amd64`, base Git
  repository/reference/image recipe, optional kernel modules, masked service or
  socket names, additional Debian archive areas and the supported `i386` architecture.
  Optional hidden launcher/autostart IDs and package cohorts are explicit data.
- `packages`: extra system package selectors and relative local-DEB directory.
- `repositories`: caller-selected HTTPS sources with suite/components, package
  scope and one public-key input (HTTPS URL, armored text or base64 binary), full
  fingerprint, and optional hash. Installed source/keyring names can be explicit.
  `runtime_source: managed` (the default) generates those files in the image.
  Choose `package` only when the upstream package maintains its own update source
  and keyring. Capture still authenticates that repository and freezes its DEBs;
  the installed package scope preferences remain generated for both modes.
  Verify the package's source registration and updates in the target system.
- `users`: one person binds to the account created by the installer. Additional
  people declare distinct account names and an optional administrator role.
- Each user's `workspaces` declares a stable ID/title, optional child account
  name, package/application selection and a list of ordinary `desktops`.
  Workspaces get independent existing DE contexts; desktops within one workspace
  share it. The main workspace uses its login account and login-manager lifecycle.
  `catalog: selected` limits the system menu to explicitly chosen package launchers;
  the default `inherit` retains the base menu policy. There are at most 32 roles.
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
omit values. The same rules apply to the separate secrets file. No command imports
PyYAML. Only the reference in tests needs version >=6.0.2,<7, the optional `test`
extra; its upstream MIT license remains unchanged. Runtime application consumes generated data, not YAML.

Package installation is system-wide. Per-workspace selections define the union
to install and the application visibility/data policy, not separate dpkg databases
or a promise to prevent execution of every package binary. Imported application
state must use supported package handlers; do not clone machine/device identities.

The example uses a neutral placeholder base source and no real credentials or
service composition. A private profile, secret values, internal endpoints and
provider-specific declarations must not be copied into public examples or tests.

## Optional workspace VPN chain

An individual workspace can declare a two-stage network policy. Use installed
declaration IDs for the outer worker and inner service and an exact routing
group ID. Credentials, command lines and peer addresses do not belong here.

```yaml
vpn_chain:
  outer: org.example.Outer
  inner: org.example.Inner
  exit_group: egress-1
  outer_loss: block
```

Omitting `outer_loss` selects `block`. The only alternative,
`direct-inner-only`, permits the inner service to reconnect directly after
outer loss. Applications still require the selected exit group.

A confidential recipe can select this policy for a child workspace.
The first workspace is the person's login and cannot host a chain. Recipes
with a chain require runtime plan 2 and `karyo-linux-composition=0.1.0-4`.
Other recipes keep plan 1 and can use composition revision 3 or 4.

### External launch inventory

Supply the launch inventory with the separate seed export. The private
YAML input uses `vpn_chains.<user-id>.<workspace-id>`. Each object has
these required fields.

| Field | Contents |
| --- | --- |
| `schema` | Integer 1 |
| `inner_sha256`, `outer_sha256` | Lowercase SHA256 of each installed declaration, including final newlines |
| `links` | Four distinct private IPv4 /30 strings keyed by `physical`, `carrier`, `applications` and `direct` |
| `dns` | A private `zone`, one IPv4 `upstream` and a list of [name, IPv4] pairs in `records` |
| `recovery` | A nonempty list of [protocol, IPv4, port] triples for the outer transport |

Reserve the direct subnet even in block mode so the desktop owner can
apply a later authenticated choice. Reserve different networks for each
child. The desktop validates the addresses and installed declarations.

Export emits `chain-<user-id>.<workspace-id>.json` in the same private
directory as the other external files. Its name is included in
`binding.json`. The operator must protect that directory as trusted input.
The binding identifies the plan and expected filenames. It does not sign
the secret data. Only the installed owner consumes these files. References
under `vpn_chains` cannot be used as home file inputs.

The launch inventory contains no account password or bearer token. Keep
client enrollment separate. Provisioning alone grants no application
internet access. A trusted assignment owner must enforce the selected
group for the full lifetime of each path.

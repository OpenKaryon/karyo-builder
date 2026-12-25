# Rust recipe model, sixth stage

`rust/recipe-model` is the native validation of the
[distribution recipe](DISTRIBUTION_YAML.md), schema 1. It checks every section of a
recipe and turns it into typed values. Its program `karyo-recipe` reads the recipe for
`validate`, `plan`, `fetch`, `prepare`, `build` and `export-seeds`. It also resolves the
secret fields that a recipe selects, handles files among the captured build inputs, forms
the plans of a prepared build, exports seeds and publishes both kinds of directories.

Python still parses the command line, creates and removes the private staging directories,
adds the APT sources and the source repository to a prepared build, and runs Git, APT and
the build stages. Its own validation in `karyo_builder/distribution_recipe.py`, the runtime
plan and secret lookup in `distribution_prepare.py` and `configuration_yaml.py` remain only
for the comparisons below and never replace the program. No command imports PyYAML.

## The installed program

Every installation on Linux contains `karyo-recipe` beside the Python modules, built as
described for the [source view stage](SOURCE_VIEW_STAGE.md#build-and-install). Builder
runs only this file. No variable or option selects another one, and `PATH` is not
searched. If the program is missing or fails, the command fails. Install Builder again
in that case.

The program is an internal helper, and its arguments can change with any version:

| Arguments | Result |
| --- | --- |
| `validate PATH` | the summary with counts as one JSON line |
| `plan PATH [OUTPUT_PATH]` | the same summary, and optionally a new redacted plan file with mode 0600 |
| `capture PATH` | the recipe itself, for Builder only |
| `check-secrets PATH` | whether the selected fields of a secrets file are valid, for Builder only |
| `export-secrets PATH` | the payloads of these fields; only the tests use it |
| `inputs OPERATION ...` | [operations on build input files](#build-inputs), for Builder only |
| `compile-tree STAGE` | the [plans of a prepared build](#prepared-builds-and-seeds), for Builder only |
| `export-tree PATH SECRETS_PATH STAGE` | the seeds of a recipe and their binding, for Builder only |
| `publish-tree STAGE DESTINATION` | the stage under its final, vacant name, for Builder only |

Every failure has exit status 1 and one line on standard error. The line contains fixed
text and list positions, never a path or a value from the recipe or the secrets file.

`capture` passes on confidential data. It therefore writes only to an anonymous Unix
socket pair, which Builder creates for the process, and refuses a terminal, file or
pipe. The answer is the length of the original file as four bytes in big-endian order, the
exact bytes of the file, and the normalized recipe as compact JSON up to the end of the
stream. Builder accepts it only if the process also succeeded. Both parts come from one
read of the file, so a later change of the file cannot separate them. Recipe data never
appears in arguments, environment variables or logs.

### Secrets

`check-secrets` and `export-secrets` need the same kind of socket and check it before they
open the file. All lengths are four bytes in big-endian order:

1. Builder sends the length of the request and the request itself, at most 4 MiB of
   compact JSON: a list of `{"field": "service.token", "encoding": "text", "chain": false}`
   in the order of the output. The encoding is `text` or `json`, and `chain` marks a VPN
   launch inventory.
2. The program reads the YAML file once and checks every selected field. If all are valid,
   it answers with the three bytes `OK\n`.
3. `export-secrets` then sends the length and the bytes of each payload, without names.
4. The stream ends, and the exit status is 0.

`karyo_builder/native_secrets.py` is the other side of `check-secrets`, which
`prepare --secrets` uses. It accepts the result only with exactly the `OK`, the end of the
stream, an empty standard error and the status 0. Otherwise, or after an interrupt, it stops
the program. Diagnostics are compared with a fixed list, so a new message of the program must
be added to `REFUSALS` there; until then, Builder reports only a general failure. Builder has
no counterpart of `export-secrets` and never receives a secret value.

### Build inputs

`inputs` needs the same kind of socket. Its operations work on the package files and
captured inputs of `fetch` and `prepare`:

| Arguments after `inputs` | Request | Purpose |
| --- | --- | --- |
| `capture DIRECTORY TARGET` | list of names to skip | capture the loose files of the local package directory |
| `inventory ROOT` | none | list the captured files |
| `manifest ROOT` | the expected SHA256 digest as a string | return the manifest |
| `copy SOURCE TARGET` | list of objects with `file` and `sha256` | create `TARGET` and copy the package files into it |

Requests and answers are JSON after their length, four bytes in big-endian order. Only the
answer of `manifest` contains the raw bytes of the file instead of JSON. The limits are
64 MiB for a message, 262,144 files, a directory depth of 128, and 8 GiB for each loose
input file. `karyo_builder/native_inputs.py` is the other side.

### Prepared builds and seeds

`compile-tree`, `export-tree` and `publish-tree` need the same kind of socket. `STAGE` is a
directory with mode 0700 that Builder has just created beside the destination.

`compile-tree` receives a request of at most 64 MiB: its length, four bytes in big-endian
order, and a compact JSON object with exactly these fields:

| Field | Contents |
| --- | --- |
| `recipe` | the normalized recipe |
| `base` | the captured image recipe, unchanged |
| `selected` | the selected packages of the capture |
| `foreign` | the foreign architectures of the captured configuration |
| `inputs` | the repository inputs, as returned after copying the packages |
| `revision` | the captured commit |
| `digest` | the SHA256 digest of the capture manifest |

It writes `image.json`, `repository.json`, `build.json` and the overlay with the runtime
plan, the inline files, the module list and the hook. The request contains the names of
secret fields, but no values, and neither reaches the files.

`export-tree` has no request. It reads the recipe once, and refuses a public recipe or one
without external files before it opens the secrets file. It checks all selected fields, then
writes one file at a time with mode 0600, and finally `binding.json`.

`publish-tree` has no request either. It renames the stage in one step with `renameat2` and
`RENAME_NOREPLACE`. Any existing name, even a dangling link or an empty directory, is kept
and reported as `Publication destination already exists`.

The answer is `OK` with a line feed, or for `export-tree` `OK`, a space, the number of
exported files without the binding, and a line feed. `karyo_builder/native_publication.py`
is the other side. It accepts only this exact answer, the end of the stream, an empty
standard error and the status 0, and waits at most two minutes for each operation. After a
failure or an interrupt, it first stops the program and then removes the stage, never the
destination. It keeps the stage open and compares device and inode numbers without following
links before and after the publication and before the removal. It therefore leaves a directory
that has taken the name of the stage alone, and reports a failure if the destination is not
the original stage. This detects a mistake, but is no protection from an attacker who can
change names between two steps: the parent directory must be trusted.

`REFUSALS` in the same module lists the diagnostics that may be shown for each operation,
including every rule of the recipe model. A test compares the rules with the Rust sources.

## Scope

| Input | Rules |
| --- | --- |
| Top level | known fields, `schema`, `confidential` |
| `system` | all fields, including the path or URL of the base repository |
| `packages` | selectors, local directory and snapshots |
| `repositories` | endpoints, scopes, public keys, source files and keyrings; distinct identifiers, one owner per package, distinct and unreserved file names |
| `users` | identifiers, labels, accounts, workspaces, protection policies, applications, desktops and VPN chains; one installer, distinct identifiers and accounts, derived account names, system accounts, one workstation per user, 32 workspaces in total |
| `files` | destinations and data sources |
| `extensions` | declared workspace, package selector, handler name, input that `files` provisions in the same workspace; one use of a handler per workspace, 128 entries |
| `output` | optional signing key, a complete fingerprint of 40 uppercase hexadecimal digits |
| Versions | one version of each package in `packages`, `applications` and `extensions` |

An absent `extensions` section becomes an empty list, and an absent `output` section
an empty mapping. A handler is only a name: the model neither looks it up nor runs it.
It also does not check that the package contains the handler, or that a signing key
exists.

The result is called `PartialDistribution`, and the constant `UNCHECKED` lists the
sections without a check. Both names come from earlier stages. The list is now empty.
The serialized result equals the complete normalized value of Python, including
`schema: 1`, and is itself a valid recipe.

## Two entry points

| Function | Input | Numbers in embedded JSON |
| --- | --- | --- |
| `validate_document` | the bytes of a recipe | exact |
| `validate_partial` | a `serde_json::Value` that a parser has already built | as far as `Value` holds them |

`validate_document` reads the text with the [YAML crate](../rust/distribution-recipe/README.md),
which limits size and nesting, rejects duplicate keys and accepts only finite numbers.
It then applies the rules of this model. Use it for recipes. `ExactJson` is the type
that keeps the embedded JSON.

The function takes bytes, not a path. `read_yaml` of the YAML crate checks and captures a
file and returns its exact bytes. A caller must give these bytes to `validate_document`.
It must not open the path again, because the file could have changed since the checks,
and must not serialize the parsed value instead.

`validate_partial` applies the same rules to plain data and knows neither YAML nor JSON
syntax. Its caller has to enforce those limits. By default, `serde_json` turns integers
beyond 64 bits into floats, and the original number is lost before the model runs, so
the model cannot report the change. This matters only to embedded JSON in `files`: do
not install files from this result if the data came from the text of a recipe. The
`arbitrary_precision` feature of serde_json stays off, because it represents numbers as
mappings with a special key, which input could contain as well.

Neither function opens a file, resolves a secret, runs a command or uses a network. Only
the program opens files: the recipe, the secrets file, captured build inputs, the new
output of `plan` and the files of a private staging directory.

## Repository URLs and keys

`src/url.rs` ports the rules of Python's `urlsplit` that decide about a recipe,
because a general URL parser accepts other input. It keeps the oddities: a port is
not checked, an empty user name or query is allowed, and tabs in a base repository
URL are ignored. The result holds URLs as written, except that trailing slashes of a
package repository's `uri` are removed.

The characters that Unicode compatibility normalization expands to a URL delimiter
are a fixed list. A test derives the same list from Python's `unicodedata`.

Keys are checked as far as in Python: the form of the fingerprint and hash, the size,
the beginning of armored text, and the encoding and first packet tag of a binary key.
The base64 rules are those of the strict mode in Python 3.13 and later. Nothing is
fetched, and no key is compared with its fingerprint or hash.

## Errors

Messages of the rules are those of the Python validation, and the first error is the
same one. There is one deliberate exception: if `urlsplit` itself fails, its message can
quote the URL with a password. The Rust model reports `Distribution URL is malformed`
for all of these failures.

`Error` has room only for fixed text and list positions, so it cannot repeat a value
or an unknown key. Types with recipe data have no `Debug` implementation. They can be
serialized, which does reveal their contents; do not log the result.

## Unicode

Labels must not contain control, format, private or unassigned characters. The Rust
standard library has no function for these categories, so the model derives them from
its debug escapes. This behavior is not a documented guarantee of Rust. The tests
compare it with Python's `unicodedata`; run them with each new compiler.

Python and rustc may know different versions of Unicode. A character that only one
of them knows is accepted by one side and rejected by the other. Python itself
already differs in this way between Debian 13 and Ubuntu 26.04.

## Tests

Use the build environment of the
[source view stage](SOURCE_VIEW_STAGE.md#build-and-install): Cargo with Rust 1.85 or
later, the packaged `libc`, `rustix` (at least 0.38 and below 2, with its `fs` feature),
`serde`, `serde_json`, `sha2` (0.10) and `yaml-rust2` crates, and `CARGO_HOME` with the
offline configuration. The Python tests also need PyYAML, because
the reference imports it: install `python3-yaml` or the `test` extra, `pip install '.[test]'`.

```sh
export CARGO_HOME=/var/tmp/karyo-cargo CARGO_TARGET_DIR=/var/tmp/karyo-target
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_recipe_*.py' -v
cargo test --offline --manifest-path rust/recipe-model/Cargo.toml
```

The images from `environments/` already set `CARGO_HOME`; keep their value. The model
depends on `rust/distribution-recipe` through a relative path, so the Python tests copy
both crates side by side before building. `cargo test` instead creates
`rust/recipe-model/Cargo.lock`, which must not be committed. Without Cargo, the
comparisons are skipped, and a skipped comparison is no evidence of parity.

`test_recipe_model.py` gives the same synthetic recipes to both validations and
compares messages or complete normalized values. It replaces, removes and duplicates
every field, combines two errors to compare their order, and covers text and list
limits, account and repository collisions, URLs, keys, extensions, signing
fingerprints, version conflicts and character categories. It replaces Python's
`urlsplit` messages with the fixed one before comparing. The keys and fingerprints are
placeholders, and nothing connects to a network. `test_recipe_files.py` covers the
`files` section in more detail.

The driver `examples/validate.rs` exists only for these tests. It reads JSON lines from
standard input, takes no arguments and does not repeat rejected input. The sdist contains
its source with the rest of both crates, but no installation contains the driver.

`test_packaging.py` runs `validate`, `plan` and the internal loading of a recipe from an
installed wheel and an editable install, and compares the results with Python. It also
removes the program and replaces it with a failing one. A working copy on `PATH` must not
help in either case. With PyYAML blocked, it exports synthetic seeds, copies a package
input and publishes compiled plans.

`test_native_secrets.py` compares the payloads and messages for synthetic secrets with the
Python reference, speaks to the program directly, and replaces it with scripts that stop,
stall, send too much or print a marked value. None of them may count as a successful check,
leave a process behind, or reveal the value.

`test_native_publication.py` contains the earlier Python code for prepared builds and seed
bindings. It compares complete directories, including modes, with those of the program, and
publishes beside competing files, directories and links. Failing scripts, interrupts and
late errors must not leave a stage behind or remove anything that was already published.

`test_recipe.py` and the `test_distribution_*.py` files also run commands that read a
recipe. In a checkout, put the program beside the modules first, with
`python3 setup.py build_ext --inplace` or an editable install.

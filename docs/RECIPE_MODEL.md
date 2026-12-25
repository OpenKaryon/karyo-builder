# Rust recipe model, fourth stage

`rust/recipe-model` is the native validation of the
[distribution recipe](DISTRIBUTION_YAML.md), schema 1. It checks every section of a
recipe and turns it into typed values. Its program `karyo-recipe` reads the recipe for
`validate`, `plan`, `fetch`, `prepare`, `build` and `export-seeds`.

Python still parses the command line, reads secrets with PyYAML and runs the build. Its
own validation in `karyo_builder/distribution_recipe.py` remains only for the comparisons
below and never replaces the program.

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

Every failure has exit status 1 and one line on standard error. The line contains fixed
text and list positions, never a path or a value from the recipe.

`capture` passes on confidential data. It therefore writes only to an anonymous Unix
socket pair, which Builder creates for the process, and refuses a terminal, file or
pipe. The answer is the length of the original file as four bytes in big-endian order, the
exact bytes of the file, and the normalized recipe as compact JSON up to the end of the
stream. Builder accepts it only if the process also succeeded. Both parts come from one
read of the file, so a later change of the file cannot separate them. Recipe data never
appears in arguments, environment variables or logs.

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
the program opens files: the recipe and, for `plan`, the new output.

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
later, the packaged `libc`, `serde`, `serde_json` and `yaml-rust2` crates, and
`CARGO_HOME` with the offline configuration. The Python tests also need PyYAML
(`python3-yaml`), because Python's validation imports it.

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
help in either case.

`test_recipe.py` and the `test_distribution_*.py` files also run commands that read a
recipe. In a checkout, put the program beside the modules first, with
`python3 setup.py build_ext --inplace` or an editable install.

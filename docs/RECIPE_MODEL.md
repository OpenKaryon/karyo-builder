# Rust recipe model, second stage

`rust/recipe-model` is the beginning of a native validation of the
[distribution recipe](DISTRIBUTION_YAML.md), schema 1. It checks most of the
recipe and turns that part into typed values. No Builder command uses it yet:
`karyo_builder/distribution_recipe.py` still validates every recipe completely.

## Scope

| Input | Checked in Rust |
| --- | --- |
| Top level: known fields, `schema`, `confidential` | yes |
| `system`, including the path or URL of the base repository | yes |
| `packages`: selectors, local directory and snapshots | yes |
| `repositories`: endpoints, scopes, public keys, source files and keyrings | yes |
| Relationships of repositories: distinct identifiers, one owner per package, distinct and unreserved file names | yes |
| `users`: identifiers, labels, accounts, workspaces, protection policies, applications, desktops and VPN chains | yes |
| Relationships of users: one installer, distinct identifiers and accounts, derived account names, system accounts, one workstation per user, 32 workspaces in total | yes |
| `files`: destinations and data sources | yes |
| Conflicting versions of one package in `packages`, `applications` and `extensions` | yes |
| Everything else in `extensions` and `output` | no |

The function is called `validate_partial`, and the constant `UNCHECKED` lists the
sections of the last row. The result, `PartialDistribution`, holds only checked
values, so unchecked sections are absent. Success therefore does not mean that a
recipe is valid. Do not build from this result while `UNCHECKED` has entries.

An extension takes part in the version comparison if it has exactly the known fields
and a valid package selector. Others are skipped. For a recipe with an invalid
extension or output, the Rust model can thus succeed or report a version conflict
where Python reports the invalid section.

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

## Input and errors

The input is a `serde_json::Value`, used as plain data. The crate reads no files and
knows neither YAML nor JSON syntax. A parser has to enforce limits on size and
nesting, reject duplicate keys and accept only finite numbers before it calls the
model. Numbers beyond 64 bits lose precision in this type. That matters only to
embedded JSON in `files`, and needs a decision before a command uses the model. The
`arbitrary_precision` feature of serde_json stays off, because it represents numbers
as mappings with a special key, which input could contain as well.

Messages are those of the Python validation, and the first error is the same one.
There is one deliberate exception: if `urlsplit` itself fails, its message can quote
the URL with a password. The Rust model reports `Distribution URL is malformed` for
all of these failures.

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
later, the packaged `serde` and `serde_json` crates, and `CARGO_HOME` with the offline
configuration. The Python test also needs PyYAML (`python3-yaml`), because Builder's
validation imports it.

```sh
export CARGO_HOME=/var/tmp/karyo-cargo CARGO_TARGET_DIR=/var/tmp/karyo-target
PYTHONPATH=src python3 -m unittest discover -s tests -p test_recipe_model.py -v
cargo test --offline --manifest-path rust/recipe-model/Cargo.toml
```

The images from `environments/` already set `CARGO_HOME`; keep their value. The
Python test copies the crate before building it. `cargo test` instead creates
`rust/recipe-model/Cargo.lock`, which must not be committed.

`test_recipe_model.py` gives the same synthetic recipes to both validations and
compares messages or normalized values. It replaces, removes and duplicates every
checked field, combines two errors to compare their order, and covers text and list
limits, account and repository collisions, URLs, keys, version conflicts and character
categories. It replaces Python's `urlsplit` messages with the fixed one before
comparing. It also requires that each entry of `UNCHECKED` is reported for a recipe
that Python rejects. The keys are placeholders, and nothing connects to a network.

The driver `examples/validate.rs` exists only for this test. It reads JSON lines from
standard input, takes no arguments and does not repeat rejected input. It is not
installed, and the crate is not part of Builder's sdist or wheel.

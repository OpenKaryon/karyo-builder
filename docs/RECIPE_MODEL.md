# Rust recipe model, first stage

`rust/recipe-model` is the beginning of a native validation of the
[distribution recipe](DISTRIBUTION_YAML.md), schema 1. It checks a part of the
recipe and turns that part into typed values. No Builder command uses it yet:
`karyo_builder/distribution_recipe.py` still validates every recipe completely.

## Scope

| Input | Checked in Rust |
| --- | --- |
| Top level: known fields, `schema`, `confidential` | yes |
| `system`, except for the URL of a remote base repository | yes |
| `users`: identifiers, labels, accounts, workspaces, protection policies, applications, desktops and VPN chains | yes |
| Relationships of users: one installer, distinct identifiers and accounts, derived account names, system accounts, one workstation per user, 32 workspaces in total | yes |
| `system.base.repository` with `://` | no |
| Contents of `packages`, `repositories`, `files`, `extensions` and `output` | no |
| Conflicting versions of one package, also between `applications` | no |

The function is called `validate_partial`, and the constant `UNCHECKED` lists the
last three rows. The result, `PartialDistribution`, holds only checked values: a
repository URL becomes `None`, and unchecked sections are absent. Success therefore
does not mean that a recipe is valid. Do not build from this result while
`UNCHECKED` has entries.

URLs wait for a later stage because Python's `urlsplit` has rules of its own, for
example for brackets and Unicode host names. The base repository and the package
repositories should share one tested port of them.

## Input and errors

The input is a `serde_json::Value`, used as plain data. The crate reads no files and
knows neither YAML nor JSON syntax. A parser has to enforce limits on size and
nesting, reject duplicate keys and accept only finite numbers before it calls the
model. Numbers beyond 64 bits lose precision in this type. That does not matter to
the checked fields, but embedded JSON in `files` needs a decision before that
section moves.

Messages are those of the Python validation, and the first error is the same one.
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
limits, account collisions and character categories. It also requires that each
entry of `UNCHECKED` is reported for a recipe that Python rejects.

The driver `examples/validate.rs` exists only for this test. It reads JSON lines from
standard input, takes no arguments and does not repeat rejected input. It is not
installed, and the crate is not part of Builder's sdist or wheel.

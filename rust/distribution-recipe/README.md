# Distribution recipe YAML

This crate reads bounded, data-only YAML in Rust. It is meant to replace
`load_yaml` in `src/karyo_builder/configuration_yaml.py`, but nothing uses it yet:
Builder still reads all configuration with Python, and no package contains this
crate. The section "Before a switch" lists what is still needed.

## API

```rust
pub fn load_yaml(raw: &[u8]) -> Result<Value, Error>;
```

`Value` is null, a boolean, an integer of any size, a finite float, a string, a
sequence or a mapping. A `Mapping` keeps its unique string keys in document order.
Empty input is null. The limits are public constants: 1 MiB, 50,000 tokens, 48 nested
collections, 262,144 characters per scalar and 4,300 digits per integer. The last one
is Python's default limit.

`Error` is a plain reason without any input. The `Debug` form of a `Value` names only
its type. The crate opens no files, so the file checks of `read_yaml` remain in Python.

## How it works

PyYAML follows YAML 1.1 and yaml-rust2 0.10 follows YAML 1.2. They differ mainly in how
they recognize scalars, comments, line breaks, tabs, directives and flow collections. This
crate therefore handles these parts itself, for the supported data only, and gives
yaml-rust2 a *skeleton* of the document that both libraries read alike:

| Document | Skeleton |
| --- | --- |
| `key: [a: 'b', ? c]  # comment` | `"0": [{"1": "2"}, {"3": "4"}]` |

1. `source.rs` checks the encoding and recognizes the line breaks of YAML 1.1.
2. `skeleton.rs` replaces every scalar by a number in double quotes and writes flow
   collections as JSON on one line. It leaves out comments, directives and document
   markers. Block collections keep their indicators and columns. This step applies the
   limits, the rules for simple keys and the grammar of flow collections, and refuses
   aliases, anchors and tags.
3. `text.rs` reads the text of the scalars with its folding, escapes and surrogate pairs.
   `scalar.rs` assigns types to plain scalars, and `directive.rs` checks directives.
4. `yaml.rs` parses the skeleton with yaml-rust2 and builds the value from the parser
   events. yaml-rust2 alone decides how block collections nest and whether their entries
   are complete. Every number must return exactly once and in order. Keys that are not
   strings and duplicate keys are refused here.

This is not a general YAML parser: there are no aliases, anchors, tags, multiple documents
or streams. No character has a special meaning, so no document can run out of
replacements.

If yaml-rust2 panics, the result is an error, provided that the program unwinds on
panic. The panic hook of the program still runs.

## Differences from Python

There is no known document that only one of the loaders accepts, or that they read
differently. The former gaps are the group `closed_gaps` in
`tests/fixtures/configuration/yaml_corpus.json`, and all of them must have equal values.

Two details differ in the kind of refusal, but not in the result:

- Some versions of Python raise `OverflowError` instead of `ValueError` for escapes such
  as `\UFFFFFFFF`. This crate returns an ordinary error.
- Python's limit for integer digits is a setting of the interpreter. This crate always
  uses its default.

`%TAG` and reserved directives are checked and then ignored, as in PyYAML. A tag remains
an error, even if a directive declares its handle.

## Before a switch

Run the comparison on Debian 13 and Ubuntu 26.04, which package different versions of
yaml-rust2 and PyYAML. Treat every mismatch as a gap that blocks the switch. Do not remove
its test, and do not fall back to another parser at run time.

## Tests

Install `cargo`, `librust-yaml-rust2-dev` and `librust-serde-json-dev`. Point `CARGO_HOME`
to a configuration for the packaged crates, as in
[`docs/SOURCE_VIEW_STAGE.md`](../../docs/SOURCE_VIEW_STAGE.md). Then run from the root of
the checkout:

```sh
export CARGO_TARGET_DIR=/var/tmp/karyo-target
cargo test --offline --manifest-path rust/distribution-recipe/Cargo.toml
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_*yaml.py' -v
```

`cargo test` creates `rust/distribution-recipe/Cargo.lock`. The Python test compiles a copy
of the crate and leaves no such file. It is skipped if Cargo or yaml-rust2 is absent, and
a skipped comparison is no evidence of parity.

The comparison covers the shared corpus with every kind of line break, JSON from
`json.dumps`, all limits and two sets of 6,000 reproducible variants. All comparisons work
in both directions: Rust must accept the same documents as Python and return equal values.

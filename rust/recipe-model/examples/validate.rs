// SPDX-License-Identifier: GPL-3.0-or-later
//! Test-only driver of `tests/test_recipe_model.py` and `tests/test_recipe_files.py`.
//!
//! Reads one JSON document per line from standard input and answers each with one
//! JSON line. It takes no arguments and never repeats rejected input.
use std::io::{self, BufRead, BufWriter, Write};

use karyo_recipe_model::{validate_document, PartialDistribution, UNCHECKED};
use serde::Serialize;

/// Serialized directly, because a `serde_json::Value` would round wide numbers.
#[derive(Serialize)]
#[serde(untagged)]
enum Answer {
    Valid {
        checked: Box<PartialDistribution>,
        unchecked: &'static [&'static str],
    },
    Invalid {
        error: String,
    },
}

fn answer(line: &[u8]) -> Answer {
    match validate_document(line) {
        Ok(checked) => Answer::Valid {
            checked: Box::new(checked),
            unchecked: &UNCHECKED,
        },
        Err(error) => Answer::Invalid {
            error: error.to_string(),
        },
    }
}

fn main() -> io::Result<()> {
    let mut output = BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().split(b'\n') {
        serde_json::to_writer(&mut output, &answer(&line?))?;
        output.write_all(b"\n")?;
    }
    output.flush()
}

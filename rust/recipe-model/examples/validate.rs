// SPDX-License-Identifier: GPL-3.0-or-later
//! Test-only driver of `tests/test_recipe_model.py`.
//!
//! Reads one JSON document per line from standard input and answers each with one
//! JSON line. It takes no arguments and never repeats rejected input.
use std::io::{self, BufRead, BufWriter, Write};

use karyo_recipe_model::{validate_partial, UNCHECKED};
use serde_json::{json, Value};

fn answer(line: &[u8]) -> Value {
    let Ok(input) = serde_json::from_slice::<Value>(line) else {
        return json!({"error": "Invalid JSON test input"});
    };
    match validate_partial(&input) {
        Ok(checked) => json!({"checked": checked, "unchecked": UNCHECKED}),
        Err(error) => json!({"error": error.to_string()}),
    }
}

fn main() -> io::Result<()> {
    let mut output = BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().split(b'\n') {
        writeln!(output, "{}", answer(&line?))?;
    }
    output.flush()
}

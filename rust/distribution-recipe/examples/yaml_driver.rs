// SPDX-License-Identifier: GPL-3.0-or-later
//! Lets `tests/test_rust_yaml.py` compare this crate with the Python loader.
//!
//! Standard input is a series of documents, each after a line with its number of
//! bytes. Every document yields one line of JSON on standard output. This is an
//! example, so that no installation contains it.
use std::error::Error;
use std::io::{self, BufRead, Read, Write};

use karyo_distribution_recipe::{load_yaml, Value};
use serde_json::json;

/// Marks numbers and mappings, because JSON would lose types and order.
fn tagged(value: &Value) -> serde_json::Value {
    match value {
        Value::Null => json!(null),
        Value::Bool(value) => json!(value),
        Value::Integer(value) => json!({"int": value.as_str()}),
        Value::Float(value) => json!({"float": format!("{:016x}", value.to_bits())}),
        Value::String(value) => json!(value),
        Value::Sequence(items) => items.iter().map(tagged).collect(),
        Value::Mapping(mapping) => {
            let entries: Vec<_> = mapping
                .entries()
                .iter()
                .map(|(key, value)| json!([key, tagged(value)]))
                .collect();
            json!({"map": entries})
        }
    }
}

fn main() -> Result<(), Box<dyn Error>> {
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    let mut header = String::new();
    while input.read_line(&mut header)? != 0 {
        let mut raw = vec![0; header.trim_end().parse()?];
        input.read_exact(&mut raw)?;
        let result = match load_yaml(&raw) {
            Ok(value) => json!({"value": tagged(&value)}),
            Err(error) => json!({"error": error.to_string()}),
        };
        writeln!(output, "{result}")?;
        header.clear();
    }
    Ok(())
}

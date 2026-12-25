// SPDX-License-Identifier: GPL-3.0-or-later
//! JSON that a recipe embeds in its files. It stays text, which keeps its numbers.
//!
//! `serde_json::Value` rounds large integers and gives one key a special meaning. Here,
//! `RawValue` splits a collection into the texts of its members instead.
use std::collections::BTreeMap;

use karyo_distribution_recipe as yaml;
use serde::Deserialize;
use serde_json::value::RawValue;
use serde_json::{Map, Value};

use super::{malformed, Failure, LIMIT, MAX_PAYLOAD};

/// The members of an object, in the order of code points like in Python.
type Fields<'a> = BTreeMap<String, &'a RawValue>;

/// Splits a normalized recipe into data with null in place of all embedded JSON, and the
/// embedded JSON of each file.
pub(super) fn separate(normalized: &[u8]) -> Result<(Value, Vec<Option<&RawValue>>), Failure> {
    let fields: Fields = serde_json::from_slice(normalized).map_err(|_| malformed())?;
    let mut embedded = Vec::new();
    let mut recipe = Map::new();
    for (name, value) in fields {
        let value = if name == "files" {
            let mut files = Vec::new();
            for fields in parse::<Vec<Fields>>(value)? {
                let (file, json) = file(fields)?;
                files.push(file);
                embedded.push(json);
            }
            Value::Array(files)
        } else {
            parse(value)?
        };
        recipe.insert(name, value);
    }
    Ok((Value::Object(recipe), embedded))
}

fn file(fields: Fields<'_>) -> Result<(Value, Option<&RawValue>), Failure> {
    let mut json = None;
    let mut file = Map::new();
    for (name, value) in fields {
        let value = if name == "value" {
            let mut source = Map::new();
            for (name, value) in parse::<Fields>(value)? {
                let value = if name == "json" {
                    json = Some(value);
                    Value::Null
                } else {
                    parse(value)?
                };
                source.insert(name, value);
            }
            Value::Object(source)
        } else {
            parse(value)?
        };
        file.insert(name, value);
    }
    Ok((Value::Object(file), json))
}

fn parse<'a, T: Deserialize<'a>>(raw: &'a RawValue) -> Result<T, Failure> {
    serde_json::from_str(raw.get()).map_err(|_| malformed())
}

/// Returns the bytes of Python's `json.dumps(value, sort_keys=True,
/// ensure_ascii=False, indent=2)` and a line feed.
///
/// Numbers keep their spelling, for which the sender uses Python as well.
pub(super) fn encoded(raw: &RawValue) -> Result<Vec<u8>, Failure> {
    let mut output = Vec::new();
    append(&mut output, raw, 0)?;
    output.push(b'\n');
    Ok(output)
}

/// Appends a value whose first line is already indented.
fn append(output: &mut Vec<u8>, raw: &RawValue, depth: usize) -> Result<(), Failure> {
    if depth > yaml::MAX_DEPTH {
        return Err(malformed());
    }
    // Indentation can multiply the size, so do not wait for the complete result.
    if output.len() > MAX_PAYLOAD {
        return Err(Failure::new(LIMIT));
    }
    match raw.get().as_bytes() {
        [b'{', ..] => {
            let fields: Fields = parse(raw)?;
            output.push(b'{');
            for (position, (name, value)) in fields.iter().enumerate() {
                separator(output, position, depth + 1);
                string(output, name)?;
                output.extend_from_slice(b": ");
                append(output, value, depth + 1)?;
            }
            if !fields.is_empty() {
                break_line(output, depth);
            }
            output.push(b'}');
        }
        [b'[', ..] => {
            let items: Vec<&RawValue> = parse(raw)?;
            output.push(b'[');
            for (position, value) in items.iter().enumerate() {
                separator(output, position, depth + 1);
                append(output, value, depth + 1)?;
            }
            if !items.is_empty() {
                break_line(output, depth);
            }
            output.push(b']');
        }
        [b'"', ..] => string(output, &parse::<String>(raw)?)?,
        scalar => output.extend_from_slice(scalar),
    }
    Ok(())
}

/// Both languages escape only quotes, backslashes and characters below U+0020.
fn string(output: &mut Vec<u8>, text: &str) -> Result<(), Failure> {
    serde_json::to_writer(output, text).map_err(|_| malformed())
}

fn separator(output: &mut Vec<u8>, position: usize, depth: usize) {
    if position > 0 {
        output.push(b',');
    }
    break_line(output, depth);
}

fn break_line(output: &mut Vec<u8>, depth: usize) {
    output.push(b'\n');
    output.resize(output.len() + 2 * depth, b' ');
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pretty(json: &str) -> Result<String, String> {
        let raw = RawValue::from_string(json.to_owned()).unwrap();
        match encoded(&raw) {
            Ok(data) => Ok(String::from_utf8(data).unwrap()),
            Err(Failure(message)) => Err(message),
        }
    }

    #[test]
    fn scalars_keep_their_spelling() {
        let widest = "9".repeat(yaml::MAX_INTEGER_DIGITS);
        for text in [
            "null",
            "true",
            "0",
            "-0.0",
            "1e+16",
            "1e-07",
            "18446744073709551616",
            &widest,
            r#""\"\\/\b\f\n\r\t\u0000\u001f""#,
            "\"\u{7f}\u{85}\u{2028}é📝\"",
            "[]",
            "{}",
        ] {
            assert_eq!(pretty(text), Ok(format!("{text}\n")));
        }
    }

    #[test]
    fn collections_are_sorted_and_indented() {
        let json = r#"{"z":[],"é":{},"a":[1,[true,null],{"c":"","b":-0.5}],"�":1,"📝":2,
            "B":100000000000000000000,"$serde_json::private::RawValue":"[","":3,
            "$serde_json::private::Number":{"$serde_json::private::Number":"1"}}"#;
        let expected = r#"{
  "": 3,
  "$serde_json::private::Number": {
    "$serde_json::private::Number": "1"
  },
  "$serde_json::private::RawValue": "[",
  "B": 100000000000000000000,
  "a": [
    1,
    [
      true,
      null
    ],
    {
      "b": -0.5,
      "c": ""
    }
  ],
  "z": [],
  "é": {},
  "�": 1,
  "📝": 2
}
"#;
        assert_eq!(pretty(json), Ok(expected.to_owned()));
    }

    #[test]
    fn depth_and_size_are_bounded() {
        let nested = |depth| "[".repeat(depth) + &"]".repeat(depth);
        assert!(pretty(&nested(yaml::MAX_DEPTH)).is_ok());
        let deep = nested(yaml::MAX_DEPTH + 2);
        assert_eq!(pretty(&deep), Err(malformed().0));
        // The compact text is within the limit, but each item gets its own line.
        let items = vec!["0"; MAX_PAYLOAD / 4].join(",");
        assert_eq!(pretty(&format!("[{items}]")), Err(LIMIT.to_owned()));
    }
}

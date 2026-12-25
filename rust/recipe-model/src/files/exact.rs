// SPDX-License-Identifier: GPL-3.0-or-later
//! Validation of a raw document that keeps embedded JSON exact.
//!
//! `serde_json::Value` cannot hold integers beyond 64 bits. The rules therefore
//! check a copy without the embedded JSON, which goes from the parsed document to
//! the result as JSON text.
use karyo_distribution_recipe as yaml;
use serde::ser::{Error as _, Serializer};
use serde::Serialize;
use serde_json::value::{to_raw_value, RawValue};
use serde_json::Value;

use super::Source;
use crate::{validate_partial, Error, PartialDistribution};

const UNREPRESENTED: Error = Error::rule("Embedded JSON cannot be represented");

/// One JSON value as compact text, with its original numbers and order of keys.
///
/// It lacks `Debug`, because the value may be confidential. Serialize it directly
/// to text: `serde_json::to_value` would round its numbers again.
#[derive(Serialize)]
#[serde(transparent)]
pub struct ExactJson(Box<RawValue>);

impl ExactJson {
    pub(super) fn new(value: &impl Serialize) -> Result<Self, Error> {
        to_raw_value(value).map(Self).map_err(|_| UNREPRESENTED)
    }

    /// The JSON text.
    pub fn as_str(&self) -> &str {
        self.0.get()
    }
}

/// Checks a YAML or JSON document like [`validate_partial`], without any loss in
/// the embedded JSON of `files`.
///
/// The limits of `karyo-distribution-recipe` apply to the document.
pub fn validate_document(raw: &[u8]) -> Result<PartialDistribution, Error> {
    let document = yaml::load_yaml(raw).map_err(refusal)?;
    let mut checked = validate_partial(&plain(&document, &["files", "value", "json"]))?;
    // The result has every file of the document, in the same order.
    for (position, file) in checked.files.iter_mut().enumerate() {
        if let Source::Json { json } = &mut file.value {
            let value = payload(&document, position).ok_or(UNREPRESENTED)?;
            *json = ExactJson::new(&Exact(value))?;
        }
    }
    Ok(checked)
}

/// Copies a document for the rules, with null in place of the value at `omitted`.
///
/// The path names fields only and passes through lists. No rule looks at the value
/// of embedded JSON, only at its presence.
fn plain(value: &yaml::Value, omitted: &[&str]) -> Value {
    match value {
        yaml::Value::Null => Value::Null,
        yaml::Value::Bool(value) => Value::Bool(*value),
        yaml::Value::Integer(value) => integer(value.as_str()),
        yaml::Value::Float(value) => Value::from(*value),
        yaml::Value::String(value) => Value::String(value.clone()),
        yaml::Value::Sequence(items) => {
            Value::Array(items.iter().map(|item| plain(item, omitted)).collect())
        }
        yaml::Value::Mapping(mapping) => {
            let fields = mapping.entries().iter().map(|(name, value)| {
                let value = match omitted {
                    [last] if *last == name.as_str() => Value::Null,
                    [next, rest @ ..] if *next == name.as_str() => plain(value, rest),
                    _ => plain(value, &[]),
                };
                (name.clone(), value)
            });
            Value::Object(fields.collect())
        }
    }
}

/// Any float can stand for a wider integer, because no rule accepts either.
fn integer(digits: &str) -> Value {
    digits
        .parse::<i64>()
        .map(Value::from)
        .or_else(|_| digits.parse::<u64>().map(Value::from))
        .unwrap_or_else(|_| Value::from(f64::MAX))
}

/// Finds the embedded JSON of one file.
fn payload(document: &yaml::Value, position: usize) -> Option<&yaml::Value> {
    let yaml::Value::Sequence(files) = field(document, "files")? else {
        return None;
    };
    field(field(files.get(position)?, "value")?, "json")
}

fn field<'a>(value: &'a yaml::Value, name: &str) -> Option<&'a yaml::Value> {
    match value {
        yaml::Value::Mapping(fields) => fields.get(name),
        _ => None,
    }
}

/// Serializes a parsed value to JSON text. The parser has bounded its depth.
pub(crate) struct Exact<'a>(pub(crate) &'a yaml::Value);

impl Serialize for Exact<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self.0 {
            yaml::Value::Null => serializer.serialize_unit(),
            yaml::Value::Bool(value) => serializer.serialize_bool(*value),
            // The canonical digits are already JSON, whatever their number.
            yaml::Value::Integer(value) => RawValue::from_string(value.as_str().to_owned())
                .map_err(|_| S::Error::custom("invalid integer"))?
                .serialize(serializer),
            yaml::Value::Float(value) => serializer.serialize_f64(*value),
            yaml::Value::String(value) => serializer.serialize_str(value),
            yaml::Value::Sequence(items) => serializer.collect_seq(items.iter().map(Exact)),
            yaml::Value::Mapping(mapping) => serializer.collect_map(
                mapping
                    .entries()
                    .iter()
                    .map(|(name, value)| (name, Exact(value))),
            ),
        }
    }
}

/// The messages of the parser, which are fixed text as well.
fn refusal(error: yaml::Error) -> Error {
    Error::rule(match error {
        yaml::Error::Input => "YAML input exceeds its byte or encoding limits",
        yaml::Error::Invalid => "Invalid data-only UTF-8 YAML",
        yaml::Error::Tokens => "YAML input exceeds its token limit",
        yaml::Error::Unsupported => "YAML aliases, anchors and explicit tags are unsupported",
        yaml::Error::Depth => "YAML nesting exceeds its limit",
        yaml::Error::Scalar => "YAML scalar exceeds its limit",
        yaml::Error::Integer => "YAML integer exceeds its limit",
        yaml::Error::Key => "YAML mapping keys must be strings",
        yaml::Error::DuplicateKey => "Duplicate YAML mapping key",
        yaml::Error::NotFinite => "YAML values must be finite JSON-compatible data",
        // The parser's other errors concern files, which load_yaml never opens.
        _ => "YAML input cannot be read",
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEAD: &str = r#""system": {"name": "Example", "version": "1.0", "base":
        {"repository": "/srv/example", "ref": "main", "recipe": "image.json"}},
        "users": [{"id": "owner", "account": {"installer": true},
        "workspaces": [{"id": "main", "title": "Main"}]}]"#;

    fn file(target: &str, value: &str) -> String {
        format!(r#"{{"user":"owner","workspace":"main","target":"{target}","value":{value}}}"#)
    }

    fn document(files: &str) -> String {
        format!(r#"{{"schema": 1, {HEAD}, "files": {files}}}"#)
    }

    fn embedded(json: &str) -> String {
        document(&format!(
            "[{}]",
            file("a", &format!(r#"{{"json":{json}}}"#))
        ))
    }

    /// Returns the embedded JSON of the first file.
    fn kept(document: &str) -> String {
        let checked = validate_document(document.as_bytes()).unwrap();
        let Source::Json { json } = &checked.files[0].value else {
            panic!("the file has embedded JSON");
        };
        json.as_str().to_owned()
    }

    fn message(document: &str) -> String {
        let error = validate_document(document.as_bytes()).err();
        error.expect("an invalid document").to_string()
    }

    #[test]
    fn integers_of_any_accepted_size_are_exact() {
        let widest = "9".repeat(yaml::MAX_INTEGER_DIGITS);
        for digits in [
            "0",
            "-1",
            "9007199254740993",
            "-9223372036854775809",
            "18446744073709551615",
            "18446744073709551616",
            "1000000000000000000000000000000",
            &widest,
            &format!("-{widest}"),
        ] {
            assert_eq!(kept(&embedded(digits)), digits);
            let nested = format!(r#"{{"a":[{digits},{{"b":{digits}}}]}}"#);
            assert_eq!(kept(&embedded(&nested)), nested);
        }
        // Python also reads this integer as zero.
        assert_eq!(kept(&embedded("-0")), "0");
        assert_eq!(
            message(&embedded(&format!("{widest}9"))),
            "YAML integer exceeds its limit"
        );
    }

    #[test]
    fn floats_keep_their_bits_and_type() {
        for text in [
            "0.0",
            "-0.0",
            "1.0",
            "0.1",
            "1e16",
            "1e23",
            "-2.5e-7",
            "5e-324",
            "2.2250738585072011e-308",
            "2.2250738585072014e-308",
            "1.7976931348623157e308",
            "9007199254740993.0",
        ] {
            let result = kept(&embedded(text));
            let bits = |text: &str| text.parse::<f64>().unwrap().to_bits();
            assert_eq!(bits(&result), bits(text), "{text}");
            assert!(result.contains(['.', 'e']), "{result} must stay a float");
        }
        assert_eq!(
            message(&embedded("1e999")),
            "YAML values must be finite JSON-compatible data"
        );
    }

    #[test]
    fn keys_keep_their_order_and_have_no_special_names() {
        for json in [
            "null",
            "{}",
            r#"{"z":1,"":null,"a":[true,[],{"y":"\"\\\n","b":false}]}"#,
            r#"{"$serde_json::private::Number":"1"}"#,
            r#"{"$serde_json::private::Number":18446744073709551616}"#,
            r#"{"$serde_json::private::RawValue":"[1]"}"#,
            r#"{"$serde_json::private::RawValue":"[","a":{"$serde_json::private::RawValue":null}}"#,
            r#"{"files":[{"value":{"json":18446744073709551616}}]}"#,
        ] {
            assert_eq!(kept(&embedded(json)), json);
        }
    }

    #[test]
    fn serialization_keeps_every_payload_at_its_file() {
        let files = format!(
            "[{},{},{},{}]",
            file("a", r#"{"json":18446744073709551616}"#),
            file("b", r#"{"text":"Example"}"#),
            file("c", r#"{"json":null}"#),
            file("d", r#"{"json":[-0.0,-18446744073709551617]}"#),
        );
        let checked = validate_document(document(&files).as_bytes()).unwrap();
        assert_eq!(serde_json::to_string(&checked.files).unwrap(), files);
        let whole = serde_json::to_string(&checked).unwrap();
        assert!(whole.contains(&files));
    }

    #[test]
    fn block_yaml_is_as_exact_as_json() {
        let document = "\
schema: 1
system:
  name: Example
  version: '1.0'
  base: {repository: /srv/example, ref: main, recipe: image.json}
users:
- id: owner
  account: {installer: true}
  workspaces:
  - {id: main, title: Main}
files:
- user: owner
  workspace: main
  target: a
  value:
    json:
      z: 18446744073709551616
      a: [~, '1']
";
        assert_eq!(
            kept(document),
            r#"{"z":18446744073709551616,"a":[null,"1"]}"#
        );
    }

    #[test]
    fn wide_integers_are_invalid_elsewhere() {
        for schema in ["18446744073709551616", "-9223372036854775809", "1.0"] {
            assert_eq!(
                message(&format!(r#"{{"schema": {schema}, {HEAD}}}"#)),
                "Only distribution schema 1 is supported"
            );
        }
        for root in ["", "18446744073709551616", "[1]", "text"] {
            assert_eq!(
                message(root),
                "Distribution mapping has missing or unsupported fields"
            );
        }
    }

    #[test]
    fn errors_hold_no_input() {
        for document in [
            r#"{"canary": "#.to_owned(),
            r#"{"canary": 1, "canary": 1}"#.to_owned(),
            embedded(r#"{"canary": *canary}"#),
            embedded(r#""canary", "canary": 1"#),
            embedded(r#""canary", "text": "canary""#),
        ] {
            let error = validate_document(document.as_bytes()).err();
            let error = error.expect("an invalid document");
            assert!(!format!("{error} {error:?}").contains("canary"));
        }
    }

    #[test]
    fn refusals_have_the_text_of_the_parser() {
        for error in [
            yaml::Error::Input,
            yaml::Error::Invalid,
            yaml::Error::Tokens,
            yaml::Error::Unsupported,
            yaml::Error::Depth,
            yaml::Error::Scalar,
            yaml::Error::Integer,
            yaml::Error::Key,
            yaml::Error::DuplicateKey,
            yaml::Error::NotFinite,
        ] {
            assert_eq!(refusal(error).to_string(), error.to_string());
        }
    }
}

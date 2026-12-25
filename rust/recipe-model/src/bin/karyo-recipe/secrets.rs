// SPDX-License-Identifier: GPL-3.0-or-later
//! Checks and exports the values that a recipe selects from a protected YAML file.
//!
//! The module `publish` derives the selection from a recipe and writes the values to files.
//!
//! For `check-secrets` and `export-secrets`, Builder sends the selection through the
//! socket pair: its length as four bytes in big-endian order, and a JSON array of
//! `{"field", "encoding", "chain"}`. The answer is `OK` with a line feed, once every
//! selected value is valid. An export continues with the length and the bytes of each
//! value, in the order of the selection.
//!
//! Failures and frames name no field, and nothing reports values that are not selected.
use std::borrow::Cow;
use std::ffi::OsStr;
use std::io::{Read, Write};
use std::num::ParseIntError;
use std::os::unix::net::UnixStream;

use karyo_distribution_recipe as yaml;
use serde::Deserialize;

use super::{lexical, Failure, ARGUMENTS, DEFECT};

const MAX_SELECTION: usize = 4 * 1024 * 1024;
const MAX_PAYLOAD: usize = 1024 * 1024;
const MAX_INVENTORY: usize = 65536;
const ACCEPTED: &[u8] = b"OK\n";

const UNDECLARED: &str = "A declared secret field is unavailable";
const TEXT: &str = "Text file input must resolve to a string";
const LIMIT: &str = "Provisioned file exceeds its limit";
const INVENTORY: &str = "Expected a bounded external launch inventory";

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Operation {
    Check,
    Export,
}

/// Reads the file once and answers only after it has checked the whole selection.
pub(super) fn run(
    operation: Operation,
    path: &OsStr,
    mut stream: UnixStream,
) -> Result<(), Failure> {
    let selection = receive(&mut stream)?;
    let secrets = Secrets::read(path, &selection)?;
    stream.write_all(ACCEPTED)?;
    if operation == Operation::Export {
        for entry in &selection {
            let payload = secrets.payload(entry)?;
            let length = u32::try_from(payload.len()).map_err(|_| Failure::new(DEFECT))?;
            stream.write_all(&length.to_be_bytes())?;
            stream.write_all(&payload)?;
        }
    }
    Ok(())
}

fn receive(stream: &mut UnixStream) -> Result<Vec<Entry>, Failure> {
    let mut length = [0; 4];
    stream.read_exact(&mut length)?;
    let length = u32::from_be_bytes(length) as usize;
    if length > MAX_SELECTION {
        return Err(Failure::new(ARGUMENTS));
    }
    let mut data = vec![0; length];
    stream.read_exact(&mut data)?;
    // An error of serde_json could quote the selection.
    let entries: Vec<Entry> = serde_json::from_slice(&data).map_err(|_| Failure::new(ARGUMENTS))?;
    let is_text_chain = |entry: &Entry| entry.chain && entry.encoding == Encoding::Text;
    if entries.iter().any(is_text_chain) {
        return Err(Failure::new(ARGUMENTS));
    }
    Ok(entries)
}

/// The content of a protected file. It lacks `Debug`, because it is confidential.
pub(super) struct Secrets(yaml::Value);

impl Secrets {
    /// Reads the file once and checks the whole selection.
    pub(super) fn read<'a>(
        path: &OsStr,
        selection: impl IntoIterator<Item = &'a Entry>,
    ) -> Result<Self, Failure> {
        let (value, _) = yaml::read_yaml(&lexical(path), true)?;
        let secrets = Self(value);
        // Many entries can select one large value, so no payload is kept for the export.
        for entry in selection {
            secrets.payload(entry)?;
        }
        Ok(secrets)
    }

    pub(super) fn payload(&self, entry: &Entry) -> Result<Cow<'_, [u8]>, Failure> {
        entry.payload(&self.0)
    }
}

/// One selected value.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Entry {
    /// A dotted path into the secrets.
    field: String,
    encoding: Encoding,
    /// Whether the value must be the launch inventory of a VPN chain.
    chain: bool,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Encoding {
    Text,
    Json,
}

impl Entry {
    /// Selects the content of a file from the encoding that the recipe names, if any.
    pub(super) fn file(field: &str, encoding: Option<&str>) -> Option<Self> {
        let encoding = match encoding {
            None | Some("text") => Encoding::Text,
            Some("json") => Encoding::Json,
            Some(_) => return None,
        };
        Some(Self {
            field: field.to_owned(),
            encoding,
            chain: false,
        })
    }

    /// Selects the launch inventory of a workspace with a VPN chain.
    pub(super) fn chain(user: &str, workspace: &str) -> Self {
        Self {
            field: format!("vpn_chains.{user}.{workspace}"),
            encoding: Encoding::Json,
            chain: true,
        }
    }

    /// Returns the exact bytes of the file that Builder provisions.
    fn payload<'a>(&self, secrets: &'a yaml::Value) -> Result<Cow<'a, [u8]>, Failure> {
        let value = self
            .field
            .split('.')
            .try_fold(secrets, member)
            .ok_or_else(|| Failure::new(UNDECLARED))?;
        let data = match (self.encoding, value) {
            (Encoding::Json, _) => Cow::Owned(encoded(value).map_err(|_| Failure::new(DEFECT))?),
            (Encoding::Text, yaml::Value::String(text)) => Cow::Borrowed(text.as_bytes()),
            (Encoding::Text, _) => return Err(Failure::new(TEXT)),
        };
        if data.len() > MAX_PAYLOAD {
            return Err(Failure::new(LIMIT));
        }
        if self.chain && (data.len() > MAX_INVENTORY || !is_inventory(value)) {
            return Err(Failure::new(INVENTORY));
        }
        Ok(data)
    }
}

fn member<'a>(value: &'a yaml::Value, name: &str) -> Option<&'a yaml::Value> {
    match value {
        yaml::Value::Mapping(fields) => fields.get(name),
        _ => None,
    }
}

/// Checks the outline of a launch inventory. The installed system checks the rest.
fn is_inventory(value: &yaml::Value) -> bool {
    let section = |name, fields: &[&str]| {
        member(value, name).is_some_and(|section| has_exactly(section, fields))
    };
    has_exactly(
        value,
        &[
            "schema",
            "links",
            "dns",
            "inner_sha256",
            "outer_sha256",
            "recovery",
        ],
    ) && matches!(member(value, "schema"),
        Some(yaml::Value::Integer(schema)) if schema.as_str() == "1")
        && section("links", &["physical", "carrier", "applications", "direct"])
        && section("dns", &["zone", "upstream", "records"])
}

/// Whether the value is a mapping with these fields and no others.
fn has_exactly(value: &yaml::Value, names: &[&str]) -> bool {
    // The keys of a mapping are unique.
    matches!(value, yaml::Value::Mapping(fields) if fields.entries().len() == names.len()
        && names.iter().all(|name| fields.get(name).is_some()))
}

/// Returns the bytes of Python's `json.dumps(value, sort_keys=True,
/// ensure_ascii=False, indent=2)` and a line feed.
fn encoded(value: &yaml::Value) -> serde_json::Result<Vec<u8>> {
    let mut output = Vec::new();
    write_json(&mut output, value, 0)?;
    output.push(b'\n');
    Ok(output)
}

/// Appends a value whose first line is already indented. The parser bounds the depth.
fn write_json(output: &mut Vec<u8>, value: &yaml::Value, depth: usize) -> serde_json::Result<()> {
    match value {
        yaml::Value::Null => output.extend_from_slice(b"null"),
        yaml::Value::Bool(value) => output.extend_from_slice(value.to_string().as_bytes()),
        yaml::Value::Integer(value) => output.extend_from_slice(value.as_str().as_bytes()),
        yaml::Value::Float(value) => output.extend_from_slice(float(*value)?.as_bytes()),
        // Both languages escape only quotes, backslashes and characters below U+0020.
        yaml::Value::String(text) => serde_json::to_writer(output, text)?,
        yaml::Value::Sequence(items) => {
            output.push(b'[');
            for (position, item) in items.iter().enumerate() {
                separate(output, position, depth + 1);
                write_json(output, item, depth + 1)?;
            }
            if !items.is_empty() {
                break_line(output, depth);
            }
            output.push(b']');
        }
        yaml::Value::Mapping(mapping) => {
            let mut entries: Vec<_> = mapping.entries().iter().collect();
            // The order of UTF-8 bytes is that of code points, by which Python sorts.
            entries.sort_unstable_by(|(one, _), (other, _)| one.cmp(other));
            output.push(b'{');
            for (position, (name, value)) in entries.iter().enumerate() {
                separate(output, position, depth + 1);
                serde_json::to_writer(&mut *output, name)?;
                output.extend_from_slice(b": ");
                write_json(output, value, depth + 1)?;
            }
            if !entries.is_empty() {
                break_line(output, depth);
            }
            output.push(b'}');
        }
    }
    Ok(())
}

fn separate(output: &mut Vec<u8>, position: usize, depth: usize) {
    if position > 0 {
        output.push(b',');
    }
    break_line(output, depth);
}

fn break_line(output: &mut Vec<u8>, depth: usize) {
    output.push(b'\n');
    output.resize(output.len() + 2 * depth, b' ');
}

/// Spells a finite float like Python's `repr`.
///
/// `serde_json` finds the same shortest digits, but switches to an exponent elsewhere
/// and writes it differently.
fn float(value: f64) -> serde_json::Result<String> {
    let text = serde_json::to_string(&value)?;
    let (sign, text) = match text.strip_prefix('-') {
        Some(text) => ("-", text),
        None => ("", text.as_str()),
    };
    let (mantissa, exponent) = text.split_once('e').unwrap_or((text, "0"));
    let exponent: i32 = exponent
        .parse()
        .map_err(<serde_json::Error as serde::ser::Error>::custom::<ParseIntError>)?;
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let all = [whole, fraction].concat();
    let significant = all.trim_start_matches('0');
    let digits = significant.trim_end_matches('0');
    if digits.is_empty() {
        return Ok(format!("{sign}0.0"));
    }
    // The value is 0.DIGITS * 10^point. The lengths are those of a short text.
    let point = whole.len() as i32 - (all.len() - significant.len()) as i32 + exponent;
    let count = digits.len() as i32;
    Ok(if !(-3..=16).contains(&point) {
        let (first, rest) = digits.split_at(1);
        let dot = if rest.is_empty() { "" } else { "." };
        format!("{sign}{first}{dot}{rest}e{:+03}", point - 1)
    } else if point <= 0 {
        format!("{sign}0.{}{digits}", "0".repeat(-point as usize))
    } else if point >= count {
        format!("{sign}{digits}{}.0", "0".repeat((point - count) as usize))
    } else {
        let (whole, fraction) = digits.split_at(point as usize);
        format!("{sign}{whole}.{fraction}")
    })
}

/// `tests/secrets.rs` runs the program with files and sockets.
#[cfg(test)]
mod tests {
    use super::*;

    fn json(document: &str) -> String {
        let value = yaml::load_yaml(document.as_bytes()).unwrap();
        String::from_utf8(encoded(&value).unwrap()).unwrap()
    }

    #[test]
    fn floats_have_the_spelling_of_python() {
        for (text, expected) in [
            ("0.0", "0.0"),
            ("-0.0", "-0.0"),
            ("0e5", "0.0"),
            ("1.0", "1.0"),
            ("0.1", "0.1"),
            ("-1.50", "-1.5"),
            ("100.0", "100.0"),
            ("1E5", "100000.0"),
            ("-2.50e10", "-25000000000.0"),
            ("123.456", "123.456"),
            ("0.001", "0.001"),
            ("0.0001", "0.0001"),
            ("0.00012345", "0.00012345"),
            ("0.00001", "1e-05"),
            ("0.000012345", "1.2345e-05"),
            ("1e-7", "1e-07"),
            ("1e15", "1000000000000000.0"),
            ("9999999999999998.0", "9999999999999998.0"),
            ("9007199254740993.0", "9007199254740992.0"),
            ("1e16", "1e+16"),
            ("12345678901234567890.0", "1.2345678901234567e+19"),
            ("1e22", "1e+22"),
            ("1e23", "1e+23"),
            ("1e100", "1e+100"),
            ("-1.5e300", "-1.5e+300"),
            ("5e-324", "5e-324"),
            ("2.2250738585072014e-308", "2.2250738585072014e-308"),
            ("1.7976931348623157e308", "1.7976931348623157e+308"),
            // Exactly between two shortest forms, of which Python takes the even one.
            ("1125899906842624.25", "1125899906842624.2"),
        ] {
            assert_eq!(json(text), format!("{expected}\n"), "{text}");
        }
    }

    #[test]
    fn integers_keep_every_digit() {
        let widest = format!("-{}", "9".repeat(yaml::MAX_INTEGER_DIGITS));
        for digits in ["0", "-1", "18446744073709551616", &widest] {
            assert_eq!(json(digits), format!("{digits}\n"));
        }
        assert_eq!(json("-0"), "0\n");
    }

    #[test]
    fn strings_have_the_escapes_of_python() {
        let document = r#""\"\\/\b\t\n\f\r\0\e\x1f\x7f\x85\u2028é\ud83d\udcdd""#;
        let expected = concat!(
            r#""\"\\/\b\t\n\f\r\u0000\u001b\u001f"#,
            "\u{7f}\u{85}\u{2028}é📝\"\n"
        );
        assert_eq!(json(document), expected);
    }

    #[test]
    fn collections_are_sorted_and_indented() {
        let document = r#"{"z": [], "é": {}, "a": [1, [true, null], {"c": "", "b": -0.5}],
            "\ufffd": 1, "\ud83d\udcdd": 2, "": 3, "B": 4,
            "$serde_json::private::RawValue": "["}"#;
        let expected = r#"{
  "": 3,
  "$serde_json::private::RawValue": "[",
  "B": 4,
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
        assert_eq!(json(document), expected);
        assert_eq!(json("[]"), "[]\n");
        assert_eq!(json("{}"), "{}\n");
        assert_eq!(json(""), "null\n");
    }
}

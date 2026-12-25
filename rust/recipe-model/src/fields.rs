// SPDX-License-Identifier: GPL-3.0-or-later
//! Checks of single fields, shared by all sections.
use std::collections::BTreeSet;
use std::ops::RangeInclusive;

use serde::de::DeserializeOwned;
use serde::Serialize;
use serde_json::{Map, Value};

use crate::error::Error;

pub(crate) type Fields = Map<String, Value>;

const LABEL: Error = Error::rule("Distribution labels require bounded printable text");

/// A bounded lowercase name of a user, workspace, account or module.
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord, Serialize)]
pub struct Identifier(String);

impl Identifier {
    pub(crate) fn new(text: Option<&str>) -> Result<Self, Error> {
        text.filter(|text| {
            shaped(text, 31, u8::is_ascii_lowercase, |byte| {
                lowercase_or_digit(byte) || b"_-".contains(byte)
            })
        })
        .map(|text| Self(text.to_owned()))
        .ok_or(Error::rule(
            "Distribution identifiers require bounded lowercase names",
        ))
    }

    pub(crate) fn parse(value: &Value) -> Result<Self, Error> {
        Self::new(value.as_str())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

/// Returns a mapping that has all required and no unknown fields.
pub(crate) fn mapping<'a>(
    value: &'a Value,
    required: &[&str],
    optional: &[&str],
) -> Result<&'a Fields, Error> {
    value
        .as_object()
        .filter(|fields| {
            required.iter().all(|name| fields.contains_key(*name))
                && fields
                    .keys()
                    .all(|name| required.iter().chain(optional).any(|known| known == name))
        })
        .ok_or(Error::rule(
            "Distribution mapping has missing or unsupported fields",
        ))
}

pub(crate) fn boolean(
    fields: &Fields,
    name: &str,
    default: bool,
    error: Error,
) -> Result<bool, Error> {
    fields
        .get(name)
        .map_or(Some(default), Value::as_bool)
        .ok_or(error)
}

/// Reads one word of an enumeration, or its default if the field is absent.
pub(crate) fn choice<T: Default + DeserializeOwned>(
    fields: &Fields,
    name: &str,
    error: Error,
) -> Result<T, Error> {
    match fields.get(name) {
        None => Ok(T::default()),
        // serde also reads {"word": null} as a word, and its errors quote the input.
        Some(value) if value.is_string() => {
            serde_json::from_value(value.clone()).map_err(|_| error)
        }
        Some(_) => Err(error),
    }
}

/// Checks each entry, and that no two entries are equal.
pub(crate) fn list<T: Ord>(
    value: &Value,
    sizes: RangeInclusive<usize>,
    check: fn(&Value) -> Result<T, Error>,
) -> Result<Vec<T>, Error> {
    let entries = value
        .as_array()
        .filter(|entries| sizes.contains(&entries.len()))
        .ok_or(Error::rule("Distribution list has an invalid size"))?;
    let result = entries.iter().map(check).collect::<Result<Vec<T>, _>>()?;
    if result.iter().collect::<BTreeSet<_>>().len() != result.len() {
        return Err(Error::rule("Distribution list contains duplicate entries"));
    }
    Ok(result)
}

pub(crate) fn optional_list<T: Ord>(
    fields: &Fields,
    name: &str,
    maximum: usize,
    check: fn(&Value) -> Result<T, Error>,
) -> Result<Vec<T>, Error> {
    fields
        .get(name)
        .map_or(Ok(Vec::new()), |value| list(value, 0..=maximum, check))
}

/// Returns printable text without surrounding whitespace.
pub(crate) fn label(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|text| {
            !text.trim().is_empty() && text.chars().count() <= 80 && !text.chars().any(unprintable)
        })
        .map(|text| text.trim().to_owned())
        .ok_or(LABEL)
}

/// Returns a label that also fits the desktop's own lists of names.
pub(crate) fn caption(value: &Value) -> Result<String, Error> {
    let text = label(value)?;
    if text.contains([':', ',']) {
        return Err(LABEL);
    }
    Ok(text)
}

pub(crate) fn relative(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|path| {
            path.chars().count() <= 512
                && !path.contains(['\\', ':'])
                && !path.chars().any(|character| character < ' ')
                && path.split('/').all(|part| !matches!(part, "" | "." | ".."))
        })
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Distribution path must be a bounded relative path",
        ))
}

/// Checks a package name with an optional architecture and exact version.
pub(crate) fn package(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|text| is_package(text))
        .map(str::to_owned)
        .ok_or(Error::rule("Distribution package selector is invalid"))
}

pub(crate) fn package_name(value: &Value) -> Result<String, Error> {
    let name = package(value)?;
    if name.contains([':', '=']) {
        return Err(Error::rule(
            "Repository scope must name packages without versions",
        ));
    }
    Ok(name)
}

/// Reads a SHA-256 digest in lowercase. Each caller has its own message.
pub(crate) fn sha256(value: &Value) -> Option<String> {
    fn digit(byte: &u8) -> bool {
        matches!(byte, b'0'..=b'9' | b'a'..=b'f')
    }
    value
        .as_str()
        .filter(|text| text.len() == 64 && shaped(text, 64, digit, digit))
        .map(str::to_owned)
}

fn is_package(text: &str) -> bool {
    fn version(byte: &u8) -> bool {
        byte.is_ascii_alphanumeric() || b".+:~_-".contains(byte)
    }
    let (text, exact) = split(text, '=');
    let (name, architecture) = split(text, ':');
    name.len() >= 2
        && shaped(name, usize::MAX, lowercase_or_digit, |byte| {
            lowercase_or_digit(byte) || b"+.-".contains(byte)
        })
        && architecture.is_none_or(|name| matches!(name, "amd64" | "i386"))
        && exact.is_none_or(|text| shaped(text, usize::MAX, version, version))
}

fn split(text: &str, separator: char) -> (&str, Option<&str>) {
    match text.split_once(separator) {
        Some((left, right)) => (left, Some(right)),
        None => (text, None),
    }
}

/// Whether text is not empty, has at most `maximum` bytes and only accepted ones.
pub(crate) fn shaped(
    text: &str,
    maximum: usize,
    first: fn(&u8) -> bool,
    all: fn(&u8) -> bool,
) -> bool {
    let bytes = text.as_bytes();
    bytes.len() <= maximum && bytes.first().is_some_and(first) && bytes.iter().all(all)
}

pub(crate) fn lowercase_or_digit(byte: &u8) -> bool {
    byte.is_ascii_lowercase() || byte.is_ascii_digit()
}

/// Python's `str.isspace`, which also includes four control characters.
pub(crate) fn is_space(character: char) -> bool {
    character.is_whitespace() || ('\x1c'..='\x1f').contains(&character)
}

/// Whether Unicode files the character under C* (control, format, private or
/// unassigned), Zl or Zp.
///
/// std has no function for general categories. Its debug escapes cover exactly
/// these, the spaces of Zs other than U+0020, and quotes and backslashes. A
/// leading character keeps combining marks unescaped. The differential tests
/// compare the result with Python's `unicodedata`.
fn unprintable(character: char) -> bool {
    let space = character.is_whitespace()
        && !character.is_control()
        && !matches!(character, '\u{2028}' | '\u{2029}');
    if space || matches!(character, '"' | '\'' | '\\') {
        return false;
    }
    let text = String::from_iter(['-', character]);
    let mut escaped = text.escape_debug();
    escaped.nth(1) == Some('\\')
}

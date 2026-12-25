// SPDX-License-Identifier: GPL-3.0-or-later
//! The `output` section. It names a signing key, but never holds one.
use serde::Serialize;
use serde_json::Value;

use crate::error::Error;
use crate::fields::{mapping, shaped, Fields};

#[derive(Serialize)]
pub struct Output {
    /// The complete public fingerprint. `None` if the recipe selects no key.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub signing_key: Option<String>,
}

impl Output {
    /// Reads the section from the top level of a recipe.
    pub(crate) fn parse(recipe: &Fields) -> Result<Self, Error> {
        let signing_key = match recipe.get("output") {
            Some(value) => mapping(value, &[], &["signing_key"])?.get("signing_key"),
            None => None,
        };
        Ok(Self {
            signing_key: signing_key.map(fingerprint).transpose()?,
        })
    }
}

/// Unlike a repository key, a signing key has exactly 40 digits.
fn fingerprint(value: &Value) -> Result<String, Error> {
    fn digit(byte: &u8) -> bool {
        matches!(byte, b'0'..=b'9' | b'A'..=b'F')
    }
    value
        .as_str()
        .filter(|text| text.len() == 40 && shaped(text, 40, digit, digit))
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Signing identity must be a complete public fingerprint",
        ))
}

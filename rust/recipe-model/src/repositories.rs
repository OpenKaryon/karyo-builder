// SPDX-License-Identifier: GPL-3.0-or-later
//! The `repositories` section: package sources, their keys and what they own.
use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::error::Error;
use crate::fields::{
    choice, is_space, list, lowercase_or_digit, mapping, package_name, sha256, shaped, Fields,
    Identifier,
};
use crate::url::Url;

const KEYRINGS: &str = "/usr/share/keyrings/";
/// Files of the base system, which no repository may replace.
const RESERVED_SOURCES: [&str; 3] = ["karyo-media.sources", "karyo.sources", "debian.sources"];
const RESERVED_KEYRINGS: [&str; 4] = [
    "karyo-archive.gpg",
    "karyo-archive-keyring.gpg",
    "karyo-archive-keyring.asc",
    "debian-archive-keyring.gpg",
];

#[derive(Serialize)]
pub struct Repository {
    pub id: Identifier,
    /// An HTTPS URL without trailing slashes.
    pub uri: String,
    pub suite: Identifier,
    pub components: Vec<Identifier>,
    /// The packages that only this repository provides.
    pub packages: Vec<String>,
    pub key: Key,
    pub runtime_source: RuntimeSource,
    /// `None` stands for the identifier with the suffix `.sources`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_file: Option<String>,
    /// `None` stands for a file named after the identifier. Its suffix depends on
    /// the encoding of the key.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub keyring: Option<String>,
}

/// Who maintains the source file on the installed system.
#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum RuntimeSource {
    #[default]
    Managed,
    Package,
}

#[derive(Serialize)]
pub struct Key {
    pub fingerprint: String,
    #[serde(flatten)]
    pub source: KeySource,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
}

/// Public key material, or where to fetch it. Only its beginning is checked.
#[derive(Serialize)]
#[serde(rename_all = "lowercase")]
pub enum KeySource {
    Url(String),
    Armored(String),
    Base64(String),
}

/// Reads the section from the top level of a recipe.
pub(crate) fn repositories(recipe: &Fields) -> Result<Vec<Repository>, Error> {
    let Some(value) = recipe.get("repositories") else {
        return Ok(Vec::new());
    };
    let entries = value
        .as_array()
        .filter(|entries| entries.len() <= 32)
        .ok_or(Error::rule("Too many distribution repositories"))?;
    let mut repositories: Vec<Repository> = Vec::new();
    let mut owned = BTreeSet::new();
    let mut sources = BTreeSet::from(RESERVED_SOURCES.map(str::to_owned));
    let mut keyrings = BTreeSet::from(RESERVED_KEYRINGS.map(|name| format!("{KEYRINGS}{name}")));
    for entry in entries {
        let fields = mapping(
            entry,
            &["id", "uri", "suite", "components", "packages", "key"],
            &["source_file", "keyring", "runtime_source"],
        )?;
        // Fields are checked in the order of Python, which decides the first error.
        let runtime_source = choice(
            fields,
            "runtime_source",
            Error::rule("Repository runtime source ownership is unsupported"),
        )?;
        let id = Identifier::parse(&fields["id"])?;
        let suite = Identifier::parse(&fields["suite"])?;
        let uri = endpoint(&fields["uri"])?.trim_end_matches('/').to_owned();
        if repositories.iter().any(|known| known.id == id) {
            return Err(Error::rule("Duplicate repository identifier"));
        }
        let components = list(&fields["components"], 1..=16, Identifier::parse)?;
        let packages = list(&fields["packages"], 1..=2048, package_name)?;
        for name in &packages {
            if !owned.insert(name.clone()) {
                return Err(Error::rule(
                    "A package requires one distribution repository owner",
                ));
            }
        }
        let key = Key::parse(&fields["key"])?;
        let source_file = fields.get("source_file").map(source_file).transpose()?;
        let keyring = fields.get("keyring").map(keyring).transpose()?;
        let source = source_file
            .clone()
            .unwrap_or_else(|| format!("{}.sources", id.as_str()));
        if !sources.insert(source) {
            return Err(Error::rule("Reserved or duplicate repository source_file"));
        }
        // The encoding of a remote key is unknown until it is fetched, so both
        // possible names are reserved.
        let possible = match &keyring {
            Some(path) => vec![path.clone()],
            None => [".gpg", ".asc"]
                .map(|suffix| format!("{KEYRINGS}{}{suffix}", id.as_str()))
                .to_vec(),
        };
        for path in possible {
            if !keyrings.insert(path) {
                return Err(Error::rule("Reserved or duplicate repository keyring"));
            }
        }
        repositories.push(Repository {
            id,
            uri,
            suite,
            components,
            packages,
            key,
            runtime_source,
            source_file,
            keyring,
        });
    }
    Ok(repositories)
}

impl Key {
    fn parse(value: &Value) -> Result<Self, Error> {
        let fields = mapping(
            value,
            &["fingerprint"],
            &["url", "armored", "base64", "sha256"],
        )?;
        let mut sources = ["url", "armored", "base64"]
            .into_iter()
            .filter_map(|name| Some((name, fields.get(name)?)));
        let (Some((name, source)), None) = (sources.next(), sources.next()) else {
            return Err(Error::rule("Choose one repository public-key source"));
        };
        Ok(Self {
            fingerprint: fingerprint(&fields["fingerprint"])?,
            source: match name {
                "url" => KeySource::Url(endpoint(source)?.to_owned()),
                "armored" => KeySource::Armored(armored(source)?),
                _ => KeySource::Base64(binary(source)?),
            },
            sha256: match fields.get("sha256") {
                Some(value) => {
                    Some(sha256(value).ok_or(Error::rule("Repository key hash is invalid"))?)
                }
                None => None,
            },
        })
    }
}

/// Returns an HTTPS URL as it was written.
fn endpoint(value: &Value) -> Result<&str, Error> {
    let text = value
        .as_str()
        .filter(|text| !text.contains(|character: char| is_space(character) || character < ' '))
        .ok_or(Error::rule("Repository endpoint must be text"))?;
    let url = Url::split(text)?;
    if url.scheme != "https" || !url.username.is_empty() || !url.plain {
        return Err(Error::rule(
            "Repository endpoint must use HTTPS without embedded credentials",
        ));
    }
    Ok(text)
}

fn fingerprint(value: &Value) -> Result<String, Error> {
    fn digit(byte: &u8) -> bool {
        matches!(byte, b'0'..=b'9' | b'A'..=b'F')
    }
    value
        .as_str()
        .filter(|text| matches!(text.len(), 40 | 64) && shaped(text, 64, digit, digit))
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Repository key requires its complete fingerprint",
        ))
}

fn key_text(value: &Value) -> Result<&str, Error> {
    value
        .as_str()
        .filter(|text| (1..=65536).contains(&text.chars().count()))
        .ok_or(Error::rule("Repository public key exceeds its limit"))
}

fn armored(value: &Value) -> Result<String, Error> {
    let text = key_text(value)?;
    if !text.starts_with("-----BEGIN PGP PUBLIC KEY BLOCK-----") {
        return Err(Error::rule(
            "Only public repository key material is allowed",
        ));
    }
    Ok(text.to_owned())
}

fn binary(value: &Value) -> Result<String, Error> {
    let text = key_text(value)?;
    let first =
        first_byte(text).ok_or(Error::rule("Repository binary key requires valid base64"))?;
    // The packet tag of OpenPGP, in its current or its old format.
    let tag = if first & 0x40 != 0 {
        first & 0x3f
    } else {
        (first >> 2) & 0x0f
    };
    if first & 0x80 == 0 || tag != 6 {
        return Err(Error::rule(
            "Repository binary key must start with public key material",
        ));
    }
    Ok(text.to_owned())
}

/// Returns the first byte of valid base64.
///
/// Like Python's strict mode, this requires padding and allows no other characters,
/// but ignores unused bits before the padding.
fn first_byte(text: &str) -> Option<u8> {
    let data = text
        .strip_suffix("==")
        .or_else(|| text.strip_suffix('='))
        .unwrap_or(text);
    if text.len() % 4 != 0 || !data.bytes().all(|byte| sextet(byte).is_some()) {
        return None;
    }
    let mut sextets = data.bytes().filter_map(sextet);
    Some((sextets.next()? << 2) | (sextets.next()? >> 4))
}

fn sextet(byte: u8) -> Option<u8> {
    match byte {
        b'A'..=b'Z' => Some(byte - b'A'),
        b'a'..=b'z' => Some(byte - b'a' + 26),
        b'0'..=b'9' => Some(byte - b'0' + 52),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

fn source_file(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| name.strip_suffix(".sources").is_some_and(is_file_stem))
        .map(str::to_owned)
        .ok_or(Error::rule("Repository source filename is invalid"))
}

fn keyring(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|path| {
            path.strip_prefix(KEYRINGS)
                .and_then(|name| {
                    name.strip_suffix(".gpg")
                        .or_else(|| name.strip_suffix(".asc"))
                })
                .is_some_and(is_file_stem)
        })
        .map(str::to_owned)
        .ok_or(Error::rule("Repository keyring path is invalid"))
}

fn is_file_stem(text: &str) -> bool {
    shaped(text, usize::MAX, lowercase_or_digit, |byte| {
        lowercase_or_digit(byte) || b"_.-".contains(byte)
    })
}

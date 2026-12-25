// SPDX-License-Identifier: GPL-3.0-or-later
//! The versioned JSON contract with `karyo_builder/source_view_filter.py`.
use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};

use crate::digest::Identity;
use crate::error::Error;

const SCHEMA: u32 = 1;

/// The reviewed policy. Python has already validated its paths.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    schema: u32,
    exclude_directories: Vec<String>,
    external_symlinks: BTreeMap<String, String>,
}

impl Request {
    pub fn parse(data: &[u8]) -> Result<Self, Error> {
        let request: Self = serde_json::from_slice(data)
            .map_err(|error| Error::Interface(format!("Invalid filter request: {error}")))?;
        if request.schema != SCHEMA {
            return Err(Error::Interface(format!(
                "Only filter request schema {SCHEMA} is supported"
            )));
        }
        Ok(request)
    }

    /// Finds the excluded directory that is or contains a path.
    pub fn excluding(&self, path: &str) -> Option<&str> {
        self.exclude_directories
            .iter()
            .map(String::as_str)
            .find(|directory| {
                path.strip_prefix(directory)
                    .is_some_and(|rest| rest.is_empty() || rest.starts_with('/'))
            })
    }

    /// Whether the snapshot declares exactly this link as external.
    pub fn is_external(&self, link: &str, target: &str) -> bool {
        self.external_symlinks
            .get(link)
            .is_some_and(|declared| declared == target)
    }
}

/// One retained member, with the fields of its manifest row.
#[derive(Debug, Serialize)]
pub struct Retained {
    pub path: String,
    pub mode: u64,
    #[serde(flatten)]
    pub content: Content,
}

#[derive(Debug, Serialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum Content {
    File(Identity),
    Directory,
    Symlink { target: String },
}

/// Everything that Python needs in order to accept and publish a view.
#[derive(Debug, Serialize)]
pub struct Report {
    schema: u32,
    version: &'static str,
    /// The compressed archive as it was read.
    pub input: Identity,
    /// The uncompressed archive as it was written.
    pub output: Identity,
    pub matched_directories: BTreeSet<String>,
    pub excluded_members: u64,
    pub retained_members: Vec<Retained>,
}

impl Report {
    pub fn new(
        input: Identity,
        output: Identity,
        matched_directories: BTreeSet<String>,
        excluded_members: u64,
        retained_members: Vec<Retained>,
    ) -> Self {
        Self {
            schema: SCHEMA,
            version: env!("CARGO_PKG_VERSION"),
            input,
            output,
            matched_directories,
            excluded_members,
            retained_members,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn exclusions_match_whole_components() {
        let data = json!({"schema": 1, "exclude_directories": ["other", "a/b"],
                          "external_symlinks": {}});
        let request = Request::parse(data.to_string().as_bytes()).unwrap();
        for path in ["a/b", "a/b/c"] {
            assert_eq!(request.excluding(path), Some("a/b"));
        }
        for path in ["a", "a/bc", "x/a/b", "a/b.c"] {
            assert_eq!(request.excluding(path), None);
        }
    }

    #[test]
    fn other_requests_are_interface_errors() {
        for data in [
            json!({"schema": 2, "exclude_directories": [], "external_symlinks": {}}),
            json!({"schema": 1, "exclude_directories": []}),
            json!({"schema": 1, "exclude_directories": [], "external_symlinks": {"a": 1}}),
            json!({"schema": 1, "exclude_directories": [], "external_symlinks": {}, "new": 1}),
        ] {
            let error = Request::parse(data.to_string().as_bytes()).unwrap_err();
            assert!(matches!(error, Error::Interface(_)), "{data}");
        }
    }

    #[test]
    fn retained_members_use_manifest_fields() {
        let identity = Identity {
            bytes: 5,
            sha256: "digest".to_owned(),
        };
        let target = "target".to_owned();
        for (content, expected) in [
            (
                Content::File(identity),
                json!({"path": "a", "mode": 420, "kind": "file", "bytes": 5, "sha256": "digest"}),
            ),
            (
                Content::Directory,
                json!({"path": "a", "mode": 420, "kind": "directory"}),
            ),
            (
                Content::Symlink { target },
                json!({"path": "a", "mode": 420, "kind": "symlink", "target": "target"}),
            ),
        ] {
            let member = Retained {
                path: "a".to_owned(),
                mode: 0o644,
                content,
            };
            assert_eq!(serde_json::to_value(member).unwrap(), expected);
        }
    }
}

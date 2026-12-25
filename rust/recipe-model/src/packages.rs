// SPDX-License-Identifier: GPL-3.0-or-later
//! The `packages` section, and the versions selected by all sections.
use std::collections::BTreeMap;

use serde::Serialize;
use serde_json::Value;

use crate::error::Error;
use crate::fields::{mapping, optional_list, package, relative, sha256, Fields, Identifier};

const SNAPSHOT: Error =
    Error::rule("Package snapshots require distinct directories and exact manifest hashes");

#[derive(Serialize)]
pub struct Packages {
    pub install: Vec<String>,
    /// The directory of local packages, relative to the recipe.
    pub directory: String,
    pub require_local: Vec<String>,
    pub snapshots: Vec<Snapshot>,
}

#[derive(Serialize)]
pub struct Snapshot {
    pub directory: Identifier,
    pub manifest_sha256: String,
}

impl Packages {
    /// Reads the section from the top level of a recipe.
    pub(crate) fn parse(recipe: &Fields) -> Result<Self, Error> {
        let absent = Fields::new();
        let fields = match recipe.get("packages") {
            Some(value) => mapping(
                value,
                &[],
                &["install", "directory", "require_local", "snapshots"],
            )?,
            None => &absent,
        };
        Ok(Self {
            install: optional_list(fields, "install", 2048, package)?,
            directory: fields
                .get("directory")
                .map_or(Ok("packages".to_owned()), relative)?,
            require_local: optional_list(fields, "require_local", 2048, package)?,
            snapshots: fields.get("snapshots").map_or(Ok(Vec::new()), snapshots)?,
        })
    }
}

fn snapshots(value: &Value) -> Result<Vec<Snapshot>, Error> {
    let entries = value
        .as_array()
        .filter(|entries| entries.len() <= 8)
        .ok_or(Error::rule("Package snapshot list exceeds its limit"))?;
    let mut snapshots: Vec<Snapshot> = Vec::new();
    for entry in entries {
        let fields = mapping(entry, &["directory", "manifest_sha256"], &[])?;
        let directory = Identifier::parse(&fields["directory"])?;
        if snapshots.iter().any(|known| known.directory == directory) {
            return Err(SNAPSHOT);
        }
        snapshots.push(Snapshot {
            directory,
            manifest_sha256: sha256(&fields["manifest_sha256"]).ok_or(SNAPSHOT)?,
        });
    }
    Ok(snapshots)
}

/// Yields the package selectors of `extensions`, a section that is still unchecked.
///
/// Entries that Python would reject for their fields or selector are skipped.
pub(crate) fn extension_selectors(recipe: &Fields) -> impl Iterator<Item = &str> {
    let entries = recipe.get("extensions").and_then(Value::as_array);
    entries.into_iter().flatten().filter_map(|entry| {
        let required = ["user", "workspace", "package", "handler", "input"];
        let selector = &mapping(entry, &required, &[]).ok()?["package"];
        package(selector).ok()?;
        selector.as_str()
    })
}

/// Requires one version of each package. All workspaces share a package database,
/// and the architectures of a package can only coexist at the same version.
pub(crate) fn check_versions<'a>(
    selectors: impl IntoIterator<Item = &'a str>,
) -> Result<(), Error> {
    let mut versions = BTreeMap::new();
    for selector in selectors {
        let Some((package, version)) = selector.split_once('=') else {
            continue;
        };
        let name = package.split_once(':').map_or(package, |(name, _)| name);
        if *versions.entry(name).or_insert(version) != version {
            return Err(Error::rule(
                "Workspaces share one package database and cannot select conflicting versions",
            ));
        }
    }
    Ok(())
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Typed model of the distribution recipe, schema 1.
//!
//! This is a partial port of `karyo_builder/distribution_recipe.py`, which remains
//! the only complete validation. See `docs/RECIPE_MODEL.md`.
//!
//! The input is plain data, so any parser can provide it. The types with recipe
//! data deliberately lack `Debug`, because a recipe may be confidential.
mod error;
mod fields;
mod files;
mod packages;
mod repositories;
mod system;
mod url;
mod users;

use serde::Serialize;
use serde_json::Value;

pub use error::Error;
pub use fields::Identifier;
pub use files::{Encoding as FileEncoding, ProvisionedFile, Source as FileSource};
pub use packages::{Packages, Snapshot};
pub use repositories::{Key, KeySource, Repository, RuntimeSource};
pub use system::{Base, System};
pub use users::{
    Account, Catalog, HomeEncryption, OnLeave, OuterLoss, Password, User, VpnChain, Workspace,
};

/// The sections that [`validate_partial`] accepts without a check.
///
/// Only the package selectors of well-formed `extensions` are compared with the
/// versions that other sections select.
pub const UNCHECKED: [&str; 2] = ["extensions", "output"];

/// The checked part of a recipe, with defaults filled in.
///
/// It proves nothing about the rest of the document and holds none of it. Do not
/// build from it before [`UNCHECKED`] is empty.
#[derive(Serialize)]
pub struct PartialDistribution {
    pub confidential: bool,
    pub system: System,
    pub packages: Packages,
    pub repositories: Vec<Repository>,
    pub users: Vec<User>,
    pub files: Vec<ProvisionedFile>,
}

/// Checks a recipe, except for the sections in [`UNCHECKED`].
///
/// The first broken rule is reported, in the order of the Python validation.
pub fn validate_partial(input: &Value) -> Result<PartialDistribution, Error> {
    let fields = fields::mapping(
        input,
        &["schema", "system", "users"],
        &[
            "confidential",
            "packages",
            "repositories",
            "files",
            "extensions",
            "output",
        ],
    )?;
    if fields["schema"].as_u64() != Some(1) {
        return Err(Error::rule("Only distribution schema 1 is supported"));
    }
    let confidential = fields::boolean(
        fields,
        "confidential",
        true,
        Error::rule("Confidential output classification must be explicit boolean data"),
    )?;
    let system = System::parse(&fields["system"])?;
    let packages = Packages::parse(fields)?;
    let repositories = repositories::repositories(fields)?;
    let users = users::users(&fields["users"], confidential)?;
    let files = files::files(fields, &users, confidential)?;
    let applications = users
        .iter()
        .flat_map(|user| &user.workspaces)
        .flat_map(|workspace| &workspace.applications);
    let selectors = packages
        .install
        .iter()
        .chain(&packages.require_local)
        .chain(applications)
        .map(String::as_str)
        .chain(packages::extension_selectors(fields));
    packages::check_versions(selectors)?;
    Ok(PartialDistribution {
        confidential,
        system,
        packages,
        repositories,
        users,
        files,
    })
}

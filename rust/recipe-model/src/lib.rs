// SPDX-License-Identifier: GPL-3.0-or-later
//! Typed model of the distribution recipe, schema 1.
//!
//! This is a port of `karyo_builder/distribution_recipe.py`. The program
//! `karyo-recipe` makes it available to Builder. See `docs/RECIPE_MODEL.md`.
//!
//! [`validate_document`] takes the bytes of a recipe and opens no file.
//! [`validate_partial`] checks data that a parser has already built, and keeps its
//! numbers only as `serde_json` holds them. The functions `render_*` write a checked
//! recipe in the order of its document. The types with recipe data deliberately lack
//! `Debug`, because a recipe may be confidential.
mod error;
mod extensions;
mod fields;
mod files;
mod output;
mod packages;
mod render;
mod repositories;
mod system;
mod url;
mod users;

use serde::Serialize;
use serde_json::Value;

pub use error::Error;
pub use extensions::Extension;
pub use fields::Identifier;
pub use files::{validate_document, ExactJson};
pub use files::{Encoding as FileEncoding, ProvisionedFile, Source as FileSource};
pub use output::Output;
pub use packages::{Packages, Snapshot};
pub use render::{escape as escape_json, render_normalized, render_plan, render_summary};
pub use repositories::{Key, KeySource, Repository, RuntimeSource};
pub use system::{Base, System};
pub use users::{
    Account, Catalog, HomeEncryption, OnLeave, OuterLoss, Password, User, VpnChain, Workspace,
};

/// The sections that [`validate_partial`] accepts without a check: none.
pub const UNCHECKED: [&str; 0] = [];

/// A checked recipe, with defaults filled in.
///
/// The name dates from the time when some sections were unchecked. All of them are
/// checked now, see [`UNCHECKED`]. The serialized form is a valid recipe again.
#[derive(Serialize)]
pub struct PartialDistribution {
    /// Always 1, the only supported schema.
    pub schema: u8,
    pub confidential: bool,
    pub system: System,
    pub packages: Packages,
    pub repositories: Vec<Repository>,
    pub users: Vec<User>,
    pub files: Vec<ProvisionedFile>,
    pub extensions: Vec<Extension>,
    pub output: Output,
}

/// Checks a recipe that a parser has already turned into data.
///
/// The first broken rule is reported, in the order of the Python validation. Use
/// [`validate_document`] for the text of a recipe: `Value` cannot hold every number
/// that `files` may embed.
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
    let extensions = extensions::extensions(fields, &users, &files)?;
    let output = Output::parse(fields)?;
    let applications = users
        .iter()
        .flat_map(|user| &user.workspaces)
        .flat_map(|workspace| &workspace.applications);
    let selectors = packages
        .install
        .iter()
        .chain(&packages.require_local)
        .chain(extensions.iter().map(|extension| &extension.package))
        .chain(applications)
        .map(String::as_str);
    packages::check_versions(selectors)?;
    Ok(PartialDistribution {
        schema: 1,
        confidential,
        system,
        packages,
        repositories,
        users,
        files,
        extensions,
        output,
    })
}

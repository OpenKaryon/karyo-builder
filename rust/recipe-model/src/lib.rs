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
mod system;
mod users;

use serde::Serialize;
use serde_json::Value;

pub use error::Error;
pub use fields::Identifier;
pub use system::{Base, System};
pub use users::{
    Account, Catalog, HomeEncryption, OnLeave, OuterLoss, Password, User, VpnChain, Workspace,
};

/// Everything that [`validate_partial`] accepts without a check.
///
/// An entry is a field, except for the last one: a rule about the package
/// selectors of all sections.
pub const UNCHECKED: [&str; 7] = [
    "system.base.repository",
    "packages",
    "repositories",
    "files",
    "extensions",
    "output",
    "package version conflicts",
];

/// The checked part of a recipe, with defaults filled in.
///
/// It proves nothing about the rest of the document and holds none of it. Do not
/// build from it before [`UNCHECKED`] is empty.
#[derive(Serialize)]
pub struct PartialDistribution {
    pub confidential: bool,
    pub system: System,
    pub users: Vec<User>,
}

/// Checks the top level, `system` and `users` of a recipe, but nothing in
/// [`UNCHECKED`].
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
    Ok(PartialDistribution {
        confidential,
        system: System::parse(&fields["system"])?,
        users: users::users(&fields["users"], confidential)?,
    })
}

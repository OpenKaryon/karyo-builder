// SPDX-License-Identifier: GPL-3.0-or-later
//! The `extensions` section: packaged handlers that configure workspaces.
//!
//! A handler is only a name here. Nothing looks it up or runs it.
use serde::Serialize;
use serde_json::Value;

use crate::fields::{mapping, package, relative, shaped, Fields, Identifier};
use crate::{Error, ProvisionedFile, User};

#[derive(Serialize)]
pub struct Extension {
    pub user: Identifier,
    pub workspace: Identifier,
    /// The selector of the package that contains the handler.
    pub package: String,
    /// A dotted identifier, never a command or path.
    pub handler: String,
    /// The target of a file that the recipe provisions in the same workspace.
    pub input: String,
}

/// Checks the extensions of a recipe against its checked users and files.
pub(crate) fn extensions(
    recipe: &Fields,
    users: &[User],
    files: &[ProvisionedFile],
) -> Result<Vec<Extension>, Error> {
    let Some(value) = recipe.get("extensions") else {
        return Ok(Vec::new());
    };
    let entries = value
        .as_array()
        .filter(|entries| entries.len() <= 128)
        .ok_or(Error::rule("Invalid extension list"))?;
    let mut extensions: Vec<Extension> = Vec::with_capacity(entries.len());
    for entry in entries {
        let extension = Extension::parse(entry, users, files)?;
        if extensions.iter().any(|known| {
            known.user == extension.user
                && known.workspace == extension.workspace
                && known.handler == extension.handler
        }) {
            return Err(Error::rule("Duplicate workspace handler"));
        }
        extensions.push(extension);
    }
    Ok(extensions)
}

impl Extension {
    fn parse(value: &Value, users: &[User], files: &[ProvisionedFile]) -> Result<Self, Error> {
        let fields = mapping(
            value,
            &["user", "workspace", "package", "handler", "input"],
            &[],
        )?;
        let user = Identifier::parse(&fields["user"])?;
        let workspace = Identifier::parse(&fields["workspace"])?;
        let declared = users
            .iter()
            .filter(|known| known.id == user)
            .flat_map(|known| &known.workspaces)
            .any(|known| known.id == workspace);
        if !declared {
            return Err(Error::rule("Extension requires a declared workspace"));
        }
        let package = package(&fields["package"])?;
        let input = relative(&fields["input"])?;
        let handler = handler(&fields["handler"])?;
        let provisioned = files
            .iter()
            .any(|file| file.user == user && file.workspace == workspace && file.target == input);
        if !provisioned {
            return Err(Error::rule(
                "Extension input must be an explicitly provisioned file",
            ));
        }
        Ok(Self {
            user,
            workspace,
            package,
            handler,
            input,
        })
    }
}

fn handler(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| is_handler(name))
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Extension must name a packaged handler, not a command",
        ))
}

/// Whether the name has three to six parts. Like Python, this sets no length limit.
fn is_handler(name: &str) -> bool {
    (3..=6).contains(&name.split('.').count())
        && name.split('.').all(|part| {
            shaped(part, usize::MAX, u8::is_ascii_alphabetic, |byte| {
                byte.is_ascii_alphanumeric() || *byte == b'_'
            })
        })
}

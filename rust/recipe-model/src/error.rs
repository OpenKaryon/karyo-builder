// SPDX-License-Identifier: GPL-3.0-or-later
//! Diagnostics that cannot hold input.
use std::fmt;

/// An account name, by its position in the document.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum AccountField {
    User(usize),
    Workspace(usize, usize),
}

/// A broken rule, with the message of the Python validation.
///
/// Recipes may contain private data. This type has room only for fixed text and
/// positions, so neither `Display` nor `Debug` can reveal a value or an unknown key.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Error(Kind);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Rule(&'static str),
    Account(AccountField, &'static str),
    /// Positions of a file and of the earlier one that it conflicts with. `None`
    /// stands for the desktop list, which Builder writes itself.
    Destinations(usize, Option<usize>),
}

impl Error {
    pub(crate) const fn rule(rule: &'static str) -> Self {
        Self(Kind::Rule(rule))
    }

    pub(crate) const fn account(field: AccountField, rule: &'static str) -> Self {
        Self(Kind::Account(field, rule))
    }

    pub(crate) const fn destinations(file: usize, earlier: Option<usize>) -> Self {
        Self(Kind::Destinations(file, earlier))
    }
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.0 {
            Kind::Rule(rule) => formatter.write_str(rule),
            Kind::Account(AccountField::User(user), rule) => {
                write!(formatter, "users[{user}].account.name {rule}")
            }
            Kind::Account(AccountField::Workspace(user, workspace), rule) => {
                write!(
                    formatter,
                    "users[{user}].workspaces[{workspace}].account {rule}"
                )
            }
            Kind::Destinations(file, earlier) => {
                write!(
                    formatter,
                    "Conflicting file destinations: files[{file}].target and "
                )?;
                match earlier {
                    Some(earlier) => write!(formatter, "files[{earlier}].target"),
                    None => formatter.write_str("workspace.desktops"),
                }
            }
        }
    }
}

impl std::error::Error for Error {}

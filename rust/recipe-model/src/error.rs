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
pub struct Error {
    field: Option<AccountField>,
    rule: &'static str,
}

impl Error {
    pub(crate) const fn rule(rule: &'static str) -> Self {
        Self { field: None, rule }
    }

    pub(crate) const fn account(field: AccountField, rule: &'static str) -> Self {
        Self {
            field: Some(field),
            rule,
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.field {
            None => {}
            Some(AccountField::User(user)) => write!(formatter, "users[{user}].account.name ")?,
            Some(AccountField::Workspace(user, workspace)) => {
                write!(formatter, "users[{user}].workspaces[{workspace}].account ")?;
            }
        }
        formatter.write_str(self.rule)
    }
}

impl std::error::Error for Error {}

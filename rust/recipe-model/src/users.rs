// SPDX-License-Identifier: GPL-3.0-or-later
//! The `users` section: people, their workspaces and the accounts of both.
use std::collections::BTreeSet;

use serde::{Deserialize, Serialize, Serializer};
use serde_json::{json, Value};

use crate::error::{AccountField, Error};
use crate::fields::{
    boolean, caption, choice, list, lowercase_or_digit, mapping, optional_list, package, shaped,
    Fields, Identifier,
};

/// Static base-passwd accounts of Debian 13, as in `distribution_recipe.py`.
const BASE_ACCOUNTS: [&str; 18] = [
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news", "uucp", "proxy",
    "www-data", "backup", "list", "irc", "_apt", "nobody",
];

const PROTECTION: Error = Error::rule("Unsupported workspace protection or storage policy");

#[derive(Serialize)]
pub struct User {
    pub id: Identifier,
    pub label: String,
    pub account: Account,
    pub workspaces: Vec<Workspace>,
}

pub enum Account {
    /// The person who installs the system chooses the name.
    Installer,
    Named {
        name: Identifier,
        administrator: bool,
    },
}

impl Serialize for Account {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Installer => json!({"installer": true}),
            Self::Named {
                name,
                administrator,
            } => json!({"name": name, "administrator": administrator}),
        }
        .serialize(serializer)
    }
}

#[derive(Serialize)]
pub struct Workspace {
    pub id: Identifier,
    pub title: String,
    /// `None` for the main workspace, which uses the account of its user.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub account: Option<Identifier>,
    pub password: Password,
    pub home_encryption: HomeEncryption,
    pub on_leave: OnLeave,
    pub workstation: bool,
    pub applications: Vec<String>,
    pub catalog: Catalog,
    pub desktops: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub vpn_chain: Option<VpnChain>,
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum Password {
    #[default]
    None,
    Home,
    Separate,
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum HomeEncryption {
    #[default]
    None,
    Fscrypt,
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum OnLeave {
    #[default]
    Keep,
    Close,
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum Catalog {
    #[default]
    Inherit,
    Selected,
}

#[derive(Serialize)]
pub struct VpnChain {
    pub outer: String,
    pub inner: String,
    pub exit_group: String,
    pub outer_loss: OuterLoss,
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum OuterLoss {
    #[default]
    Block,
    DirectInnerOnly,
}

pub(crate) fn users(value: &Value, confidential: bool) -> Result<Vec<User>, Error> {
    let entries = value
        .as_array()
        .filter(|entries| (1..=16).contains(&entries.len()))
        .ok_or(Error::rule("Distribution requires a bounded user list"))?;
    let mut users: Vec<User> = Vec::new();
    let mut accounts = BTreeSet::new();
    for (position, entry) in entries.iter().enumerate() {
        let fields = mapping(entry, &["id", "account", "workspaces"], &["label"])?;
        let id = Identifier::parse(&fields["id"])?;
        let label = match fields.get("label") {
            Some(value) => caption(value)?,
            None => id.as_str().to_owned(),
        };
        if users.iter().any(|user| user.id == id) {
            return Err(Error::rule("Duplicate distribution user identifier"));
        }
        let account = Account::parse(&fields["account"], position)?;
        if let Account::Named { name, .. } = &account {
            claim(&mut accounts, name)?;
        }
        let workspaces = workspaces(
            &fields["workspaces"],
            position,
            &id,
            confidential,
            &mut accounts,
        )?;
        users.push(User {
            id,
            label,
            account,
            workspaces,
        });
    }
    let installers = users
        .iter()
        .filter(|user| matches!(user.account, Account::Installer));
    if installers.count() != 1 {
        return Err(Error::rule(
            "Exactly one person must bind to the installer account",
        ));
    }
    if users
        .iter()
        .map(|user| user.workspaces.len())
        .sum::<usize>()
        > 32
    {
        return Err(Error::rule(
            "Distribution supports at most 32 workspace menu roles",
        ));
    }
    Ok(users)
}

impl Account {
    fn parse(value: &Value, position: usize) -> Result<Self, Error> {
        let fields = mapping(value, &[], &["installer", "name", "administrator"])?;
        if fields.get("installer") == Some(&Value::Bool(true)) {
            if fields.len() != 1 {
                return Err(Error::rule("Installer account has unsupported overrides"));
            }
            return Ok(Self::Installer);
        }
        let name = fields
            .get("name")
            .filter(|_| !fields.contains_key("installer"))
            .ok_or(Error::rule(
                "Additional user requires an explicit new account name",
            ))?;
        Ok(Self::Named {
            name: account_name(name.as_str(), AccountField::User(position))?,
            administrator: boolean(
                fields,
                "administrator",
                false,
                Error::rule("Invalid independent user role"),
            )?,
        })
    }
}

fn workspaces(
    value: &Value,
    position: usize,
    user: &Identifier,
    confidential: bool,
    accounts: &mut BTreeSet<Identifier>,
) -> Result<Vec<Workspace>, Error> {
    let entries = value
        .as_array()
        .filter(|entries| (1..=32).contains(&entries.len()))
        .ok_or(Error::rule("Invalid workspace list"))?;
    let mut workspaces: Vec<Workspace> = Vec::new();
    for (index, entry) in entries.iter().enumerate() {
        let fields = mapping(
            entry,
            &["id", "title"],
            &[
                "account",
                "password",
                "home_encryption",
                "on_leave",
                "workstation",
                "applications",
                "desktops",
                "catalog",
                "vpn_chain",
            ],
        )?;
        let main = index == 0;
        let vpn_chain = fields.get("vpn_chain").map(VpnChain::parse).transpose()?;
        if vpn_chain.is_some() && main {
            return Err(Error::rule("A protected chain requires a child workspace"));
        }
        if vpn_chain.is_some() && !confidential {
            return Err(Error::rule(
                "A protected workspace requires external launch inputs",
            ));
        }
        let id = Identifier::parse(&fields["id"])?;
        let title = caption(&fields["title"])?;
        if workspaces.iter().any(|workspace| workspace.id == id) {
            return Err(Error::rule("Duplicate workspace identifier"));
        }
        let password: Password = choice(fields, "password", PROTECTION)?;
        let home_encryption: HomeEncryption = choice(fields, "home_encryption", PROTECTION)?;
        let on_leave: OnLeave = choice(fields, "on_leave", PROTECTION)?;
        let workstation = boolean(fields, "workstation", false, PROTECTION)?;
        if home_encryption == HomeEncryption::Fscrypt && password != Password::Separate {
            return Err(PROTECTION);
        }
        let account = if main {
            if fields.contains_key("account")
                || password != Password::None
                || home_encryption != HomeEncryption::None
                || on_leave != OnLeave::Keep
                || workstation
            {
                return Err(Error::rule(
                    "Main workspace uses its login account and login-manager lifecycle",
                ));
            }
            None
        } else {
            let name = child_account(fields, user, &id, AccountField::Workspace(position, index))?;
            claim(accounts, &name)?;
            Some(name)
        };
        if workstation && workspaces.iter().any(|workspace| workspace.workstation) {
            return Err(Error::rule(
                "One native workstation role is supported per user family",
            ));
        }
        workspaces.push(Workspace {
            id,
            title,
            account,
            password,
            home_encryption,
            on_leave,
            workstation,
            applications: optional_list(fields, "applications", 2048, package)?,
            catalog: choice(
                fields,
                "catalog",
                Error::rule(
                    "Workspace catalog must inherit or select explicit application packages",
                ),
            )?,
            desktops: match fields.get("desktops") {
                Some(value) => list(value, 1..=32, caption)?,
                None => vec!["Desktop 1".to_owned()],
            },
            vpn_chain,
        });
    }
    Ok(workspaces)
}

/// Returns the explicit account, or one derived from both identifiers.
fn child_account(
    fields: &Fields,
    user: &Identifier,
    workspace: &Identifier,
    field: AccountField,
) -> Result<Identifier, Error> {
    if let Some(value) = fields.get("account") {
        return account_name(value.as_str(), field);
    }
    let mut name = format!("{}-{}", user.as_str(), workspace.as_str());
    name.truncate(31);
    account_name(Some(&name), field)
}

fn account_name(text: Option<&str>, field: AccountField) -> Result<Identifier, Error> {
    let name = Identifier::new(text)?;
    if name.as_str() == "user" {
        return Err(Error::account(field, "requires an ordinary account name"));
    }
    if BASE_ACCOUNTS.contains(&name.as_str()) {
        return Err(Error::account(
            field,
            "collides with a system account of the trixie target",
        ));
    }
    Ok(name)
}

fn claim(accounts: &mut BTreeSet<Identifier>, name: &Identifier) -> Result<(), Error> {
    if accounts.insert(name.clone()) {
        Ok(())
    } else {
        Err(Error::rule("Duplicate account destination"))
    }
}

impl VpnChain {
    fn parse(value: &Value) -> Result<Self, Error> {
        let fields = mapping(value, &["outer", "inner", "exit_group"], &["outer_loss"])?;
        let outer = service(&fields["outer"])?;
        let inner = service(&fields["inner"])?;
        if outer == inner {
            return Err(Error::rule("VPN chain services must be distinct"));
        }
        let exit_group = fields["exit_group"]
            .as_str()
            .filter(|text| {
                shaped(text, 128, u8::is_ascii_alphanumeric, |byte| {
                    byte.is_ascii_alphanumeric() || b"._:-".contains(byte)
                })
            })
            .map(str::to_owned)
            .ok_or(Error::rule("Invalid routing group identifier"))?;
        Ok(Self {
            outer,
            inner,
            exit_group,
            outer_loss: choice(fields, "outer_loss", Error::rule("Invalid VPN loss policy"))?,
        })
    }
}

fn service(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| is_service(name))
        .map(str::to_owned)
        .ok_or(Error::rule("Invalid installed VPN service identifier"))
}

fn is_service(name: &str) -> bool {
    let parts: Vec<&str> = name.split('.').collect();
    name.len() <= 160
        && (3..=8).contains(&parts.len())
        && shaped(parts[0], 160, u8::is_ascii_lowercase, lowercase_or_digit)
        && parts[1..].iter().all(|part| {
            shaped(part, 160, u8::is_ascii_alphabetic, |byte| {
                byte.is_ascii_alphanumeric() || b"_-".contains(byte)
            })
        })
}

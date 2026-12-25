// SPDX-License-Identifier: GPL-3.0-or-later
//! The `files` section: files that Builder installs into workspace homes.
//!
//! Nothing here opens a file or resolves a secret; a secret stays a reference.
//!
//! [`validate_document`] keeps embedded JSON exact. In a `Value` that a caller has
//! parsed, it is only as exact as that value: by default `serde_json` turns integers
//! beyond 64 bits into floats, may read a float one unit in the last place off, and
//! reads the integer `-0` as a float. This module cannot report such a change.
mod exact;

use serde::Serialize;
use serde_json::Value;

use crate::fields::{mapping, relative, Fields, Identifier};
use crate::{Error, User};

pub(crate) use exact::Exact;
pub use exact::{validate_document, ExactJson};

/// The desktop list, which Builder writes into the home of every workspace.
const RESERVED: &str = ".config/karyo/desktops.json";

#[derive(Serialize)]
pub struct ProvisionedFile {
    pub user: Identifier,
    pub workspace: Identifier,
    /// Relative to the home of the workspace.
    pub target: String,
    pub value: Source,
}

/// The only source of a file. Serialization names it by its field.
#[derive(Serialize)]
#[serde(untagged)]
pub enum Source {
    Text {
        text: String,
    },
    /// Any value, including null.
    Json {
        json: ExactJson,
    },
    Secret {
        /// A dotted path into the external secrets, never a secret itself.
        secret: String,
        /// `None` if the recipe leaves the default, which is text.
        #[serde(skip_serializing_if = "Option::is_none")]
        encoding: Option<Encoding>,
    },
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Encoding {
    Text,
    Json,
}

/// Checks the files of a recipe against its checked users.
pub(crate) fn files(
    fields: &Fields,
    users: &[User],
    confidential: bool,
) -> Result<Vec<ProvisionedFile>, Error> {
    let Some(value) = fields.get("files") else {
        return Ok(Vec::new());
    };
    let entries = value
        .as_array()
        .filter(|entries| entries.len() <= 512)
        .ok_or(Error::rule("Invalid distribution file list"))?;
    let mut files: Vec<ProvisionedFile> = Vec::with_capacity(entries.len());
    for (position, entry) in entries.iter().enumerate() {
        let fields = mapping(entry, &["user", "workspace", "target", "value"], &[])?;
        let user = Identifier::parse(&fields["user"])?;
        let workspace = Identifier::parse(&fields["workspace"])?;
        if !declared(users, &user, &workspace) {
            return Err(Error::rule(
                "File destination requires a declared workspace",
            ));
        }
        let target = relative(&fields["target"])?;
        if overlap(&target, RESERVED) {
            return Err(Error::destinations(position, None));
        }
        // Every earlier entry was kept, so an index is also a position in the recipe.
        let earlier = files.iter().position(|file| {
            file.user == user && file.workspace == workspace && overlap(&file.target, &target)
        });
        if earlier.is_some() {
            return Err(Error::destinations(position, earlier));
        }
        files.push(ProvisionedFile {
            user,
            workspace,
            target,
            value: Source::parse(&fields["value"], confidential)?,
        });
    }
    Ok(files)
}

fn declared(users: &[User], user: &Identifier, workspace: &Identifier) -> bool {
    users
        .iter()
        .filter(|known| known.id == *user)
        .flat_map(|known| &known.workspaces)
        .any(|known| known.id == *workspace)
}

/// Whether the paths are equal, or one needs the other to be a directory.
fn overlap(one: &str, other: &str) -> bool {
    let within = |path: &str, directory: &str| {
        path.strip_prefix(directory)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with('/'))
    };
    within(one, other) || within(other, one)
}

impl Source {
    fn parse(value: &Value, confidential: bool) -> Result<Self, Error> {
        let fields = mapping(value, &[], &["text", "json", "secret", "encoding"])?;
        let encoding = fields.get("encoding");
        let source = match (fields.get("text"), fields.get("json"), fields.get("secret")) {
            (Some(text), None, None) => Self::Text {
                text: text
                    .as_str()
                    .map(str::to_owned)
                    .ok_or(Error::rule("Literal file content must be text"))?,
            },
            (None, Some(json), None) => Self::Json {
                json: ExactJson::new(json)?,
            },
            (None, None, Some(secret)) => {
                return Ok(Self::Secret {
                    secret: reference(secret, confidential)?,
                    encoding: encoding.map(Encoding::parse).transpose()?,
                });
            }
            _ => return Err(Error::rule("Choose one provisioned file data source")),
        };
        if encoding.is_some() {
            return Err(Error::rule(
                "Encoding applies only to explicit secret references",
            ));
        }
        Ok(source)
    }
}

impl Encoding {
    fn parse(value: &Value) -> Result<Self, Error> {
        match value.as_str() {
            Some("text") => Ok(Self::Text),
            Some("json") => Ok(Self::Json),
            _ => Err(Error::rule("Unsupported secret file encoding")),
        }
    }
}

fn reference(value: &Value, confidential: bool) -> Result<String, Error> {
    let text = value
        .as_str()
        .filter(|text| {
            text.split('.')
                .all(|part| Identifier::new(Some(part)).is_ok())
        })
        .ok_or(Error::rule(
            "Secret references require explicit bounded field names",
        ))?;
    if text.split('.').next() == Some("vpn_chains") {
        return Err(Error::rule(
            "Reserved network inputs cannot be installed into a user home",
        ));
    }
    if !confidential {
        return Err(Error::rule(
            "Secret file payload requires confidential output",
        ));
    }
    Ok(text.to_owned())
}

/// `tests/test_recipe_files.py` compares the rules themselves with Python.
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn check(files: Value, confidential: bool) -> Result<Vec<ProvisionedFile>, Error> {
        let users = json!([
            {
                "id": "owner",
                "account": {"installer": true},
                "workspaces": [{"id": "main", "title": "Main"}, {"id": "work", "title": "Work"}],
            },
            {
                "id": "second",
                "account": {"name": "colleague"},
                "workspaces": [{"id": "main", "title": "Main"}],
            },
        ]);
        let users = crate::users::users(&users, true)?;
        let recipe = json!({ "files": files });
        super::files(recipe.as_object().unwrap(), &users, confidential)
    }

    fn file(target: &str) -> Value {
        json!({"user": "owner", "workspace": "main", "target": target, "value": {"text": ""}})
    }

    fn with(value: Value) -> Value {
        json!([{"user": "owner", "workspace": "main", "target": "a", "value": value}])
    }

    fn message(files: Value) -> String {
        check(files, true).err().expect("invalid files").to_string()
    }

    #[test]
    fn absent_files_are_an_empty_list() {
        let files = super::files(&Fields::new(), &[], true).unwrap();
        assert!(files.is_empty());
        assert_eq!(message(json!(null)), "Invalid distribution file list");
    }

    #[test]
    fn values_serialize_as_they_were_written() {
        for value in [
            json!({"text": ""}),
            json!({"json": null}),
            json!({"json": {"nested": [1, 1.5, true, null, u64::MAX, i64::MIN]}}),
            json!({"secret": "service"}),
            json!({"secret": "service.token", "encoding": "text"}),
            json!({"secret": "service.settings", "encoding": "json"}),
        ] {
            let input = with(value);
            let files = check(input.clone(), true).unwrap();
            assert_eq!(serde_json::to_value(files).unwrap(), input);
        }
    }

    #[test]
    fn null_is_a_source_and_an_encoding() {
        assert_eq!(
            message(with(json!({"json": null, "text": "a"}))),
            "Choose one provisioned file data source"
        );
        assert_eq!(
            message(with(json!({"json": null, "encoding": null}))),
            "Encoding applies only to explicit secret references"
        );
        assert_eq!(
            message(with(json!({"secret": "a", "encoding": null}))),
            "Unsupported secret file encoding"
        );
    }

    #[test]
    fn conflicts_name_the_first_earlier_destination() {
        for target in [
            ".config",
            ".config/karyo",
            ".config/karyo/desktops.json",
            ".config/karyo/desktops.json/a",
        ] {
            assert_eq!(
                message(json!([file("a"), file(target)])),
                "Conflicting file destinations: files[1].target and workspace.desktops"
            );
        }
        for targets in [["b", "a", "a/b"], ["b", "a/b", "a"], ["b", "a", "a"]] {
            assert_eq!(
                message(json!(targets.map(file))),
                "Conflicting file destinations: files[2].target and files[1].target"
            );
        }
        assert_eq!(
            message(json!([file("a/c"), file("a/b"), file("a")])),
            "Conflicting file destinations: files[2].target and files[0].target"
        );
    }

    #[test]
    fn neighbours_and_other_workspaces_do_not_conflict() {
        let mut files = vec![file("a/b"), file("a/bc"), file("ab"), file("a/b.c")];
        for (user, workspace) in [("owner", "work"), ("second", "main")] {
            let mut other = file("a");
            other["user"] = json!(user);
            other["workspace"] = json!(workspace);
            files.push(other);
        }
        assert!(check(Value::Array(files), true).is_ok());
    }

    #[test]
    fn a_workspace_belongs_to_its_user() {
        let mut entry = file("a");
        entry["user"] = json!("second");
        entry["workspace"] = json!("work");
        assert_eq!(
            message(json!([entry])),
            "File destination requires a declared workspace"
        );
    }

    #[test]
    fn at_most_512_files() {
        let files = |count| Value::Array((0..count).map(|n| file(&format!("f{n}"))).collect());
        assert_eq!(check(files(512), true).map(|files| files.len()), Ok(512));
        assert_eq!(message(files(513)), "Invalid distribution file list");
    }

    #[test]
    fn secrets_require_confidential_output() {
        let secret = with(json!({"secret": "service.token"}));
        assert!(check(secret.clone(), true).is_ok());
        let error = check(secret, false).err().expect("a public secret");
        assert_eq!(
            error.to_string(),
            "Secret file payload requires confidential output"
        );
        assert!(check(json!([file("a")]), false).is_ok());
    }

    #[test]
    fn errors_hold_no_input() {
        let mut stranger = file("a");
        stranger["user"] = json!("canary");
        let mut unknown = file("a");
        unknown["canary"] = json!("canary");
        for files in [
            json!("canary"),
            json!(["canary"]),
            json!([stranger]),
            json!([unknown]),
            json!([file("/canary")]),
            json!([file("canary"), file("canary/canary")]),
            json!([file(".config/karyo/desktops.json/canary")]),
            with(json!("canary")),
            with(json!({"canary": "canary"})),
            with(json!({"text": ["canary"]})),
            with(json!({"text": "canary", "json": "canary"})),
            with(json!({"json": "canary", "encoding": "canary"})),
            with(json!({"secret": "canary."})),
            with(json!({"secret": "vpn_chains.canary"})),
            with(json!({"secret": "canary", "encoding": "canary"})),
        ] {
            let error = check(files, true).err().expect("invalid files");
            assert!(!format!("{error} {error:?}").contains("canary"));
        }
    }
}

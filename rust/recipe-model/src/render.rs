// SPDX-License-Identifier: GPL-3.0-or-later
//! The JSON that Builder shows, stores and passes on for a checked recipe.
//!
//! Python fills defaults into the dictionary that it has read. Fields therefore keep
//! the order of the document, and absent ones follow in the order of the validation.
//! The typed model has lost the former, so this module combines both. Embedded JSON
//! goes from the document directly to text, which keeps its numbers and keys exact.
use karyo_distribution_recipe as yaml;
use serde::ser::Serializer;
use serde::Serialize;

use crate::files::Exact;
use crate::{Account, Error, PartialDistribution, Repository, System, User, Workspace};

const MISMATCH: Error = Error::rule("Recipe differs from its validated form");
const UNREPRESENTED: Error = Error::rule("Recipe cannot be represented as JSON");

/// Returns the complete normalized recipe as compact UTF-8 JSON.
///
/// The result can be confidential. `checked` must be the validation of `document`.
pub fn render_normalized(
    document: &yaml::Value,
    checked: &PartialDistribution,
) -> Result<Vec<u8>, Error> {
    let recipe = recipe(document, checked, View::Complete)?;
    serde_json::to_vec(&recipe).map_err(|_| UNREPRESENTED)
}

/// Returns the text of a plan file, without file data and key material.
///
/// The bytes equal those of Python's `json.dump(..., indent=2)` and a line feed.
/// `checked` must be the validation of `document`.
pub fn render_plan(document: &yaml::Value, checked: &PartialDistribution) -> Result<String, Error> {
    let plan = Fields(vec![
        ("kind", Node::Text("distribution-plan")),
        ("base_resolved", Node::Bool(false)),
        ("configuration", recipe(document, checked, View::Redacted)?),
    ]);
    let text = serde_json::to_string_pretty(&plan).map_err(|_| UNREPRESENTED)?;
    let mut text = escape(&text);
    text.push('\n');
    Ok(text)
}

/// Returns the line with counts that `validate` and `plan` print.
pub fn render_summary(checked: &PartialDistribution) -> String {
    let workspaces = || checked.users.iter().flat_map(|user| &user.workspaces);
    let desktops: usize = workspaces().map(|entry| entry.desktops.len()).sum();
    format!(
        concat!(
            r#"{{"status": "valid", "schema": {}, "confidential": {}, "users": {}, "#,
            r#""workspaces": {}, "desktops": {}, "repositories": {}, "files": {}, "#,
            r#""extensions": {}}}"#,
            "\n"
        ),
        checked.schema,
        checked.confidential,
        checked.users.len(),
        workspaces().count(),
        desktops,
        checked.repositories.len(),
        checked.files.len(),
        checked.extensions.len(),
    )
}

/// Escapes JSON text like Python's `ensure_ascii`.
///
/// JSON has these characters only within strings, where serde_json has already
/// escaped the other control characters in the same way as Python.
pub fn escape(text: &str) -> String {
    let mut result = String::with_capacity(text.len());
    for character in text.chars() {
        if character.is_ascii() && character != '\x7f' {
            result.push(character);
        } else {
            for unit in character.encode_utf16(&mut [0; 2]).iter() {
                result.push_str(&format!("\\u{unit:04x}"));
            }
        }
    }
    result
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum View {
    Complete,
    /// Without file data and key material.
    Redacted,
}

/// It lacks `Debug`, because a recipe may be confidential.
enum Node<'a> {
    /// A part of the document that validation leaves as it is.
    Kept(&'a yaml::Value),
    Bool(bool),
    Text(&'a str),
    List(Vec<Node<'a>>),
    Fields(Fields<'a>),
}

impl Serialize for Node<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Kept(value) => Exact(value).serialize(serializer),
            Self::Bool(value) => serializer.serialize_bool(*value),
            Self::Text(value) => serializer.serialize_str(value),
            Self::List(items) => serializer.collect_seq(items),
            Self::Fields(fields) => fields.serialize(serializer),
        }
    }
}

/// An ordered mapping with the assignments of a Python dictionary.
struct Fields<'a>(Vec<(&'a str, Node<'a>)>);

impl Serialize for Fields<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.collect_map(self.0.iter().map(|(name, node)| (name, node)))
    }
}

impl<'a> Fields<'a> {
    fn new(document: &'a yaml::Value) -> Result<Self, Error> {
        let yaml::Value::Mapping(mapping) = document else {
            return Err(MISMATCH);
        };
        let entries = mapping.entries().iter();
        Ok(Self(
            entries
                .map(|(name, value)| (name.as_str(), Node::Kept(value)))
                .collect(),
        ))
    }

    /// Returns a value of the document that has not been replaced.
    fn get(&self, name: &str) -> Option<&'a yaml::Value> {
        self.0.iter().find_map(|(known, node)| match node {
            Node::Kept(value) if *known == name => Some(*value),
            _ => None,
        })
    }

    fn required(&self, name: &str) -> Result<&'a yaml::Value, Error> {
        self.get(name).ok_or(MISMATCH)
    }

    /// Replaces a value at its position, or appends it.
    fn set(&mut self, name: &'a str, node: Node<'a>) {
        match self.0.iter_mut().find(|(known, _)| *known == name) {
            Some((_, value)) => *value = node,
            None => self.0.push((name, node)),
        }
    }

    /// Appends a value only if the field is absent.
    fn set_default(&mut self, name: &'a str, node: Node<'a>) {
        if !self.0.iter().any(|(known, _)| *known == name) {
            self.0.push((name, node));
        }
    }

    fn set_empty_lists(&mut self, names: &[&'a str]) {
        for name in names {
            self.set_default(name, Node::List(Vec::new()));
        }
    }
}

/// Combines the entries of a list with their checked forms.
fn entries<'a, T>(
    document: &'a yaml::Value,
    checked: &'a [T],
    combine: impl Fn(&'a yaml::Value, &'a T) -> Result<Node<'a>, Error>,
) -> Result<Node<'a>, Error> {
    match document {
        yaml::Value::Sequence(items) if items.len() == checked.len() => items
            .iter()
            .zip(checked)
            .map(|(item, checked)| combine(item, checked))
            .collect::<Result<_, _>>()
            .map(Node::List),
        _ => Err(MISMATCH),
    }
}

// The order of the assignments below is that of `validate_distribution` in Python.

fn recipe<'a>(
    document: &'a yaml::Value,
    checked: &'a PartialDistribution,
    view: View,
) -> Result<Node<'a>, Error> {
    let mut fields = Fields::new(document)?;
    fields.set_default("confidential", Node::Bool(true));
    let system = system(fields.required("system")?, &checked.system)?;
    fields.set("system", system);

    let mut packages = match fields.get("packages") {
        Some(document) => Fields::new(document)?,
        None => Fields(Vec::new()),
    };
    packages.set_empty_lists(&["install"]);
    packages.set_default("directory", Node::Text(&checked.packages.directory));
    packages.set_empty_lists(&["require_local", "snapshots"]);
    fields.set("packages", Node::Fields(packages));

    if let Some(document) = fields.get("repositories") {
        let repositories = entries(document, &checked.repositories, |document, checked| {
            repository(document, checked, view)
        })?;
        fields.set("repositories", repositories);
    }
    fields.set_empty_lists(&["repositories"]);

    let users = entries(fields.required("users")?, &checked.users, user)?;
    fields.set("users", users);

    if let (Some(document), View::Redacted) = (fields.get("files"), view) {
        let files = entries(document, &checked.files, |document, _| {
            let mut fields = Fields::new(document)?;
            let redacted = Fields(vec![("redacted", Node::Bool(true))]);
            fields.set("value", Node::Fields(redacted));
            Ok(Node::Fields(fields))
        })?;
        fields.set("files", files);
    }
    fields.set_empty_lists(&["files", "extensions"]);
    fields.set_default("output", Node::Fields(Fields(Vec::new())));
    Ok(Node::Fields(fields))
}

fn system<'a>(document: &'a yaml::Value, checked: &'a System) -> Result<Node<'a>, Error> {
    let mut fields = Fields::new(document)?;
    fields.set("name", Node::Text(&checked.name));
    fields.set_default("architecture", Node::Text(checked.architecture));
    fields.set_default("distribution", Node::Text(checked.distribution));
    fields.set_empty_lists(&[
        "modules",
        "masked_services",
        "foreign_architectures",
        "hidden_launchers",
        "hidden_autostart",
        "hidden_application_packages",
        "archive_areas",
    ]);
    Ok(Node::Fields(fields))
}

fn repository<'a>(
    document: &'a yaml::Value,
    checked: &'a Repository,
    view: View,
) -> Result<Node<'a>, Error> {
    let mut fields = Fields::new(document)?;
    fields.set_default("runtime_source", Node::Text("managed"));
    fields.set("uri", Node::Text(&checked.uri));
    if view == View::Redacted {
        let key = Fields(vec![("fingerprint", Node::Text(&checked.key.fingerprint))]);
        fields.set("key", Node::Fields(key));
    }
    Ok(Node::Fields(fields))
}

fn user<'a>(document: &'a yaml::Value, checked: &'a User) -> Result<Node<'a>, Error> {
    let mut fields = Fields::new(document)?;
    fields.set("label", Node::Text(&checked.label));
    if matches!(checked.account, Account::Named { .. }) {
        let mut account = Fields::new(fields.required("account")?)?;
        account.set_default("administrator", Node::Bool(false));
        fields.set("account", Node::Fields(account));
    }
    let workspaces = entries(
        fields.required("workspaces")?,
        &checked.workspaces,
        workspace,
    )?;
    fields.set("workspaces", workspaces);
    Ok(Node::Fields(fields))
}

fn workspace<'a>(document: &'a yaml::Value, checked: &'a Workspace) -> Result<Node<'a>, Error> {
    let mut fields = Fields::new(document)?;
    if let Some(document) = fields.get("vpn_chain") {
        let mut chain = Fields::new(document)?;
        chain.set_default("outer_loss", Node::Text("block"));
        fields.set("vpn_chain", Node::Fields(chain));
    }
    fields.set("title", Node::Text(&checked.title));
    fields.set_default("password", Node::Text("none"));
    fields.set_default("home_encryption", Node::Text("none"));
    fields.set_default("on_leave", Node::Text("keep"));
    fields.set_default("workstation", Node::Bool(false));
    if let Some(account) = &checked.account {
        fields.set_default("account", Node::Text(account.as_str()));
    }
    fields.set_empty_lists(&["applications"]);
    fields.set_default("catalog", Node::Text("inherit"));
    let desktops = checked.desktops.iter().map(|name| Node::Text(name));
    fields.set("desktops", Node::List(desktops.collect()));
    Ok(Node::Fields(fields))
}

/// `tests/cli.rs` runs the program that uses these functions.
#[cfg(test)]
mod tests {
    use super::*;
    use crate::validate_document;
    use serde_json::Value;

    const SYSTEM: &str = r#"{"name":"Example","version":"1.0","base":{"repository":"/srv/example","ref":"main","recipe":"image.json"}}"#;
    const USERS: &str = r#"[{"id":"owner","account":{"installer":true},"workspaces":[{"id":"main","title":"Main"}]}]"#;

    fn read(text: &str) -> (yaml::Value, PartialDistribution) {
        let raw = text.as_bytes();
        let Ok(checked) = validate_document(raw) else {
            panic!("the example is valid");
        };
        (yaml::load_yaml(raw).unwrap(), checked)
    }

    fn normalized(text: &str) -> String {
        let (document, checked) = read(text);
        String::from_utf8(render_normalized(&document, &checked).unwrap()).unwrap()
    }

    fn plan(text: &str) -> String {
        let (document, checked) = read(text);
        render_plan(&document, &checked).unwrap()
    }

    /// A recipe whose fields all differ in order from the typed model.
    fn unordered() -> String {
        r#"{
            "output": {},
            "users": [
                {"workspaces": [
                    {"title": " Main ", "id": "main"},
                    {"desktops": [" Näh"], "vpn_chain": {"exit_group": "egress",
                     "inner": "org.example.Inner", "outer": "org.example.Outer"},
                     "on_leave": "close", "id": "work", "title": "Work"}],
                 "account": {"installer": true}, "id": "owner"},
                {"label": " Second ", "account": {"name": "colleague"}, "id": "second",
                 "workspaces": [{"id": "main", "title": "Main"}]}],
            "repositories": [{"uri": "https://packages.example.invalid/debian//",
                "key": {"url": "https://packages.example.invalid/key/", "fingerprint":
                        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
                "packages": ["example-tool"], "components": ["main"], "suite": "stable",
                "id": "example"}],
            "system": {"archive_areas": ["main"], "version": "1.0", "name": " Example ",
                "base": {"ref": "main", "recipe": "image.json", "repository": "/srv/example"}},
            "packages": {"snapshots": [], "install": ["example-tool"]},
            "schema": 1
        }"#
        .to_owned()
    }

    #[test]
    fn fields_keep_their_order_and_defaults_follow() {
        let expected = [
            r#"{"output":{},"users":[{"workspaces":[{"title":"Main","id":"main","#,
            r#""password":"none","home_encryption":"none","on_leave":"keep","workstation":false,"#,
            r#""applications":[],"catalog":"inherit","desktops":["Desktop 1"]},"#,
            r#"{"desktops":["Näh"],"vpn_chain":{"exit_group":"egress","inner":"org.example.Inner","#,
            r#""outer":"org.example.Outer","outer_loss":"block"},"on_leave":"close","id":"work","#,
            r#""title":"Work","password":"none","home_encryption":"none","workstation":false,"#,
            r#""account":"owner-work","applications":[],"catalog":"inherit"}],"#,
            r#""account":{"installer":true},"id":"owner","label":"owner"},"#,
            r#"{"label":"Second","account":{"name":"colleague","administrator":false},"#,
            r#""id":"second","workspaces":[{"id":"main","title":"Main","password":"none","#,
            r#""home_encryption":"none","on_leave":"keep","workstation":false,"applications":[],"#,
            r#""catalog":"inherit","desktops":["Desktop 1"]}]}],"#,
            r#""repositories":[{"uri":"https://packages.example.invalid/debian","#,
            r#""key":{"url":"https://packages.example.invalid/key/","#,
            r#""fingerprint":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},"#,
            r#""packages":["example-tool"],"components":["main"],"suite":"stable","#,
            r#""id":"example","runtime_source":"managed"}],"#,
            r#""system":{"archive_areas":["main"],"version":"1.0","name":"Example","#,
            r#""base":{"ref":"main","recipe":"image.json","repository":"/srv/example"},"#,
            r#""architecture":"amd64","distribution":"trixie","modules":[],"masked_services":[],"#,
            r#""foreign_architectures":[],"hidden_launchers":[],"hidden_autostart":[],"#,
            r#""hidden_application_packages":[]},"#,
            r#""packages":{"snapshots":[],"install":["example-tool"],"directory":"packages","#,
            r#""require_local":[]},"schema":1,"confidential":true,"files":[],"extensions":[]}"#,
        ];
        assert_eq!(normalized(&unordered()), expected.concat());
    }

    #[test]
    fn absent_sections_follow_in_the_order_of_python() {
        let text = format!(r#"{{"users":{USERS},"schema":1,"system":{SYSTEM}}}"#);
        let result = normalized(&text);
        let end = concat!(
            r#","confidential":true,"packages":{"install":[],"directory":"packages","#,
            r#""require_local":[],"snapshots":[]},"repositories":[],"files":[],"#,
            r#""extensions":[],"output":{}}"#
        );
        assert!(result.starts_with(r#"{"users":[{"id":"owner","#));
        assert!(result.ends_with(end), "{result}");
    }

    /// The defaults above must be those of the typed model.
    #[test]
    fn the_text_and_the_typed_model_have_equal_values() {
        let minimal = format!(r#"{{"schema":1,"system":{SYSTEM},"users":{USERS}}}"#);
        for text in [minimal, unordered()] {
            let (document, checked) = read(&text);
            let result = render_normalized(&document, &checked).unwrap();
            let result: Value = serde_json::from_slice(&result).unwrap();
            assert_eq!(result, serde_json::to_value(&checked).unwrap());
        }
    }

    #[test]
    fn normalization_is_idempotent() {
        let once = normalized(&unordered());
        assert_eq!(normalized(&once), once);
    }

    #[test]
    fn embedded_json_is_exact() {
        let embedded = concat!(
            r#"{"z":18446744073709551616,"$serde_json::private::RawValue":"[","a":["#,
            r#"-100000000000000000000000000000,0.5,-0.0,null,"é\u0001",{}],"#,
            r#""$serde_json::private::Number":{"$serde_json::private::Number":"1"}}"#
        );
        let files = format!(
            r#"[{{"value":{{"json":{embedded}}},"target":"a","workspace":"main","user":"owner"}}]"#
        );
        let text = format!(r#"{{"schema":1,"files":{files},"system":{SYSTEM},"users":{USERS}}}"#);
        let expected = format!(r#""files":{files},"system":"#);
        assert!(normalized(&text).contains(&expected));
        let plan = plan(&text);
        assert!(!plan.contains("serde_json") && !plan.contains("18446744073709551616"));
    }

    #[test]
    fn a_plan_has_the_bytes_of_python_and_no_payload() {
        let text = r#"{
            "schema": 1,
            "system": {"name": "\ud83d\udcdd é\"", "version": "1.0", "base":
                {"repository": "/srv/example", "ref": "main", "recipe": "a\u007fb"}},
            "users": [{"id": "owner", "account": {"installer": true},
                       "workspaces": [{"id": "main", "title": "Main"}]}],
            "repositories": [{"id": "example", "uri": "https://packages.example.invalid/",
                "suite": "stable", "components": ["main"], "packages": ["example-tool"],
                "key": {"armored": "-----BEGIN PGP PUBLIC KEY BLOCK-----canary", "fingerprint":
                        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}}],
            "files": [{"value": {"text": "canary"}, "user": "owner", "workspace": "main",
                       "target": "a"},
                      {"user": "owner", "workspace": "main", "target": "b",
                       "value": {"secret": "canary"}}]
        }"#;
        let expected = r#"{
  "kind": "distribution-plan",
  "base_resolved": false,
  "configuration": {
    "schema": 1,
    "system": {
      "name": "\ud83d\udcdd \u00e9\"",
      "version": "1.0",
      "base": {
        "repository": "/srv/example",
        "ref": "main",
        "recipe": "a\u007fb"
      },
      "architecture": "amd64",
      "distribution": "trixie",
      "modules": [],
      "masked_services": [],
      "foreign_architectures": [],
      "hidden_launchers": [],
      "hidden_autostart": [],
      "hidden_application_packages": [],
      "archive_areas": []
    },
    "users": [
      {
        "id": "owner",
        "account": {
          "installer": true
        },
        "workspaces": [
          {
            "id": "main",
            "title": "Main",
            "password": "none",
            "home_encryption": "none",
            "on_leave": "keep",
            "workstation": false,
            "applications": [],
            "catalog": "inherit",
            "desktops": [
              "Desktop 1"
            ]
          }
        ],
        "label": "owner"
      }
    ],
    "repositories": [
      {
        "id": "example",
        "uri": "https://packages.example.invalid",
        "suite": "stable",
        "components": [
          "main"
        ],
        "packages": [
          "example-tool"
        ],
        "key": {
          "fingerprint": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        },
        "runtime_source": "managed"
      }
    ],
    "files": [
      {
        "value": {
          "redacted": true
        },
        "user": "owner",
        "workspace": "main",
        "target": "a"
      },
      {
        "user": "owner",
        "workspace": "main",
        "target": "b",
        "value": {
          "redacted": true
        }
      }
    ],
    "confidential": true,
    "packages": {
      "install": [],
      "directory": "packages",
      "require_local": [],
      "snapshots": []
    },
    "extensions": [],
    "output": {}
  }
}
"#;
        assert_eq!(plan(text), expected);
    }

    #[test]
    fn the_summary_counts_without_naming() {
        let (_, checked) = read(&unordered());
        assert_eq!(
            render_summary(&checked),
            concat!(
                r#"{"status": "valid", "schema": 1, "confidential": true, "users": 2, "#,
                r#""workspaces": 3, "desktops": 3, "repositories": 1, "files": 0, "#,
                r#""extensions": 0}"#,
                "\n"
            )
        );
    }

    #[test]
    fn another_document_is_refused() {
        let (_, checked) = read(&unordered());
        for text in ["", "{}", r#"{"system": {}, "users": []}"#] {
            let document = yaml::load_yaml(text.as_bytes()).unwrap();
            assert_eq!(render_normalized(&document, &checked), Err(MISMATCH));
            assert_eq!(render_plan(&document, &checked), Err(MISMATCH));
        }
    }
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! The resolved recipe that Builder captures beside the repository inputs.
//!
//! Builder has already validated it. The rules here protect the paths, the arguments
//! and the configuration that this program makes from it.
use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

use crate::error::Error;

/// The name of the recipe in the input directory.
pub const FILE: &str = "repository-recipe.json";

/// Fields that only Builder needs, such as the schema, are ignored.
#[derive(Debug, Deserialize)]
pub struct Recipe {
    pub codename: String,
    component: String,
    origin: String,
    label: String,
    validity: Validity,
    #[serde(default)]
    foreign_architectures: Vec<String>,
    pub inputs: Vec<Input>,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "kebab-case")]
enum Validity {
    Rolling { days: u32 },
    InstallationMedia,
}

/// One captured file. The order of the fields is that of the records.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Input {
    pub file: String,
    pub sha256: String,
    pub bytes: u64,
}

impl Input {
    pub fn is_binary(&self) -> bool {
        self.file.ends_with(".deb")
    }

    pub fn is_source(&self) -> bool {
        self.file.ends_with(".dsc")
    }
}

impl Recipe {
    pub fn parse(data: &[u8]) -> Result<Self, Error> {
        // The message of the parser could quote a value.
        let recipe: Self = serde_json::from_slice(data).map_err(|error| {
            Error::new(format!(
                "Invalid captured repository recipe at line {} column {}",
                error.line(),
                error.column()
            ))
        })?;
        recipe.check()?;
        Ok(recipe)
    }

    fn check(&self) -> Result<(), Error> {
        if !matches!(self.foreign_architectures.as_slice(), [] | [_])
            || self.foreign_architectures.iter().any(|name| name != "i386")
        {
            return Err(Error::new("Unsupported foreign package architectures"));
        }
        if !is_archive_name(&self.codename) || !is_archive_name(&self.component) {
            return Err(Error::new(
                "Repository codename and component must be simple archive names",
            ));
        }
        if !is_line(&self.origin) || !is_line(&self.label) {
            return Err(Error::new(
                "Repository origin and label must be non-empty text on one line",
            ));
        }
        if matches!(self.validity, Validity::Rolling { days } if !(1..=365).contains(&days)) {
            return Err(Error::new(
                "Rolling repository validity must be between 1 and 365 days",
            ));
        }
        let mut names = BTreeSet::new();
        for input in &self.inputs {
            if !is_basename(&input.file) || !names.insert(&input.file) {
                return Err(Error::new(
                    "Repository inputs need distinct canonical basenames",
                ));
            }
        }
        Ok(())
    }

    /// The architectures whose binary packages the repository can have, besides `all`.
    pub fn targets(&self) -> Vec<&str> {
        let foreign = self.foreign_architectures.iter().map(String::as_str);
        std::iter::once("amd64").chain(foreign).collect()
    }

    /// The file `conf/distributions` of reprepro.
    pub fn distributions(&self) -> String {
        let mut architectures = self.targets();
        if self.inputs.iter().any(Input::is_source) {
            architectures.push("source");
        }
        let mut text = format!(
            "Origin: {}\nLabel: {}\nSuite: {codename}\nCodename: {codename}\n\
             Architectures: {}\nComponents: {}\nDescription: Karyo package snapshot\n",
            self.origin,
            self.label,
            architectures.join(" "),
            self.component,
            codename = self.codename,
        );
        if let Validity::Rolling { days } = self.validity {
            text.push_str(&format!("ValidFor: {days}d\n"));
        }
        text
    }
}

/// Accepts `[a-z][a-z0-9-]*`, which can be neither a path nor an option.
fn is_archive_name(text: &str) -> bool {
    text.starts_with(|first: char| first.is_ascii_lowercase())
        && text
            .bytes()
            .all(|byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'-'))
}

/// Accepts the basenames of the capture, `[A-Za-z0-9][A-Za-z0-9.+~_%-]*`.
fn is_basename(text: &str) -> bool {
    text.starts_with(|first: char| first.is_ascii_alphanumeric())
        && text
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b".+~_%-".contains(&byte))
}

fn is_line(text: &str) -> bool {
    !text.trim().is_empty() && !text.contains(['\r', '\n', '\0'])
}

#[cfg(test)]
mod tests {
    use serde_json::{json, Value};

    use super::*;

    fn recipe(change: impl FnOnce(&mut Value)) -> Result<Recipe, Error> {
        let mut value = json!({
            "schema": 1, "codename": "trixie", "component": "main", "architecture": "amd64",
            "origin": "Karyo QA", "label": "Karyo label",
            "validity": {"kind": "rolling", "days": 7},
            "inputs": [{"file": "fixture_1.0_all.deb", "sha256": "0", "bytes": 7}],
        });
        change(&mut value);
        Recipe::parse(value.to_string().as_bytes())
    }

    fn failure(change: impl FnOnce(&mut Value)) -> String {
        recipe(change).unwrap_err().to_string()
    }

    #[test]
    fn a_rolling_binary_repository_expires() {
        assert_eq!(
            recipe(|_| ()).unwrap().distributions(),
            "Origin: Karyo QA\nLabel: Karyo label\nSuite: trixie\nCodename: trixie\n\
             Architectures: amd64\nComponents: main\nDescription: Karyo package snapshot\n\
             ValidFor: 7d\n"
        );
    }

    #[test]
    fn media_with_foreign_and_source_packages_do_not_expire() {
        let recipe = recipe(|value| {
            value["validity"] = json!({"kind": "installation-media"});
            value["foreign_architectures"] = json!(["i386"]);
            value["inputs"][0]["file"] = json!("fixture_1.0.dsc");
        })
        .unwrap();
        assert_eq!(recipe.targets(), ["amd64", "i386"]);
        let text = recipe.distributions();
        assert!(text.contains("\nArchitectures: amd64 i386 source\n"));
        assert!(!text.contains("ValidFor"));
    }

    #[test]
    fn unsupported_architectures_are_rejected() {
        for names in [
            json!(["i368"]),
            json!(["i386", "i386"]),
            json!(["i386", "arm64"]),
        ] {
            let message = failure(|value| value["foreign_architectures"] = names);
            assert_eq!(message, "Unsupported foreign package architectures");
        }
        assert!(recipe(|value| value["foreign_architectures"] = json!([])).is_ok());
        assert!(recipe(|value| value["foreign_architectures"] = json!(null)).is_err());
    }

    #[test]
    fn input_names_cannot_leave_the_input_directory() {
        for name in [
            "",
            ".",
            "..",
            "../fixture.deb",
            "/fixture.deb",
            "pool/fixture.deb",
            ".fixture.deb",
            "-fixture.deb",
            "fixture .deb",
            "fixture\n.deb",
            "fixture\0.deb",
            "\u{444}ixture.deb",
        ] {
            let message = failure(|value| value["inputs"][0]["file"] = json!(name));
            assert_eq!(
                message, "Repository inputs need distinct canonical basenames",
                "{name:?}"
            );
        }
        assert!(recipe(|value| {
            value["inputs"][0]["file"] = json!("Fix-ture_1%3a1.0+b1~rc_all.deb");
        })
        .is_ok());
    }

    #[test]
    fn repeated_input_names_are_rejected() {
        let message = failure(|value| {
            let input = value["inputs"][0].clone();
            value["inputs"].as_array_mut().unwrap().push(input);
        });
        assert_eq!(
            message,
            "Repository inputs need distinct canonical basenames"
        );
    }

    #[test]
    fn values_cannot_add_configuration_or_options() {
        for (field, text) in [
            ("origin", "Karyo\nSignWith: default"),
            ("label", " "),
            ("label", "Karyo\r"),
            ("codename", "--help"),
            ("codename", "trixie/updates"),
            ("component", "main contrib"),
            ("component", ""),
        ] {
            assert!(
                recipe(|value| value[field] = json!(text)).is_err(),
                "{field}: {text:?}"
            );
        }
        for validity in [
            json!({"kind": "rolling"}),
            json!({"kind": "rolling", "days": 0}),
            json!({"kind": "rolling", "days": 366}),
            json!({"kind": "forever"}),
        ] {
            assert!(recipe(|value| value["validity"] = validity).is_err());
        }
    }

    #[test]
    fn parser_failures_do_not_quote_the_recipe() {
        let message = failure(|value| value["inputs"] = json!("private"));
        assert!(message.starts_with("Invalid captured repository recipe at line 1"));
        assert!(!message.contains("private"));
    }
}

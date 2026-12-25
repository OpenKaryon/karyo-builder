// SPDX-License-Identifier: GPL-3.0-or-later
//! The `system` section.
use serde::Serialize;
use serde_json::Value;

use crate::error::Error;
use crate::fields::{
    is_space, label, lowercase_or_digit, mapping, optional_list, package_name, relative, shaped,
    Identifier,
};
use crate::url::Url;

/// The only target of schema 1.
const DISTRIBUTION: &str = "trixie";
const ARCHITECTURE: &str = "amd64";

#[derive(Serialize)]
pub struct System {
    pub name: String,
    pub version: String,
    pub distribution: &'static str,
    pub architecture: &'static str,
    pub base: Base,
    pub modules: Vec<Identifier>,
    pub masked_services: Vec<String>,
    pub foreign_architectures: Vec<String>,
    pub hidden_launchers: Vec<String>,
    pub hidden_autostart: Vec<String>,
    pub hidden_application_packages: Vec<String>,
    pub archive_areas: Vec<String>,
}

#[derive(Serialize)]
pub struct Base {
    /// The absolute path of a local repository, or an HTTPS or SSH URL without a
    /// password. It is kept as written.
    pub repository: String,
    #[serde(rename = "ref")]
    pub reference: String,
    pub recipe: String,
}

impl System {
    pub(crate) fn parse(value: &Value) -> Result<Self, Error> {
        let fields = mapping(
            value,
            &["name", "version", "base"],
            &[
                "architecture",
                "distribution",
                "modules",
                "masked_services",
                "foreign_architectures",
                "hidden_launchers",
                "hidden_autostart",
                "hidden_application_packages",
                "archive_areas",
            ],
        )?;
        // Fields are checked in the order of Python, which decides the first error.
        let name = label(&fields["name"])?;
        let version = version(&fields["version"])?;
        let targets = |field: &str, only: &str| fields.get(field).is_none_or(|value| value == only);
        if !targets("distribution", DISTRIBUTION) || !targets("architecture", ARCHITECTURE) {
            return Err(Error::rule(
                "Distribution schema 1 currently targets Debian 13 amd64",
            ));
        }
        Ok(Self {
            name,
            version,
            distribution: DISTRIBUTION,
            architecture: ARCHITECTURE,
            base: Base::parse(&fields["base"])?,
            modules: optional_list(fields, "modules", 32, Identifier::parse)?,
            masked_services: optional_list(fields, "masked_services", 64, unit)?,
            foreign_architectures: optional_list(fields, "foreign_architectures", 1, foreign)?,
            hidden_launchers: optional_list(fields, "hidden_launchers", 256, desktop_file)?,
            hidden_autostart: optional_list(fields, "hidden_autostart", 256, desktop_file)?,
            hidden_application_packages: optional_list(
                fields,
                "hidden_application_packages",
                64,
                package_name,
            )?,
            archive_areas: optional_list(fields, "archive_areas", 4, area)?,
        })
    }
}

impl Base {
    fn parse(value: &Value) -> Result<Self, Error> {
        let fields = mapping(value, &["repository", "ref", "recipe"], &[])?;
        Ok(Self {
            repository: repository(&fields["repository"])?,
            reference: reference(&fields["ref"])?,
            recipe: relative(&fields["recipe"])?,
        })
    }
}

fn repository(value: &Value) -> Result<String, Error> {
    let text = value
        .as_str()
        .filter(|text| !text.is_empty() && !text.contains(['\r', '\n', '\0']))
        .ok_or(Error::rule("Base source must select a Git repository"))?;
    if text.contains("://") {
        let url = Url::split(text)?;
        let supported = match url.scheme.as_str() {
            "https" => url.username.is_empty(),
            "ssh" => matches!(url.username.as_str(), "" | "git"),
            _ => false,
        };
        if !supported || !url.plain {
            return Err(Error::rule(
                "Base Git source requires a supported authenticated transport",
            ));
        }
    } else if !text.starts_with('/') {
        return Err(Error::rule(
            "A local base repository must be an explicit absolute path",
        ));
    }
    Ok(text.to_owned())
}

fn reference(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|text| {
            !text.is_empty()
                && !text.starts_with('-')
                && text.chars().count() <= 200
                && !text.contains(|character: char| is_space(character) || character == '\0')
        })
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Base Git reference must be explicit bounded text",
        ))
}

fn version(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|text| {
            shaped(text, 40, u8::is_ascii_digit, |byte| {
                lowercase_or_digit(byte) || b".+-".contains(byte)
            })
        })
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Distribution version must be a bounded quoted string",
        ))
}

fn unit(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| {
            name.strip_suffix(".service")
                .or_else(|| name.strip_suffix(".socket"))
                .is_some_and(|stem| {
                    shaped(stem, 101, u8::is_ascii_alphanumeric, |byte| {
                        byte.is_ascii_alphanumeric() || b"_.@-".contains(byte)
                    })
                })
        })
        .map(str::to_owned)
        .ok_or(Error::rule("Invalid masked unit name"))
}

fn desktop_file(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| {
            name.strip_suffix(".desktop").is_some_and(|stem| {
                shaped(
                    stem,
                    240,
                    |byte| byte.is_ascii_alphanumeric() || *byte == b'_',
                    |byte| byte.is_ascii_alphanumeric() || b"_.-".contains(byte),
                )
            })
        })
        .map(str::to_owned)
        .ok_or(Error::rule(
            "Application visibility requires desktop-file basenames",
        ))
}

fn foreign(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| *name == "i386")
        .map(str::to_owned)
        .ok_or(Error::rule("Unsupported foreign architecture"))
}

fn area(value: &Value) -> Result<String, Error> {
    value
        .as_str()
        .filter(|name| matches!(*name, "main" | "contrib" | "non-free" | "non-free-firmware"))
        .map(str::to_owned)
        .ok_or(Error::rule("Unsupported Debian archive area"))
}

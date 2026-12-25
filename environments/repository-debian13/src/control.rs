// SPDX-License-Identifier: GPL-3.0-or-later
//! Reads the identity of a binary package from its control file.
//!
//! `dpkg-deb --field` without field names prints the file as it is, so nothing has
//! checked this text. Text that dpkg could read in another way is rejected.
use crate::error::Error;

pub const UNEXPECTED: &str = "Unexpected binary package identity or architecture";
const MALFORMED: &str = "Malformed binary package control file";

/// The fields of `Identity`, in its order.
const FIELDS: [&str; 3] = ["Package", "Version", "Architecture"];

#[derive(Debug, PartialEq, Eq)]
pub struct Identity {
    pub package: String,
    pub version: String,
    pub architecture: String,
}

impl Identity {
    pub fn parse(text: &str) -> Result<Self, Error> {
        let mut values: [Option<&str>; 3] = [None; 3];
        // Whether the field that a continuation line belongs to is one of FIELDS.
        let mut previous = None;
        let mut lines = text
            .split('\n')
            .map(|line| line.strip_suffix('\r').unwrap_or(line));
        for line in lines.by_ref().take_while(|line| !line.is_empty()) {
            if line.contains('\r') {
                return Err(Error::new(MALFORMED));
            }
            if line.starts_with([' ', '\t']) {
                match previous {
                    Some(false) => continue,
                    Some(true) => return Err(Error::new(UNEXPECTED)),
                    None => return Err(Error::new(MALFORMED)),
                }
            }
            let (name, value) = line.split_once(':').ok_or_else(|| Error::new(MALFORMED))?;
            if !is_word(name) {
                return Err(Error::new(MALFORMED));
            }
            let field = FIELDS
                .iter()
                .position(|field| field.eq_ignore_ascii_case(name));
            if let Some(field) = field {
                if values[field].replace(value.trim_ascii()).is_some() {
                    return Err(Error::new(MALFORMED));
                }
            }
            previous = Some(field.is_some());
        }
        // A binary package has exactly one paragraph.
        if lines.any(|line| !line.trim_ascii().is_empty()) {
            return Err(Error::new(MALFORMED));
        }
        match values {
            [Some(package), Some(version), Some(architecture)]
                if [package, version, architecture].into_iter().all(is_word) =>
            {
                Ok(Self {
                    package: package.to_owned(),
                    version: version.to_owned(),
                    architecture: architecture.to_owned(),
                })
            }
            _ => Err(Error::new(UNEXPECTED)),
        }
    }
}

/// Field names, package names, versions and architectures are visible ASCII. The tools
/// check the exact syntax of each.
fn is_word(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_graphic())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn failure(text: &str) -> String {
        Identity::parse(text).unwrap_err().to_string()
    }

    #[test]
    fn an_ordinary_control_file_has_one_identity() {
        let expected = Identity {
            package: "libfixture1".to_owned(),
            version: "1:2.0~rc1-3+b1".to_owned(),
            architecture: "amd64".to_owned(),
        };
        let text = "Package: libfixture1\nVersion: 1:2.0~rc1-3+b1\nArchitecture: amd64\n\
                    Maintainer: Ünit <qa@karyo.invalid>\nDescription: summary\n Package: text\n .\n\tmore\n";
        assert_eq!(Identity::parse(text).unwrap(), expected);
        // Names ignore case, and neither padding nor the line ends belong to a value.
        let text =
            "architecture:amd64\r\nPACKAGE: \t libfixture1 \r\nversion: 1:2.0~rc1-3+b1\r\n\r\n\n";
        assert_eq!(Identity::parse(text).unwrap(), expected);
        let text = "Package: libfixture1\nVersion: 1:2.0~rc1-3+b1\nArchitecture: amd64";
        assert_eq!(Identity::parse(text).unwrap(), expected);
    }

    #[test]
    fn absent_empty_or_folded_identities_are_unexpected() {
        for text in [
            "",
            "\nPackage: a\n",
            "Package: a\nVersion: 1\n",
            "Package: a\nVersion:\nArchitecture: all\n",
            "Package: a\nVersion: 1\n 2\nArchitecture: all\n",
            "Package: a b\nVersion: 1\nArchitecture: all\n",
            "Package: \u{430}\nVersion: 1\nArchitecture: all\n",
        ] {
            let message = failure(text);
            assert!(message == UNEXPECTED || message == MALFORMED, "{text:?}");
        }
        assert_eq!(failure("Package: a\nVersion: 1\n"), UNEXPECTED);
    }

    #[test]
    fn ambiguous_control_files_are_malformed() {
        let identity = "Package: a\nVersion: 1\nArchitecture: all\n";
        for text in [
            format!("{identity}package: b\n"),
            format!("{identity}\nPackage: b\n"),
            format!("{identity}no field\n"),
            format!("{identity}Bad name: b\n"),
            format!("{identity}: b\n"),
            format!("{identity}Description: a\rPackage: b\n"),
            format!(" folded\n{identity}"),
        ] {
            assert_eq!(failure(&text), MALFORMED, "{text:?}");
        }
    }

    #[test]
    fn failures_do_not_repeat_the_control_file() {
        assert!(!failure("Package: a\nprivate text\n").contains("private"));
    }
}

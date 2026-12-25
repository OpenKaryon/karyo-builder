// SPDX-License-Identifier: GPL-3.0-or-later
//! The manifest and the checksums of a signed repository.
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

/// One file of a repository. The order of the fields is that of the manifest.
#[derive(Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Record {
    pub(super) file: String,
    pub(super) sha256: String,
    pub(super) bytes: u64,
}

#[derive(Serialize)]
pub(super) struct Signature {
    pub(super) file: String,
    pub(super) signing_fingerprint: String,
}

/// Everything that signing has verified. Its fields become the manifest.
#[derive(Serialize)]
pub(super) struct Manifest<'a> {
    pub(super) schema: u8,
    pub(super) kind: &'a str,
    pub(super) status: &'a str,
    pub(super) signatures: &'a str,
    pub(super) builder_version: &'a str,
    /// The checksum of `repository_sign.py`, which runs GnuPG.
    pub(super) signer_sha256: &'a str,
    /// The checksum of this program, which has decided and verified.
    pub(super) native_signer_sha256: &'a str,
    pub(super) unsigned_manifest_sha256: &'a str,
    pub(super) configuration: &'a RawValue,
    pub(super) inputs: &'a RawValue,
    pub(super) signing: Signing<'a>,
    pub(super) validation: Validation<'a>,
    pub(super) files: &'a [Record],
}

#[derive(Serialize)]
pub(super) struct Signing<'a> {
    pub(super) requested_fingerprint: &'a str,
    pub(super) signatures: &'a [Signature],
    pub(super) gpg_version: &'a str,
    pub(super) private_keys_in_output: bool,
}

#[derive(Serialize)]
pub(super) struct Validation<'a> {
    pub(super) release_signatures: &'a str,
    pub(super) apt_install: &'a str,
}

impl Manifest<'_> {
    pub(super) fn text(&self) -> serde_json::Result<String> {
        serde_json::to_string(self).map(|json| indented(&json))
    }
}

/// Lists the checksums of all files in the format of `sha256sum`.
pub(super) fn checksums(files: &[Record], records: [(&str, &str); 2]) -> String {
    let mut text = String::new();
    for Record { file, sha256, .. } in files {
        text.push_str(&format!("{sha256}  repository/{file}\n"));
    }
    for (file, sha256) in records {
        text.push_str(&format!("{sha256}  {file}\n"));
    }
    text
}

/// Lays out valid JSON like Python's `json.dumps(..., indent=2)`, and adds a line feed.
///
/// Parts of the unsigned manifest keep the order of their fields and the text of their
/// numbers this way, which `serde_json::Value` would change.
fn indented(json: &str) -> String {
    let mut output = String::with_capacity(json.len() * 2);
    let mut depth = 0;
    let mut quoted = false;
    let mut characters = json.chars().peekable();
    while let Some(character) = characters.next() {
        match character {
            '\\' if quoted => {
                output.push('\\');
                output.extend(characters.next());
            }
            '"' => {
                quoted = !quoted;
                output.push('"');
            }
            _ if quoted => escape(&mut output, character),
            ' ' | '\t' | '\n' | '\r' => {}
            '{' | '[' => {
                output.push(character);
                while characters.next_if(char::is_ascii_whitespace).is_some() {}
                if let Some(end) = characters.next_if(|next| matches!(next, '}' | ']')) {
                    output.push(end);
                } else {
                    depth += 1;
                    line(&mut output, depth);
                }
            }
            '}' | ']' => {
                depth -= 1;
                line(&mut output, depth);
                output.push(character);
            }
            ',' => {
                output.push(',');
                line(&mut output, depth);
            }
            ':' => output.push_str(": "),
            _ => output.push(character),
        }
    }
    output.push('\n');
    output
}

fn line(output: &mut String, depth: usize) {
    output.push('\n');
    output.push_str(&"  ".repeat(depth));
}

/// Adds a character of a string like Python's `ensure_ascii`.
fn escape(output: &mut String, character: char) {
    if character.is_ascii() && character != '\x7f' {
        output.push(character);
    } else {
        for unit in character.encode_utf16(&mut [0; 2]).iter() {
            output.push_str(&format!("\\u{unit:04x}"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_has_the_layout_of_python() {
        let source = concat!(
            r#"{"z":[],"a":{ },"text":"é\u0001\"{[,: \\","list":[1.50, {"n":-0.0,"#,
            "\"big\":18446744073709551616}\n,[\t]],\"\u{1f4dd}\u{7f}\":null}"
        );
        let expected = r#"{
  "z": [],
  "a": {},
  "text": "\u00e9\u0001\"{[,: \\",
  "list": [
    1.50,
    {
      "n": -0.0,
      "big": 18446744073709551616
    },
    []
  ],
  "\ud83d\udcdd\u007f": null
}
"#;
        assert_eq!(indented(source), expected);
        assert_eq!(indented(expected), expected);
    }

    #[test]
    fn checksums_name_the_records_last() {
        let files = [Record {
            file: "dists/trixie/Release".to_owned(),
            sha256: "a".repeat(64),
            bytes: 1,
        }];
        let records = [("unsigned-manifest.json", "b"), ("manifest.json", "c")];
        let expected = format!(
            "{}  repository/dists/trixie/Release\nb  unsigned-manifest.json\nc  manifest.json\n",
            "a".repeat(64)
        );
        assert_eq!(checksums(&files, records), expected);
    }
}

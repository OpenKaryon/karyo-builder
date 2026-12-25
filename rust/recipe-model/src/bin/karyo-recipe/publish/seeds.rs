// SPDX-License-Identifier: GPL-3.0-or-later
//! The files that a recipe takes from the secrets, and the binding to their plan.
//!
//! The installed system compares the binding with its own plan. Both therefore need the
//! same bytes as Python's `json.dumps`.
use std::ffi::OsStr;
use std::fs::File;
use std::io::{self, Write};
use std::os::unix::fs::MetadataExt;

use karyo_recipe_model::render_normalized;
use rustix::fs::{openat, Dir, Mode, OFlags};
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};

use super::{locate, private};
use crate::secrets::{Entry, Secrets};
use crate::{plans, Failure, Recipe, DEFECT};

const BINDING: &str = "binding.json";

const PUBLIC: &str = "Public installations cannot export seeds";
const UNDECLARED: &str = "No external files are declared";

/// Writes all selected values and the binding, and returns the number of values.
///
/// The secrets are opened only for a recipe that needs them, and every value is checked
/// before the first file is created.
pub(super) fn export(recipe: &OsStr, secrets: &OsStr, stage: &OsStr) -> Result<usize, Failure> {
    let recipe = Recipe::read(recipe)?;
    if !recipe.checked.confidential {
        return Err(Failure::new(PUBLIC));
    }
    let normalized = render_normalized(&recipe.document, &recipe.checked)?;
    let (plan, normalized) = plans::runtime(&normalized)?;
    let seeds = selection(&plan, &normalized).ok_or_else(|| Failure::new(DEFECT))?;
    if seeds.is_empty() {
        return Err(Failure::new(UNDECLARED));
    }
    let binding = binding(&plan, &seeds).map_err(|_| Failure::new(DEFECT))?;
    let stage = Stage::open(stage)?;
    let secrets = Secrets::read(secrets, seeds.iter().map(|seed| &seed.entry))?;
    for seed in &seeds {
        stage.store(&seed.name, &secrets.payload(&seed.entry)?)?;
    }
    // The binding comes last, so an incomplete directory never has one.
    stage.store(BINDING, &binding)?;
    Ok(seeds.len())
}

/// One file of the export.
struct Seed {
    name: String,
    entry: Entry,
}

/// Lists the external files of the plan and then its launch inventories.
///
/// The plan does not repeat the references, which are at the same position in the recipe.
/// `None` means that the two do not belong together.
fn selection(plan: &Value, recipe: &Value) -> Option<Vec<Seed>> {
    let planned = plan["files"].as_array()?;
    let declared = recipe["files"].as_array()?;
    if planned.len() != declared.len() {
        return None;
    }
    let mut seeds = Vec::new();
    for (file, declaration) in planned.iter().zip(declared) {
        let source = &declaration["value"];
        let external = file["external"] == true;
        if external != source.get("secret").is_some() {
            return None;
        }
        if external {
            let encoding = match source.get("encoding") {
                Some(encoding) => Some(encoding.as_str()?),
                None => None,
            };
            seeds.push(Seed {
                name: file["payload"].as_str()?.to_owned(),
                entry: Entry::file(source["secret"].as_str()?, encoding)?,
            });
        }
    }
    for user in plan["users"].as_array()? {
        for workspace in user["workspaces"].as_array()? {
            if workspace.get("vpn_chain").is_some() {
                let (user, workspace) = (user["id"].as_str()?, workspace["id"].as_str()?);
                seeds.push(Seed {
                    name: format!("chain-{user}.{workspace}.json"),
                    entry: Entry::chain(user, workspace),
                });
            }
        }
    }
    let valid = |seed: &Seed| is_basename(&seed.name) && seed.name != BINDING;
    seeds.iter().all(valid).then_some(seeds)
}

/// Whether a generated name stays in its directory. It also cannot begin with a dot.
fn is_basename(name: &str) -> bool {
    name.starts_with(|first: char| first.is_ascii_alphanumeric())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
}

/// Returns the content of `binding.json`: the checksum of the plan and the file names.
fn binding(plan: &Value, seeds: &[Seed]) -> serde_json::Result<Vec<u8>> {
    /// The fields have the order of their names, by which Python sorts them.
    #[derive(Serialize)]
    struct Binding<'a> {
        files: Vec<&'a str>,
        plan: String,
        schema: u32,
    }

    let mut canonical = Vec::new();
    write_canonical(&mut canonical, plan)?;
    canonical.push(b'\n');
    let mut output = serde_json::to_vec_pretty(&Binding {
        files: seeds.iter().map(|seed| seed.name.as_str()).collect(),
        plan: format!("{:x}", Sha256::digest(&canonical)),
        schema: 1,
    })?;
    output.push(b'\n');
    Ok(output)
}

/// Appends the bytes of Python's `json.dumps(value, sort_keys=True, ensure_ascii=False)`.
///
/// Only a float could look different, and no field of a plan accepts one.
fn write_canonical(output: &mut Vec<u8>, value: &Value) -> serde_json::Result<()> {
    match value {
        Value::Array(items) => {
            output.push(b'[');
            for (position, item) in items.iter().enumerate() {
                if position > 0 {
                    output.extend_from_slice(b", ");
                }
                write_canonical(output, item)?;
            }
            output.push(b']');
        }
        Value::Object(fields) => {
            // Another crate could enable the feature of serde_json that keeps the order.
            let mut fields: Vec<_> = fields.iter().collect();
            fields.sort_unstable_by(|(one, _), (other, _)| one.cmp(other));
            output.push(b'{');
            for (position, (name, value)) in fields.into_iter().enumerate() {
                if position > 0 {
                    output.extend_from_slice(b", ");
                }
                serde_json::to_writer(&mut *output, name)?;
                output.extend_from_slice(b": ");
                write_canonical(output, value)?;
            }
            output.push(b'}');
        }
        _ => serde_json::to_writer(output, value)?,
    }
    Ok(())
}

/// An open, private and initially empty directory. Renaming it does not redirect files.
struct Stage {
    directory: File,
    owner: u32,
}

impl Stage {
    fn open(path: &OsStr) -> Result<Self, Failure> {
        let (parent, name) = locate(path)?;
        let directory = private(&parent, &name)?;
        require_empty(&directory)?;
        let owner = directory.metadata()?.uid();
        Ok(Self { directory, owner })
    }

    /// Creates a file that only its owner can access. An existing name is an error, even
    /// if it is a link.
    fn store(&self, name: &str, data: &[u8]) -> io::Result<()> {
        let flags =
            OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let file = openat(&self.directory, name, flags, Mode::from_raw_mode(0o600))?;
        let mut file = File::from(file);
        let status = file.metadata()?;
        // The new file belongs to this process, and so must the directory around it.
        if status.uid() != self.owner || status.mode() & 0o177 != 0 {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        file.write_all(data)
    }
}

fn require_empty(directory: &File) -> io::Result<()> {
    for entry in Dir::read_from(directory)? {
        let entry = entry?;
        let name = entry.file_name().to_bytes();
        if name != b"." && name != b".." {
            return Err(io::ErrorKind::AlreadyExists.into());
        }
    }
    Ok(())
}

/// `tests/publish.rs` runs the program with files and sockets.
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn canonical(value: &Value) -> String {
        let mut output = Vec::new();
        write_canonical(&mut output, value).unwrap();
        String::from_utf8(output).unwrap()
    }

    fn names(plan: &Value, recipe: &Value) -> Option<Vec<String>> {
        let seeds = selection(plan, recipe)?;
        Some(seeds.into_iter().map(|seed| seed.name).collect())
    }

    #[test]
    fn a_plan_has_the_spelling_of_python() {
        let value = json!({
            "z": [], "a": {}, "é": [1, true, null, "\"\\\n\u{1b}\u{7f}é\u{2028}"],
            "\u{ffff}": 1, "\u{1f4dd}": 2, "B": {"b": 1, "a": [[], [2]]},
        });
        let expected = concat!(
            r#"{"B": {"a": [[], [2]], "b": 1}, "a": {}, "z": [], "#,
            r#""é": [1, true, null, "\"\\\n\u001b"#,
            "\u{7f}é\u{2028}\"], \"\u{ffff}\": 1, \"\u{1f4dd}\": 2}"
        );
        assert_eq!(canonical(&value), expected);
    }

    #[test]
    fn files_come_before_inventories_in_the_order_of_the_plan() {
        let plan = json!({
            "files": [{"payload": "file-0"}, {"payload": "file-1", "external": true},
                      {"payload": "file-2", "external": true}],
            "users": [
                {"id": "b", "workspaces": [{"id": "z"}, {"id": "y", "vpn_chain": {}},
                                           {"id": "x", "vpn_chain": {}}]},
                {"id": "a", "workspaces": [{"id": "w", "vpn_chain": {}}]}],
        });
        let recipe = json!({"files": [
            {"value": {"json": null}},
            {"value": {"secret": "service.token"}},
            {"value": {"secret": "service.settings", "encoding": "json"}},
        ]});
        let expected = [
            "file-1",
            "file-2",
            "chain-b.y.json",
            "chain-b.x.json",
            "chain-a.w.json",
        ];
        assert_eq!(
            names(&plan, &recipe),
            Some(expected.map(str::to_owned).to_vec())
        );
    }

    #[test]
    fn a_plan_of_another_recipe_or_with_an_unsafe_name_is_refused() {
        let plan = |file: Value| json!({"files": [file], "users": []});
        let external = |name: &str| plan(json!({"payload": name, "external": true}));
        let secret = json!({"files": [{"value": {"secret": "service.token"}}]});
        let inline = json!({"files": [{"value": {"text": "inline"}}]});
        assert!(names(&external("file-0"), &secret).is_some());
        assert_eq!(names(&external("file-0"), &inline), None);
        assert_eq!(names(&external("file-0"), &json!({"files": []})), None);
        assert_eq!(names(&plan(json!({"payload": "file-0"})), &secret), None);
        for name in [
            "",
            ".",
            "..",
            "../a",
            "/a",
            "a/b",
            ".a",
            "a\0",
            "binding.json",
        ] {
            assert_eq!(names(&external(name), &secret), None, "{name:?}");
        }
    }
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Compiles a captured recipe into the plans of an image, a repository and a runtime.
//!
//! ```text
//! karyo-recipe compile-tree STAGE
//! ```
//!
//! STAGE is a new private directory, which already has the repository inputs. The request
//! passes through the socket pair at standard output: its length as four bytes in
//! big-endian order, and one JSON object with the fields of [`Request`]. The answer is
//! `OK` with a line feed, once all files are complete. After a failure the caller must
//! remove STAGE, because it can have some of the files.
//!
//! A file from the external secrets appears in the plans only as an external payload. No
//! output has its value or the name of its field.
use std::ffi::OsString;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;

use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use super::{lexical, Failure, ARGUMENTS, DEFECT};

#[path = "plans/embedded.rs"]
mod embedded;
#[path = "plans/folder.rs"]
mod folder;

use folder::Folder;

const MAX_REQUEST: u32 = 64 * 1024 * 1024;
const MAX_PAYLOAD: usize = 1024 * 1024;
const ACCEPTED: &[u8] = b"OK\n";

const PUBLIC: &str = "Public images cannot request external credentials";
const LIMIT: &str = "Provisioned file exceeds its limit";

/// Unit names are data for the generic runtime, so this script has no configuration.
const HOOK: &[u8] = b"#!/bin/sh\nset -eu\n/usr/sbin/karyo-linux-composition apply-system\n";

/// What Builder has verified and captured for one distribution.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request<'a> {
    /// The normalized recipe. Embedded JSON has the number format of Python.
    #[serde(borrow)]
    recipe: &'a RawValue,
    /// The image recipe of the base.
    base: Map<String, Value>,
    /// The selectors of all captured and deferred packages.
    selected: Vec<String>,
    /// The foreign architectures of the recipe and the base.
    foreign: Vec<String>,
    /// The files that the repository stage reads.
    inputs: Vec<Input>,
    /// The captured commit of the base.
    revision: String,
    /// The SHA256 of the capture manifest.
    digest: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Input {
    path: String,
    sha256: String,
}

pub(super) fn run(args: &[OsString], mut stream: UnixStream) -> Result<(), Failure> {
    let [stage] = args else {
        return Err(Failure::new(ARGUMENTS));
    };
    let data = receive(&mut stream)?;
    // An error of serde_json could quote the recipe.
    let request: Request = serde_json::from_slice(&data).map_err(|_| malformed())?;
    compile(&Folder::stage(&lexical(stage))?, &request)?;
    stream.write_all(ACCEPTED)?;
    Ok(())
}

/// Returns the runtime plan of a normalized recipe, and the recipe itself.
///
/// The recipe has null in place of the JSON that its files embed, because a `Value`
/// cannot hold every number. No other value differs.
pub(super) fn runtime(normalized: &[u8]) -> Result<(Value, Value), Failure> {
    let (recipe, _) = embedded::separate(normalized)?;
    Ok((plan(&recipe)?, recipe))
}

fn receive(stream: &mut UnixStream) -> Result<Vec<u8>, Failure> {
    let mut size = [0; 4];
    stream.read_exact(&mut size)?;
    let size = u32::from_be_bytes(size);
    if size > MAX_REQUEST {
        return Err(malformed());
    }
    let mut data = Vec::new();
    stream.take(size.into()).read_to_end(&mut data)?;
    if data.len() as u64 != u64::from(size) {
        return Err(malformed());
    }
    Ok(data)
}

fn compile(stage: &Folder, request: &Request) -> Result<(), Failure> {
    let (recipe, embedded) = embedded::separate(request.recipe.get().as_bytes())?;
    let system = field(&recipe, "system")?;
    // Form every plan before the first file is written.
    let plan = plan(&recipe)?;
    let image = image(request, system)?;
    let repository = repository(request, system)?;
    let build = build(request, &recipe, &plan)?;
    let modules = modules(system)?;
    let services = json!({"schema": 1, "masked_services": field(system, "masked_services")?});

    stage.write("image.json", &encoded(&image)?, 0o600)?;
    stage.write("repository.json", &encoded(&repository)?, 0o600)?;
    stage.write("build.json", &encoded(&build)?, 0o600)?;

    // A closed build workspace must not make ordinary image directories private:
    // live-build preserves directory modes when it merges includes.chroot.
    let overlay = stage.create("overlay", 0o700)?;
    let etc = overlay
        .create("includes.chroot", 0o755)?
        .create("etc", 0o755)?;
    let composition = etc
        .create("karyo-linux", 0o755)?
        .create("composition", 0o700)?;
    composition.write("plan.json", &encoded(&plan)?, 0o600)?;
    composition.write("system.json", &encoded(&services)?, 0o600)?;
    write_payloads(&composition, list(&recipe, "files")?, &embedded)?;
    if !modules.is_empty() {
        let folder = etc.create("modules-load.d", 0o755)?;
        folder.write("karyo-composition.conf", modules.as_bytes(), 0o644)?;
    }
    overlay
        .create_default("hooks")?
        .create_default("live")?
        .write("0930-karyo-composition.hook.chroot", HOOK, 0o755)?;
    Ok(())
}

/// Writes the files whose content is part of the recipe, one at a time.
fn write_payloads(
    composition: &Folder,
    files: &[Value],
    embedded: &[Option<&RawValue>],
) -> Result<(), Failure> {
    // Without such a file, there is no directory for them either.
    let mut folder = None;
    for (index, (file, json)) in files.iter().zip(embedded).enumerate() {
        let source = field(file, "value")?;
        if source.get("secret").is_some() {
            continue;
        }
        let data = match json {
            Some(json) => embedded::encoded(json)?,
            None => text(source, "text")?.as_bytes().to_vec(),
        };
        if data.len() > MAX_PAYLOAD {
            return Err(Failure::new(LIMIT));
        }
        if folder.is_none() {
            folder = Some(composition.create("payload", 0o700)?);
        }
        if let Some(folder) = &folder {
            folder.write(&payload_name(index), &data, 0o600)?;
        }
    }
    Ok(())
}

/// The name of a payload depends only on its position, never on a field.
fn payload_name(index: usize) -> String {
    format!("file-{index}")
}

/// Passwords are chosen on the installed system and are never part of this plan.
fn plan(recipe: &Value) -> Result<Value, Failure> {
    let system = field(recipe, "system")?;
    let mut schema = 1;
    let mut users = list(recipe, "users")?.to_vec();
    for user in &mut users {
        let id = text(user, "id")?.to_owned();
        let workspaces = user.get_mut("workspaces").and_then(Value::as_array_mut);
        for workspace in workspaces.ok_or_else(malformed)? {
            let role = application_role(&id, text(workspace, "id")?);
            let fields = workspace.as_object_mut().ok_or_else(malformed)?;
            // Older installers must reject a protected plan in its entirety.
            if fields.contains_key("vpn_chain") {
                schema = 2;
            }
            fields.insert("application_role".to_owned(), Value::String(role));
        }
    }
    let mut files = Vec::new();
    for (index, file) in list(recipe, "files")?.iter().enumerate() {
        let mut binding = Map::new();
        for name in ["user", "workspace", "target"] {
            binding.insert(name.to_owned(), field(file, name)?.clone());
        }
        binding.insert("payload".to_owned(), Value::String(payload_name(index)));
        if field(file, "value")?.get("secret").is_some() {
            if field(recipe, "confidential")?.as_bool() != Some(true) {
                return Err(Failure::new(PUBLIC));
            }
            binding.insert("external".to_owned(), Value::Bool(true));
        }
        files.push(Value::Object(binding));
    }
    Ok(json!({
        "schema": schema,
        "users": users,
        "files": files,
        "application_visibility": {
            "hidden_launchers": field(system, "hidden_launchers")?,
            "hidden_autostart": field(system, "hidden_autostart")?,
            "hidden_packages": field(system, "hidden_application_packages")?,
        },
        "extensions": field(recipe, "extensions")?,
    }))
}

/// A cosmetic identity in the catalog, never one for authorization or networks.
fn application_role(user: &str, workspace: &str) -> String {
    let digest = format!("{:x}", Sha256::digest(format!("{user}\0{workspace}")));
    format!("w_{}", &digest[..24])
}

/// Returns the image recipe of the base with the selections of this distribution.
fn image(request: &Request, system: &Value) -> Result<Value, Failure> {
    let base = request.base.get("archive_areas").and_then(Value::as_array);
    let base = base.ok_or_else(malformed)?;
    let mut areas: Vec<Value> = Vec::new();
    for area in base.iter().chain(list(system, "archive_areas")?) {
        if !areas.contains(area) {
            areas.push(area.clone());
        }
    }
    let mut image = request.base.clone();
    for (name, value) in [
        ("packages", json!(request.selected)),
        ("version", field(system, "version")?.clone()),
        ("archive_areas", Value::Array(areas)),
        ("foreign_architectures", json!(request.foreign)),
    ] {
        image.insert(name.to_owned(), value);
    }
    Ok(Value::Object(image))
}

fn repository(request: &Request, system: &Value) -> Result<Value, Failure> {
    let base = |name: &str| request.base.get(name).ok_or_else(malformed);
    let name = field(system, "name")?;
    Ok(json!({
        "schema": 1,
        "codename": base("distribution")?,
        "architecture": base("architecture")?,
        "foreign_architectures": request.foreign,
        "component": "main",
        "origin": name,
        "label": name,
        "validity": {"kind": "installation-media"},
        "inputs": request.inputs,
    }))
}

fn build(request: &Request, recipe: &Value, plan: &Value) -> Result<Value, Failure> {
    Ok(json!({
        "schema": 1,
        "kind": "prepared-distribution",
        "confidential": field(recipe, "confidential")?,
        "configuration": "source.git",
        "revision": request.revision,
        "input_manifest_sha256": request.digest,
        // The public fingerprint, or null.
        "signing_key": field(recipe, "output")?.get("signing_key"),
        "runtime": {
            "package": "karyo-linux-composition",
            "schema": field(plan, "schema")?,
        },
    }))
}

/// Returns the lines of a file for `modules-load.d`.
fn modules(system: &Value) -> Result<String, Failure> {
    let mut lines = String::new();
    for module in list(system, "modules")? {
        lines.push_str(module.as_str().ok_or_else(malformed)?);
        lines.push('\n');
    }
    Ok(lines)
}

/// Returns the bytes of Python's `json.dumps(value, sort_keys=True,
/// ensure_ascii=False, indent=2)` and a line feed.
///
/// The keys of a `Value` are sorted by code point, and the only numbers in the plans are
/// small integers.
fn encoded(value: &Value) -> Result<Vec<u8>, Failure> {
    let mut data = serde_json::to_vec_pretty(value).map_err(|_| Failure::new(DEFECT))?;
    data.push(b'\n');
    Ok(data)
}

/// The caller has checked the recipe, so only a defect or another caller gets this.
fn malformed() -> Failure {
    Failure::new(ARGUMENTS)
}

fn field<'a>(value: &'a Value, name: &str) -> Result<&'a Value, Failure> {
    value.get(name).ok_or_else(malformed)
}

fn list<'a>(value: &'a Value, name: &str) -> Result<&'a [Value], Failure> {
    let items = field(value, name)?.as_array();
    items.map(Vec::as_slice).ok_or_else(malformed)
}

fn text<'a>(value: &'a Value, name: &str) -> Result<&'a str, Failure> {
    field(value, name)?.as_str().ok_or_else(malformed)
}

/// `tests/plans.rs` runs the program, which writes the plans to files.
#[cfg(test)]
mod tests {
    use super::*;

    fn recipe(confidential: bool, files: &str) -> String {
        format!(
            r#"{{"users":[{{"workspaces":[{{"title":"Main","id":"main"}},
                {{"vpn_chain":{{"outer":"a"}},"id":"work"}}],"id":"owner"}}],
            "system":{{"hidden_launchers":["a.desktop"],"hidden_autostart":[],
                "hidden_application_packages":["example-tool"]}},
            "files":{files},"extensions":[],"confidential":{confidential}}}"#
        )
    }

    /// `Failure` has no `Debug`, so its results cannot be unwrapped.
    fn message<T>(result: Result<T, Failure>) -> String {
        match result {
            Ok(_) => panic!("the input must be refused"),
            Err(Failure(message)) => message,
        }
    }

    #[test]
    fn the_runtime_plan_does_not_depend_on_embedded_json() {
        let files = r#"[
            {"value":{"json":{"z":18446744073709551616,"$serde_json::private::RawValue":"["}},
             "user":"owner","workspace":"main","target":"a"},
            {"target":"b","value":{"encoding":"json","secret":"service.canary"},
             "user":"owner","workspace":"work"},
            {"target":"c","value":{"text":"canary"},"user":"owner","workspace":"main"}]"#;
        let Ok((plan, normalized)) = runtime(recipe(true, files).as_bytes()) else {
            panic!("the recipe is valid");
        };
        let role = |workspace| application_role("owner", workspace);
        assert_eq!(
            plan,
            json!({
                "schema": 2,
                "users": [{"id": "owner", "workspaces": [
                    {"id": "main", "title": "Main", "application_role": role("main")},
                    {"id": "work", "vpn_chain": {"outer": "a"}, "application_role": role("work")},
                ]}],
                "files": [
                    {"user": "owner", "workspace": "main", "target": "a", "payload": "file-0"},
                    {"user": "owner", "workspace": "work", "target": "b", "payload": "file-1",
                     "external": true},
                    {"user": "owner", "workspace": "main", "target": "c", "payload": "file-2"},
                ],
                "application_visibility": {"hidden_launchers": ["a.desktop"],
                    "hidden_autostart": [], "hidden_packages": ["example-tool"]},
                "extensions": [],
            })
        );
        assert_eq!(normalized["files"][0]["value"], json!({"json": null}));
        assert_eq!(
            normalized["files"][1]["value"],
            json!({"secret": "service.canary", "encoding": "json"})
        );
        // The recipe itself has not received the additions of the plan.
        let main = &normalized["users"][0]["workspaces"][0];
        assert_eq!(main, &json!({"id": "main", "title": "Main"}));
    }

    #[test]
    fn refusals_name_no_input() {
        let files = r#"[{"user":"owner","workspace":"main","target":"a",
            "value":{"secret":"canary"}}]"#;
        let public = recipe(false, files);
        assert_eq!(message(runtime(public.as_bytes())), PUBLIC);
        let incomplete = recipe(true, r#"[{"canary":1}]"#);
        for data in [
            "",
            "canary",
            "[]",
            "{}",
            r#"{"files":"canary"}"#,
            &incomplete,
        ] {
            assert_eq!(message(runtime(data.as_bytes())), ARGUMENTS, "{data}");
        }
        assert_eq!(message(runtime(b"{\"canary\":\"\xff\"}")), ARGUMENTS);
    }
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Checks a generated unsigned APT repository and writes its manifest and checksums.
//!
//! ```text
//! karyo-recipe record-repository STAGE
//! ```
//!
//! STAGE is the staging directory of Builder with the collected results of the SDK
//! container: `repository`, `environment.json`, `binary-inputs.json` and `build.log`. The
//! request passes through the socket pair at standard output: its length as four bytes in
//! big-endian order, and one JSON object with the fields of [`Request`]. The answer is `OK`
//! with a line feed, once `manifest.json` and `SHA256SUMS` are complete.
//!
//! The program does not give STAGE its final name. After any failure, Builder removes both
//! files, so that a retained directory cannot be mistaken for a successful result.
use std::ffi::{OsStr, OsString};
use std::fs::OpenOptions;
use std::io::{self, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;

use karyo_recipe_model::escape_json;
use rustix::fs::FileType;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::inputs::files::{transfer, Bounds, Directory, Fault};
use super::inputs::receive;
use super::{lexical, Failure, ARGUMENTS, DEFECT};

#[path = "repository/json.rs"]
mod json;

use json::Json;

const ACCEPTED: &[u8] = b"OK\n";
const MAX_RECORD: u64 = 64 * 1024 * 1024;
const MAX_FILES: usize = 256 * 1024;
const MAX_DEPTH: usize = 128;

const LINK: &str = "Repository artifacts must not contain symlinks";
const UNSIGNED: &str = "Repository stage must produce unsigned package indexes";
const NAME: &str = "Repository artifact names must be UTF-8 text";
const CHANGED: &str = "Repository output changed while it was recorded";
const LIMIT: &str = "Repository output exceeds its limit";
const RECORDS: &str = "Repository generation left an incomplete or invalid build record";
const RUNNER: &str = "Repository runner identity is missing or invalid; rebuild the SDK image";

/// What Builder knows about the run.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    builder_version: String,
    /// The immutable identity of the SDK image, not of the runner in it.
    image_id: String,
    recipe_sha256: String,
    /// The resolved recipe without its inputs.
    configuration: Json,
    inputs: Json,
}

/// The order of the fields is part of the format.
#[derive(Serialize)]
struct Manifest<'a> {
    schema: u8,
    kind: &'a str,
    status: &'a str,
    signatures: &'a str,
    builder_version: &'a str,
    recipe_sha256: &'a str,
    configuration: &'a Json,
    inputs: &'a Json,
    binary_inputs: Json,
    environment: Json,
    runner_sha256: String,
    build_log_sha256: String,
    validation: Validation,
    files: &'a [Record],
}

#[derive(Serialize)]
struct Validation {
    native_repository_check: &'static str,
    source_pgp_authentication: &'static str,
    apt_install: &'static str,
    signing: &'static str,
}

/// One file below `repository`.
#[derive(Serialize)]
struct Record {
    file: String,
    sha256: String,
    bytes: u64,
}

impl Record {
    fn is_signature(&self) -> bool {
        self.file.ends_with("/InRelease") || self.file.ends_with("/Release.gpg")
    }
}

pub(super) fn run(args: &[OsString], mut stream: UnixStream) -> Result<(), Failure> {
    let [stage] = args else {
        return Err(Failure::new(ARGUMENTS));
    };
    let request: Request = receive(&mut stream)?;
    let valid = request.image_id.starts_with("sha256:")
        && is_digest(&request.recipe_sha256)
        && matches!(
            (&request.configuration, &request.inputs),
            (Json::Fields(_), Json::List(_))
        );
    if !valid {
        return Err(Failure::new(ARGUMENTS));
    }
    record(&lexical(stage), &request)?;
    stream.write_all(ACCEPTED)?;
    Ok(())
}

fn record(path: &Path, request: &Request) -> Result<(), Failure> {
    let stage = Directory::open(path)?;
    let files = artifacts(&stage)?;
    if files.is_empty() || files.iter().any(Record::is_signature) {
        return Err(Failure::new(UNSIGNED));
    }
    let (environment, runner_sha256) = environment(&stage, &request.image_id)?;
    let manifest = Manifest {
        schema: 1,
        kind: "apt-repository",
        status: "success",
        signatures: "absent",
        builder_version: &request.builder_version,
        recipe_sha256: &request.recipe_sha256,
        configuration: &request.configuration,
        inputs: &request.inputs,
        binary_inputs: binary_inputs(&stage)?,
        environment,
        runner_sha256,
        build_log_sha256: log(&stage)?,
        validation: Validation {
            native_repository_check: "passed",
            source_pgp_authentication: "not-evaluated",
            apt_install: "not-run",
            signing: "separate-stage",
        },
        files: &files,
    };
    // These are the bytes of Python's `json.dumps(manifest, indent=2)` and a line feed.
    let text = serde_json::to_string_pretty(&manifest).map_err(|_| Failure::new(DEFECT))?;
    let mut text = escape_json(&text);
    text.push('\n');
    let mut checksums = String::new();
    for file in &files {
        checksums.push_str(&format!("{}  repository/{}\n", file.sha256, file.file));
    }
    checksums.push_str(&format!("{:x}  manifest.json\n", Sha256::digest(&text)));
    create(&path.join("manifest.json"), text.as_bytes())?;
    create(&path.join("SHA256SUMS"), checksums.as_bytes())?;
    Ok(())
}

/// Creates a file with the permissions of the umask. An existing name is an error.
fn create(path: &Path, data: &[u8]) -> io::Result<()> {
    let mut file = OpenOptions::new().write(true).create_new(true).open(path)?;
    file.write_all(data)
}

/// Lists all files of the repository in the order of their complete paths.
fn artifacts(stage: &Directory) -> Result<Vec<Record>, Failure> {
    let name = OsStr::new("repository");
    let mut files = Vec::new();
    match stage.kind(name) {
        Ok(FileType::Symlink) => return Err(Failure::new(LINK)),
        Ok(FileType::Directory) => walk(&stage.enter(name)?, "", 0, &mut files)?,
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    // The bytes of UTF-8 have the same order as the characters that Python compares.
    files.sort_by(|first, second| first.file.cmp(&second.file));
    Ok(files)
}

fn walk(
    directory: &Directory,
    prefix: &str,
    depth: usize,
    files: &mut Vec<Record>,
) -> Result<(), Failure> {
    if depth > MAX_DEPTH {
        return Err(Failure::new(LIMIT));
    }
    for name in directory.names()? {
        let kind = directory.kind(&name)?;
        if kind == FileType::Symlink {
            return Err(Failure::new(LINK));
        }
        let text = name.to_str().ok_or_else(|| Failure::new(NAME))?;
        let file = format!("{prefix}{text}");
        match kind {
            FileType::Directory => {
                walk(
                    &directory.enter(&name)?,
                    &format!("{file}/"),
                    depth + 1,
                    files,
                )?;
            }
            FileType::RegularFile => {
                if files.len() >= MAX_FILES {
                    return Err(Failure::new(LIMIT));
                }
                let identity = directory
                    .regular(&name)
                    .and_then(|file| transfer(&file, io::sink(), &Bounds::NONE))
                    .map_err(|fault| match fault {
                        Fault::System(error) => Failure::from(error),
                        _ => Failure::new(CHANGED),
                    })?;
                files.push(Record {
                    file,
                    sha256: identity.sha256,
                    bytes: identity.bytes,
                });
            }
            // Builder does not collect such files from the container in the first place.
            _ => {}
        }
    }
    Ok(())
}

/// Returns the environment with the identity of the image, and the identity of the runner.
///
/// The runner reports itself among the data of its environment. In the manifest it has its
/// own field, because the image contains it but does not have the same identity.
fn environment(stage: &Directory, image_id: &str) -> Result<(Json, String), Failure> {
    let Json::Fields(mut fields) = document(stage, "environment.json")? else {
        return Err(Failure::new(RECORDS));
    };
    // The container must not be able to state another image than the one that ran.
    if fields.iter().any(|(name, _)| name == "image_id") {
        return Err(Failure::new(RECORDS));
    }
    let position = fields.iter().position(|(name, _)| name == "runner_sha256");
    let runner = match position.map(|position| fields.remove(position)) {
        Some((_, Json::Text(runner))) if is_digest(&runner) => runner,
        _ => return Err(Failure::new(RUNNER)),
    };
    let image = ("image_id".to_owned(), Json::Text(image_id.to_owned()));
    fields.insert(0, image);
    Ok((Json::Fields(fields), runner))
}

fn binary_inputs(stage: &Directory) -> Result<Json, Failure> {
    match document(stage, "binary-inputs.json")? {
        Json::List(items) if items.iter().all(|item| matches!(item, Json::Fields(_))) => {
            Ok(Json::List(items))
        }
        _ => Err(Failure::new(RECORDS)),
    }
}

fn log(stage: &Directory) -> Result<String, Failure> {
    let identity = stage
        .regular(OsStr::new("build.log"))
        .and_then(|file| transfer(&file, io::sink(), &Bounds::NONE))
        .map_err(unusable)?;
    Ok(identity.sha256)
}

fn document(stage: &Directory, name: &str) -> Result<Json, Failure> {
    let bounds = Bounds {
        largest: MAX_RECORD,
        ..Bounds::NONE
    };
    let mut data = Vec::new();
    stage
        .regular(OsStr::new(name))
        .and_then(|file| transfer(&file, &mut data, &bounds))
        .map_err(unusable)?;
    // An error of serde_json could quote the data.
    serde_json::from_slice(&data).map_err(|_| Failure::new(RECORDS))
}

/// The container has succeeded, so an absent record is a defect of the SDK.
fn unusable(fault: Fault) -> Failure {
    match fault {
        Fault::System(error) if error.kind() != io::ErrorKind::NotFound => error.into(),
        Fault::Unsuitable => Failure::new(LIMIT),
        _ => Failure::new(RECORDS),
    }
}

fn is_digest(text: &str) -> bool {
    text.len() == 64
        && text
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

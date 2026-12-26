// SPDX-License-Identifier: GPL-3.0-or-later
//! The files that Builder captures, lists, checks and copies for one distribution.
//!
//! ```text
//! karyo-recipe inputs capture DIRECTORY TARGET   request: names to skip
//! karyo-recipe inputs inventory ROOT             no request
//! karyo-recipe inputs manifest ROOT              request: the expected SHA256
//! karyo-recipe inputs copy SOURCE TARGET         request: a list of {file, sha256}
//! karyo-recipe inputs snapshot SOURCE TARGET     request: signed manifest SHA256
//! karyo-recipe inputs previous SOURCE            request: publication manifest SHA256
//! karyo-recipe inputs retain SOURCE SITE         request: publication manifest SHA256
//! ```
//!
//! Requests and answers pass through the socket pair at standard output. Each is a
//! length as four bytes in big-endian order and as many bytes of data: JSON, except for
//! `manifest`, `snapshot` and `previous`, which return the exact bytes of a file. An answer is sent
//! only after the whole operation has succeeded.
use std::collections::HashMap;
use std::ffi::{OsStr, OsString};
use std::fs;
use std::io::{self, Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::net::UnixStream;
use std::path::Path;

use rustix::fs::FileType;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

use super::{Failure, ARGUMENTS};

#[path = "inputs/files.rs"]
pub(super) mod files;

#[path = "inputs/archive.rs"]
mod archive;

use files::{transfer, Bounds, Directory, Fault, Identity};

/// The limit of a request, an answer and a manifest.
const MAX_MESSAGE: u32 = 64 * 1024 * 1024;
const MAX_FILES: usize = 256 * 1024;
const MAX_DEPTH: usize = 128;
/// The rules for one local package or source archive.
const INPUT: Bounds = Bounds {
    smallest: 1,
    largest: 8 * 1024 * 1024 * 1024,
    single_link: true,
};

const INPUT_NAME: &str = "Local package input requires a canonical basename";
const INPUT_LINK: &str = "Vendor input paths must not traverse symlinks or junctions";
const INPUT_FILE: &str = "Vendor input must be a bounded single-link regular file";
const INPUT_CHANGED: &str = "Vendor input changed during capture";
const INPUT_TRUNCATED: &str = "Vendor input was truncated during capture";
const INPUT_GROWN: &str = "Vendor input grew during capture";
const INPUT_DIGEST: &str = "Vendor input SHA256 mismatch";
const ROOT_LINK: &str = "Captured distribution files must not be links";
const ROOT_FILE: &str = "Captured distribution inputs must be regular files and directories";
const NESTED_LINK: &str = "Repository artifacts must not contain symlinks";
const FILE_NAME: &str = "Distribution input file names must be UTF-8 text";
const FILES_CHANGED: &str = "Distribution input data changed after capture";
const FILES_LIMIT: &str = "Distribution input files exceed their limit";
const MANIFEST: &str = "Distribution input manifest differs from the selected digest";
const MANIFEST_LIMIT: &str = "Distribution input manifest exceeds its limit";
const PACKAGE_PATH: &str = "Package input requires a canonical relative path";
const PACKAGE_NAME: &str = "Repository inputs require distinct basenames";
const PACKAGE_CHANGED: &str = "Package input changed during preparation";
const SIGNED: &str = "Signed repository manifest SHA256 does not match the selected input";
const UNSIGNED: &str = "Image input must be a signed Builder repository snapshot";
const TARGET: &str = "The signed archive must target trixie amd64";
const CHANGED: &str = "Repository payload changed after signing";
const COPY: &str = "Repository changed during image capture";
const PREVIOUS: &str = "Previous publication manifest does not match the selected input";
const NOT_SITE: &str = "Previous input must be a prepared APT publication";
const MODIFIED: &str = "Previous publication changed after preparation";
const CONFLICT: &str = "A retained package path has conflicting contents";
const RETENTION: &str = "Previous publication changed during retention";
const FUTURE: &str = "Previous release metadata has a future modification time";

/// One file as Builder records it. The order of the fields is part of the answer.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Record {
    file: String,
    sha256: String,
    bytes: u64,
}

impl Record {
    fn new(file: String, identity: Identity) -> Self {
        Self {
            file,
            sha256: identity.sha256,
            bytes: identity.bytes,
        }
    }
}

/// A recorded input that belongs to the repository.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Selected {
    file: String,
    sha256: String,
}

pub(super) fn run(args: &[OsString], mut stream: UnixStream) -> Result<(), Failure> {
    let answer = match args {
        [operation, directory, target] if operation == "capture" => {
            let skipped: Vec<String> = receive(&mut stream)?;
            encode(&capture(Path::new(directory), Path::new(target), &skipped)?)?
        }
        [operation, root] if operation == "inventory" => encode(&inventory(Path::new(root))?)?,
        [operation, root] if operation == "manifest" => {
            let expected: String = receive(&mut stream)?;
            manifest(Path::new(root), &expected)?
        }
        [operation, source, target] if operation == "copy" => {
            let selected: Vec<Selected> = receive(&mut stream)?;
            encode(&copy(Path::new(source), Path::new(target), &selected)?)?
        }
        [operation, source, target] if operation == "snapshot" => {
            archive::snapshot(Path::new(source), Path::new(target), receive(&mut stream)?)?
        }
        [operation, source] if operation == "previous" => {
            archive::previous(Path::new(source), receive(&mut stream)?)?
        }
        [operation, source, site] if operation == "retain" => encode(&archive::retain(
            Path::new(source),
            Path::new(site),
            receive(&mut stream)?,
        )?)?,
        _ => return Err(Failure::new(ARGUMENTS)),
    };
    send(&mut stream, &answer)
}

pub(super) fn receive<T: DeserializeOwned>(stream: &mut UnixStream) -> Result<T, Failure> {
    let mut size = [0; 4];
    stream.read_exact(&mut size)?;
    let size = u32::from_be_bytes(size);
    if size > MAX_MESSAGE {
        return Err(Failure::new(ARGUMENTS));
    }
    let mut data = Vec::new();
    stream.take(size.into()).read_to_end(&mut data)?;
    // A shorter request is incomplete, even if its data happens to be valid.
    if data.len() as u64 != u64::from(size) {
        return Err(Failure::new(ARGUMENTS));
    }
    serde_json::from_slice(&data).map_err(|_| Failure::new(ARGUMENTS))
}

fn encode(records: &[Record]) -> Result<Vec<u8>, Failure> {
    Ok(serde_json::to_vec(records).map_err(io::Error::from)?)
}

fn send(stream: &mut UnixStream, answer: &[u8]) -> Result<(), Failure> {
    let size = u32::try_from(answer.len())
        .ok()
        .filter(|size| *size <= MAX_MESSAGE)
        .ok_or_else(|| Failure::new(FILES_LIMIT))?;
    stream.write_all(&size.to_be_bytes())?;
    stream.write_all(answer)?;
    Ok(())
}

/// Keeps errors of the system apart from files that were changed or replaced.
pub(super) fn refused(fault: Fault, message: &str) -> Failure {
    match fault {
        Fault::System(error) => error.into(),
        _ => Failure::new(message),
    }
}

/// Copies every package and source file that lies directly in the local directory.
fn capture(directory: &Path, target: &Path, skipped: &[String]) -> Result<Vec<Record>, Failure> {
    // A link in the path matters only if there is a file to capture, so list it anyway.
    let (source, linked) = match Directory::without_links(directory)? {
        Some(source) => (source, false),
        None => (Directory::follow(directory)?, true),
    };
    let target = Directory::open(target)?;
    let mut records = Vec::new();
    for name in source.names()? {
        let text = name.to_str();
        if name.as_bytes().starts_with(b".")
            || text.is_some_and(|text| skipped.iter().any(|item| item == text))
        {
            continue;
        }
        let text = text
            .filter(|text| is_canonical(text))
            .ok_or_else(|| Failure::new(INPUT_NAME))?;
        if linked || source.kind(&name)? == FileType::Symlink {
            return Err(Failure::new(INPUT_LINK));
        }
        let file = source
            .regular(&name)
            .map_err(|fault| refused(fault, INPUT_FILE))?;
        limit(&records)?;
        // Nothing states the checksum of a new input, so two reads have to agree.
        let identity = transfer(&file, io::sink(), &INPUT)
            .and_then(|read| target.store(&name, &file, &INPUT, &read.sha256))
            .map_err(|fault| {
                let message = match fault {
                    Fault::Unsuitable => INPUT_FILE,
                    Fault::Truncated => INPUT_TRUNCATED,
                    Fault::Grown => INPUT_GROWN,
                    Fault::Mismatch => INPUT_DIGEST,
                    _ => INPUT_CHANGED,
                };
                refused(fault, message)
            })?;
        records.push(Record::new(text.to_owned(), identity));
    }
    Ok(records)
}

fn is_canonical(name: &str) -> bool {
    name.starts_with(|first: char| first.is_ascii_alphanumeric())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b".+~_%-".contains(&byte))
}

fn limit(records: &[Record]) -> Result<(), Failure> {
    if records.len() < MAX_FILES {
        Ok(())
    } else {
        Err(Failure::new(FILES_LIMIT))
    }
}

/// Lists all captured files except for the source repository and the manifest itself.
fn inventory(root: &Path) -> Result<Vec<Record>, Failure> {
    let root = Directory::open(root)?;
    let mut records = Vec::new();
    for name in root.names()? {
        if name == "source.git" || name == "capture.json" {
            continue;
        }
        match root.kind(&name)? {
            FileType::Symlink => return Err(Failure::new(ROOT_LINK)),
            FileType::Directory => walk(&root.enter(&name)?, readable(&name)?, 1, &mut records)?,
            FileType::RegularFile => list(&root, &name, readable(&name)?.to_owned(), &mut records)?,
            _ => return Err(Failure::new(ROOT_FILE)),
        }
    }
    // The bytes of UTF-8 have the same order as the characters that Python compares.
    records.sort_by(|first, second| first.file.cmp(&second.file));
    Ok(records)
}

fn walk(
    directory: &Directory,
    path: &str,
    depth: usize,
    records: &mut Vec<Record>,
) -> Result<(), Failure> {
    if depth > MAX_DEPTH {
        return Err(Failure::new(FILES_LIMIT));
    }
    for name in directory.names()? {
        match directory.kind(&name)? {
            FileType::Symlink => return Err(Failure::new(NESTED_LINK)),
            FileType::Directory => {
                let path = format!("{path}/{}", readable(&name)?);
                walk(&directory.enter(&name)?, &path, depth + 1, records)?;
            }
            FileType::RegularFile => {
                let path = format!("{path}/{}", readable(&name)?);
                list(directory, &name, path, records)?;
            }
            // Inventories have never listed sockets or pipes, which the tools of APT
            // can leave behind. Nothing opens them, and a missing file is noticed.
            _ => {}
        }
    }
    Ok(())
}

fn list(
    directory: &Directory,
    name: &OsStr,
    path: String,
    records: &mut Vec<Record>,
) -> Result<(), Failure> {
    limit(records)?;
    let identity = directory
        .regular(name)
        .and_then(|file| transfer(&file, io::sink(), &Bounds::NONE))
        .map_err(|fault| refused(fault, FILES_CHANGED))?;
    records.push(Record::new(path, identity));
    Ok(())
}

fn readable(name: &OsStr) -> Result<&str, Failure> {
    name.to_str().ok_or_else(|| Failure::new(FILE_NAME))
}

/// Returns the manifest if exactly the returned bytes have the expected checksum.
fn manifest(root: &Path, expected: &str) -> Result<Vec<u8>, Failure> {
    let bounds = Bounds {
        largest: MAX_MESSAGE.into(),
        ..Bounds::NONE
    };
    let mut data = Vec::new();
    let identity = Directory::open(root)?
        .regular(OsStr::new("capture.json"))
        .and_then(|file| transfer(&file, &mut data, &bounds))
        .map_err(|fault| {
            let message = match fault {
                Fault::Unsuitable => MANIFEST_LIMIT,
                _ => MANIFEST,
            };
            refused(fault, message)
        })?;
    if identity.sha256 == expected {
        Ok(data)
    } else {
        Err(Failure::new(MANIFEST))
    }
}

/// Copies the recorded inputs into one new directory without their folders.
fn copy(source: &Path, target: &Path, selected: &[Selected]) -> Result<Vec<Record>, Failure> {
    // Check the whole list first, so that a refused one leaves no directory behind.
    let mut digests = HashMap::new();
    let mut chosen = Vec::new();
    for item in selected {
        let name = basename(&item.file).ok_or_else(|| Failure::new(PACKAGE_PATH))?;
        match digests.insert(name, item.sha256.as_str()) {
            None => chosen.push((name, item)),
            // Snapshots of different binaries may each carry their common source
            // closure. Capture already requires one input per binary package.
            Some(digest) if digest == item.sha256 && !is_binary(name) => {}
            Some(_) => return Err(Failure::new(PACKAGE_NAME)),
        }
    }
    let source = Directory::open(source)?;
    fs::create_dir(target)?;
    let target = Directory::open(target)?;
    let mut records = Vec::new();
    for (name, item) in chosen {
        let identity = source
            .descend(&item.file)
            .and_then(|file| target.store(OsStr::new(name), &file, &Bounds::NONE, &item.sha256))
            .map_err(|fault| refused(fault, PACKAGE_CHANGED))?;
        records.push(Record::new(name.to_owned(), identity));
    }
    Ok(records)
}

/// Returns the last part of a relative path that cannot leave its directory.
fn basename(path: &str) -> Option<&str> {
    let valid = |part: &str| !matches!(part, "" | "." | "..") && !part.contains('\0');
    if path.split('/').all(valid) {
        path.rsplit('/').next()
    } else {
        None
    }
}

/// Like `pathlib`, this sees no suffix in a name that consists only of ".deb".
fn is_binary(name: &str) -> bool {
    name.len() > ".deb".len() && name.ends_with(".deb")
}

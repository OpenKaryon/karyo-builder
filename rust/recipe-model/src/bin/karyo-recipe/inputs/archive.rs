// SPDX-License-Identifier: GPL-3.0-or-later
//! Capture signed repositories and retain the payload of an earlier publication.
//!
//! Names used to open files come from directory entries, never from the manifest.
//! Verify the source while copying it, then independently read back the destination.
use std::collections::HashMap;
use std::ffi::OsStr;
use std::fs::File;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use rustix::fs::FileType;
use serde::de::{value::MapAccessDeserializer, MapAccess, Visitor};
use serde::{Deserialize, Deserializer};

use super::files::{transfer, Bounds, Directory};
use super::{
    readable, refused, Failure, Record, CHANGED, CONFLICT, COPY, FILES_LIMIT, FUTURE, MAX_DEPTH,
    MAX_FILES, MAX_MESSAGE, MODIFIED, NESTED_LINK, NOT_SITE, PREVIOUS, RETENTION, SIGNED, TARGET,
    UNSIGNED,
};

const RELEASE: &str = "apt/dists/trixie/Release";

#[derive(Deserialize)]
struct Manifest {
    kind: String,
    status: String,
    signatures: Option<String>,
    configuration: Option<Object<Configuration>>,
    #[serde(deserialize_with = "records")]
    files: Vec<Record>,
}

// Serde also accepts positional arrays for structs. The manifest format and
// Python consumers require named fields, including for every inventory row.
struct Object<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: Deserializer<'de>>(input: D) -> Result<Self, D::Error> {
        struct Fields<T>(std::marker::PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for Fields<T> {
            type Value = Object<T>;
            fn expecting(&self, out: &mut std::fmt::Formatter) -> std::fmt::Result {
                out.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Self::Value, A::Error> {
                T::deserialize(MapAccessDeserializer::new(map)).map(Object)
            }
        }
        input.deserialize_map(Fields(std::marker::PhantomData))
    }
}

fn records<'de, D: Deserializer<'de>>(input: D) -> Result<Vec<Record>, D::Error> {
    let rows = Vec::<Object<Record>>::deserialize(input)?;
    Ok(rows.into_iter().map(|Object(row)| row).collect())
}

#[derive(Deserialize)]
struct Configuration {
    codename: String,
    architecture: String,
}

fn pinned(folder: &Directory, name: &str, digest: &str, message: &str) -> Result<Vec<u8>, Failure> {
    let mut bytes = Vec::new();
    let bounds = Bounds {
        largest: MAX_MESSAGE.into(),
        ..Bounds::NONE
    };
    let identity = folder
        .descend(name)
        .and_then(|file| transfer(&file, &mut bytes, &bounds))
        .map_err(|fault| refused(fault, message))?;
    if identity.sha256 != digest {
        return Err(Failure::new(message));
    }
    Ok(bytes)
}

fn parse(raw: &[u8], message: &str) -> Result<Manifest, Failure> {
    let Object(manifest): Object<Manifest> =
        serde_json::from_slice(raw).map_err(|_| Failure::new(message))?;
    if manifest.files.len() > MAX_FILES {
        return Err(Failure::new(FILES_LIMIT));
    }
    Ok(manifest)
}

pub(super) fn snapshot(source: &Path, target: &Path, digest: String) -> Result<Vec<u8>, Failure> {
    let root = Directory::open(source)?;
    let raw = pinned(&root, "manifest.json", &digest, SIGNED)?;
    let manifest = parse(&raw, UNSIGNED)?;
    if manifest.kind != "signed-apt-repository"
        || manifest.status != "success"
        || manifest.signatures.as_deref() != Some("verified")
    {
        return Err(Failure::new(UNSIGNED));
    }
    let Object(config) = manifest.configuration.ok_or_else(|| Failure::new(TARGET))?;
    if config.codename != "trixie" || config.architecture != "amd64" {
        return Err(Failure::new(TARGET));
    }
    let payload = root.enter(OsStr::new("repository"))?;
    let parent = Directory::without_links(target.parent().ok_or_else(|| Failure::new(COPY))?)?
        .ok_or_else(|| Failure::new(NESTED_LINK))?;
    let name = target.file_name().ok_or_else(|| Failure::new(COPY))?;
    let copy = parent.create_child(name)?;
    visit(
        &payload,
        &manifest.files,
        Destination::Snapshot(&copy),
        CHANGED,
    )?;
    visit(
        &parent.enter(name)?,
        &manifest.files,
        Destination::Check,
        COPY,
    )?;
    Ok(raw)
}

fn publication(source: &Path, digest: &str) -> Result<(Directory, Vec<Record>), Failure> {
    let root = Directory::open(source)?;
    let raw = pinned(&root, "manifest.json", digest, PREVIOUS)?;
    let manifest = parse(&raw, NOT_SITE)?;
    if manifest.kind != "apt-publication" || manifest.status != "prepared" {
        return Err(Failure::new(NOT_SITE));
    }
    if !manifest
        .files
        .windows(2)
        .all(|pair| pair[0].file < pair[1].file)
    {
        return Err(Failure::new(MODIFIED));
    }
    Ok((root.enter(OsStr::new("site"))?, manifest.files))
}

/// The caller checks the release dates before allowing any old payload to be copied.
/// Only return the exact bytes bound to the selected publication.
pub(super) fn previous(source: &Path, digest: String) -> Result<Vec<u8>, Failure> {
    let (site, files) = publication(source, &digest)?;
    let row = files
        .iter()
        .find(|row| row.file == RELEASE)
        .ok_or_else(|| Failure::new(MODIFIED))?;
    let data = pinned(&site, RELEASE, &row.sha256, MODIFIED)?;
    if data.len() as u64 != row.bytes {
        return Err(Failure::new(MODIFIED));
    }
    Ok(data)
}

pub(super) fn retain(source: &Path, site: &Path, digest: String) -> Result<Vec<Record>, Failure> {
    let (previous, files) = publication(source, &digest)?;
    let current = Directory::open(site)?;
    visit(&previous, &files, Destination::Retain(&current), MODIFIED)
}

#[derive(Clone, Copy)]
enum Destination<'a> {
    Snapshot(&'a Directory),
    Check,
    Retain(&'a Directory),
}

struct Inventory<'a> {
    pending: HashMap<&'a str, &'a Record>,
    retained: Vec<Record>,
    changed: &'static str,
}

fn visit(
    source: &Directory,
    files: &[Record],
    target: Destination<'_>,
    changed: &'static str,
) -> Result<Vec<Record>, Failure> {
    let mut inventory = Inventory {
        pending: files.iter().map(|row| (row.file.as_str(), row)).collect(),
        retained: Vec::new(),
        changed,
    };
    if inventory.pending.len() != files.len() {
        return Err(Failure::new(changed));
    }
    inventory.walk(source, "", 0, target)?;
    if !inventory.pending.is_empty() {
        return Err(Failure::new(changed));
    }
    inventory.retained.sort_by(|a, b| a.file.cmp(&b.file));
    Ok(inventory.retained)
}

impl Inventory<'_> {
    fn walk(
        &mut self,
        source: &Directory,
        prefix: &str,
        depth: usize,
        target: Destination<'_>,
    ) -> Result<(), Failure> {
        if depth > MAX_DEPTH {
            return Err(Failure::new(FILES_LIMIT));
        }
        for name in source.names()? {
            let path = format!("{prefix}{}", readable(&name)?);
            match source.kind(&name)? {
                FileType::Directory => {
                    let child = source.enter(&name)?;
                    let directory;
                    let next = if let Destination::Snapshot(out) = target {
                        directory = out.create_child(&name)?;
                        Destination::Snapshot(&directory)
                    } else {
                        target
                    };
                    self.walk(&child, &format!("{path}/"), depth + 1, next)?;
                }
                FileType::RegularFile => self.file(source, &name, path, target)?,
                FileType::Symlink => return Err(Failure::new(NESTED_LINK)),
                _ => return Err(Failure::new(self.changed)),
            }
        }
        if let Destination::Snapshot(out) = target {
            out.archive_mode(source)?;
        }
        Ok(())
    }

    fn file(
        &mut self,
        source: &Directory,
        name: &OsStr,
        path: String,
        target: Destination<'_>,
    ) -> Result<(), Failure> {
        let row = self
            .pending
            .remove(path.as_str())
            .ok_or_else(|| Failure::new(self.changed))?;
        let bounds = Bounds {
            smallest: row.bytes,
            largest: row.bytes,
            single_link: false,
        };
        let file = source
            .regular(name)
            .map_err(|fault| refused(fault, self.changed))?;
        let verify = |file: &File, message| {
            let identity =
                transfer(file, io::sink(), &bounds).map_err(|fault| refused(fault, message))?;
            if identity.sha256 == row.sha256 {
                Ok(())
            } else {
                Err(Failure::new(message))
            }
        };
        match target {
            Destination::Snapshot(directory) => {
                directory
                    .store_archive(name, &file, &bounds, &row.sha256)
                    .map_err(|fault| refused(fault, self.changed))?;
            }
            Destination::Retain(root) if should_retain(&path) => {
                let folder = retained_parent(root, &path)?;
                match folder.kind(name) {
                    Ok(FileType::RegularFile) => {
                        verify(&file, self.changed)?;
                        let existing = folder
                            .regular(name)
                            .map_err(|fault| refused(fault, CONFLICT))?;
                        verify(&existing, CONFLICT)?;
                    }
                    Err(e) if e.kind() == io::ErrorKind::NotFound => {
                        let identity = folder
                            .store(name, &file, &bounds, &row.sha256)
                            .map_err(|fault| refused(fault, self.changed))?;
                        let copy = folder
                            .regular(name)
                            .map_err(|fault| refused(fault, RETENTION))?;
                        verify(&copy, RETENTION)?;
                        self.retained.push(Record::new(path, identity));
                    }
                    Err(e) => return Err(e.into()),
                    _ => return Err(Failure::new(CONFLICT)),
                }
            }
            Destination::Retain(root)
                if matches!(
                    path.as_str(),
                    RELEASE | "apt/dists/trixie/InRelease" | "apt/dists/trixie/Release.gpg"
                ) =>
            {
                verify(&file, self.changed)?;
                let current = root
                    .descend(&path)
                    .map_err(|fault| refused(fault, RETENTION))?;
                refresh_metadata(&file, &current, row)?;
            }
            _ => verify(&file, self.changed)?,
        }
        Ok(())
    }
}

/// HTTP dates have one-second resolution. Two fast builds can otherwise give
/// different InRelease files the same Last-Modified and keep APT on an old index.
/// Only touch the new site's metadata, never its signed bytes or the source tree.
fn refresh_metadata(old: &File, new: &File, row: &Record) -> Result<(), Failure> {
    let before = old.metadata()?.mtime();
    let metadata = new.metadata()?;
    if metadata.nlink() != 1 {
        return Err(Failure::new(CONFLICT));
    }
    if before < 0 || metadata.mtime() > before {
        return Ok(());
    }
    let digest =
        transfer(new, io::sink(), &Bounds::NONE).map_err(|fault| refused(fault, RETENTION))?;
    if digest.sha256 == row.sha256 {
        return Ok(());
    }
    let next = UNIX_EPOCH + Duration::from_secs(before as u64 + 1);
    if let Ok(delay) = next.duration_since(SystemTime::now()) {
        // Never let a timestamp from an input make the build sleep indefinitely.
        if delay > Duration::from_secs(1) {
            return Err(Failure::new(FUTURE));
        }
        std::thread::sleep(delay);
    }
    new.set_modified(SystemTime::now())?;
    Ok(())
}

fn should_retain(path: &str) -> bool {
    path.starts_with("apt/pool/")
        || (path.starts_with("apt/dists/") && path.contains("/by-hash/SHA256/"))
}

/// Only visited names from the old tree can reach this function. Do not copy
/// arbitrary empty folders or follow links in the new site.
fn retained_parent(root: &Directory, path: &str) -> Result<Directory, Failure> {
    let mut folder = root.enter(OsStr::new("."))?;
    let (parents, _) = path
        .rsplit_once('/')
        .ok_or_else(|| Failure::new(CONFLICT))?;
    for part in parents.split('/') {
        let name = OsStr::new(part);
        folder = match folder.kind(name) {
            Ok(FileType::Directory) => folder.enter(name)?,
            Err(e) if e.kind() == io::ErrorKind::NotFound => folder.create_child(name)?,
            Err(e) => return Err(e.into()),
            _ => return Err(Failure::new(CONFLICT)),
        };
    }
    Ok(folder)
}

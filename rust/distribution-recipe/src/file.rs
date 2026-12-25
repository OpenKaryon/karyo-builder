// SPDX-License-Identifier: GPL-3.0-or-later
//! Captures one regular file that must not change between its checks.
use std::fs::{self, File, Metadata, OpenOptions};
use std::io::{self, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use crate::error::Error;
use crate::value::Value;
use crate::yaml::{load_yaml, MAX_BYTES};

#[cfg(test)]
mod tests;

/// Reads one document and returns its value with the exact bytes of the file.
///
/// The path must name a regular file with one link and at most `MAX_BYTES` bytes, not a
/// symbolic link. Its group and other users must have no permissions if it is private.
/// The bytes can be private too, so callers must keep them out of diagnostics.
pub fn read_yaml(path: &Path, private: bool) -> Result<(Value, Vec<u8>), Error> {
    let input = Input::check(path, private)?;
    let mut file = input.open()?;
    let raw = read_bounded(&mut file)?;
    input.verify(&file, Error::ChangedDuringCapture)?;
    drop(file);
    Ok((load_yaml(&raw)?, raw))
}

/// A path and the file that it named when it was checked.
struct Input {
    path: PathBuf,
    identity: Identity,
}

impl Input {
    fn check(path: &Path, private: bool) -> Result<Self, Error> {
        // Like pathlib, this drops a trailing slash, which would follow a link.
        let path: PathBuf = path.components().collect();
        let info = fs::symlink_metadata(&path).map_err(unreadable)?;
        if !info.is_file()
            || info.nlink() != 1
            || info.size() > MAX_BYTES as u64
            || private && info.mode() & 0o077 != 0
        {
            return Err(Error::File);
        }
        let identity = Identity::new(&info);
        Ok(Self { path, identity })
    }

    /// Opens the checked file. The flags matter if something else has replaced it.
    fn open(&self) -> Result<File, Error> {
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&self.path)
            .map_err(unreadable)?;
        self.verify(&file, Error::ChangedBeforeCapture)?;
        Ok(file)
    }

    fn verify(&self, file: &File, changed: Error) -> Result<(), Error> {
        let info = file.metadata().map_err(unreadable)?;
        if Identity::new(&info) == self.identity {
            Ok(())
        } else {
            Err(changed)
        }
    }
}

#[derive(Eq, PartialEq)]
struct Identity {
    device: u64,
    inode: u64,
    size: u64,
    modified: (i64, i64),
    /// The type and the permissions.
    mode: u32,
    links: u64,
}

impl Identity {
    fn new(info: &Metadata) -> Self {
        Self {
            device: info.dev(),
            inode: info.ino(),
            size: info.size(),
            modified: (info.mtime(), info.mtime_nsec()),
            mode: info.mode(),
            links: info.nlink(),
        }
    }
}

/// Reads at most one byte more than the limit, even if the file grows meanwhile.
fn read_bounded(file: &mut File) -> Result<Vec<u8>, Error> {
    let mut raw = Vec::new();
    file.take(MAX_BYTES as u64 + 1)
        .read_to_end(&mut raw)
        .map_err(unreadable)?;
    Ok(raw)
}

/// Keeps only the kind of the error.
fn unreadable(error: io::Error) -> Error {
    Error::Read(error.kind())
}

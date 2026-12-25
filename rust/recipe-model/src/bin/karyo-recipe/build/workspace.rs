// SPDX-License-Identifier: GPL-3.0-or-later
//! The retained directory of one build and what its stages leave there.
//!
//! Nothing here follows a link below the workspace, or removes a file.
use std::ffi::OsStr;
use std::fs::{self, DirBuilder, File, Metadata};
use std::io::{self, Read};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::Path;

use rustix::fs::{mkdirat, open, openat, statat, AtFlags, Dir, FileType, Mode, OFlags};

use super::super::Failure;

const INCOMPLETE: &str = "Distribution stage did not produce one complete retained result";

pub(super) fn incomplete() -> Failure {
    Failure::new(INCOMPLETE)
}

/// An open directory. Renaming it or a parent does not redirect later operations.
pub(super) struct Folder(File);

impl Folder {
    /// Creates the private workspace. Any existing name is an error, even a dangling link.
    pub(super) fn workspace(path: &Path) -> io::Result<Self> {
        if let Some(parent) = path.parent() {
            // As with Python, only the last directory is private.
            fs::create_dir_all(parent)?;
        }
        DirBuilder::new().mode(0o700).create(path)?;
        let folder = Self(File::from(open(path, Self::flags(), Mode::empty())?));
        if folder.0.metadata()?.mode() & 0o077 != 0 {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        Ok(folder)
    }

    fn flags() -> OFlags {
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC
    }

    /// Creates the output of a stage. Its permissions depend on the umask, but nobody else
    /// can enter the workspace.
    pub(super) fn create(&self, name: &str) -> io::Result<()> {
        mkdirat(&self.0, name, Mode::from_raw_mode(0o777))?;
        Ok(())
    }

    /// Opens a directory that a stage has left.
    pub(super) fn enter(&self, name: &str) -> Result<Self, Failure> {
        if self.kind(OsStr::new(name))? != FileType::Directory {
            return Err(incomplete());
        }
        let folder = openat(&self.0, name, Self::flags(), Mode::empty());
        Ok(Self(File::from(folder.map_err(io::Error::from)?)))
    }

    /// Returns the type of an entry itself, not of the target of a link.
    fn kind(&self, name: &OsStr) -> io::Result<FileType> {
        let status = statat(&self.0, name, AtFlags::SYMLINK_NOFOLLOW)?;
        Ok(FileType::from_raw_mode(status.st_mode))
    }

    pub(super) fn has(&self, name: &str) -> io::Result<bool> {
        match self.kind(OsStr::new(name)) {
            Ok(_) => Ok(true),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
            Err(error) => Err(error),
        }
    }

    /// Returns the name of the only directory. Hidden names belong to failed attempts, and
    /// other files are no results. A link could be one, so it makes the result ambiguous.
    pub(super) fn only_directory(&self) -> Result<String, Failure> {
        let mut found = None;
        for entry in Dir::read_from(&self.0).map_err(io::Error::from)? {
            let entry = entry.map_err(io::Error::from)?;
            let name = entry.file_name().to_bytes();
            if name.starts_with(b".") {
                continue;
            }
            match self.kind(OsStr::from_bytes(name))? {
                FileType::Directory if found.is_none() => {
                    found = Some(canonical(name).ok_or_else(incomplete)?);
                }
                FileType::Directory | FileType::Symlink => return Err(incomplete()),
                _ => {}
            }
        }
        found.ok_or_else(incomplete)
    }

    /// Reads a regular file that has at most this size and does not change meanwhile.
    pub(super) fn read(&self, name: &str, largest: u64) -> Result<Vec<u8>, Failure> {
        // Opening a device can have effects, so the type is checked before and after.
        if self.kind(OsStr::new(name))? != FileType::RegularFile {
            return Err(incomplete());
        }
        let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        let file = openat(&self.0, name, flags, Mode::empty()).map_err(io::Error::from)?;
        let file = File::from(file);
        let before = file.metadata()?;
        if !before.is_file() || before.size() > largest {
            return Err(incomplete());
        }
        let mut data = Vec::new();
        // One more byte shows that the file has grown.
        (&file).take(before.size() + 1).read_to_end(&mut data)?;
        if data.len() as u64 != before.size() || stamp(&file.metadata()?) != stamp(&before) {
            return Err(incomplete());
        }
        Ok(data)
    }
}

/// What every write to a file changes.
fn stamp(status: &Metadata) -> [i64; 4] {
    [
        status.mtime(),
        status.mtime_nsec(),
        status.ctime(),
        status.ctime_nsec(),
    ]
}

/// Accepts names that have no special meaning in a path, an option or a message.
fn canonical(name: &[u8]) -> Option<String> {
    let valid = name.first().is_some_and(u8::is_ascii_alphanumeric)
        && name
            .iter()
            .all(|byte| byte.is_ascii_alphanumeric() || b".+~_-".contains(byte));
    if valid {
        String::from_utf8(name.to_vec()).ok()
    } else {
        None
    }
}

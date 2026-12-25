// SPDX-License-Identifier: GPL-3.0-or-later
//! New files and directories below an open directory. Nothing follows a link or replaces
//! an existing name.
use std::fs::{File, Permissions};
use std::io::{self, Write};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::Path;

use rustix::fs::{mkdirat, open, openat, Mode, OFlags};

/// An open directory. Renaming it or a parent does not redirect later operations.
pub(super) struct Folder(File);

impl Folder {
    /// Opens the directory of the caller, which must be real and private.
    pub(super) fn stage(path: &Path) -> io::Result<Self> {
        let folder = File::from(open(path, Self::flags(), Mode::empty())?);
        if folder.metadata()?.mode() & 0o077 != 0 {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        Ok(Self(folder))
    }

    fn flags() -> OFlags {
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC
    }

    /// Creates a directory with exactly these permissions.
    pub(super) fn create(&self, name: &str, mode: u32) -> io::Result<Self> {
        let folder = self.enter_new(name, mode)?;
        folder.0.set_permissions(Permissions::from_mode(mode))?;
        Ok(folder)
    }

    /// Creates a directory whose permissions depend only on the umask.
    pub(super) fn create_default(&self, name: &str) -> io::Result<Self> {
        self.enter_new(name, 0o777)
    }

    fn enter_new(&self, name: &str, mode: u32) -> io::Result<Self> {
        mkdirat(&self.0, name, Mode::from_raw_mode(mode))?;
        let folder = openat(&self.0, name, Self::flags(), Mode::empty())?;
        Ok(Self(File::from(folder)))
    }

    /// Creates a file. As for any new file, the umask can restrict its permissions.
    pub(super) fn write(&self, name: &str, data: &[u8], mode: u32) -> io::Result<()> {
        let flags =
            OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let file = openat(&self.0, name, flags, Mode::from_raw_mode(mode))?;
        File::from(file).write_all(data)
    }
}

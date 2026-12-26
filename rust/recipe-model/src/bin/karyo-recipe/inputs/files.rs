// SPDX-License-Identifier: GPL-3.0-or-later
//! Files that are opened relative to an open directory and must not change while read.
use std::ffi::{OsStr, OsString};
use std::fs::{File, Metadata};
use std::io::{self, BufReader, Read, Seek, Write};
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Component, Path};

use rustix::fs::{
    chmodat, mkdirat, open, openat, statat, unlinkat, AtFlags, Dir, FileType, Mode, OFlags,
};
use sha2::{Digest, Sha256};

const BLOCK: usize = 256 * 1024;

/// The reason why a file cannot be used. Only the caller knows a suitable message.
pub(crate) enum Fault {
    /// Its size or number of links is outside the bounds.
    Unsuitable,
    Truncated,
    Grown,
    /// It is no regular file, or something has written to it meanwhile.
    Changed,
    /// Its contents do not have the expected checksum.
    Mismatch,
    System(io::Error),
}

impl From<io::Error> for Fault {
    fn from(error: io::Error) -> Self {
        Self::System(error)
    }
}

/// What a file must fulfill at the moment when its transfer begins.
pub(crate) struct Bounds {
    pub(crate) smallest: u64,
    pub(crate) largest: u64,
    pub(crate) single_link: bool,
}

impl Bounds {
    pub(crate) const NONE: Self = Self {
        smallest: 0,
        largest: u64::MAX,
        single_link: false,
    };

    fn allow(&self, stamp: &Stamp) -> bool {
        (self.smallest..=self.largest).contains(&stamp.size)
            && (stamp.links == 1 || !self.single_link)
    }
}

/// The checksum and size of the bytes that were really read.
pub(crate) struct Identity {
    pub(crate) sha256: String,
    pub(crate) bytes: u64,
}

/// An open directory. Renaming it or a parent does not redirect later operations.
///
/// The descriptor only gives access to names, so that a parent directory needs no more
/// permissions than for an ordinary path.
pub(crate) struct Directory(OwnedFd);

impl Directory {
    /// Opens a directory, which must not itself be a symbolic link.
    pub(crate) fn open(path: &Path) -> io::Result<Self> {
        Ok(Self(open(path, Self::flags(), Mode::empty())?))
    }

    /// Opens a directory like an ordinary path, through any links.
    pub(crate) fn follow(path: &Path) -> io::Result<Self> {
        let flags = Self::flags().difference(OFlags::NOFOLLOW);
        Ok(Self(open(path, flags, Mode::empty())?))
    }

    /// Opens an absolute path step by step. `None` means that some part is a link.
    pub(crate) fn without_links(path: &Path) -> io::Result<Option<Self>> {
        if !path.is_absolute() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let mut current = Self::open(Path::new("/"))?;
        for part in path.components() {
            if part == Component::RootDir {
                continue;
            }
            // Python also keeps "..", so it is an ordinary step to the parent here.
            let name = part.as_os_str();
            if current.kind(name)? == FileType::Symlink {
                return Ok(None);
            }
            current = current.enter(name)?;
        }
        Ok(Some(current))
    }

    fn flags() -> OFlags {
        OFlags::PATH | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC
    }

    pub(crate) fn enter(&self, name: &OsStr) -> io::Result<Self> {
        Ok(Self(openat(&self.0, name, Self::flags(), Mode::empty())?))
    }

    /// Create a single child below this descriptor. Never follow a competing link.
    pub(super) fn create_child(&self, name: &OsStr) -> io::Result<Self> {
        mkdirat(&self.0, name, Mode::from_raw_mode(0o700))?;
        self.enter(name)
    }

    /// An archive copy must not grant access that was absent on the source.
    pub(super) fn archive_mode(&self, source: &Self) -> io::Result<()> {
        let mode = statat(&source.0, ".", AtFlags::empty())?.st_mode & 0o755;
        Ok(chmodat(
            &self.0,
            ".",
            Mode::from_raw_mode(mode),
            AtFlags::empty(),
        )?)
    }

    /// Lets every user list and enter this directory itself, whatever the umask.
    pub(crate) fn open_to_everyone(&self) -> io::Result<()> {
        let mode = Mode::from_raw_mode(0o755);
        Ok(chmodat(&self.0, ".", mode, AtFlags::empty())?)
    }

    /// Returns the type of an entry itself, not of the target of a link.
    pub(crate) fn kind(&self, name: &OsStr) -> io::Result<FileType> {
        let status = statat(&self.0, name, AtFlags::SYMLINK_NOFOLLOW)?;
        Ok(FileType::from_raw_mode(status.st_mode))
    }

    /// Lists all names in the order of their bytes, which Python uses for text as well.
    pub(crate) fn names(&self) -> io::Result<Vec<OsString>> {
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
        let readable = openat(&self.0, ".", flags, Mode::empty())?;
        let mut names = Vec::new();
        for entry in Dir::read_from(&readable)? {
            let entry = entry?;
            let name = entry.file_name().to_bytes();
            if name != b"." && name != b".." {
                names.push(OsStr::from_bytes(name).to_owned());
            }
        }
        names.sort();
        Ok(names)
    }

    /// Opens a regular file for reading. The type is checked first, because opening a
    /// device can have effects, and again for the file that was opened.
    pub(crate) fn regular(&self, name: &OsStr) -> Result<File, Fault> {
        if self.kind(name)? != FileType::RegularFile {
            return Err(Fault::Changed);
        }
        let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        let file = openat(&self.0, name, flags, Mode::empty()).map_err(io::Error::from)?;
        let file = File::from(file);
        if file.metadata()?.is_file() {
            Ok(file)
        } else {
            Err(Fault::Changed)
        }
    }

    /// Opens a regular file below this directory. No part of the path may be a link.
    pub(crate) fn descend(&self, path: &str) -> Result<File, Fault> {
        let Some((first, rest)) = path.split_once('/') else {
            return self.regular(OsStr::new(path));
        };
        let first = OsStr::new(first);
        if self.kind(first)? != FileType::Directory {
            return Err(Fault::Changed);
        }
        self.enter(first)?.descend(rest)
    }

    /// Copies an open file to a new name if it has the expected checksum. A refused copy
    /// is removed again.
    pub(crate) fn store(
        &self,
        name: &OsStr,
        file: &File,
        bounds: &Bounds,
        expected: &str,
    ) -> Result<Identity, Fault> {
        self.store_file(name, file, bounds, expected, None)
    }

    /// Carry over ordinary archive permissions after checking the bytes written.
    pub(super) fn store_archive(
        &self,
        name: &OsStr,
        file: &File,
        bounds: &Bounds,
        expected: &str,
    ) -> Result<Identity, Fault> {
        let mode = std::fs::Permissions::from_mode(file.metadata()?.mode() & 0o644);
        self.store_file(name, file, bounds, expected, Some(mode))
    }

    fn store_file(
        &self,
        name: &OsStr,
        file: &File,
        bounds: &Bounds,
        expected: &str,
        permissions: Option<std::fs::Permissions>,
    ) -> Result<Identity, Fault> {
        let flags =
            OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        // As for any new file, the umask decides about the permissions.
        let mode = if permissions.is_some() { 0o600 } else { 0o666 };
        let output = openat(&self.0, name, flags, Mode::from_raw_mode(mode));
        let output = File::from(output.map_err(io::Error::from)?);
        let result = match transfer(file, &output, bounds) {
            Ok(copied) if copied.sha256 != expected => Err(Fault::Mismatch),
            Ok(copied) => match permissions {
                Some(mode) => output
                    .set_permissions(mode)
                    .map(|()| copied)
                    .map_err(Fault::from),
                None => Ok(copied),
            },
            result => result,
        };
        if result.is_err() {
            // The first error matters more. The whole output is refused in any case.
            let _ = unlinkat(&self.0, name, AtFlags::empty());
        }
        result
    }
}

/// Reads a file from its start and passes on the same bytes that it identifies.
///
/// The kernel records only the beginning of a write, in steps of some milliseconds. A
/// caller without a checksum should therefore read a file twice, as `capture` does.
///
/// The bounds apply to the same metadata that limits the read. The output therefore never
/// receives more bytes than they allow, even if the file grows after the check.
pub(crate) fn transfer(
    mut file: &File,
    output: impl Write,
    bounds: &Bounds,
) -> Result<Identity, Fault> {
    file.rewind()?;
    let before = Stamp::new(&file.metadata()?);
    if !bounds.allow(&before) {
        return Err(Fault::Unsuitable);
    }
    let mut output = Hashed {
        output,
        digest: Sha256::new(),
    };
    let input = file.take(before.size);
    let bytes = io::copy(&mut BufReader::with_capacity(BLOCK, input), &mut output)?;
    if bytes < before.size {
        return Err(Fault::Truncated);
    }
    // One more byte shows that the file has grown. The output does not receive it.
    if io::copy(&mut file.take(1), &mut io::sink())? > 0 {
        return Err(Fault::Grown);
    }
    if Stamp::new(&file.metadata()?) != before {
        return Err(Fault::Changed);
    }
    Ok(Identity {
        sha256: format!("{:x}", output.digest.finalize()),
        bytes,
    })
}

struct Hashed<W> {
    output: W,
    digest: Sha256,
}

impl<W: Write> Write for Hashed<W> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        let length = self.output.write(data)?;
        self.digest.update(&data[..length]);
        Ok(length)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.output.flush()
    }
}

/// What every write to a file changes. A program can set back the time of the last
/// modification, but not the time of the last change.
#[derive(Eq, PartialEq)]
struct Stamp {
    size: u64,
    links: u64,
    modified: (i64, i64),
    changed: (i64, i64),
}

impl Stamp {
    fn new(info: &Metadata) -> Self {
        Self {
            size: info.size(),
            links: info.nlink(),
            modified: (info.mtime(), info.mtime_nsec()),
            changed: (info.ctime(), info.ctime_nsec()),
        }
    }
}

/// Changes a file between the checks of an operation, which a second process cannot do
/// at an exact moment. The other tests are in `tests/inputs.rs`.
#[cfg(test)]
mod tests {
    use std::fs::{self, OpenOptions};
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::*;

    const BOUNDS: Bounds = Bounds {
        smallest: 1,
        largest: 4,
        single_link: true,
    };

    /// A new directory with the file `input`, which is removed with its content.
    struct Folder(PathBuf);

    impl Folder {
        fn new(data: &[u8]) -> Self {
            static NEXT: AtomicUsize = AtomicUsize::new(0);
            let number = NEXT.fetch_add(1, Ordering::Relaxed);
            let name = format!("karyo-files-{}-{number}", std::process::id());
            let folder = Self(std::env::temp_dir().join(name));
            fs::create_dir(&folder.0).unwrap();
            fs::write(folder.0.join("input"), data).unwrap();
            folder
        }

        fn input(&self) -> File {
            File::open(self.0.join("input")).unwrap()
        }

        fn append(&self, data: &[u8]) {
            let path = self.0.join("input");
            let mut file = OpenOptions::new().append(true).open(path).unwrap();
            file.write_all(data).unwrap();
        }

        fn link(&self) {
            fs::hard_link(self.0.join("input"), self.0.join("second")).unwrap();
        }
    }

    impl Drop for Folder {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// Collects its input and runs an action when the first bytes arrive.
    struct Meddler<F> {
        action: Option<F>,
        data: Vec<u8>,
    }

    impl<F: FnOnce()> Meddler<F> {
        fn new(action: F) -> Self {
            Self {
                action: Some(action),
                data: Vec::new(),
            }
        }
    }

    impl<F: FnOnce()> Write for Meddler<F> {
        fn write(&mut self, data: &[u8]) -> io::Result<usize> {
            if let Some(action) = self.action.take() {
                action();
            }
            self.data.extend(data);
            Ok(data.len())
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn files_at_the_bounds_are_transferred_from_their_start() {
        for data in [&b"a"[..], b"abcd"] {
            let folder = Folder::new(data);
            let file = folder.input();
            for _ in 0..2 {
                let mut output = Vec::new();
                let result = transfer(&file, &mut output, &BOUNDS);
                assert!(result.is_ok_and(|identity| identity.bytes == data.len() as u64));
                assert_eq!(output, data);
            }
        }
    }

    #[test]
    fn the_bounds_apply_to_the_file_as_it_is_now() {
        let changes: [fn(&Folder); 3] = [
            |folder| folder.append(b"e"),
            |folder| folder.link(),
            |folder| fs::write(folder.0.join("input"), "").unwrap(),
        ];
        for change in changes {
            let folder = Folder::new(b"abcd");
            let file = folder.input();
            // Everything was in order when the file was opened.
            assert!(transfer(&file, io::sink(), &BOUNDS).is_ok());
            change(&folder);
            let mut output = Vec::new();
            let result = transfer(&file, &mut output, &BOUNDS);
            assert!(matches!(result, Err(Fault::Unsuitable)));
            assert!(output.is_empty());
            let directory = Directory::open(&folder.0).unwrap();
            let result = directory.store(OsStr::new("copy"), &file, &BOUNDS, "");
            assert!(matches!(result, Err(Fault::Unsuitable)));
            assert!(!folder.0.join("copy").exists());
        }
    }

    #[test]
    fn a_file_that_grows_meanwhile_cannot_exceed_the_bounds() {
        let folder = Folder::new(b"abcd");
        let mut output = Meddler::new(|| folder.append(&[b'e'; 100_000]));
        let result = transfer(&folder.input(), &mut output, &BOUNDS);
        assert!(matches!(result, Err(Fault::Grown)));
        assert_eq!(output.data, b"abcd");
    }

    #[test]
    fn a_file_that_shrinks_or_gets_a_link_meanwhile_is_refused() {
        let folder = Folder::new(&vec![b'a'; 3 * BLOCK]);
        let mut output = Meddler::new(|| fs::write(folder.0.join("input"), "a").unwrap());
        let result = transfer(&folder.input(), &mut output, &Bounds::NONE);
        assert!(matches!(result, Err(Fault::Truncated)));

        let folder = Folder::new(b"abcd");
        let mut output = Meddler::new(|| folder.link());
        let result = transfer(&folder.input(), &mut output, &BOUNDS);
        assert!(matches!(result, Err(Fault::Changed)));
    }
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Creates one private temporary directory, which then belongs to Builder.
//!
//! ```text
//! karyo-recipe temporary PARENT PREFIX
//!
//! program: NAME <name> <device> <inode>   the new name and the identity of the parent
//! Builder: CREATE
//! program: CREATED <device> <inode>       the identity of the new directory
//! Builder: KEEP
//! ```
//!
//! Every message is one line. The program removes the directory again unless Builder has
//! taken it over, and Builder can remove it as soon as it knows the identity. Only if the
//! program is killed between the creation and the message CREATED, the directory remains.
//! It is empty then, because nobody writes to it before KEEP. Neither side guesses that a
//! directory is the new one because of its name. PARENT must be absolute and PREFIX one
//! of the prefixes below.
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::UnixStream;
use std::path::Path;

use rustix::fs::{mkdirat, open, openat, unlinkat, AtFlags, Mode, OFlags};

use super::{Failure, ARGUMENTS, UNAVAILABLE};

/// How the names of all temporary directories begin.
const PREFIXES: [&str; 5] = [
    ".karyo-seeds-",
    ".karyo-prepare-",
    ".configuration-git-",
    "karyo-apt-",
    "karyo-repository-",
];

const CREATE: &[u8] = b"CREATE\n";
const KEEP: &[u8] = b"KEEP\n";

type Identity = (u64, u64);

pub(super) fn run(args: &[OsString], mut stream: UnixStream) -> Result<(), Failure> {
    let [parent, prefix] = args else {
        return Err(Failure::new(ARGUMENTS));
    };
    let parent = Path::new(parent);
    let known = PREFIXES
        .into_iter()
        .find(|known| prefix.as_os_str() == *known);
    let (Some(prefix), true) = (known, parent.is_absolute()) else {
        return Err(Failure::new(ARGUMENTS));
    };
    // From here on, renaming the parent or replacing its path redirects nothing. The
    // descriptor only gives access to names and needs no permission to list them.
    let flags = OFlags::PATH | OFlags::DIRECTORY | OFlags::CLOEXEC;
    let parent = open(parent, flags, Mode::empty()).map_err(io::Error::from)?;
    let parent = File::from(parent);
    let name = format!("{prefix}{}", random()?);

    let (device, inode) = identify(&parent)?;
    stream.write_all(format!("NAME {name} {device} {inode}\n").as_bytes())?;
    expect(&mut stream, CREATE)?;
    let mut directory = Created::new(&parent, &name)?;
    let (device, inode) = directory.open()?;
    stream.write_all(format!("CREATED {device} {inode}\n").as_bytes())?;
    expect(&mut stream, KEEP)?;
    directory.kept = true;
    Ok(())
}

/// Returns 128 random bits of the operating system as 32 hexadecimal digits.
fn random() -> io::Result<String> {
    let mut data = [0; 16];
    File::open("/dev/urandom")?.read_exact(&mut data)?;
    Ok(format!("{:032x}", u128::from_ne_bytes(data)))
}

/// Reads the next message. The end of the stream is an error of the system.
fn expect(stream: &mut UnixStream, message: &[u8]) -> Result<(), Failure> {
    let mut received = vec![0; message.len()];
    stream.read_exact(&mut received)?;
    if received == message {
        Ok(())
    } else {
        Err(Failure::new(ARGUMENTS))
    }
}

fn identify(directory: &File) -> io::Result<Identity> {
    let status = directory.metadata()?;
    Ok((status.dev(), status.ino()))
}

/// Opens a directory itself, not the target of a link, whatever its permissions are.
fn enter(parent: &File, name: &str) -> io::Result<File> {
    let flags = OFlags::PATH | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    Ok(File::from(openat(parent, name, flags, Mode::empty())?))
}

/// A new directory, which is removed again unless it is kept.
struct Created<'a> {
    parent: &'a File,
    name: &'a str,
    /// While this is open, no other directory can get the same identity.
    original: Option<(File, Identity)>,
    kept: bool,
}

impl<'a> Created<'a> {
    /// Creates the directory. Anything that already has this name is an error.
    fn new(parent: &'a File, name: &'a str) -> io::Result<Self> {
        mkdirat(parent, name, Mode::from_raw_mode(0o700))?;
        Ok(Self {
            parent,
            name,
            original: None,
            kept: false,
        })
    }

    /// Returns the identity of the directory if only its owner can access it.
    fn open(&mut self) -> Result<Identity, Failure> {
        let directory = enter(self.parent, self.name)?;
        let identity = identify(&directory)?;
        let mode = directory.metadata()?.mode();
        self.original = Some((directory, identity));
        // An unusual umask can take permissions from the owner. The directory can also
        // inherit the bit for its group, which gives no access.
        if mode & 0o777 == 0o700 {
            Ok(identity)
        } else {
            Err(Failure::new(UNAVAILABLE))
        }
    }

    /// Whether the name certainly still belongs to the new directory.
    fn is_original(&self) -> bool {
        self.original.as_ref().is_some_and(|(_, identity)| {
            let found = enter(self.parent, self.name).and_then(|found| identify(&found));
            found.is_ok_and(|found| found == *identity)
        })
    }
}

impl Drop for Created<'_> {
    fn drop(&mut self) {
        if !self.kept && self.is_original() {
            // This cannot remove a directory with content, a file or a link. The first
            // error, which has led here, matters more than another one.
            let _ = unlinkat(self.parent, self.name, AtFlags::REMOVEDIR);
        }
    }
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Fills a private staging directory with seeds, and publishes a finished one.
//!
//! ```text
//! karyo-recipe export-tree CONFIG_PATH SECRETS_PATH STAGE   answer: OK COUNT
//! karyo-recipe publish-tree STAGE DESTINATION               answer: OK
//! ```
//!
//! Neither operation has a request. The answer is one line, sent after everything has
//! succeeded, and never contains a payload.
//!
//! Builder creates the staging directory next to the destination and removes it after a
//! failure, including files that an interrupted export has left there. An export does not
//! know the destination, so that nothing is published before Builder has seen its answer.
use std::ffi::{OsStr, OsString};
use std::fs::File;
use std::io::{self, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::UnixStream;

use rustix::fs::{open, openat, renameat_with, Mode, OFlags, RenameFlags};
use rustix::io::Errno;

use super::{lexical, Failure, ARGUMENTS, UNAVAILABLE};

#[path = "publish/seeds.rs"]
mod seeds;

/// How the names of Builder's own staging directories begin.
const STAGES: [&[u8]; 2] = [b".karyo-seeds-", b".karyo-prepare-"];

const EXISTS: &str = "Publication destination already exists";

pub(super) fn run(
    operation: &OsStr,
    args: &[OsString],
    mut stream: UnixStream,
) -> Result<(), Failure> {
    let answer = match args {
        [recipe, secrets, stage] if operation == "export-tree" => {
            format!("OK {}\n", seeds::export(recipe, secrets, stage)?)
        }
        [stage, destination] if operation == "publish-tree" => {
            publish(stage, destination)?;
            "OK\n".to_owned()
        }
        _ => return Err(Failure::new(ARGUMENTS)),
    };
    stream.write_all(answer.as_bytes())?;
    Ok(())
}

/// Gives a staging directory its final name in the same parent directory.
///
/// The kernel checks and takes the name in one step. Whatever already has it stays, even
/// an empty directory or a dangling link.
fn publish(stage: &OsStr, destination: &OsStr) -> Result<(), Failure> {
    let (parent, staged) = locate(stage)?;
    let (target_parent, target) = locate(destination)?;
    let known = STAGES.iter().any(|prefix| {
        let name = staged.as_bytes();
        name.len() > prefix.len() && name.starts_with(prefix)
    });
    if !known || staged == target || identity(&parent)? != identity(&target_parent)? {
        return Err(Failure::new(ARGUMENTS));
    }
    private(&parent, &staged)?;
    let flags = RenameFlags::NOREPLACE;
    match renameat_with(
        &parent,
        staged.as_os_str(),
        &target_parent,
        target.as_os_str(),
        flags,
    ) {
        Ok(()) => Ok(()),
        Err(error) if error == Errno::EXIST => Err(Failure::new(EXISTS)),
        Err(error) => Err(io::Error::from(error).into()),
    }
}

/// Opens the parent directory of a path and returns the last name.
///
/// Later operations use both, so that they see a link at this name itself. A path that
/// ends with ".." or the root has no such name.
fn locate(path: &OsStr) -> Result<(File, OsString), Failure> {
    let path = lexical(path);
    let (Some(parent), Some(name)) = (path.parent(), path.file_name()) else {
        return Err(Failure::new(ARGUMENTS));
    };
    // The descriptor only gives access to names and needs no permission to list them.
    let flags = OFlags::PATH | OFlags::DIRECTORY | OFlags::CLOEXEC;
    let parent = lexical(parent.as_os_str());
    let parent = open(&parent, flags, Mode::empty()).map_err(io::Error::from)?;
    Ok((File::from(parent), name.to_owned()))
}

fn identity(directory: &File) -> io::Result<(u64, u64)> {
    let status = directory.metadata()?;
    Ok((status.dev(), status.ino()))
}

/// Opens a directory that is no link and that only its owner can access.
fn private(parent: &File, name: &OsStr) -> Result<File, Failure> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let directory = openat(parent, name, flags, Mode::empty()).map_err(io::Error::from)?;
    let directory = File::from(directory);
    // A directory can inherit the bit for its group, which gives no access.
    if directory.metadata()?.mode() & 0o777 == 0o700 {
        Ok(directory)
    } else {
        Err(Failure::new(UNAVAILABLE))
    }
}

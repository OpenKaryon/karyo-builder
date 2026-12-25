// SPDX-License-Identifier: GPL-3.0-or-later
//! The places of a build, checked before anything is created.
use std::ffi::OsString;
use std::fs;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Component, Path, PathBuf};

use rustix::io::Errno;

use super::super::{lexical, Failure, ARGUMENTS};

const SEPARATE: &str = "Image output, native work root and prepared sources must be separate";
const KEYS: &str = "Signing key storage and the build workspace must remain separate";
const DIRECTORIES: &str = "Image output and native work root must be directories";
const WHITESPACE: &str = "Native live-build requires a work root without whitespace";
const COMMA: &str = "The repository stage cannot bind a build workspace path containing a comma";

pub(super) struct Paths {
    pub(super) workspace: PathBuf,
    output: PathBuf,
    work_root: PathBuf,
    keys: PathBuf,
}

impl Paths {
    /// Accepts only paths whose parts can be compared.
    pub(super) fn parse(args: &[OsString]) -> Result<Self, Failure> {
        let [workspace, output, work_root, keys] = args else {
            return Err(Failure::new(ARGUMENTS));
        };
        let resolved = |path: &OsString| {
            let path = lexical(path);
            if path.is_absolute() && path.components().all(|part| part != Component::ParentDir) {
                Ok(path)
            } else {
                Err(Failure::new(ARGUMENTS))
            }
        };
        let paths = Self {
            workspace: resolved(workspace)?,
            output: resolved(output)?,
            work_root: resolved(work_root)?,
            keys: resolved(keys)?,
        };
        if paths.workspace.file_name().is_none() {
            return Err(Failure::new(ARGUMENTS));
        }
        Ok(paths)
    }

    /// Applies the path rules of all stages. The output may be in the workspace.
    pub(super) fn check(&self) -> Result<(), Failure> {
        let source = self.workspace.join("prepared/source.git");
        let refuse = |refused: bool, message: &str| {
            if refused {
                Err(Failure::new(message))
            } else {
                Ok(())
            }
        };
        refuse(
            overlap(&self.output, &self.work_root)
                || overlap(&self.output, &source)
                || overlap(&self.work_root, &source),
            SEPARATE,
        )?;
        refuse(overlap(&self.keys, &self.workspace), KEYS)?;
        for path in [&self.output, &self.work_root] {
            refuse(!can_be_directory(path)?, DIRECTORIES)?;
        }
        // Bytes that are no UTF-8 become replacement characters, which are no whitespace.
        let work_root = self.work_root.to_string_lossy();
        refuse(work_root.chars().any(is_space), WHITESPACE)?;
        let workspace = self.workspace.as_os_str().as_bytes();
        refuse(workspace.contains(&b','), COMMA)
    }
}

fn overlap(first: &Path, second: &Path) -> bool {
    first.starts_with(second) || second.starts_with(first)
}

/// Missing parents are created later, so the closest existing one decides.
fn can_be_directory(path: &Path) -> io::Result<bool> {
    for path in path.ancestors() {
        match fs::metadata(path) {
            Ok(status) => return Ok(status.is_dir()),
            Err(error) if is_absent(&error) => {}
            Err(error) => return Err(error),
        }
    }
    Ok(false)
}

/// Whether Python's `Path.exists` returns false instead of raising this error.
fn is_absent(error: &io::Error) -> bool {
    Errno::from_io_error(error)
        .is_some_and(|error| [Errno::NOENT, Errno::NOTDIR, Errno::LOOP].contains(&error))
}

/// Python's `str.isspace` also includes four separators of ASCII.
fn is_space(character: char) -> bool {
    character.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&character)
}

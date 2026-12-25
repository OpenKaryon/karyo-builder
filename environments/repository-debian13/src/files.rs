// SPDX-License-Identifier: GPL-3.0-or-later
//! Reads captured files, writes records and hands the results to their collector.
use std::fs::{self, File, Permissions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::error::Error;
use crate::recipe::Input;

const CHANGED: &str = "Captured repository input changed";
const READ: &str = "read a captured repository input";

/// Opens a regular file, but neither a symbolic link nor a device.
pub fn open(path: &Path) -> Result<File, Error> {
    let named = fs::symlink_metadata(path).map_err(Error::io(READ))?;
    if !named.is_file() {
        return Err(Error::new(CHANGED));
    }
    let file = File::open(path).map_err(Error::io(READ))?;
    let opened = file.metadata().map_err(Error::io(READ))?;
    if (named.dev(), named.ino()) != (opened.dev(), opened.ino()) {
        return Err(Error::new(CHANGED));
    }
    Ok(file)
}

pub fn read(path: &Path) -> Result<Vec<u8>, Error> {
    let mut data = Vec::new();
    open(path)?
        .read_to_end(&mut data)
        .map_err(Error::io(READ))?;
    Ok(data)
}

/// Checks that a file is still the one that Builder captured.
pub fn verify(path: &Path, expected: &Input) -> Result<(), Error> {
    let (sha256, bytes) = digest(open(path)?).map_err(Error::io(READ))?;
    if sha256 == expected.sha256 && bytes == expected.bytes {
        Ok(())
    } else {
        Err(Error::new(CHANGED))
    }
}

/// Returns the checksum in lowercase and the number of bytes. Inputs can be larger
/// than the memory of the container.
pub fn digest(mut stream: impl Read) -> io::Result<(String, u64)> {
    let mut digest = Sha256::new();
    let mut bytes = 0;
    let mut buffer = vec![0; 1024 * 1024];
    loop {
        match stream.read(&mut buffer) {
            Ok(0) => return Ok((format!("{:x}", digest.finalize()), bytes)),
            Ok(length) => {
                digest.update(&buffer[..length]);
                bytes += length as u64;
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
}

/// Writes a new file with the format of Python's `json.dumps(value, indent=2)`.
pub fn write_record(path: &Path, value: &impl Serialize) -> io::Result<()> {
    let mut data = serde_json::to_vec_pretty(value)?;
    data.push(b'\n');
    File::create_new(path)?.write_all(&data)
}

/// Lets the collecting host user, who may have another UID, remove this tree.
///
/// Each directory is opened before it is read, because its owner may lack the access as
/// well. One failure does not keep the other directories closed.
pub fn open_directories(root: &Path) -> io::Result<()> {
    match fs::symlink_metadata(root) {
        Ok(found) if found.is_dir() => {}
        Ok(_) => return Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    }
    let mut result = Ok(());
    let mut pending = vec![root.to_owned()];
    while let Some(path) = pending.pop() {
        result = result.and(open_directory(&path, &mut pending));
    }
    result
}

/// Opens one directory and adds the directories in it to the pending ones.
fn open_directory(path: &Path, pending: &mut Vec<PathBuf>) -> io::Result<()> {
    fs::set_permissions(path, Permissions::from_mode(0o777))?;
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        // This is the type of a link itself, not of its target.
        if entry.file_type()?.is_dir() {
            pending.push(entry.path());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::symlink;

    use super::*;
    use crate::scratch::{mode, Scratch};

    fn input(sha256: &str, bytes: u64) -> Input {
        Input {
            file: "fixture.deb".to_owned(),
            sha256: sha256.to_owned(),
            bytes,
        }
    }

    // The one-block message from the SHA-256 examples in FIPS 180-2.
    const ABC: &str = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";

    #[test]
    fn inputs_need_the_captured_size_and_checksum() {
        let scratch = Scratch::new();
        let path = scratch.path().join("fixture.deb");
        fs::write(&path, "abc").unwrap();
        verify(&path, &input(ABC, 3)).unwrap();
        for changed in [input(ABC, 4), input(&"0".repeat(64), 3)] {
            let error = verify(&path, &changed).unwrap_err();
            assert_eq!(error.to_string(), CHANGED);
        }
    }

    #[test]
    fn links_directories_and_missing_files_are_not_inputs() {
        let scratch = Scratch::new();
        let path = scratch.path().join("fixture.deb");
        fs::write(&path, "abc").unwrap();
        let link = scratch.path().join("link.deb");
        symlink(&path, &link).unwrap();
        for other in [link.as_path(), scratch.path()] {
            let error = verify(other, &input(ABC, 3)).unwrap_err();
            assert_eq!(error.to_string(), CHANGED);
        }
        let error = verify(&scratch.path().join("absent"), &input(ABC, 3)).unwrap_err();
        assert!(error.to_string().starts_with("Cannot read a captured"));
    }

    #[test]
    fn records_never_replace_or_follow_an_existing_name() {
        let scratch = Scratch::new();
        let path = scratch.path().join("record.json");
        write_record(&path, &["value"]).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "[\n  \"value\"\n]\n");
        assert!(write_record(&path, &["other"]).is_err());
        let link = scratch.path().join("link.json");
        symlink(scratch.path().join("target"), &link).unwrap();
        assert!(write_record(&link, &["other"]).is_err());
        assert!(!scratch.path().join("target").exists());
    }

    #[test]
    fn closed_directories_are_opened_without_following_links() {
        let scratch = Scratch::new();
        let root = scratch.path().join("repository");
        let nested = root.join("pool/main");
        fs::create_dir_all(&nested).unwrap();
        fs::write(nested.join("file"), "").unwrap();
        fs::set_permissions(nested.join("file"), Permissions::from_mode(0o640)).unwrap();
        let outside = scratch.path().join("outside");
        fs::create_dir(&outside).unwrap();
        fs::set_permissions(&outside, Permissions::from_mode(0o700)).unwrap();
        symlink(&outside, root.join("link")).unwrap();
        for closed in [&nested, &root.join("pool"), &root] {
            fs::set_permissions(closed, Permissions::from_mode(0o000)).unwrap();
        }
        open_directories(&root).unwrap();
        for opened in [&root, &root.join("pool"), &nested] {
            assert_eq!(mode(opened), 0o777);
        }
        assert_eq!(mode(&nested.join("file")), 0o640);
        assert_eq!(mode(&outside), 0o700);
    }

    #[test]
    fn an_absent_tree_needs_no_access() {
        let scratch = Scratch::new();
        open_directories(&scratch.path().join("absent")).unwrap();
    }
}

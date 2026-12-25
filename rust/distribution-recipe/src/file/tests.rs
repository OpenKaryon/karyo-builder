// SPDX-License-Identifier: GPL-3.0-or-later
//! The races are deterministic: each test changes the file between two steps.
use std::fs::{DirBuilder, Permissions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, SystemTime};

use super::*;

const DOCUMENT: &[u8] = b"a: 1\n";

/// A new private directory that is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        loop {
            let number = NEXT.fetch_add(1, Ordering::Relaxed);
            let name = format!("karyo-read-yaml-{}-{number}", std::process::id());
            let path = std::env::temp_dir().join(name);
            match DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Self(path),
                Err(error) if error.kind() == ErrorKind::AlreadyExists => {}
                Err(error) => panic!("no temporary directory: {error}"),
            }
        }
    }

    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }

    /// Creates a file that is valid as a private one.
    fn file(&self, name: &str, raw: &[u8]) -> PathBuf {
        let path = self.path(name);
        fs::write(&path, raw).unwrap();
        set_mode(&path, 0o600);
        path
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn set_mode(path: &Path, mode: u32) {
    fs::set_permissions(path, Permissions::from_mode(mode)).unwrap();
}

fn make_fifo(path: &Path) {
    // The standard library has no safe function for this.
    let status = Command::new("mkfifo").arg(path).status().unwrap();
    assert!(status.success());
}

fn failure(path: &Path, private: bool) -> Option<Error> {
    read_yaml(path, private).err()
}

/// Fails instead of waiting forever for the writer of a FIFO.
fn without_blocking<T: Send + 'static>(action: impl FnOnce() -> T + Send + 'static) -> T {
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || sender.send(action()));
    receiver
        .recv_timeout(Duration::from_secs(30))
        .expect("the action must finish without a writer")
}

/// A name for diagnostics and the function that changes the file.
type Change = (&'static str, fn(&Path));

/// Every way to change a file that the identity must reveal.
const CHANGES: [Change; 6] = [
    ("append", append),
    ("truncate", truncate),
    ("rewrite", rewrite),
    ("change mode", change_mode),
    ("add link", add_link),
    ("replace", replace),
];

fn append(path: &Path) {
    let mut file = OpenOptions::new().append(true).open(path).unwrap();
    file.write_all(b"b: 2\n").unwrap();
}

fn truncate(path: &Path) {
    let file = OpenOptions::new().write(true).open(path).unwrap();
    file.set_len(0).unwrap();
}

/// Keeps the size. The explicit time avoids a dependency on the clock's resolution.
fn rewrite(path: &Path) {
    let mut file = OpenOptions::new().write(true).open(path).unwrap();
    file.write_all(b"a: 2\n").unwrap();
    file.set_modified(SystemTime::UNIX_EPOCH).unwrap();
}

fn change_mode(path: &Path) {
    set_mode(path, 0o640);
}

fn add_link(path: &Path) {
    fs::hard_link(path, path.with_extension("link")).unwrap();
}

/// Both files exist at the same time, so their inodes differ.
fn replace(path: &Path) {
    let other = path.with_extension("new");
    fs::write(&other, DOCUMENT).unwrap();
    set_mode(&other, 0o600);
    fs::rename(other, path).unwrap();
}

#[test]
fn the_value_comes_with_the_exact_bytes() {
    let folder = Folder::new();
    let documents: [&[u8]; 4] = [
        DOCUMENT,
        b"",
        b"\xef\xbb\xbfa: 1\r\n# comment\r\n",
        "a: '\u{1F4DD}'".as_bytes(),
    ];
    for raw in documents {
        let path = folder.file("recipe.yaml", raw);
        for private in [false, true] {
            let expected = (load_yaml(raw).unwrap(), raw.to_vec());
            assert!(read_yaml(&path, private) == Ok(expected));
        }
    }
}

#[test]
fn only_private_files_need_private_permissions() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    for mode in [0o400, 0o600, 0o700] {
        set_mode(&path, mode);
        assert_eq!(failure(&path, true), None, "{mode:o}");
        assert_eq!(failure(&path, false), None, "{mode:o}");
    }
    for mode in [0o640, 0o620, 0o610, 0o604, 0o602, 0o601, 0o666] {
        set_mode(&path, mode);
        assert_eq!(failure(&path, true), Some(Error::File), "{mode:o}");
        assert_eq!(failure(&path, false), None, "{mode:o}");
    }
}

#[test]
fn symbolic_links_are_refused_only_as_the_last_component() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    let link = folder.path("link");
    for target in [&path, &folder.0, &folder.path("missing")] {
        symlink(target, &link).unwrap();
        assert_eq!(failure(&link, false), Some(Error::File));
        assert_eq!(failure(&link.join(""), false), Some(Error::File));
        fs::remove_file(&link).unwrap();
    }
    symlink(&folder.0, &link).unwrap();
    assert_eq!(failure(&link.join("recipe.yaml"), true), None);
}

#[test]
fn a_trailing_slash_is_ignored_like_in_python() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    assert_eq!(failure(&path.join(""), true), None);
}

#[test]
fn hard_links_are_refused() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    let link = folder.path("link");
    fs::hard_link(&path, &link).unwrap();
    assert_eq!(failure(&path, false), Some(Error::File));
    assert_eq!(failure(&link, false), Some(Error::File));
    fs::remove_file(&path).unwrap();
    assert_eq!(failure(&link, false), None);
}

#[test]
fn other_file_types_are_refused_without_blocking() {
    let folder = Folder::new();
    let fifo = folder.path("fifo");
    make_fifo(&fifo);
    for path in [folder.0.clone(), fifo, PathBuf::from("/dev/null")] {
        let result = without_blocking(move || failure(&path, false));
        assert_eq!(result, Some(Error::File));
    }
}

#[test]
fn a_missing_file_is_an_error_of_the_system() {
    let folder = Folder::new();
    let expected = Some(Error::Read(ErrorKind::NotFound));
    assert_eq!(failure(&folder.path("missing"), false), expected);
}

#[test]
fn the_size_limit_is_inclusive() {
    let folder = Folder::new();
    let mut raw = vec![b'#'; MAX_BYTES];
    let path = folder.file("recipe.yaml", &raw);
    assert!(read_yaml(&path, true) == Ok((Value::Null, raw.clone())));
    raw.push(b'#');
    let path = folder.file("recipe.yaml", &raw);
    assert_eq!(failure(&path, true), Some(Error::File));
}

#[test]
fn changes_before_the_capture_are_refused() {
    for (name, change) in CHANGES {
        let folder = Folder::new();
        let path = folder.file("recipe.yaml", DOCUMENT);
        let input = Input::check(&path, true).unwrap();
        change(&path);
        let result = input.open().err();
        assert_eq!(result, Some(Error::ChangedBeforeCapture), "{name}");
    }
}

#[test]
fn changes_during_the_capture_are_refused() {
    for (name, change) in CHANGES {
        for is_read_first in [false, true] {
            let folder = Folder::new();
            let path = folder.file("recipe.yaml", DOCUMENT);
            let input = Input::check(&path, true).unwrap();
            let mut file = input.open().unwrap();
            if is_read_first {
                assert_eq!(read_bounded(&mut file).unwrap(), DOCUMENT);
                change(&path);
            } else {
                change(&path);
                read_bounded(&mut file).unwrap();
            }
            let result = input.verify(&file, Error::ChangedDuringCapture);
            assert_eq!(result, Err(Error::ChangedDuringCapture), "{name}");
        }
    }
}

#[test]
fn a_replacement_by_a_link_is_not_followed() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    let input = Input::check(&path, true).unwrap();
    let moved = folder.path("moved");
    fs::rename(&path, &moved).unwrap();
    // The link leads to the checked file itself, so only O_NOFOLLOW can refuse it.
    symlink(&moved, &path).unwrap();
    assert!(matches!(input.open(), Err(Error::Read(_))));
}

#[test]
fn a_replacement_by_a_fifo_does_not_block() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    let input = Input::check(&path, true).unwrap();
    fs::remove_file(&path).unwrap();
    make_fifo(&path);
    let result = without_blocking(move || input.open().err());
    assert_eq!(result, Some(Error::ChangedBeforeCapture));
}

#[test]
fn a_growing_file_cannot_exceed_the_bound() {
    let folder = Folder::new();
    let path = folder.file("recipe.yaml", DOCUMENT);
    let input = Input::check(&path, true).unwrap();
    let mut file = input.open().unwrap();
    fs::write(&path, vec![b'#'; MAX_BYTES + 100]).unwrap();
    assert_eq!(read_bounded(&mut file).unwrap().len(), MAX_BYTES + 1);
}

#[test]
fn diagnostics_omit_the_path_and_the_content() {
    let marker = "SYNTHETIC_CONFIGURATION_VALUE";
    let folder = Folder::new();
    let path = folder.file(marker, format!("key: [{marker}").as_bytes());
    let missing = folder.path(&format!("{marker}_MISSING"));
    for path in [&path, &missing, &path.join("child"), &folder.0] {
        let error = failure(path, false).unwrap();
        let text = format!("{error} {error:?}");
        assert!(!text.contains(marker) && !text.contains("karyo-read-yaml"));
    }
}

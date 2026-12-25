// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `temporary` the way Builder does, and ends the conversation at every point.
#![cfg(target_os = "linux")]

use std::collections::HashSet;
use std::ffi::OsStr;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::fs::{symlink, MetadataExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";

const PREFIX: &str = "karyo-apt-";
const PREFIXES: [&str; 5] = [
    ".karyo-seeds-",
    ".karyo-prepare-",
    ".configuration-git-",
    PREFIX,
    "karyo-repository-",
];

/// A new directory, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-temporary-{}-{number}", std::process::id());
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn names(path: &Path) -> Vec<String> {
    let mut names: Vec<_> = fs::read_dir(path)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().into_string().unwrap())
        .collect();
    names.sort();
    names
}

fn identity(path: &Path) -> String {
    let status = fs::symlink_metadata(path).unwrap();
    format!("{} {}", status.dev(), status.ino())
}

fn command<S: AsRef<OsStr>>(arguments: &[S]) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
    command
        .arg("temporary")
        .args(arguments)
        .env_clear()
        .stdin(Stdio::null())
        .stderr(Stdio::piped());
    command
}

/// Builder's side of one conversation.
struct Session {
    stream: BufReader<UnixStream>,
    process: Child,
}

impl Session {
    fn start<S: AsRef<OsStr>>(arguments: &[S]) -> Self {
        let (parent, child) = UnixStream::pair().unwrap();
        // The command holds the other end, so it must be gone before the read.
        let process = command(arguments)
            .stdout(OwnedFd::from(child))
            .spawn()
            .unwrap();
        Self {
            stream: BufReader::new(parent),
            process,
        }
    }

    /// Starts in this parent and returns the announced name.
    fn announced(parent: &Path) -> (Self, String) {
        let mut session = Self::start(&[parent.as_os_str(), OsStr::new(PREFIX)]);
        let name = session.name(parent);
        (session, name)
    }

    /// Continues until the directory exists.
    fn created(parent: &Path) -> (Self, String) {
        let (mut session, name) = Self::announced(parent);
        session.send("CREATE\n");
        session.confirmed(&parent.join(&name));
        (session, name)
    }

    /// Waits until the program has created exactly this directory.
    fn confirmed(&mut self, path: &Path) {
        // The directory need not exist before the program says so.
        let line = self.line();
        assert_eq!(line, format!("CREATED {}\n", identity(path)));
    }

    fn name(&mut self, parent: &Path) -> String {
        let line = self.line();
        let line = line.strip_prefix("NAME ").unwrap();
        let (name, rest) = line.split_once(' ').unwrap();
        assert_eq!(rest, format!("{}\n", identity(parent)));
        name.to_owned()
    }

    fn line(&mut self) -> String {
        let mut line = String::new();
        self.stream.read_line(&mut line).unwrap();
        line
    }

    fn send(&mut self, message: &str) {
        self.stream.get_mut().write_all(message.as_bytes()).unwrap();
    }

    /// Ends the messages of Builder, as its own end would.
    fn leave(self) -> Result<(), String> {
        self.stream.get_ref().shutdown(Shutdown::Write).unwrap();
        self.finish()
    }

    /// Returns the diagnostic of a failure. Neither result has any further output.
    fn finish(mut self) -> Result<(), String> {
        let mut rest = String::new();
        self.stream.read_to_string(&mut rest).unwrap();
        assert_eq!(rest, "");
        let output = self.process.wait_with_output().unwrap();
        let message = String::from_utf8(output.stderr).unwrap();
        if output.status.success() {
            assert_eq!(message, "");
            return Ok(());
        }
        assert_eq!(output.status.code(), Some(1));
        let message = message.strip_prefix("karyo-builder: ").unwrap();
        Err(message.strip_suffix('\n').unwrap().to_owned())
    }
}

fn refused(message: &str) -> Result<(), String> {
    Err(message.to_owned())
}

#[test]
fn a_new_directory_is_private_and_has_a_random_name() {
    let hexadecimal = |byte: u8| matches!(byte, b'0'..=b'9' | b'a'..=b'f');
    let folder = Folder::new();
    let mut found = HashSet::new();
    for prefix in PREFIXES {
        for _ in 0..4 {
            let mut session = Session::start(&[folder.0.as_os_str(), OsStr::new(prefix)]);
            let name = session.name(&folder.0);
            let random = name.strip_prefix(prefix).unwrap();
            assert_eq!(random.len(), 32);
            assert!(random.bytes().all(hexadecimal));
            // Nothing exists before Builder knows the name.
            let path = folder.path(&name);
            assert!(!path.exists());
            session.send("CREATE\n");
            session.confirmed(&path);
            let status = fs::symlink_metadata(&path).unwrap();
            assert!(status.is_dir());
            assert_eq!(status.mode() & 0o777, 0o700);
            session.send("KEEP\n");
            assert_eq!(session.finish(), Ok(()));
            assert!(names(&path).is_empty());
            assert!(found.insert(random.to_owned()));
        }
    }
    assert_eq!(names(&folder.0).len(), found.len());
}

#[test]
fn a_directory_that_builder_does_not_take_over_is_removed() {
    let folder = Folder::new();
    let (session, _) = Session::announced(&folder.0);
    assert_eq!(session.leave(), refused(UNAVAILABLE));
    let (mut session, _) = Session::announced(&folder.0);
    session.send("REMOVE\n");
    assert_eq!(session.finish(), refused(ARGUMENTS));

    let (session, _) = Session::created(&folder.0);
    assert_eq!(session.leave(), refused(UNAVAILABLE));
    for message in ["DROP\n", "KEEP "] {
        let (mut session, _) = Session::created(&folder.0);
        session.send(message);
        assert_eq!(session.finish(), refused(ARGUMENTS));
    }
    // An incomplete message is not enough.
    let (mut session, _) = Session::created(&folder.0);
    session.send("KEEP");
    assert_eq!(session.leave(), refused(UNAVAILABLE));
    assert!(names(&folder.0).is_empty());
}

#[test]
fn an_existing_name_is_neither_used_nor_removed() {
    let folder = Folder::new();
    let outside = folder.path("outside");
    fs::create_dir(&outside).unwrap();
    let parent = folder.path("parent");
    fs::create_dir(&parent).unwrap();
    let occupy: [&dyn Fn(&Path); 4] = [
        &|path: &Path| fs::create_dir(path).unwrap(),
        &|path: &Path| fs::write(path, "keep").unwrap(),
        &|path: &Path| symlink(&outside, path).unwrap(),
        &|path: &Path| symlink("missing", path).unwrap(),
    ];
    for create in occupy {
        let (mut session, name) = Session::announced(&parent);
        create(&parent.join(&name));
        let before = identity(&parent.join(&name));
        session.send("CREATE\n");
        assert_eq!(session.finish(), refused(UNAVAILABLE));
        assert_eq!(identity(&parent.join(&name)), before);
    }
    assert_eq!(names(&parent).len(), 4);
    assert!(names(&outside).is_empty());
}

#[test]
fn a_replacement_is_not_removed() {
    let folder = Folder::new();
    let (session, name) = Session::created(&folder.0);
    fs::rename(folder.path(&name), folder.path("moved")).unwrap();
    fs::create_dir(folder.path(&name)).unwrap();
    assert_eq!(session.leave(), refused(UNAVAILABLE));
    assert_eq!(names(&folder.0), [name, "moved".to_owned()]);

    // The original directory stays as well if it is no longer empty.
    let folder = Folder::new();
    let (session, name) = Session::created(&folder.0);
    fs::write(folder.path(&name).join("file"), "keep").unwrap();
    assert_eq!(session.leave(), refused(UNAVAILABLE));
    assert_eq!(names(&folder.path(&name)), ["file"]);
}

#[test]
fn a_killed_program_leaves_at_most_an_empty_private_directory() {
    let folder = Folder::new();
    let (mut session, _) = Session::announced(&folder.0);
    session.process.kill().unwrap();
    assert!(!session.process.wait().unwrap().success());
    assert!(names(&folder.0).is_empty());

    // No program can clean up after this signal. Builder knows the identity by now.
    let (mut session, name) = Session::created(&folder.0);
    session.process.kill().unwrap();
    assert!(!session.process.wait().unwrap().success());
    assert_eq!(names(&folder.0), [name.as_str()]);
    let path = folder.path(&name);
    let status = fs::symlink_metadata(&path).unwrap();
    assert_eq!(status.mode() & 0o777, 0o700);
    assert!(names(&path).is_empty());
}

#[test]
fn the_parent_cannot_be_exchanged() {
    let folder = Folder::new();
    let (parent, moved) = (folder.path("parent"), folder.path("moved"));
    fs::create_dir(&parent).unwrap();
    let (mut session, name) = Session::announced(&parent);
    fs::rename(&parent, &moved).unwrap();
    fs::create_dir(&parent).unwrap();
    session.send("CREATE\n");
    session.confirmed(&moved.join(&name));
    assert!(names(&parent).is_empty());
    assert_eq!(session.leave(), refused(UNAVAILABLE));
    assert!(names(&moved).is_empty());
}

#[test]
fn other_arguments_and_outputs_are_refused() {
    let folder = Folder::new();
    let parent = folder.0.to_str().unwrap();
    let cases: [&[&str]; 11] = [
        &[],
        &[parent],
        &[parent, PREFIX, "canary"],
        &[parent, ""],
        &[parent, "canary-"],
        &[parent, "karyo-apt"],
        &[parent, "karyo-apt-canary"],
        &[parent, "../karyo-apt-"],
        &["", PREFIX],
        &[".", PREFIX],
        &["canary", PREFIX],
    ];
    for arguments in cases {
        let result = Session::start(arguments).finish();
        assert_eq!(result, refused(ARGUMENTS), "{arguments:?}");
    }
    fs::write(folder.path("file"), "keep").unwrap();
    for name in ["file", "missing"] {
        let parent = folder.path(name);
        let result = Session::start(&[parent.as_os_str(), OsStr::new(PREFIX)]).finish();
        assert_eq!(result, refused(UNAVAILABLE), "{name}");
    }
    // A pipe is no socket, so nothing is created.
    let output = command(&[parent, PREFIX]).output().unwrap();
    assert!(output.stdout.is_empty());
    assert_eq!(output.status.code(), Some(1));
    let message = String::from_utf8(output.stderr).unwrap();
    assert_eq!(message, format!("karyo-builder: {CAPTURE}\n"));
    assert_eq!(names(&folder.0), ["file"]);
}

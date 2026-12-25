// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `karyo-recipe inputs` the way Builder does. All files are synthetic.
#![cfg(unix)]

use std::ffi::OsStr;
use std::fs::{self, DirBuilder, File};
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{symlink, DirBuilderExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const INPUT_LINK: &str = "Vendor input paths must not traverse symlinks or junctions";
const INPUT_FILE: &str = "Vendor input must be a bounded single-link regular file";
const MANIFEST: &str = "Distribution input manifest differs from the selected digest";
const PACKAGE_PATH: &str = "Package input requires a canonical relative path";
const PACKAGE_NAME: &str = "Repository inputs require distinct basenames";
const PACKAGE_CHANGED: &str = "Package input changed during preparation";

/// A new private directory, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-inputs-{}-{number}", std::process::id());
        // The path itself must not contain links, unlike that of some systems.
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }

    fn write(&self, name: impl AsRef<Path>, data: impl AsRef<[u8]>) {
        let path = self.path(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, data).unwrap();
    }

    fn folder(&self, name: &str) {
        fs::create_dir_all(self.path(name)).unwrap();
    }

    fn command(&self, arguments: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
        command
            .arg("inputs")
            .args(arguments)
            .current_dir(&self.0)
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    /// Sends some bytes and returns the answer without its length, or the diagnostic.
    fn send(&self, arguments: &[&str], request: &[u8]) -> Result<Vec<u8>, String> {
        let (mut parent, child) = UnixStream::pair().unwrap();
        let process = self
            .command(arguments)
            .stdout(OwnedFd::from(child))
            .spawn()
            .unwrap();
        // The program may end before it has read the request.
        let _ = parent.write_all(request);
        let _ = parent.shutdown(Shutdown::Write);
        let mut answer = Vec::new();
        let received = parent.read_to_end(&mut answer);
        let output = process.wait_with_output().unwrap();
        let message = String::from_utf8(output.stderr).unwrap();
        if output.status.success() {
            received.unwrap();
            assert_eq!(message, "");
            let data = answer.split_off(4);
            let length = u32::from_be_bytes(answer.try_into().unwrap());
            assert_eq!(length as usize, data.len());
            return Ok(data);
        }
        assert_eq!(output.status.code(), Some(1));
        assert!(answer.is_empty());
        let message = message.strip_prefix("karyo-builder: ").unwrap();
        Err(message.strip_suffix('\n').unwrap().to_owned())
    }

    fn ask(&self, arguments: &[&str], request: &Value) -> Result<Vec<u8>, String> {
        self.send(arguments, &frame(request.to_string().as_bytes()))
    }

    fn capture(&self, skipped: &[&str]) -> Result<Value, String> {
        let source = self.path("packages");
        self.capture_from(source.to_str().unwrap(), skipped)
    }

    fn capture_from(&self, source: &str, skipped: &[&str]) -> Result<Value, String> {
        let _ = fs::remove_dir_all(self.path("target"));
        self.folder("target");
        self.ask(&["capture", source, "target"], &json!(skipped))
            .map(|answer| serde_json::from_slice(&answer).unwrap())
    }

    fn inventory(&self) -> Result<Value, String> {
        self.send(&["inventory", "root"], b"")
            .map(|answer| serde_json::from_slice(&answer).unwrap())
    }

    fn copy(&self, selected: &[Value]) -> Result<Value, String> {
        self.ask(&["copy", "root", "copied"], &json!(selected))
            .map(|answer| serde_json::from_slice(&answer).unwrap())
    }

    fn entries(&self, name: &str) -> usize {
        fs::read_dir(self.path(name)).unwrap().count()
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn frame(data: &[u8]) -> Vec<u8> {
    let mut frame = u32::try_from(data.len()).unwrap().to_be_bytes().to_vec();
    frame.extend(data);
    frame
}

fn digest(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn record(file: &str, data: &str) -> Value {
    json!({"file": file, "sha256": digest(data), "bytes": data.len()})
}

fn selected(file: &str, data: &str) -> Value {
    json!({"file": file, "sha256": digest(data)})
}

#[test]
fn a_capture_copies_visible_files_in_order() {
    let folder = Folder::new();
    for name in [
        "b_1.0_all.deb",
        "Z.dsc",
        "a+~%-.tar.xz",
        ".hidden",
        "snapshot/x",
    ] {
        folder.write(format!("packages/{name}"), name);
    }
    let expected = json!([
        record("Z.dsc", "Z.dsc"),
        record("a+~%-.tar.xz", "a+~%-.tar.xz"),
        record("b_1.0_all.deb", "b_1.0_all.deb"),
    ]);
    assert_eq!(folder.capture(&["snapshot"]), Ok(expected));
    assert_eq!(folder.entries("target"), 3);
    assert_eq!(fs::read(folder.path("target/Z.dsc")).unwrap(), b"Z.dsc");
    // Without its declaration, the snapshot is a directory among the packages.
    assert_eq!(folder.capture(&[]), Err(INPUT_FILE.to_owned()));
}

#[test]
fn a_capture_refuses_links_special_and_empty_files() {
    let folder = Folder::new();
    folder.write("outside", "canary");
    folder.folder("packages");
    let input = folder.path("packages/input");
    let refuse = |message: &str| {
        assert_eq!(folder.capture(&[]), Err(message.to_owned()));
        assert_eq!(folder.entries("target"), 0);
        fs::remove_file(&input).unwrap();
    };
    symlink("../outside", &input).unwrap();
    refuse(INPUT_LINK);
    symlink("missing", &input).unwrap();
    refuse(INPUT_LINK);
    fs::hard_link(folder.path("outside"), &input).unwrap();
    refuse(INPUT_FILE);
    File::create(&input).unwrap();
    refuse(INPUT_FILE);
    let _listener = UnixListener::bind(&input).unwrap();
    refuse(INPUT_FILE);
    // This file has no contents on the disk, so only its size is refused.
    let large = File::create(&input).unwrap();
    large.set_len(8 * 1024 * 1024 * 1024 + 1).unwrap();
    refuse(INPUT_FILE);
}

#[test]
fn a_capture_refuses_names_that_are_not_canonical() {
    let folder = Folder::new();
    folder.folder("packages");
    for name in [
        &b"a b"[..],
        b"_a",
        b"a\n",
        b"a\xff",
        "\u{e4}".as_bytes(),
        b"--help",
    ] {
        let input = folder.path("packages").join(OsStr::from_bytes(name));
        fs::write(&input, "canary").unwrap();
        let message = "Local package input requires a canonical basename".to_owned();
        assert_eq!(folder.capture(&[]), Err(message));
        fs::remove_file(input).unwrap();
    }
}

#[test]
fn a_link_in_the_path_matters_only_for_files() {
    let folder = Folder::new();
    folder.folder("real/packages");
    symlink("real", folder.path("link")).unwrap();
    let linked = folder.path("link/packages");
    let linked = linked.to_str().unwrap();
    assert_eq!(folder.capture_from(linked, &[]), Ok(json!([])));
    folder.write("real/packages/input", "data");
    assert_eq!(folder.capture_from(linked, &[]), Err(INPUT_LINK.to_owned()));
    let parent = folder.path("real/../real/packages");
    let expected = json!([record("input", "data")]);
    assert_eq!(
        folder.capture_from(parent.to_str().unwrap(), &[]),
        Ok(expected)
    );
    // Only Builder starts the program, and it always passes a complete path.
    let relative = folder.capture_from("real/packages", &[]);
    assert_eq!(relative, Err(UNAVAILABLE.to_owned()));
}

#[test]
fn a_capture_never_replaces_a_file() {
    let folder = Folder::new();
    folder.write("packages/input", "new");
    folder.write("target/input", "kept");
    let source = folder.path("packages");
    let arguments = ["capture", source.to_str().unwrap(), "target"];
    assert_eq!(
        folder.ask(&arguments, &json!([])),
        Err(UNAVAILABLE.to_owned())
    );
    assert_eq!(fs::read(folder.path("target/input")).unwrap(), b"kept");
}

#[test]
fn an_inventory_is_sorted_by_complete_paths() {
    let folder = Folder::new();
    for name in [
        "a/z",
        "a.b",
        "a/b/c",
        "\u{e4}",
        "\u{1f4dd}",
        "\u{ff5e}",
        "a-",
        "a/capture.json",
    ] {
        folder.write(format!("root/{name}"), name);
    }
    folder.write("root/empty", "");
    folder.write("root/capture.json", "ignored");
    folder.write("root/source.git/HEAD", "ignored");
    symlink("missing", folder.path("root/source.git/link")).unwrap();
    // More than one block of the reader.
    let large = "0123456789abcdef".repeat(100_000);
    folder.write("root/large", &large);
    let expected = json!([
        record("a-", "a-"),
        record("a.b", "a.b"),
        record("a/b/c", "a/b/c"),
        record("a/capture.json", "a/capture.json"),
        record("a/z", "a/z"),
        record("empty", ""),
        record("large", &large),
        record("\u{e4}", "\u{e4}"),
        record("\u{ff5e}", "\u{ff5e}"),
        record("\u{1f4dd}", "\u{1f4dd}"),
    ]);
    assert_eq!(folder.inventory(), Ok(expected));
}

#[test]
fn an_inventory_refuses_links_and_unusual_entries() {
    let folder = Folder::new();
    folder.write("root/a/file", "data");
    let nested = folder.path("root/a/link");
    for target in ["file", "missing", "."] {
        symlink(target, &nested).unwrap();
        let message = "Repository artifacts must not contain symlinks".to_owned();
        assert_eq!(folder.inventory(), Err(message));
        fs::remove_file(&nested).unwrap();
    }
    let top = folder.path("root/top");
    symlink("a", &top).unwrap();
    let message = "Captured distribution files must not be links".to_owned();
    assert_eq!(folder.inventory(), Err(message));
    fs::remove_file(&top).unwrap();

    let _nested = UnixListener::bind(&nested).unwrap();
    assert_eq!(folder.inventory(), Ok(json!([record("a/file", "data")])));
    let _top = UnixListener::bind(&top).unwrap();
    let message = "Captured distribution inputs must be regular files and directories".to_owned();
    assert_eq!(folder.inventory(), Err(message));
    fs::remove_file(&top).unwrap();

    let name = folder.path("root/a").join(OsStr::from_bytes(b"\xff"));
    fs::write(name, "data").unwrap();
    let message = "Distribution input file names must be UTF-8 text".to_owned();
    assert_eq!(folder.inventory(), Err(message));
}

#[test]
fn the_root_must_not_be_a_link() {
    let folder = Folder::new();
    folder.write("real/capture.json", "{}");
    symlink("real", folder.path("root")).unwrap();
    assert_eq!(folder.inventory(), Err(UNAVAILABLE.to_owned()));
    let answer = folder.ask(&["manifest", "root"], &json!(digest("{}")));
    assert_eq!(answer, Err(UNAVAILABLE.to_owned()));
}

#[test]
fn a_manifest_is_returned_only_with_its_checksum() {
    let folder = Folder::new();
    folder.folder("root");
    let ask = |expected: &str| folder.ask(&["manifest", "root"], &json!(expected));
    assert_eq!(ask(&digest("data")), Err(UNAVAILABLE.to_owned()));
    folder.write("root/capture.json", "data");
    assert_eq!(ask(&digest("data")), Ok(b"data".to_vec()));
    for expected in [
        digest("other"),
        digest("data").to_uppercase(),
        String::new(),
    ] {
        assert_eq!(ask(&expected), Err(MANIFEST.to_owned()));
    }
    let path = folder.path("root/capture.json");
    fs::rename(&path, folder.path("root/other")).unwrap();
    symlink("other", &path).unwrap();
    assert_eq!(ask(&digest("data")), Err(MANIFEST.to_owned()));
    fs::remove_file(&path).unwrap();
    let large = File::create(&path).unwrap();
    large.set_len(64 * 1024 * 1024 + 1).unwrap();
    let message = "Distribution input manifest exceeds its limit".to_owned();
    assert_eq!(ask(&digest("data")), Err(message));
}

#[test]
fn a_copy_shares_sources_and_keeps_the_order() {
    let folder = Folder::new();
    for (name, data) in [
        ("one/b.dsc", "same"),
        ("two/b.dsc", "same"),
        ("a.deb", "binary"),
    ] {
        folder.write(format!("root/{name}"), data);
    }
    let answer = folder.copy(&[
        selected("one/b.dsc", "same"),
        selected("a.deb", "binary"),
        selected("two/b.dsc", "same"),
    ]);
    let expected = json!([record("b.dsc", "same"), record("a.deb", "binary")]);
    assert_eq!(answer, Ok(expected));
    assert_eq!(fs::read(folder.path("copied/a.deb")).unwrap(), b"binary");
    assert_eq!(folder.entries("copied"), 2);
    // An existing directory is never completed or replaced.
    assert_eq!(folder.copy(&[]), Err(UNAVAILABLE.to_owned()));
    assert_eq!(folder.entries("copied"), 2);
}

#[test]
fn a_copy_refuses_a_list_before_it_creates_anything() {
    let folder = Folder::new();
    folder.write("outside", "data");
    for name in ["one/a.deb", "two/a.deb", "one/a.dsc"] {
        folder.write(format!("root/{name}"), "data");
    }
    folder.write("root/two/a.dsc", "other");
    let pairs = [
        [selected("one/a.deb", "data"), selected("two/a.deb", "data")],
        [
            selected("one/a.dsc", "data"),
            selected("two/a.dsc", "other"),
        ],
    ];
    for pair in pairs {
        assert_eq!(folder.copy(&pair), Err(PACKAGE_NAME.to_owned()));
    }
    let outside = folder.path("outside");
    for name in [
        "../outside",
        "one/../../outside",
        "",
        ".",
        "..",
        "one/",
        "./one/a.dsc",
        "one//a.dsc",
        "one/a.dsc\0",
        outside.to_str().unwrap(),
    ] {
        let list = [selected("one/a.deb", "data"), selected(name, "data")];
        assert_eq!(folder.copy(&list), Err(PACKAGE_PATH.to_owned()), "{name:?}");
    }
    assert!(!folder.path("copied").exists());
}

#[test]
fn a_copy_leaves_no_changed_or_redirected_file() {
    let folder = Folder::new();
    folder.write("outside/file", "data");
    folder.write("root/changed", "other");
    symlink("../outside", folder.path("root/folder")).unwrap();
    symlink("../outside/file", folder.path("root/link")).unwrap();
    folder.folder("root/directory");
    let _socket = UnixListener::bind(folder.path("root/socket")).unwrap();
    for (name, message) in [
        ("changed", PACKAGE_CHANGED),
        ("folder/file", PACKAGE_CHANGED),
        ("link", PACKAGE_CHANGED),
        ("directory", PACKAGE_CHANGED),
        ("socket", PACKAGE_CHANGED),
        ("changed/file", PACKAGE_CHANGED),
        ("missing", UNAVAILABLE),
    ] {
        assert_eq!(
            folder.copy(&[selected(name, "data")]),
            Err(message.to_owned()),
            "{name}"
        );
        assert_eq!(folder.entries("copied"), 0);
        fs::remove_dir(folder.path("copied")).unwrap();
    }
}

#[test]
fn incomplete_or_unsupported_requests_change_nothing() {
    let folder = Folder::new();
    folder.write("root/file", "data");
    let copy = ["copy", "root", "copied"];
    let valid = frame(json!([selected("file", "data")]).to_string().as_bytes());
    let mut large = (64 * 1024 * 1024 + 1_u32).to_be_bytes().to_vec();
    large.extend(b"[]");
    assert_eq!(folder.send(&copy, &valid[..3]), Err(UNAVAILABLE.to_owned()));
    // A cut list would still be valid data if the length were ignored.
    let mut cut = frame(b"[]");
    cut[3] = 3;
    let mut requests = vec![cut, valid[..valid.len() - 1].to_vec(), large];
    for data in [
        &b""[..],
        b"{}",
        b"[1]",
        b"[] []",
        br#"[{"file": "file"}]"#,
        br#"[{"file": "file", "sha256": "", "canary": 1}]"#,
        br#"[{"file": "\udcff", "sha256": ""}]"#,
    ] {
        requests.push(frame(data));
    }
    for request in requests {
        assert_eq!(folder.send(&copy, &request), Err(ARGUMENTS.to_owned()));
    }
    let unsupported: [&[&str]; 6] = [
        &[],
        &["canary"],
        &["copy", "root"],
        &["capture", "root", "copied", "canary"],
        &["inventory"],
        &["manifest", "root", "canary"],
    ];
    for arguments in unsupported {
        assert_eq!(folder.send(arguments, &valid), Err(ARGUMENTS.to_owned()));
    }
    assert!(!folder.path("copied").exists());
}

#[test]
fn only_an_anonymous_socket_receives_answers() {
    let folder = Folder::new();
    folder.write("root/file", "data");
    let output = folder.command(&["inventory", "root"]).output().unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    let path = folder.path("output");
    let output = folder
        .command(&["inventory", "root"])
        .stdout(File::create(&path).unwrap())
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(fs::read(path).unwrap(), b"");
}

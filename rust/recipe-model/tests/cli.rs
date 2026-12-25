// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs the built `karyo-recipe` the way Builder does. All recipes are synthetic.
#![cfg(unix)]

use std::ffi::{OsStr, OsString};
use std::fs::{self, DirBuilder, File, Permissions};
use std::io::Read;
use std::net::{TcpListener, TcpStream};
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::os::unix::net::{UnixDatagram, UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::Value;

const RECIPE: &str = r#"# A comment that only the raw bytes keep: é
users:
- id: owner
  account: {installer: true}
  workspaces: [{id: main, title: Main}]
schema: 1
system:
  name: Exämple
  version: '1.0'
  base: {repository: /srv/example, ref: main, recipe: image.json}
files:
- user: owner
  workspace: main
  target: a
  value: {json: {z: 18446744073709551616, a: canary}}
"#;
const SUMMARY: &str = concat!(
    r#"{"status": "valid", "schema": 1, "confidential": true, "users": 1, "workspaces": 1, "#,
    r#""desktops": 1, "repositories": 0, "files": 1, "extensions": 0}"#,
    "\n"
);
const UNAVAILABLE: &str =
    "karyo-builder: distribution input or output is unavailable; check the selected local files\n";
const CAPTURE: &str = "karyo-builder: recipe capture is available only to Builder itself\n";

/// A new private directory with `recipe.yaml`, which is removed with its content.
///
/// It is not in the target directory, whose path can be too long for a socket.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-recipe-{}-{number}", std::process::id());
        let path = std::env::temp_dir().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        let folder = Self(path);
        fs::write(folder.path("recipe.yaml"), RECIPE).unwrap();
        folder
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }

    fn command(&self, arguments: &[&OsStr]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
        command
            .args(arguments)
            .current_dir(&self.0)
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    fn run(&self, arguments: &[&str]) -> Output {
        let arguments: Vec<&OsStr> = arguments.iter().map(OsStr::new).collect();
        self.command(&arguments).output().unwrap()
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn assert_success(output: &Output) {
    assert_eq!(String::from_utf8_lossy(&output.stderr), "");
    assert_eq!(String::from_utf8_lossy(&output.stdout), SUMMARY);
    assert_eq!(output.status.code(), Some(0));
}

fn assert_failure(output: &Output, message: &str) {
    assert_eq!(String::from_utf8_lossy(&output.stderr), message);
    assert!(output.stdout.is_empty());
    assert_eq!(output.status.code(), Some(1));
}

/// Runs `capture` with a socket pair and returns everything that it has sent.
fn captured(folder: &Folder, path: &OsStr) -> (Output, Vec<u8>) {
    let (mut parent, child) = UnixStream::pair().unwrap();
    // The command holds the other end, so it must be gone before the read.
    let process = folder
        .command(&[OsStr::new("capture"), path])
        .stdout(OwnedFd::from(child))
        .spawn()
        .unwrap();
    let mut data = Vec::new();
    parent.read_to_end(&mut data).unwrap();
    (process.wait_with_output().unwrap(), data)
}

#[test]
fn validation_and_a_plan_without_a_file_print_the_same_line() {
    let folder = Folder::new();
    assert_success(&folder.run(&["validate", "recipe.yaml"]));
    assert_success(&folder.run(&["plan", "recipe.yaml"]));
    assert_eq!(fs::read_dir(&folder.0).unwrap().count(), 1);
}

#[test]
fn a_plan_file_is_private_and_redacted() {
    let folder = Folder::new();
    assert_success(&folder.run(&["plan", "recipe.yaml", "plan.json"]));
    let path = folder.path("plan.json");
    let mode = fs::metadata(&path).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    let text = fs::read_to_string(path).unwrap();
    assert!(text.is_ascii() && text.ends_with("}\n"));
    assert!(text.contains(r#""name": "Ex\u00e4mple""#));
    assert!(!text.contains("canary") && !text.contains("18446744073709551616"));
    let plan: Value = serde_json::from_str(&text).unwrap();
    assert_eq!(plan["kind"], "distribution-plan");
    assert_eq!(plan["base_resolved"], false);
    let value = &plan["configuration"]["files"][0]["value"];
    assert_eq!(value.to_string(), r#"{"redacted":true}"#);
}

#[test]
fn a_plan_never_replaces_a_file_or_follows_a_link() {
    let folder = Folder::new();
    fs::write(folder.path("existing"), "kept").unwrap();
    symlink("existing", folder.path("link")).unwrap();
    symlink("missing", folder.path("dangling")).unwrap();
    for output in ["existing", "link", "dangling", "", ".", "absent/plan.json"] {
        let result = folder.run(&["plan", "recipe.yaml", output]);
        assert_failure(&result, UNAVAILABLE);
    }
    assert_eq!(fs::read(folder.path("existing")).unwrap(), b"kept");
    assert!(!folder.path("missing").exists());
}

#[test]
fn an_invalid_recipe_creates_no_plan() {
    let folder = Folder::new();
    fs::write(
        folder.path("recipe.yaml"),
        "schema: 2\nsystem: {}\nusers: []\n",
    )
    .unwrap();
    let output = folder.run(&["plan", "recipe.yaml", "plan.json"]);
    let message = "karyo-builder: Only distribution schema 1 is supported\n";
    assert_failure(&output, message);
    assert!(!folder.path("plan.json").exists());
}

#[test]
fn paths_may_begin_with_a_dash_or_be_no_text() {
    let folder = Folder::new();
    for (number, name) in [&b"--help"[..], b"-", b"\xff\n.yaml"].iter().enumerate() {
        let name = OsString::from_vec(name.to_vec());
        fs::write(folder.path(&name), RECIPE).unwrap();
        let mut output = OsString::from_vec(b"-\xfe".to_vec());
        output.push(number.to_string());
        let run = |arguments: &[&OsStr]| folder.command(arguments).output().unwrap();
        assert_success(&run(&[OsStr::new("validate"), &name]));
        assert_success(&run(&[OsStr::new("plan"), &name, &output]));
        assert!(folder.path(&output).is_file());
        let (process, data) = captured(&folder, &name);
        assert!(process.status.success() && !data.is_empty());
    }
}

#[test]
fn trailing_slashes_and_empty_paths_are_read_like_in_python() {
    let folder = Folder::new();
    assert_success(&folder.run(&["plan", "recipe.yaml/", "plan.json/"]));
    assert!(folder.path("plan.json").is_file());
    let message =
        "karyo-builder: YAML input requires a bounded regular file with appropriate permissions\n";
    assert_failure(&folder.run(&["validate", ""]), message);
}

#[test]
fn a_capture_has_the_exact_bytes_and_the_normalized_recipe() {
    let folder = Folder::new();
    let (output, data) = captured(&folder, OsStr::new("recipe.yaml"));
    assert_eq!(String::from_utf8_lossy(&output.stderr), "");
    assert!(output.status.success());
    let (length, rest) = data.split_at(4);
    let length = u32::from_be_bytes(length.try_into().unwrap()) as usize;
    let (raw, normalized) = rest.split_at(length);
    assert_eq!(raw, RECIPE.as_bytes());
    let normalized = std::str::from_utf8(normalized).unwrap();
    assert!(normalized.starts_with(r#"{"users":[{"id":"owner","#));
    assert!(normalized.contains(r#""value":{"json":{"z":18446744073709551616,"a":"canary"}}"#));
    assert!(normalized.contains(r#""name":"Exämple""#));
    assert!(normalized.ends_with(r#""extensions":[],"output":{}}"#));
}

#[test]
fn a_capture_can_exceed_the_buffer_of_the_socket() {
    let folder = Folder::new();
    let raw = format!("{RECIPE}{}", "# padding\n".repeat(100_000));
    fs::write(folder.path("recipe.yaml"), &raw).unwrap();
    let (output, data) = captured(&folder, OsStr::new("recipe.yaml"));
    assert!(output.status.success());
    assert_eq!(data[..4], u32::try_from(raw.len()).unwrap().to_be_bytes());
    assert!(data[4..].starts_with(raw.as_bytes()));
}

#[test]
fn a_failed_capture_sends_nothing() {
    let folder = Folder::new();
    fs::write(folder.path("invalid.yaml"), "canary: [canary]\n").unwrap();
    let message = "karyo-builder: Distribution mapping has missing or unsupported fields\n";
    for (name, message) in [("invalid.yaml", message), ("missing.yaml", UNAVAILABLE)] {
        let (output, data) = captured(&folder, OsStr::new(name));
        assert!(data.is_empty());
        assert_failure(&output, message);
    }
}

#[test]
fn a_reader_that_leaves_is_an_ordinary_failure() {
    let folder = Folder::new();
    let raw = format!("{RECIPE}{}", "# padding\n".repeat(100_000));
    fs::write(folder.path("recipe.yaml"), raw).unwrap();
    let (parent, child) = UnixStream::pair().unwrap();
    let process = folder
        .command(&[OsStr::new("capture"), OsStr::new("recipe.yaml")])
        .stdout(OwnedFd::from(child))
        .spawn()
        .unwrap();
    drop(parent);
    let output = process.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(1));
    // The end may be gone before or after the check of the socket.
    let message = String::from_utf8(output.stderr).unwrap();
    assert!([UNAVAILABLE, CAPTURE].contains(&message.as_str()));
}

#[test]
fn a_capture_refuses_every_other_output() {
    let folder = Folder::new();
    assert_failure(&folder.run(&["capture", "recipe.yaml"]), CAPTURE);

    let file = folder.path("output");
    let address = folder.path("socket");
    let listener = UnixListener::bind(&address).unwrap();
    let client = UnixStream::connect(&address).unwrap();
    let (server, _) = listener.accept().unwrap();
    let internet = TcpListener::bind("127.0.0.1:0").unwrap();
    let remote = TcpStream::connect(internet.local_addr().unwrap()).unwrap();
    let outputs: [OwnedFd; 7] = [
        File::create(&file).unwrap().into(),
        File::options()
            .write(true)
            .open("/dev/null")
            .unwrap()
            .into(),
        client.into(),
        server.into(),
        listener.into(),
        UnixDatagram::unbound().unwrap().into(),
        remote.into(),
    ];
    for output in outputs {
        // A missing recipe has the same answer, because the output is checked first.
        let output = folder
            .command(&[OsStr::new("capture"), OsStr::new("missing.yaml")])
            .stdout(output)
            .output()
            .unwrap();
        assert_failure(&output, CAPTURE);
    }
    assert_eq!(fs::read(file).unwrap(), b"");
}

#[test]
fn unsupported_arguments_are_not_repeated() {
    let folder = Folder::new();
    let message = "karyo-builder: the internal recipe helper received unsupported arguments\n";
    let cases: [&[&str]; 11] = [
        &[],
        &["canary"],
        &["--help"],
        &["validate"],
        &["plan"],
        &["capture"],
        &["Validate", "recipe.yaml"],
        &["validate", "recipe.yaml", "canary"],
        &["capture", "recipe.yaml", "canary"],
        &["plan", "recipe.yaml", "canary", "canary"],
        &["plan", "recipe.yaml", "--output", "canary"],
    ];
    for arguments in cases {
        assert_failure(&folder.run(arguments), message);
    }
    assert!(!folder.path("canary").exists());
}

#[test]
fn failures_reveal_neither_paths_nor_values() {
    let folder = Folder::new();
    fs::write(folder.path("canary.yaml"), "canary: 'canary\n").unwrap();
    symlink("recipe.yaml", folder.path("canary-link")).unwrap();
    fs::create_dir(folder.path("canary-folder")).unwrap();
    for name in [
        "canary.yaml",
        "canary-link",
        "canary-folder",
        "canary-missing",
    ] {
        for operation in ["validate", "plan", "capture"] {
            let (output, data) = if operation == "capture" {
                captured(&folder, OsStr::new(name))
            } else {
                let output = folder.run(&[operation, name]);
                let data = output.stdout.clone();
                (output, data)
            };
            let message = String::from_utf8(output.stderr).unwrap();
            assert_eq!(output.status.code(), Some(1));
            assert!(data.is_empty());
            assert!(message.starts_with("karyo-builder: ") && message.ends_with('\n'));
            assert_eq!(message.lines().count(), 1);
            assert!(!message.contains("canary"), "{message}");
        }
    }
}

#[test]
fn a_recipe_may_be_readable_for_others() {
    let folder = Folder::new();
    let path = folder.path("recipe.yaml");
    fs::set_permissions(path, Permissions::from_mode(0o644)).unwrap();
    assert_success(&folder.run(&["validate", "recipe.yaml"]));
}

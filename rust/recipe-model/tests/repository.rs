// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `karyo-recipe record-repository` the way Builder does. All files are synthetic.
#![cfg(unix)]
// One test describes a whole manifest with a single json! macro.
#![recursion_limit = "256"]

use std::fs::{self, DirBuilder, File};
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::fs::{symlink, DirBuilderExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";
const LINK: &str = "Repository artifacts must not contain symlinks";
const UNSIGNED: &str = "Repository stage must produce unsigned package indexes";
const RECORDS: &str = "Repository generation left an incomplete or invalid build record";
const RUNNER: &str = "Repository runner identity is missing or invalid; rebuild the SDK image";

/// A new private directory with a complete stage, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-repository-{}-{number}", std::process::id());
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        let folder = Self(path);
        folder.write("repository/dists/trixie/Release", "release");
        folder.write("repository/dists/trixie/main/Packages", "packages");
        folder.write("build.log", "log");
        folder.write("binary-inputs.json", "[]");
        folder.write("environment.json", environment(&"b".repeat(64)));
        folder
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join("stage").join(name)
    }

    fn write(&self, name: &str, data: impl AsRef<[u8]>) {
        let path = self.path(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, data).unwrap();
    }

    fn command(&self, arguments: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
        command
            .arg("record-repository")
            .args(arguments)
            .current_dir(&self.0)
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    /// Sends some bytes and returns the diagnostic of a refusal.
    fn send(&self, arguments: &[&str], request: &[u8]) -> Result<(), String> {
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
            assert_eq!((answer.as_slice(), message.as_str()), (&b"OK\n"[..], ""));
            return Ok(());
        }
        assert_eq!(output.status.code(), Some(1));
        assert!(answer.is_empty());
        let message = message.strip_prefix("karyo-builder: ").unwrap();
        Err(message.strip_suffix('\n').unwrap().to_owned())
    }

    fn record(&self) -> Result<(), String> {
        self.send(&["stage"], &frame(&request()))
    }

    fn refuse(&self, message: &str) {
        assert_eq!(self.record(), Err(message.to_owned()));
        self.assert_unrecorded();
    }

    fn assert_unrecorded(&self) {
        for name in ["manifest.json", "SHA256SUMS"] {
            assert!(!self.path(name).exists(), "{name}");
        }
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn environment(runner: &str) -> String {
    json!({"packages": ["a=1"], "reprepro": "synthetic", "runner_sha256": runner}).to_string()
}

/// The fields of the recipe are not in alphabetical order.
fn request() -> String {
    format!(
        concat!(
            r#"{{"builder_version":"0.1","image_id":"sha256:{image}","recipe_sha256":"{recipe}","#,
            r#""configuration":{{"schema":1,"origin":"\u00c4","codename":"trixie"}},"#,
            r#""inputs":[{{"file":"a.deb","sha256":"{recipe}","bytes":7}}]}}"#
        ),
        image = "a".repeat(64),
        recipe = "c".repeat(64),
    )
}

fn frame(data: &str) -> Vec<u8> {
    let mut frame = u32::try_from(data.len()).unwrap().to_be_bytes().to_vec();
    frame.extend(data.as_bytes());
    frame
}

fn digest(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

#[test]
fn a_complete_stage_gets_a_manifest_and_checksums() {
    let folder = Folder::new();
    assert_eq!(folder.record(), Ok(()));
    let manifest = fs::read_to_string(folder.path("manifest.json")).unwrap();
    let value: Value = serde_json::from_str(&manifest).unwrap();
    let (release, packages) = (digest("release"), digest("packages"));
    let expected = json!({
        "schema": 1, "kind": "apt-repository", "status": "success", "signatures": "absent",
        "builder_version": "0.1", "recipe_sha256": "c".repeat(64),
        "configuration": {"schema": 1, "origin": "\u{c4}", "codename": "trixie"},
        "inputs": [{"file": "a.deb", "sha256": "c".repeat(64), "bytes": 7}],
        "binary_inputs": [],
        "environment": {"image_id": format!("sha256:{}", "a".repeat(64)),
                        "packages": ["a=1"], "reprepro": "synthetic"},
        "runner_sha256": "b".repeat(64), "build_log_sha256": digest("log"),
        "validation": {"native_repository_check": "passed",
                       "source_pgp_authentication": "not-evaluated",
                       "apt_install": "not-run", "signing": "separate-stage"},
        "files": [{"file": "dists/trixie/Release", "sha256": release, "bytes": 7},
                  {"file": "dists/trixie/main/Packages", "sha256": packages, "bytes": 8}],
    });
    assert_eq!(value, expected);
    // The order and the escapes are those of Python, which `test_native_repository.py`
    // compares completely.
    assert!(manifest.starts_with("{\n  \"schema\": 1,\n  \"kind\": \"apt-repository\",\n"));
    assert!(manifest.contains("\"schema\": 1,\n    \"origin\": \"\\u00c4\",\n    \"codename\""));
    assert!(manifest.contains("\"environment\": {\n    \"image_id\": "));
    assert!(manifest.ends_with("\n}\n"));
    assert_eq!(
        fs::read_to_string(folder.path("SHA256SUMS")).unwrap(),
        format!(
            "{release}  repository/dists/trixie/Release\n\
             {packages}  repository/dists/trixie/main/Packages\n\
             {}  manifest.json\n",
            digest(&manifest)
        )
    );
}

#[test]
fn signed_linked_and_absent_repositories_are_refused() {
    let folder = Folder::new();
    for (name, message) in [("InRelease", UNSIGNED), ("Release.gpg", UNSIGNED)] {
        let path = folder.path("repository/dists/trixie").join(name);
        fs::write(&path, "synthetic").unwrap();
        folder.refuse(message);
        fs::remove_file(&path).unwrap();
    }
    let link = folder.path("repository/dists/link");
    symlink("trixie", &link).unwrap();
    folder.refuse(LINK);
    fs::remove_file(&link).unwrap();
    fs::rename(folder.path("repository"), folder.path("other")).unwrap();
    folder.refuse(UNSIGNED);
    symlink("other", folder.path("repository")).unwrap();
    folder.refuse(LINK);
}

#[test]
fn the_records_of_the_sdk_must_be_complete() {
    let folder = Folder::new();
    for runner in ["", &"B".repeat(64), &"b".repeat(63)] {
        folder.write("environment.json", environment(runner));
        folder.refuse(RUNNER);
    }
    folder.write("environment.json", "{}");
    folder.refuse(RUNNER);
    // The image is known from Docker. A container cannot state another one.
    let other = r#"{"image_id":"sha256:canary","#;
    folder.write(
        "environment.json",
        environment(&"b".repeat(64)).replacen('{', other, 1),
    );
    folder.refuse(RECORDS);
    folder.write("environment.json", "canary");
    folder.refuse(RECORDS);
    folder.write("environment.json", environment(&"b".repeat(64)));
    folder.write("binary-inputs.json", "{}");
    folder.refuse(RECORDS);
    folder.write("binary-inputs.json", "[]");
    fs::remove_file(folder.path("build.log")).unwrap();
    folder.refuse(RECORDS);
    folder.write("build.log", "log");
    assert_eq!(folder.record(), Ok(()));
}

#[test]
fn an_earlier_record_is_kept() {
    let folder = Folder::new();
    folder.write("manifest.json", "kept");
    assert_eq!(folder.record(), Err(UNAVAILABLE.to_owned()));
    assert_eq!(fs::read(folder.path("manifest.json")).unwrap(), b"kept");
    assert!(!folder.path("SHA256SUMS").exists());
}

#[test]
fn incomplete_or_unsupported_requests_record_nothing() {
    let folder = Folder::new();
    let valid = request();
    let mut requests = vec![frame(&valid)];
    requests[0].pop();
    for (old, new) in [
        ("sha256:", "canary:"),
        (r#""recipe_sha256":"c"#, r#""recipe_sha256":"C"#),
        (r#""schema":1"#, r#""schema":0.5"#),
        (r#""schema":1"#, r#""schema":1,"schema":1"#),
        (r#""builder_version""#, r#""canary""#),
        (r#""inputs":["#, r#""canary":1,"inputs":["#),
    ] {
        let changed = valid.replacen(old, new, 1);
        assert_ne!(changed, valid);
        requests.push(frame(&changed));
    }
    for data in ["", "[]", "null", "canary"] {
        requests.push(frame(data));
    }
    for request in requests {
        let result = folder.send(&["stage"], &request);
        assert_eq!(result, Err(ARGUMENTS.to_owned()));
        folder.assert_unrecorded();
    }
    let unsupported: [&[&str]; 2] = [&[], &["stage", "canary"]];
    for arguments in unsupported {
        let result = folder.send(arguments, &frame(&valid));
        assert_eq!(result, Err(ARGUMENTS.to_owned()));
    }
    let result = folder.send(&["missing"], &frame(&valid));
    assert_eq!(result, Err(UNAVAILABLE.to_owned()));
}

#[test]
fn only_an_anonymous_socket_starts_a_record() {
    let folder = Folder::new();
    let path = folder.0.join("output");
    let output = folder
        .command(&["stage"])
        .stdout(File::create(&path).unwrap())
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let message = format!("karyo-builder: {CAPTURE}\n");
    assert_eq!(String::from_utf8(output.stderr).unwrap(), message);
    assert_eq!(fs::read(path).unwrap(), b"");
    folder.assert_unrecorded();
}

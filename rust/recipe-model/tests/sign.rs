// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `sign-apt` and performs its stages the way Builder does. There is no key, and all
//! signatures are synthetic. `tests/test_native_sign.py` runs it together with Builder.
#![cfg(target_os = "linux")]

use std::ffi::OsString;
use std::fs::{self, DirBuilder};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "Repository changed during signing capture";
const EXPORT: &str = "Signing changed the Release input or did not export its public key";
const SECRET: &str = "The exported keyring contains secret key material";
const IDENTITY: &str = "The exported keyring does not belong to the selected signing key";
const RECORDS: &str = "Signing records differ from the verified result";

const JOB: &str = "20260101T000000Z-0a1b2c3d";
const STAGED: &str = "output/.partial-signing-20260101T000000Z-0a1b2c3d";
const RELEASE: &str = "repository/dists/trixie/Release";
const KEYRING: &str = "repository/archive-keyring.gpg";
const STAGES: [&str; 11] = [
    "keys",
    "capture",
    "clearsign",
    "verify-clearsigned",
    "detach-sign",
    "verify-detached",
    "export",
    "show-export",
    "version",
    "record",
    "done",
];

fn digest(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn key() -> String {
    "A".repeat(40)
}

/// The listing of a keyring with one primary key.
fn keyring(fingerprint: &str) -> String {
    format!("pub:-:255:22:\nfpr:::::::::{fingerprint}:\nuid:-:\n")
}

fn selection() -> Value {
    json!({"fingerprint": key(), "job": JOB, "builder_version": "1.0",
           "signer_sha256": "b".repeat(64)})
}

/// A new private directory, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    /// Creates a snapshot with two files, the output and the storage of the keys.
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-sign-{}-{number}", std::process::id());
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        let folder = Self(path);
        folder.save("snapshot/repository/dists/trixie/Release", "release");
        folder.save("snapshot/repository/pool/a.deb", "package");
        let file = |name: &str, data: &str| json!({"file": name, "sha256": digest(data), "bytes": data.len()});
        let manifest = json!({
            "schema": 1, "kind": "apt-repository", "status": "success", "signatures": "absent",
            "configuration": {"codename": "trixie"}, "inputs": [],
            // The order of the list does not matter.
            "files": [file("pool/a.deb", "package"), file("dists/trixie/Release", "release")]});
        folder.save("snapshot/manifest.json", manifest.to_string());
        fs::create_dir(folder.path("output")).unwrap();
        fs::create_dir(folder.path("keys")).unwrap();
        folder
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }

    /// Writes a file and creates its missing parents.
    fn save(&self, name: &str, content: impl AsRef<[u8]>) {
        let path = self.path(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, content).unwrap();
    }

    fn staged(&self, name: &str, content: impl AsRef<[u8]>) {
        self.save(&format!("{STAGED}/{name}"), content);
    }

    fn arguments(&self) -> Vec<OsString> {
        ["snapshot", "output", "keys"]
            .map(|name| OsString::from(self.path(name)))
            .to_vec()
    }

    fn run(&self, arguments: &[OsString]) -> Flow {
        let (stream, child) = UnixStream::pair().unwrap();
        // A defect must not block the tests.
        let limit = Some(Duration::from_secs(60));
        stream.set_read_timeout(limit).unwrap();
        stream.set_write_timeout(limit).unwrap();
        let process = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"))
            .arg("sign-apt")
            .args(arguments)
            .env_clear()
            .stdin(Stdio::null())
            .stderr(Stdio::piped())
            .stdout(OwnedFd::from(child))
            .spawn()
            .unwrap();
        Flow { stream, process }
    }

    fn start(&self) -> Flow {
        let mut flow = self.run(&self.arguments());
        flow.send(&selection());
        flow
    }

    /// Performs a stage successfully and returns its output.
    fn perform(&self, request: &Value) -> String {
        let status = format!(
            "[GNUPG:] VALIDSIG {0} 2026-01-01 0 0 4 0 22 10 00 {0}",
            key()
        );
        match request["stage"].as_str().unwrap() {
            "keys" => return format!("fpr:::::::::{}:", key()),
            "capture" => {
                self.staged(RELEASE, "release");
                self.staged("repository/pool/a.deb", "package");
            }
            "clearsign" => self.staged("repository/dists/trixie/InRelease", "inline"),
            "detach-sign" => self.staged("repository/dists/trixie/Release.gpg", "detached"),
            "verify-clearsigned" | "verify-detached" => return status,
            // The headers of a public key, an identity and a signature.
            "export" => self.staged(KEYRING, b"\x98\x01k\xb4\x01u\x88\x01s"),
            "show-export" => return keyring(&key()),
            "version" => return "gpg (GnuPG) 2.4\nmore".to_owned(),
            "record" => {
                self.staged("manifest.json", request["manifest"].as_str().unwrap());
                self.staged("SHA256SUMS", request["checksums"].as_str().unwrap());
            }
            stage => panic!("unknown stage {stage}"),
        }
        String::new()
    }

    /// Returns a flow that waits for the answer of this stage, and its request.
    fn reach(&self, stage: &str) -> (Flow, Value) {
        let mut flow = self.start();
        for expected in STAGES {
            let request = flow.receive().expect("the signing must continue");
            assert_eq!(request["stage"], expected);
            if expected == stage {
                return (flow, request);
            }
            flow.answer(&self.perform(&request));
        }
        panic!("unknown stage {stage}");
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Builder's side of a running signing.
struct Flow {
    stream: UnixStream,
    process: Child,
}

impl Flow {
    fn send(&mut self, message: &Value) {
        self.send_raw(message.to_string().as_bytes());
    }

    fn send_raw(&mut self, message: &[u8]) {
        let size = (message.len() as u32).to_be_bytes();
        let frame = [&size[..], message].concat();
        self.stream.write_all(&frame).unwrap();
    }

    fn answer(&mut self, output: &str) {
        self.send(&json!({ "output": output }));
    }

    /// Returns the next request, or `None` at the end.
    fn receive(&mut self) -> Option<Value> {
        let mut size = [0; 4];
        if let Err(error) = self.stream.read_exact(&mut size) {
            // The kernel reports a reset if the program has left data unread.
            let ends = [ErrorKind::UnexpectedEof, ErrorKind::ConnectionReset];
            assert!(ends.contains(&error.kind()), "{error}");
            return None;
        }
        let mut data = vec![0; u32::from_be_bytes(size) as usize];
        self.stream.read_exact(&mut data).unwrap();
        Some(serde_json::from_slice(&data).unwrap())
    }

    /// Closes the socket and returns the diagnostic of the failure.
    fn close(self) -> String {
        let Self { stream, process } = self;
        drop(stream);
        let output = process.wait_with_output().unwrap();
        assert_eq!(output.status.code(), Some(1));
        let message = String::from_utf8(output.stderr).unwrap();
        let message = message.strip_prefix("karyo-builder: ").unwrap();
        message.strip_suffix('\n').unwrap().to_owned()
    }

    /// Requires that the program ends without another request.
    fn refused(mut self) -> String {
        assert_eq!(self.receive(), None);
        self.close()
    }
}

#[test]
fn the_requested_records_describe_the_verified_result() {
    let folder = Folder::new();
    let (mut flow, request) = folder.reach("record");
    let text = request["manifest"].as_str().unwrap();
    let manifest: Value = serde_json::from_str(text).unwrap();
    assert_eq!(manifest["signatures"], "verified");
    assert_eq!(manifest["signer_sha256"], "b".repeat(64));
    let program = fs::read(env!("CARGO_BIN_EXE_karyo-recipe")).unwrap();
    assert_eq!(manifest["native_signer_sha256"], digest(program));
    assert_eq!(manifest["signing"]["requested_fingerprint"], key());
    assert_eq!(manifest["signing"]["gpg_version"], "gpg (GnuPG) 2.4");
    let files: Vec<&str> = manifest["files"]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item["file"].as_str().unwrap())
        .collect();
    let expected = [
        "archive-keyring.gpg",
        "dists/trixie/InRelease",
        "dists/trixie/Release",
        "dists/trixie/Release.gpg",
        "pool/a.deb",
    ];
    assert_eq!(files, expected);

    let unsigned = fs::read(folder.path("snapshot/manifest.json")).unwrap();
    let copy = fs::read(folder.path(format!("{STAGED}/unsigned-manifest.json"))).unwrap();
    assert_eq!(copy, unsigned);
    assert_eq!(manifest["unsigned_manifest_sha256"], digest(&unsigned));
    let sums = request["checksums"].as_str().unwrap();
    assert_eq!(sums.lines().count(), expected.len() + 2);
    assert!(sums.ends_with(&format!("{}  manifest.json\n", digest(text))));
    for (name, mode) in [("", 0o755), ("/pool", 0o755), ("/pool/a.deb", 0o644)] {
        let path = folder.path(format!("{STAGED}/repository{name}"));
        assert_eq!(
            fs::metadata(path).unwrap().permissions().mode() & 0o7777,
            mode
        );
    }

    flow.answer(&folder.perform(&request));
    assert_eq!(flow.receive(), Some(json!({"stage": "done"})));
    assert_eq!(flow.receive(), None);
    let output = flow.process.wait_with_output().unwrap();
    assert!(output.status.success());
    assert!(output.stderr.is_empty());
}

#[test]
fn a_failed_stage_or_another_answer_is_never_a_success() {
    for stage in &STAGES[..STAGES.len() - 1] {
        let folder = Folder::new();
        assert_eq!(folder.reach(stage).0.close(), UNAVAILABLE, "{stage}");
        for answer in [
            &b"{}"[..],
            b"null",
            b"[\"\"]",
            b"{\"output\":1}",
            b"{\"output\":\"\",\"ok\":true}",
            b"{\"output\":\"\"",
        ] {
            let folder = Folder::new();
            let (mut flow, request) = folder.reach(stage);
            folder.perform(&request);
            flow.send_raw(answer);
            assert_eq!(flow.refused(), ARGUMENTS, "{stage} {answer:?}");
        }
    }
}

#[test]
fn an_early_answer_never_counts_for_a_later_stage() {
    let folder = Folder::new();
    let (mut flow, request) = folder.reach("clearsign");
    folder.perform(&request);
    let answer = br#"{"output":""}"#;
    let frame = [&(answer.len() as u32).to_be_bytes()[..], answer].concat();
    flow.stream.write_all(&frame.repeat(2)).unwrap();
    assert_eq!(flow.refused(), ARGUMENTS);
}

#[test]
fn the_copy_must_equal_the_snapshot() {
    type Change = fn(&Folder);
    let changes: [Change; 3] = [
        |folder| folder.staged(RELEASE, "changed"),
        |folder| folder.staged("repository/extra", ""),
        |folder| fs::remove_dir_all(folder.path(format!("{STAGED}/repository/pool"))).unwrap(),
    ];
    for (index, change) in changes.into_iter().enumerate() {
        let folder = Folder::new();
        let (mut flow, request) = folder.reach("capture");
        let output = folder.perform(&request);
        change(&folder);
        flow.answer(&output);
        assert_eq!(flow.refused(), CAPTURE, "{index}");
    }
    let folder = Folder::new();
    let (mut flow, _) = folder.reach("capture");
    // Builder claims to have copied something.
    flow.answer("");
    assert_eq!(flow.refused(), UNAVAILABLE);
}

#[test]
fn only_the_requested_records_complete_a_result() {
    type Change = fn(&Folder);
    let changes: [Change; 5] = [
        |folder| folder.staged("manifest.json", "{}"),
        |folder| folder.staged("SHA256SUMS", ""),
        |folder| folder.staged("extra", ""),
        |folder| fs::remove_file(folder.path(format!("{STAGED}/SHA256SUMS"))).unwrap(),
        |folder| {
            let path = folder.path(format!("{STAGED}/manifest.json"));
            fs::rename(&path, folder.path("elsewhere")).unwrap();
            symlink(folder.path("elsewhere"), path).unwrap();
        },
    ];
    for (index, change) in changes.into_iter().enumerate() {
        let folder = Folder::new();
        let (mut flow, request) = folder.reach("record");
        let output = folder.perform(&request);
        change(&folder);
        flow.answer(&output);
        assert_eq!(flow.refused(), RECORDS, "{index}");
    }
}

#[test]
fn an_export_must_have_the_form_of_one_public_key() {
    let cases: [(&[u8], &str); 8] = [
        (b"", EXPORT),
        (b"synthetic", EXPORT),
        (b"\x98\x05k", EXPORT),
        (b"\x88\x01s", EXPORT),
        (b"\x98\x01k\x98\x01k", EXPORT),
        (b"-----BEGIN PGP PUBLIC KEY BLOCK-----", EXPORT),
        (b"\x94\x01s", SECRET),
        (b"\x98\x01k\x9c\x01s", SECRET),
    ];
    for (content, message) in cases {
        let folder = Folder::new();
        let (mut flow, _) = folder.reach("export");
        folder.staged(KEYRING, content);
        flow.answer("");
        // GnuPG is not even asked about such a file.
        assert_eq!(flow.refused(), message, "{content:?}");
    }
}

#[test]
fn an_export_must_belong_to_the_selected_key() {
    let other = "C".repeat(40);
    for listing in [
        String::new(),
        "synthetic".to_owned(),
        keyring(&other),
        keyring(&key()) + &keyring(&other),
        keyring(&key()).replace("pub:", "sec:"),
        format!("fpr:::::::::{}:\n", key()),
    ] {
        let folder = Folder::new();
        let (mut flow, _) = folder.reach("show-export");
        flow.answer(&listing);
        assert_eq!(flow.refused(), IDENTITY, "{listing}");
    }
    // The file must also be the one that was listed.
    let folder = Folder::new();
    let (mut flow, request) = folder.reach("show-export");
    let listing = folder.perform(&request);
    folder.staged(KEYRING, b"\x98\x01x");
    flow.answer(&listing);
    assert_eq!(flow.refused(), EXPORT);
}

#[test]
fn a_replaced_unsigned_manifest_is_not_recorded() {
    let folder = Folder::new();
    let (mut flow, request) = folder.reach("show-export");
    let output = folder.perform(&request);
    folder.save("snapshot/manifest.json", "{}");
    flow.answer(&output);
    let message = "Repository snapshot no longer matches its manifest";
    assert_eq!(flow.refused(), message);
    assert!(!folder
        .path(format!("{STAGED}/unsigned-manifest.json"))
        .exists());
}

#[test]
fn other_arguments_and_selections_are_refused() {
    let folder = Folder::new();
    let complete = folder.arguments();
    let mut refused = vec![
        Vec::new(),
        complete[..2].to_vec(),
        [&complete[..], &complete[..1]].concat(),
    ];
    for index in 0..3 {
        for path in ["", "relative", "/tmp/../output"] {
            let mut arguments = complete.clone();
            arguments[index] = path.into();
            refused.push(arguments);
        }
    }
    for arguments in refused {
        // The program does not wait for a message.
        assert_eq!(folder.run(&arguments).refused(), ARGUMENTS, "{arguments:?}");
    }
    for (field, value) in [
        ("job", json!("../20260101T000000Z-0a1b")),
        ("job", json!("20260101T000000Z-0A1B2C3D")),
        ("job", json!("20260101T000000Z-0a1b2c3d0")),
        ("signer_sha256", json!("b")),
        ("fingerprint", json!(null)),
        ("canary", json!(1)),
    ] {
        let mut message = selection();
        message[field] = value;
        let mut flow = folder.run(&complete);
        flow.send(&message);
        assert_eq!(flow.refused(), ARGUMENTS, "{message}");
    }
    assert_eq!(fs::read_dir(folder.path("output")).unwrap().count(), 0);
}

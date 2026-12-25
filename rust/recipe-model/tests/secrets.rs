// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `check-secrets` and `export-secrets` the way Builder does. All values are
//! synthetic.
#![cfg(unix)]

use std::fs::{self, DirBuilder, File, Permissions};
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::process::{Child, Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::{json, Value};

const OPERATIONS: [&str; 2] = ["check-secrets", "export-secrets"];
const SECRETS: &str = r#"# canary
service:
  token: "synthetic é\n"
  settings: {z: 18446744073709551616, a: [1e16, 0.00001, ~], é: {}}
  number: 7
  empty: ''
unselected: canary
"#;

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";
const UNDECLARED: &str = "A declared secret field is unavailable";
const TEXT: &str = "Text file input must resolve to a string";
const LIMIT: &str = "Provisioned file exceeds its limit";
const INVENTORY: &str = "Expected a bounded external launch inventory";

/// A new private directory with `secrets.yaml`, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new(secrets: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-secrets-{}-{number}", std::process::id());
        let path = std::env::temp_dir().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        let folder = Self(path);
        folder.save("secrets.yaml", secrets);
        folder
    }

    fn save(&self, name: &str, content: &str) {
        let path = self.0.join(name);
        fs::write(&path, content).unwrap();
        fs::set_permissions(path, Permissions::from_mode(0o600)).unwrap();
    }

    fn command(&self, arguments: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
        command
            .args(arguments)
            .current_dir(&self.0)
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    fn start(&self, operation: &str, name: &str) -> (UnixStream, Child) {
        let (parent, child) = UnixStream::pair().unwrap();
        // The command holds the other end, so it must be gone before the read.
        let process = self
            .command(&[operation, name])
            .stdout(OwnedFd::from(child))
            .spawn()
            .unwrap();
        (parent, process)
    }

    /// Sends the bytes and returns everything that the program has sent back.
    fn exchange(&self, operation: &str, name: &str, request: &[u8]) -> (Output, Vec<u8>) {
        let (mut parent, process) = self.start(operation, name);
        parent.write_all(request).unwrap();
        // This end stays open: the program must not wait for the end of the stream.
        let mut data = Vec::new();
        parent.read_to_end(&mut data).unwrap();
        (process.wait_with_output().unwrap(), data)
    }

    fn check(&self, selection: &Value) {
        let (output, data) = self.exchange("check-secrets", "secrets.yaml", &framed(selection));
        assert_success(&output);
        assert_eq!(data, b"OK\n");
    }

    fn export(&self, selection: &Value) -> Vec<Vec<u8>> {
        let (output, data) = self.exchange("export-secrets", "secrets.yaml", &framed(selection));
        assert_success(&output);
        let mut rest = data.strip_prefix(b"OK\n").unwrap();
        let mut payloads = Vec::new();
        while !rest.is_empty() {
            let (length, tail) = rest.split_at(4);
            let length = u32::from_be_bytes(length.try_into().unwrap()) as usize;
            let (payload, tail) = tail.split_at(length);
            payloads.push(payload.to_vec());
            rest = tail;
        }
        payloads
    }

    /// Both operations must refuse the selection before they send anything.
    fn refuse(&self, name: &str, selection: &Value, message: &str) {
        for operation in OPERATIONS {
            let (output, data) = self.exchange(operation, name, &framed(selection));
            assert!(data.is_empty());
            assert_failure(&output, message);
        }
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn assert_success(output: &Output) {
    assert_eq!(String::from_utf8_lossy(&output.stderr), "");
    assert_eq!(output.status.code(), Some(0));
}

fn assert_failure(output: &Output, message: &str) {
    let expected = format!("karyo-builder: {message}\n");
    assert_eq!(String::from_utf8_lossy(&output.stderr), expected);
    assert_eq!(output.status.code(), Some(1));
}

fn framed(selection: &Value) -> Vec<u8> {
    raw(selection.to_string().as_bytes())
}

fn raw(data: &[u8]) -> Vec<u8> {
    let length = u32::try_from(data.len()).unwrap();
    [&length.to_be_bytes()[..], data].concat()
}

fn text(field: &str) -> Value {
    json!({"field": field, "encoding": "text", "chain": false})
}

fn json_value(field: &str) -> Value {
    json!({"field": field, "encoding": "json", "chain": false})
}

fn chain() -> Value {
    json!([{"field": "vpn_chains.owner.work", "encoding": "json", "chain": true}])
}

fn inventory() -> Value {
    json!({
        "schema": 1,
        "links": {"physical": "a", "carrier": "b", "applications": "c", "direct": "d"},
        "dns": {"zone": "example.invalid", "upstream": [], "records": []},
        "inner_sha256": "0".repeat(64),
        "outer_sha256": "1".repeat(64),
        "recovery": {},
    })
}

fn with_inventory(inventory: &Value) -> Folder {
    let secrets = json!({"vpn_chains": {"owner": {"work": inventory}}});
    Folder::new(&secrets.to_string())
}

#[test]
fn an_empty_selection_still_checks_the_file() {
    let folder = Folder::new(SECRETS);
    folder.check(&json!([]));
    assert!(folder.export(&json!([])).is_empty());
    folder.refuse("missing.yaml", &json!([]), UNAVAILABLE);
}

#[test]
fn payloads_are_exact_and_follow_the_selection() {
    let folder = Folder::new(SECRETS);
    let selection = json!([
        json_value("service.settings"),
        text("service.token"),
        text("service.empty"),
        json_value("service.token"),
        json_value("service.number"),
        text("service.token"),
    ]);
    folder.check(&selection);
    let settings = r#"{
  "a": [
    1e+16,
    1e-05,
    null
  ],
  "z": 18446744073709551616,
  "é": {}
}
"#;
    let expected = [
        settings,
        "synthetic é\n",
        "",
        "\"synthetic é\\n\"\n",
        "7\n",
        "synthetic é\n",
    ];
    assert_eq!(folder.export(&selection), expected.map(str::as_bytes));
}

#[test]
fn one_invalid_value_stops_the_whole_selection() {
    let folder = Folder::new(SECRETS);
    for (entry, message) in [
        (text("service.missing"), UNDECLARED),
        (text("Service.token"), UNDECLARED),
        (text("service.token.deeper"), UNDECLARED),
        (json_value("service.number.deeper"), UNDECLARED),
        (json_value("service."), UNDECLARED),
        (json_value(""), UNDECLARED),
        (text("service.number"), TEXT),
        (text("service.settings"), TEXT),
        (text("service"), TEXT),
    ] {
        let selection = json!([text("service.token"), entry]);
        folder.refuse("secrets.yaml", &selection, message);
    }
    let empty = Folder::new("");
    empty.refuse("secrets.yaml", &json!([text("service")]), UNDECLARED);
}

#[test]
fn a_payload_has_at_most_one_mebibyte() {
    // Each escape has two bytes in YAML and six in JSON, which adds two quotes and a
    // line feed.
    let secrets = |padding: &str| format!("big: \"{}{padding}\"\n", r"\a".repeat(174_762));
    let selection = json!([json_value("big")]);
    let largest = Folder::new(&secrets("a"));
    largest.check(&selection);
    let payloads = largest.export(&selection);
    assert_eq!(payloads.len(), 1);
    assert_eq!(payloads[0].len(), 1024 * 1024);
    assert!(payloads[0].starts_with(br#""\u0007\u0007"#) && payloads[0].ends_with(b"a\"\n"));
    Folder::new(&secrets("aa")).refuse("secrets.yaml", &selection, LIMIT);
}

#[test]
fn an_inventory_is_exported_like_other_json() {
    let folder = with_inventory(&inventory());
    folder.check(&chain());
    let payloads = folder.export(&chain());
    assert_eq!(payloads.len(), 1);
    assert!(payloads[0].starts_with(b"{\n  \"dns\": {\n    \"records\": [],\n"));
    let value: Value = serde_json::from_slice(&payloads[0]).unwrap();
    assert_eq!(value, inventory());
}

#[test]
fn an_inventory_requires_its_exact_outline() {
    let mut damaged = vec![json!(null), json!("canary"), json!([]), json!({})];
    let mut damage = |change: &dyn Fn(&mut Value)| {
        let mut value = inventory();
        change(&mut value);
        damaged.push(value);
    };
    for name in [
        "schema",
        "links",
        "dns",
        "inner_sha256",
        "outer_sha256",
        "recovery",
    ] {
        damage(&|value| {
            value.as_object_mut().unwrap().remove(name);
        });
    }
    for schema in [
        json!(true),
        json!(1.0),
        json!("1"),
        json!(null),
        json!(0),
        json!(2),
        json!(-1),
    ] {
        damage(&|value| value["schema"] = schema.clone());
    }
    damage(&|value| value["canary"] = json!("canary"));
    for section in ["links", "dns"] {
        damage(&|value| value[section] = json!([]));
        damage(&|value| value[section] = json!({}));
        damage(&|value| value[section]["canary"] = json!("canary"));
    }
    damage(&|value| {
        value["links"].as_object_mut().unwrap().remove("direct");
    });
    damage(&|value| {
        value["dns"].as_object_mut().unwrap().remove("zone");
    });
    for value in damaged {
        with_inventory(&value).refuse("secrets.yaml", &chain(), INVENTORY);
    }
    // Like in Python, a missing inventory is a missing field.
    Folder::new(SECRETS).refuse("secrets.yaml", &chain(), UNDECLARED);
}

#[test]
fn an_inventory_has_at_most_64_kibibytes() {
    let padded = |length: usize| {
        let mut value = inventory();
        value["recovery"] = json!("a".repeat(length));
        with_inventory(&value)
    };
    let empty = padded(0).export(&chain())[0].len();
    let largest = padded(65536 - empty).export(&chain());
    assert_eq!(largest[0].len(), 65536);
    let larger = padded(65537 - empty);
    larger.refuse("secrets.yaml", &chain(), INVENTORY);
    // Only the inventory has this limit.
    larger.check(&json!([json_value("vpn_chains.owner.work")]));
}

#[test]
fn the_file_must_be_private_and_regular() {
    let folder = Folder::new(SECRETS);
    let selection = json!([text("service.token")]);
    let message = "YAML input requires a bounded regular file with appropriate permissions";
    folder.save("canary-shared.yaml", SECRETS);
    symlink("secrets.yaml", folder.0.join("canary-link.yaml")).unwrap();
    fs::create_dir(folder.0.join("canary-folder")).unwrap();
    for mode in [0o640, 0o604, 0o610] {
        let path = folder.0.join("canary-shared.yaml");
        fs::set_permissions(path, Permissions::from_mode(mode)).unwrap();
        folder.refuse("canary-shared.yaml", &selection, message);
    }
    for name in ["canary-link.yaml", "canary-folder", ""] {
        folder.refuse(name, &selection, message);
    }
    folder.refuse("canary-missing.yaml", &selection, UNAVAILABLE);
    let path = folder.0.join("secrets.yaml");
    fs::hard_link(&path, folder.0.join("canary-second.yaml")).unwrap();
    folder.refuse("secrets.yaml", &selection, message);
}

#[test]
fn invalid_yaml_has_a_fixed_message() {
    let folder = Folder::new(SECRETS);
    for (content, message) in [
        ("canary: 'canary", "Invalid data-only UTF-8 YAML"),
        ("canary: 1\ncanary: 2\n", "Duplicate YAML mapping key"),
        (
            "canary: *canary\n",
            "YAML aliases, anchors and explicit tags are unsupported",
        ),
        (
            "canary: 1e999\n",
            "YAML values must be finite JSON-compatible data",
        ),
    ] {
        folder.save("canary.yaml", content);
        folder.refuse("canary.yaml", &json!([]), message);
    }
}

#[test]
fn a_malformed_selection_is_not_repeated() {
    let folder = Folder::new(SECRETS);
    for selection in [
        json!(null),
        json!({}),
        json!(["canary"]),
        json!([{"field": "canary", "encoding": "text"}]),
        json!([{"field": "canary", "chain": false}]),
        json!([{"encoding": "text", "chain": false}]),
        json!([{"field": 1, "encoding": "text", "chain": false}]),
        json!([{"field": "canary", "encoding": "canary", "chain": false}]),
        json!([{"field": "canary", "encoding": "text", "chain": "canary"}]),
        json!([{"field": "canary", "encoding": "text", "chain": false, "canary": 1}]),
        json!([{"field": "canary", "encoding": "text", "chain": true}]),
    ] {
        folder.refuse("secrets.yaml", &selection, ARGUMENTS);
    }
    for data in [&b""[..], b"[", b"[] canary", b"[\"\xff\"]"] {
        for operation in OPERATIONS {
            let (output, data) = folder.exchange(operation, "secrets.yaml", &raw(data));
            assert!(data.is_empty());
            assert_failure(&output, ARGUMENTS);
        }
    }
}

#[test]
fn the_length_of_a_selection_is_bounded_and_exact() {
    let folder = Folder::new(SECRETS);
    let limit = 4 * 1024 * 1024;
    let mut selection = b"[]".to_vec();
    selection.resize(limit, b' ');
    let (output, data) = folder.exchange("check-secrets", "secrets.yaml", &raw(&selection));
    assert_success(&output);
    assert_eq!(data, b"OK\n");
    // The length alone is refused, so the program never waits for the rest.
    for length in [limit as u32 + 1, u32::MAX] {
        let (output, data) =
            folder.exchange("check-secrets", "secrets.yaml", &length.to_be_bytes());
        assert!(data.is_empty());
        assert_failure(&output, ARGUMENTS);
    }
    for request in [&b""[..], b"\0\0", b"\0\0\0\x03[]"] {
        let (mut parent, process) = folder.start("export-secrets", "secrets.yaml");
        parent.write_all(request).unwrap();
        parent.shutdown(Shutdown::Write).unwrap();
        let mut data = Vec::new();
        parent.read_to_end(&mut data).unwrap();
        assert!(data.is_empty());
        assert_failure(&process.wait_with_output().unwrap(), UNAVAILABLE);
    }
}

#[test]
fn a_reader_that_leaves_is_an_ordinary_failure() {
    let secrets = format!("big: \"{}\"\n", r"\a".repeat(170_000));
    let folder = Folder::new(&secrets);
    let (mut parent, process) = folder.start("export-secrets", "secrets.yaml");
    parent
        .write_all(&framed(&json!([json_value("big"), json_value("big")])))
        .unwrap();
    let mut accepted = [0; 3];
    parent.read_exact(&mut accepted).unwrap();
    assert_eq!(&accepted, b"OK\n");
    // The payloads exceed the buffer of the socket, so the program is still writing.
    drop(parent);
    assert_failure(&process.wait_with_output().unwrap(), UNAVAILABLE);
}

#[test]
fn only_an_anonymous_socket_is_accepted() {
    let folder = Folder::new(SECRETS);
    for operation in OPERATIONS {
        // A missing file has the same answer, because the output is checked first.
        for name in ["secrets.yaml", "missing.yaml"] {
            let output = folder.command(&[operation, name]).output().unwrap();
            assert!(output.stdout.is_empty());
            assert_failure(&output, CAPTURE);
            let path = folder.0.join("output");
            let file = File::create(&path).unwrap();
            let mut command = folder.command(&[operation, name]);
            let output = command.stdout(file).output().unwrap();
            assert_failure(&output, CAPTURE);
            assert_eq!(fs::read(path).unwrap(), b"");
        }
    }
}

#[test]
fn fields_are_never_arguments() {
    let folder = Folder::new(SECRETS);
    for operation in OPERATIONS {
        for arguments in [&[operation][..], &[operation, "secrets.yaml", "canary"]] {
            let output = folder.command(arguments).output().unwrap();
            assert!(output.stdout.is_empty());
            assert_failure(&output, ARGUMENTS);
        }
    }
}

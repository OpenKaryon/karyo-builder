// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs the built program the way the Python stage does.
use std::fs::{self, File};
use std::io::Write;
use std::path::Path;
use std::process::{Command, Output};

use flate2::{write::GzEncoder, Compression};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

/// Builds a ustar file member without the code under test.
fn member(name: &str, data: &[u8]) -> Vec<u8> {
    let size = format!("{:011o}", data.len());
    let mut blocks = vec![0; 512];
    for (offset, field) in [
        (0, name),
        (100, "0000644"),
        (108, "0000000"),
        (116, "0000000"),
        (124, size.as_str()),
        (136, "00000000000"),
        (148, "        0"),
        (257, "ustar\x0000"),
    ] {
        blocks[offset..offset + field.len()].copy_from_slice(field.as_bytes());
    }
    let sum: u32 = blocks.iter().map(|byte| u32::from(*byte)).sum();
    blocks[148..155].copy_from_slice(format!("{sum:06o}\0").as_bytes());
    blocks.extend_from_slice(data);
    blocks.resize(blocks.len().next_multiple_of(512), 0);
    blocks
}

fn archive(members: &[Vec<u8>]) -> Vec<u8> {
    let mut data = members.concat();
    data.resize((data.len() + 1024).next_multiple_of(10240), 0);
    data
}

fn identity(data: &[u8]) -> Value {
    json!({"bytes": data.len(), "sha256": format!("{:x}", Sha256::digest(data))})
}

/// Returns the finished process and its report, if it wrote one.
fn run(name: &str, schema: u32, snapshot: &[u8]) -> (Output, Option<Value>) {
    let folder = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
    if folder.exists() {
        fs::remove_dir_all(&folder).unwrap();
    }
    fs::create_dir(&folder).unwrap();
    let request = json!({"schema": schema, "exclude_directories": ["drop"],
                         "external_symlinks": {}});
    fs::write(folder.join("request.json"), request.to_string()).unwrap();
    fs::write(folder.join("source.tar.gz"), snapshot).unwrap();
    let report = folder.join("report.json");
    let output = Command::new(env!("CARGO_BIN_EXE_karyo-source-view"))
        .arg("--request")
        .arg(folder.join("request.json"))
        .arg("--report")
        .arg(&report)
        .stdin(File::open(folder.join("source.tar.gz")).unwrap())
        .output()
        .unwrap();
    let report = fs::read(report).ok();
    (
        output,
        report.map(|data| serde_json::from_slice(&data).unwrap()),
    )
}

fn compress(data: &[u8]) -> Vec<u8> {
    let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
    encoder.write_all(data).unwrap();
    encoder.finish().unwrap()
}

#[test]
fn a_view_and_its_report_are_complete() {
    let kept = member("kept", b"kept");
    let snapshot = compress(&archive(&[member("drop/this", b"dropped"), kept.clone()]));
    let (output, report) = run("complete", 1, &snapshot);
    assert_eq!(String::from_utf8_lossy(&output.stderr), "");
    assert!(output.status.success());
    assert!(output.stdout == archive(&[kept]));
    let data = identity(b"kept");
    let expected = json!({
        "schema": 1,
        "version": env!("CARGO_PKG_VERSION"),
        "input": identity(&snapshot),
        "output": identity(&output.stdout),
        "matched_directories": ["drop"],
        "excluded_members": 1,
        "retained_members": [{"path": "kept", "mode": 420, "kind": "file",
                              "bytes": data["bytes"], "sha256": data["sha256"]}],
    });
    assert_eq!(report.unwrap(), expected);
}

#[test]
fn failures_have_distinct_statuses_and_no_report() {
    let valid = compress(&archive(&[member("kept", b"kept")]));
    let escaping = compress(&archive(&[member("../kept", b"kept")]));
    for (name, schema, snapshot, status, reason) in [
        ("rejected", 1, &escaping, 65, "non-relative member"),
        ("interface", 2, &valid, 64, "schema 1 is supported"),
    ] {
        let (output, report) = run(name, schema, snapshot);
        assert_eq!(output.status.code(), Some(status));
        assert!(String::from_utf8_lossy(&output.stderr).contains(reason));
        assert_eq!(report, None);
    }
    let program = env!("CARGO_BIN_EXE_karyo-source-view");
    let output = Command::new(program).arg("--help").output().unwrap();
    assert_eq!(output.status.code(), Some(64));
}

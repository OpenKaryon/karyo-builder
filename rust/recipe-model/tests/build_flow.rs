// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `build-flow` and performs its stages the way Builder does. All results are
//! synthetic: no stage uses a network, a key or an external command.
#![cfg(target_os = "linux")]

use std::ffi::{OsStr, OsString};
use std::fs::{self, DirBuilder, File};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use sha2::{Digest, Sha256};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";
const CHANGED: &str = "Distribution configuration changed after build preflight";
const INCOMPLETE: &str = "Distribution stage did not produce one complete retained result";
const SEPARATE: &str = "Image output, native work root and prepared sources must be separate";
const KEYS: &str = "Signing key storage and the build workspace must remain separate";
const DIRECTORIES: &str = "Image output and native work root must be directories";
const WHITESPACE: &str = "Native live-build requires a work root without whitespace";
const COMMA: &str = "The repository stage cannot bind a build workspace path containing a comma";

const RECIPE: &str = "synthetic recipe";
const MANIFEST: &str = "{\"synthetic\": \"capture\"}\n";
const SIGNED: &str = "{\"synthetic\": \"signed\"}\n";
const COMPLETED: &str = r#"{"ok":true}"#;
/// The workspace, the image output, the work root and the storage of the keys.
const PLACES: [&str; 4] = ["job", "results", "native", "keys"];

fn digest(data: &str) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn configuration(recipe: &str) -> String {
    format!(r#"{{"configuration_sha256":"{}"}}"#, digest(recipe))
}

fn commit() -> String {
    "b".repeat(40)
}

fn plan(revision: &str) -> String {
    format!("{{\"revision\": \"{revision}\"}}\n")
}

fn frame(message: impl AsRef<[u8]>) -> Vec<u8> {
    let message = message.as_ref();
    let mut data = (message.len() as u32).to_be_bytes().to_vec();
    data.extend(message);
    data
}

/// A new private directory, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-build-{}-{number}", std::process::id());
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }

    /// Writes a file and creates its missing parents.
    fn save(&self, name: &str, content: &str) {
        let path = self.path(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, content).unwrap();
    }

    fn directory(&self, name: &str) {
        fs::create_dir_all(self.path(name)).unwrap();
    }

    fn link(&self, target: &str, name: &str) {
        symlink(self.path(target), self.path(name)).unwrap();
    }

    fn mode(&self, name: &str) -> u32 {
        let status = fs::symlink_metadata(self.path(name)).unwrap();
        status.permissions().mode() & 0o777
    }

    fn names(&self, name: &str) -> Vec<String> {
        let mut names: Vec<_> = fs::read_dir(self.path(name))
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }

    fn arguments(&self, places: [&str; 4]) -> Vec<OsString> {
        places.map(|name| OsString::from(self.path(name))).to_vec()
    }

    fn command(&self, arguments: &[OsString]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
        command
            .arg("build-flow")
            .args(arguments)
            .current_dir(&self.0)
            .env_clear()
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    fn run(&self, arguments: &[OsString]) -> Flow {
        let (stream, child) = UnixStream::pair().unwrap();
        // A defect must not block the tests.
        let limit = Some(Duration::from_secs(60));
        stream.set_read_timeout(limit).unwrap();
        stream.set_write_timeout(limit).unwrap();
        // The command holds the other end, so it must be gone before the first read.
        let process = self
            .command(arguments)
            .stdout(OwnedFd::from(child))
            .spawn()
            .unwrap();
        Flow { stream, process }
    }

    /// Starts a build whose recipe has been validated.
    fn start(&self, places: [&str; 4]) -> Flow {
        let mut flow = self.run(&self.arguments(places));
        flow.send(configuration(RECIPE));
        flow
    }

    /// Performs a stage successfully and returns its answer.
    fn perform(&self, stage: &str) -> String {
        match stage {
            "fetch" => {
                self.save("job/inputs/capture.json", MANIFEST);
                return configuration(RECIPE);
            }
            "prepare" => self.save("job/prepared/build.json", &plan(&commit())),
            "repository" => self.save("job/unsigned/archive-1/manifest.json", "{}"),
            "sign" => self.save("job/signed/release-1/manifest.json", SIGNED),
            "image" => {}
            _ => panic!("unknown stage {stage}"),
        }
        COMPLETED.to_owned()
    }

    /// Returns a build that waits for the answer of this stage.
    fn reach(&self, stage: &str) -> Flow {
        let mut flow = self.start(PLACES);
        loop {
            let request = flow.receive().expect("the build must continue");
            let next = request.split('"').nth(3).unwrap().to_owned();
            if next == stage {
                return flow;
            }
            let answer = self.perform(&next);
            flow.send(answer);
        }
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Builder's side of a running build.
struct Flow {
    stream: UnixStream,
    process: Child,
}

impl Flow {
    fn send(&mut self, message: impl AsRef<[u8]>) {
        self.stream.write_all(&frame(message)).unwrap();
    }

    /// Returns the next message, or `None` at the end.
    fn receive(&mut self) -> Option<String> {
        let mut size = [0; 4];
        match self.stream.read_exact(&mut size) {
            Ok(()) => {}
            // The kernel reports a reset if the program has left data unread.
            Err(error) => {
                let ends = [ErrorKind::UnexpectedEof, ErrorKind::ConnectionReset];
                assert!(ends.contains(&error.kind()), "{error}");
                return None;
            }
        }
        let mut data = vec![0; u32::from_be_bytes(size) as usize];
        self.stream.read_exact(&mut data).unwrap();
        Some(String::from_utf8(data).unwrap())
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

    /// Answers the current stage, which must be the last one.
    fn refuses(mut self, answer: impl AsRef<[u8]>) -> String {
        self.send(answer);
        self.refused()
    }
}

#[test]
fn stages_run_in_order_with_the_results_of_the_previous_ones() {
    let folder = Folder::new();
    let mut flow = folder.start(PLACES);
    let prepare = format!(r#"{{"stage":"prepare","sha256":"{}"}}"#, digest(MANIFEST));
    let image = format!(
        r#"{{"stage":"image","snapshot":"release-1","sha256":"{}","revision":"{}"}}"#,
        digest(SIGNED),
        commit()
    );
    let mut names: Vec<&str> = Vec::new();
    for (stage, request, created) in [
        ("fetch", r#"{"stage":"fetch"}"#, None),
        ("prepare", prepare.as_str(), Some("inputs")),
        ("repository", r#"{"stage":"repository"}"#, Some("prepared")),
        (
            "sign",
            r#"{"stage":"sign","snapshot":"archive-1"}"#,
            Some("unsigned"),
        ),
        ("image", image.as_str(), Some("signed")),
    ] {
        assert_eq!(flow.receive().as_deref(), Some(request));
        names.extend(created);
        let mut expected = names.clone();
        // The output directories already exist when their stage begins.
        match stage {
            "repository" => expected.push("unsigned"),
            "sign" => expected.push("signed"),
            _ => {}
        }
        expected.sort_unstable();
        assert_eq!(folder.names("job"), expected, "{stage}");
        flow.send(folder.perform(stage));
    }
    assert_eq!(flow.receive().as_deref(), Some(r#"{"stage":"done"}"#));
    assert_eq!(flow.receive(), None);
    let output = flow.process.wait_with_output().unwrap();
    assert!(output.status.success());
    assert!(output.stderr.is_empty());
    assert_eq!(folder.mode("job"), 0o700);
    // The program itself creates neither the image output nor the work root.
    assert_eq!(folder.names(""), ["job"]);
}

#[test]
fn builder_may_end_its_own_direction_after_the_last_answer() {
    let folder = Folder::new();
    let mut flow = folder.reach("image");
    flow.send(COMPLETED);
    flow.stream.shutdown(std::net::Shutdown::Write).unwrap();
    assert_eq!(flow.receive().as_deref(), Some(r#"{"stage":"done"}"#));
    assert_eq!(flow.receive(), None);
    assert!(flow.process.wait().unwrap().success());
}

#[test]
fn a_failed_stage_ends_the_build_and_keeps_the_workspace() {
    for (stage, names) in [
        ("fetch", &[][..]),
        ("prepare", &["inputs"][..]),
        ("repository", &["inputs", "prepared", "unsigned"][..]),
        ("sign", &["inputs", "prepared", "signed", "unsigned"][..]),
        ("image", &["inputs", "prepared", "signed", "unsigned"][..]),
    ] {
        // A part of an answer is no answer either.
        for part in [0, 1, 4, 14] {
            let folder = Folder::new();
            let mut flow = folder.reach(stage);
            let answer = frame(COMPLETED);
            flow.stream.write_all(&answer[..part]).unwrap();
            assert_eq!(flow.close(), UNAVAILABLE, "{stage} {part}");
            assert_eq!(folder.names("job"), names);
            assert_eq!(folder.mode("job"), 0o700);
        }
    }
}

#[test]
fn builder_can_kill_the_program_instead_of_answering() {
    for (stage, names) in [
        ("fetch", &[][..]),
        ("prepare", &["inputs"][..]),
        ("repository", &["inputs", "prepared", "unsigned"][..]),
        ("sign", &["inputs", "prepared", "signed", "unsigned"][..]),
        ("image", &["inputs", "prepared", "signed", "unsigned"][..]),
    ] {
        // An interrupt can also come after the first byte of an answer.
        for part in [0, 1] {
            let folder = Folder::new();
            let mut flow = folder.reach(stage);
            let answer = frame(COMPLETED);
            flow.stream.write_all(&answer[..part]).unwrap();
            flow.process.kill().unwrap();
            assert_eq!(flow.receive(), None);
            // This side of the socket is still open, so only the signal ends the program.
            let Flow { stream, process } = flow;
            let output = process.wait_with_output().unwrap();
            drop(stream);
            assert_eq!(output.status.signal(), Some(9), "{stage} {part}");
            assert!(output.stderr.is_empty());
            assert_eq!(folder.names("job"), names);
        }
    }
}

#[test]
fn only_exact_answers_continue_a_build() {
    for answer in [
        &b""[..],
        b"null",
        b"{}",
        b"[true]",
        b"true",
        b" {\"ok\":true}",
        b"{\"ok\":false}",
        b"{\"ok\":1}",
        b"{\"ok\":\"true\"}",
        b"{\"ok\":true,\"ok\":true}",
        b"{\"ok\":true,\"canary\":1}",
        b"{\"ok\":true}{}",
        b"{\"ok\":true",
        b"{\"canary\":\"\xff\"}",
    ] {
        let folder = Folder::new();
        let flow = folder.reach("prepare");
        folder.perform("prepare");
        assert_eq!(flow.refuses(answer), ARGUMENTS, "{answer:?}");
        assert_eq!(folder.names("job"), ["inputs", "prepared"]);

        let folder = Folder::new();
        let flow = folder.reach("fetch");
        folder.perform("fetch");
        assert_eq!(flow.refuses(answer), ARGUMENTS, "{answer:?}");
    }
}

#[test]
fn a_message_has_a_limited_size() {
    let folder = Folder::new();
    let largest = format!("{COMPLETED}{}", " ".repeat(65536 - COMPLETED.len()));
    let mut flow = folder.reach("image");
    flow.send(&largest);
    assert_eq!(flow.receive().as_deref(), Some(r#"{"stage":"done"}"#));
    assert_eq!(flow.receive(), None);
    assert!(flow.process.wait().unwrap().success());

    for size in [65537, u32::MAX] {
        let folder = Folder::new();
        let mut flow = folder.reach("image");
        // The length alone is enough for a refusal.
        flow.stream.write_all(&size.to_be_bytes()).unwrap();
        assert_eq!(flow.refused(), ARGUMENTS);
    }
}

#[test]
fn an_early_answer_never_counts_for_a_later_stage() {
    for stage in ["fetch", "prepare", "repository", "sign", "image"] {
        let folder = Folder::new();
        let mut flow = folder.reach(stage);
        let answers = [frame(folder.perform(stage)), frame(COMPLETED)].concat();
        flow.stream.write_all(&answers).unwrap();
        assert_eq!(flow.refused(), ARGUMENTS, "{stage}");
    }
}

#[test]
fn a_build_begins_only_with_one_digest() {
    let valid = digest(RECIPE);
    for message in [
        "{}".to_owned(),
        COMPLETED.to_owned(),
        format!(r#"["{valid}"]"#),
        format!(r#"{{"configuration_sha256":"{}"}}"#, valid.to_uppercase()),
        format!(r#"{{"configuration_sha256":"{}"}}"#, &valid[1..]),
        format!(r#"{{"configuration_sha256":"{valid}0"}}"#),
        format!(r#"{{"configuration_sha256":"{valid}","canary":1}}"#),
        format!(r#"{{"configuration_sha256":"{valid}","configuration_sha256":"{valid}"}}"#),
    ] {
        let folder = Folder::new();
        let flow = folder.run(&folder.arguments(PLACES));
        assert_eq!(flow.refuses(&message), ARGUMENTS, "{message}");
        assert!(folder.names("").is_empty());
    }
    let folder = Folder::new();
    let flow = folder.run(&folder.arguments(PLACES));
    assert_eq!(flow.close(), UNAVAILABLE);
    assert!(folder.names("").is_empty());
}

#[test]
fn a_recipe_that_changed_meanwhile_is_refused() {
    let folder = Folder::new();
    let flow = folder.reach("fetch");
    folder.perform("fetch");
    assert_eq!(flow.refuses(configuration("another recipe")), CHANGED);
    assert_eq!(folder.names("job"), ["inputs"]);
}

#[test]
fn a_capture_needs_an_ordinary_manifest() {
    type Leave = fn(&Folder);
    let cases: [(&str, Leave); 6] = [
        (UNAVAILABLE, |_| {}),
        (UNAVAILABLE, |folder| folder.directory("job/inputs")),
        (INCOMPLETE, |folder| {
            folder.save("elsewhere/capture.json", MANIFEST);
            folder.link("elsewhere", "job/inputs");
        }),
        (INCOMPLETE, |folder| {
            folder.save("elsewhere/capture.json", MANIFEST);
            folder.directory("job/inputs");
            folder.link("elsewhere/capture.json", "job/inputs/capture.json");
        }),
        (INCOMPLETE, |folder| {
            folder.directory("job/inputs/capture.json");
        }),
        (INCOMPLETE, |folder| {
            folder.save("job/inputs/capture.json", "");
            let file = File::create(folder.path("job/inputs/capture.json")).unwrap();
            // The file is sparse and needs no space.
            file.set_len(64 * 1024 * 1024 + 1).unwrap();
        }),
    ];
    for (index, (message, leave)) in cases.into_iter().enumerate() {
        let folder = Folder::new();
        let flow = folder.reach("fetch");
        leave(&folder);
        assert_eq!(flow.refuses(configuration(RECIPE)), message, "{index}");
        assert!(!folder.path("job/prepared").exists());
    }
}

#[test]
fn a_prepared_build_names_its_commit_and_capture() {
    let commit = commit();
    let bound = |digest: &str| {
        format!(r#"{{"revision": "{commit}", "input_manifest_sha256": "{digest}", "schema": 1}}"#)
    };
    for content in [
        plan(&commit),
        plan(&"0".repeat(64)),
        bound(&digest(MANIFEST)),
    ] {
        let folder = Folder::new();
        let mut flow = folder.reach("prepare");
        folder.save("job/prepared/build.json", &content);
        flow.send(COMPLETED);
        let request = flow.receive();
        assert_eq!(request.as_deref(), Some(r#"{"stage":"repository"}"#));
        assert_eq!(flow.close(), UNAVAILABLE);
    }
    for content in [
        String::new(),
        "{}".to_owned(),
        format!("[\"{commit}\", null]"),
        r#"{"revision": null}"#.to_owned(),
        format!(r#"{{"revision": "{commit}", "revision": "{commit}"}}"#),
        plan(""),
        plan("main"),
        plan(&commit[1..]),
        plan(&commit.to_uppercase()),
        plan(&"b".repeat(65)),
        plan(&format!("{commit}\\n")),
        plan(&format!("--{}", &commit[2..])),
        bound(&digest("another capture")),
        plan(&commit) + &" ".repeat(65536),
    ] {
        let folder = Folder::new();
        let flow = folder.reach("prepare");
        folder.save("job/prepared/build.json", &content);
        assert_eq!(flow.refuses(COMPLETED), INCOMPLETE, "{content:.200}");
        assert!(!folder.path("job/unsigned").exists());
    }
    let folder = Folder::new();
    let flow = folder.reach("prepare");
    folder.save("elsewhere", &plan(&commit));
    folder.directory("job/prepared");
    folder.link("elsewhere", "job/prepared/build.json");
    assert_eq!(flow.refuses(COMPLETED), INCOMPLETE);

    let folder = Folder::new();
    assert_eq!(folder.reach("prepare").refuses(COMPLETED), UNAVAILABLE);
}

#[test]
fn a_stage_must_leave_one_complete_result() {
    type Leave = fn(&Folder, &str);
    let cases: [Leave; 11] = [
        |_, _| {},
        |folder, output| folder.save(&format!("{output}/manifest.json"), "{}"),
        |folder, output| folder.save(&format!("{output}/.failed-1/manifest.json"), "{}"),
        |folder, output| folder.directory(&format!("{output}/first")),
        |folder, output| {
            folder.save(&format!("{output}/first/manifest.json"), "{}");
            folder.directory(&format!("{output}/second"));
        },
        |folder, output| folder.directory(&format!("{output}/first/manifest.json")),
        |folder, output| {
            folder.save("elsewhere", "{}");
            folder.directory(&format!("{output}/first"));
            folder.link("elsewhere", &format!("{output}/first/manifest.json"));
        },
        |folder, output| {
            folder.save("elsewhere/manifest.json", "{}");
            folder.link("elsewhere", &format!("{output}/first"));
        },
        |folder, output| {
            folder.save(&format!("{output}/first/manifest.json"), "{}");
            folder.link(&format!("{output}/first"), &format!("{output}/latest"));
        },
        |folder, output| {
            folder.save("elsewhere/first/manifest.json", "{}");
            fs::remove_dir(folder.path(output)).unwrap();
            folder.link("elsewhere", output);
        },
        |folder, output| folder.save(&format!("{output}/first \"name\"/manifest.json"), "{}"),
    ];
    for (stage, output) in [("repository", "job/unsigned"), ("sign", "job/signed")] {
        for (index, leave) in cases.iter().enumerate() {
            let folder = Folder::new();
            let flow = folder.reach(stage);
            leave(&folder, output);
            assert_eq!(flow.refuses(COMPLETED), INCOMPLETE, "{stage} {index}");
            // The next output does not exist, and nothing was removed.
            assert_eq!(folder.path("job/signed").exists(), stage == "sign");
            assert!(folder.path("job/prepared/build.json").exists());
        }
        // Failed attempts and files beside the result do not make it ambiguous.
        let folder = Folder::new();
        let mut flow = folder.reach(stage);
        folder.directory(&format!("{output}/.failed-1"));
        folder.link("missing", &format!("{output}/.partial-1"));
        folder.save(&format!("{output}/build.log"), "synthetic");
        flow.send(folder.perform(stage));
        assert!(flow.receive().is_some());
        assert_eq!(flow.close(), UNAVAILABLE);
    }
}

#[test]
fn misplaced_paths_are_refused_before_anything_is_created() {
    for (index, place, message) in [
        (0, "results/job", SEPARATE),
        (0, "native/job", SEPARATE),
        (0, "job,1", COMMA),
        (0, "keys/job", KEYS),
        (1, "", SEPARATE),
        (1, "native", SEPARATE),
        (1, "native/results", SEPARATE),
        (1, "job", SEPARATE),
        (1, "job/prepared", SEPARATE),
        (1, "job/prepared/source.git/results", SEPARATE),
        (1, "existing", DIRECTORIES),
        (2, "results/native", SEPARATE),
        (2, "job/prepared/source.git", SEPARATE),
        (2, "existing/native", DIRECTORIES),
        (2, "native work", WHITESPACE),
        (2, "native\u{1c}work", WHITESPACE),
        (2, "native\u{2003}work", WHITESPACE),
        (3, "job", KEYS),
        (3, "job/keys", KEYS),
        (3, "", KEYS),
    ] {
        let folder = Folder::new();
        folder.save("existing", "earlier result");
        let mut places = PLACES;
        places[index] = place;
        let flow = folder.start(places);
        assert_eq!(flow.refused(), message, "{index} {place:?}");
        assert_eq!(folder.names(""), ["existing"]);
    }
}

#[test]
fn suitable_places_are_accepted() {
    for (index, place) in [
        // The output may be beside the prepared sources.
        (1, "job/results"),
        (1, "job/prepared/source"),
        (2, "job/native"),
        // Similar names do not overlap.
        (1, "native-results"),
        (1, "результат, 1"),
        (3, "job-keys"),
        (0, "missing/parents/job"),
        (0, "job 1"),
    ] {
        let folder = Folder::new();
        let mut places = PLACES;
        places[index] = place;
        let mut flow = folder.start(places);
        let request = flow.receive();
        assert_eq!(request.as_deref(), Some(r#"{"stage":"fetch"}"#), "{place}");
        assert_eq!(folder.mode(places[0]), 0o700);
        assert!(folder.names(places[0]).is_empty());
        assert_eq!(flow.close(), UNAVAILABLE);
    }
    // A name does not have to be UTF-8 text.
    let folder = Folder::new();
    let mut arguments = folder.arguments(PLACES);
    arguments[2] = folder.path(OsStr::from_bytes(b"native-\xff\x85")).into();
    let mut flow = folder.run(&arguments);
    flow.send(configuration(RECIPE));
    assert!(flow.receive().is_some());
    assert_eq!(flow.close(), UNAVAILABLE);
}

#[test]
fn an_occupied_workspace_is_neither_followed_nor_replaced() {
    let folder = Folder::new();
    folder.directory("existing");
    folder.save("file", "keep");
    folder.link("existing", "link");
    folder.link("missing", "dangling");
    let before = folder.names("");
    for place in ["existing", "file", "link", "dangling"] {
        let flow = folder.start([place, "results", "native", "keys"]);
        assert_eq!(flow.refused(), UNAVAILABLE, "{place}");
        assert_eq!(folder.names(""), before);
    }
    assert!(folder.names("existing").is_empty());
    assert_eq!(fs::read(folder.path("file")).unwrap(), b"keep");
}

#[test]
fn other_arguments_and_outputs_are_refused() {
    let folder = Folder::new();
    let complete = folder.arguments(PLACES);
    let mut refused = vec![
        Vec::new(),
        complete[..3].to_vec(),
        [&complete[..], &[OsString::from("canary")]].concat(),
    ];
    for index in 0..4 {
        for path in ["", "job", "/tmp/../job"] {
            let mut arguments = complete.clone();
            arguments[index] = path.into();
            refused.push(arguments);
        }
    }
    let mut root = complete.clone();
    root[0] = "/".into();
    refused.push(root);
    for arguments in refused {
        // The program does not wait for a message.
        assert_eq!(folder.run(&arguments).refused(), ARGUMENTS, "{arguments:?}");
    }
    // A pipe is no socket.
    let output = folder.command(&complete).output().unwrap();
    assert!(output.stdout.is_empty());
    assert_eq!(output.status.code(), Some(1));
    let message = String::from_utf8(output.stderr).unwrap();
    assert_eq!(message, format!("karyo-builder: {CAPTURE}\n"));
    assert!(folder.names("").is_empty());
}

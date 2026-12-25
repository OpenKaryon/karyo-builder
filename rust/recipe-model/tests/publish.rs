// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `export-tree` and `publish-tree` the way Builder does. All values are synthetic.
#![cfg(target_os = "linux")]

use std::ffi::OsStr;
use std::fs::{self, DirBuilder, Permissions};
use std::io::Read;
use std::os::fd::OwnedFd;
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use sha2::{Digest, Sha256};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";
const PUBLIC: &str = "Public installations cannot export seeds";
const NOTHING: &str = "No external files are declared";
const UNDECLARED: &str = "A declared secret field is unavailable";
const TEXT: &str = "Text file input must resolve to a string";
const INVENTORY: &str = "Expected a bounded external launch inventory";
const PRIVATE: &str = "YAML input requires a bounded regular file with appropriate permissions";
const EXISTS: &str = "Publication destination already exists";

const STAGE: &str = ".karyo-seeds-test";
const SYSTEM: &str = r#""schema": 1, "system": {"name": "Example", "version": "1.0", "base":
    {"repository": "/srv/example", "ref": "main", "recipe": "image.json"}}"#;
const USERS: &str = r#""users": [{"id": "owner", "account": {"installer": true}, "workspaces": [
    {"id": "main", "title": "Näh"}]}]"#;
const CHAINED: &str = r#""users": [{"id": "owner", "account": {"installer": true}, "workspaces": [
    {"id": "main", "title": "Näh"},
    {"id": "work", "title": "Work", "vpn_chain": {"outer": "org.example.Outer",
     "inner": "org.example.Inner", "exit_group": "egress"}}]}]"#;
const FILES: &str = r#""files": [
    {"user": "owner", "workspace": "main", "target": "first", "value":
     {"secret": "service.token"}},
    {"user": "owner", "workspace": "main", "target": "inline", "value":
     {"json": {"$serde_json::private::RawValue": "[", "z": 18446744073709551616}}},
    {"user": "owner", "workspace": "main", "target": "second", "value":
     {"secret": "service.settings", "encoding": "json"}}]"#;
const SECRETS: &str = r#"
unselected: canary
service:
  token: "synthetic é\n"
  settings: {z: 18446744073709551616, a: [1e16, 0.00001, ~], é: {}}
vpn_chains:
  owner:
    work:
      schema: 1
      links: {physical: a, carrier: b, applications: c, direct: d}
      dns: {zone: example.invalid, upstream: [], records: []}
      inner_sha256: 'synthetic'
      outer_sha256: 'synthetic'
      recovery: {}
"#;
/// What Python's `json.dumps(plan, sort_keys=True, ensure_ascii=False)` returns.
const PLAN: [&str; 13] = [
    r#"{"application_visibility": {"hidden_autostart": [], "hidden_launchers": [], "#,
    r#""hidden_packages": []}, "extensions": [], "files": ["#,
    r#"{"external": true, "payload": "file-0", "target": "first", "user": "owner", "#,
    r#""workspace": "main"}, {"payload": "file-1", "target": "inline", "user": "owner", "#,
    r#""workspace": "main"}, {"external": true, "payload": "file-2", "target": "second", "#,
    r#""user": "owner", "workspace": "main"}], "schema": 2, "users": [{"account": "#,
    r#"{"installer": true}, "id": "owner", "label": "owner", "workspaces": ["#,
    r#"{"application_role": "ROLE_MAIN", "applications": [], "catalog": "inherit", "desktops": ["Desktop 1"], "#,
    r#""home_encryption": "none", "id": "main", "on_leave": "keep", "password": "none", "title": "Näh", "#,
    r#""workstation": false}, {"account": "owner-work", "application_role": "ROLE_WORK", "applications": [], "#,
    r#""catalog": "inherit", "desktops": ["Desktop 1"], "home_encryption": "none", "id": "work", "on_leave": "keep", "#,
    r#""password": "none", "title": "Work", "vpn_chain": {"exit_group": "egress", "inner": "org.example.Inner", "#,
    r#""outer": "org.example.Outer", "outer_loss": "block"}, "workstation": false}]}]}"#,
];

fn recipe(sections: &[&str]) -> String {
    format!("{{{SYSTEM}, {}}}", sections.join(", "))
}

fn digest(data: &str) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn role(user: &str, workspace: &str) -> String {
    format!("w_{}", &digest(&format!("{user}\0{workspace}"))[..24])
}

/// A new private directory, which is removed with its content.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-publish-{}-{number}", std::process::id());
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }

    /// Has all inputs of an export and an empty stage.
    fn with(recipe: &str, secrets: &str) -> Self {
        let folder = Self::new();
        folder.save("distribution.yaml", recipe);
        folder.save("secrets.yaml", secrets);
        folder.directory(STAGE, 0o700);
        folder
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }

    fn save(&self, name: &str, content: &str) {
        let path = self.path(name);
        fs::write(&path, content).unwrap();
        self.allow(name, 0o600);
    }

    fn allow(&self, name: &str, mode: u32) {
        fs::set_permissions(self.path(name), Permissions::from_mode(mode)).unwrap();
    }

    fn directory(&self, name: &str, mode: u32) {
        fs::create_dir(self.path(name)).unwrap();
        self.allow(name, mode);
    }

    fn mode(&self, name: impl AsRef<Path>) -> u32 {
        let status = fs::symlink_metadata(self.path(name)).unwrap();
        status.permissions().mode() & 0o777
    }

    /// Lists a directory below this one in the order of the names.
    fn names(&self, name: &str) -> Vec<String> {
        let mut names: Vec<_> = fs::read_dir(self.path(name))
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }

    fn command<S: AsRef<OsStr>>(&self, arguments: &[S]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_karyo-recipe"));
        command
            .args(arguments)
            .current_dir(&self.0)
            .env_clear()
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    fn start<S: AsRef<OsStr>>(&self, arguments: &[S]) -> (UnixStream, Child) {
        let (parent, child) = UnixStream::pair().unwrap();
        // The command holds the other end, so it must be gone before the read.
        let process = self
            .command(arguments)
            .stdout(OwnedFd::from(child))
            .spawn()
            .unwrap();
        (parent, process)
    }

    fn ask<S: AsRef<OsStr>>(&self, arguments: &[S]) -> Result<String, String> {
        finish(self.start(arguments))
    }

    fn export(&self) -> Result<String, String> {
        self.export_to(STAGE)
    }

    fn export_to(&self, stage: &str) -> Result<String, String> {
        self.ask(&["export-tree", "distribution.yaml", "secrets.yaml", stage])
    }

    fn publish(&self, stage: &str, destination: &str) -> Result<String, String> {
        self.ask(&["publish-tree", stage, destination])
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Returns the whole answer, or the diagnostic of a failure without an answer.
fn finish((mut parent, process): (UnixStream, Child)) -> Result<String, String> {
    // This end stays open: the program must not wait for a request.
    let mut answer = String::new();
    parent.read_to_string(&mut answer).unwrap();
    let output = process.wait_with_output().unwrap();
    let message = String::from_utf8(output.stderr).unwrap();
    if output.status.success() {
        assert_eq!(message, "");
        return Ok(answer);
    }
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(answer, "");
    let message = message.strip_prefix("karyo-builder: ").unwrap();
    Err(message.strip_suffix('\n').unwrap().to_owned())
}

fn refused(message: &str) -> Result<String, String> {
    Err(message.to_owned())
}

fn accepted() -> Result<String, String> {
    Ok("OK\n".to_owned())
}

#[test]
fn an_export_has_the_payloads_and_binding_of_python() {
    let folder = Folder::with(&recipe(&[CHAINED, FILES]), SECRETS);
    assert_eq!(folder.export(), Ok("OK 3\n".to_owned()));
    let chain = "chain-owner.work.json";
    assert_eq!(
        folder.names(STAGE),
        ["binding.json", chain, "file-0", "file-2"]
    );
    let read = |name: &str| {
        let path = Path::new(STAGE).join(name);
        assert_eq!(folder.mode(&path), 0o600);
        fs::read_to_string(folder.path(path)).unwrap()
    };
    assert_eq!(read("file-0"), "synthetic é\n");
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
    assert_eq!(read("file-2"), settings);
    let inventory = r#"{
  "dns": {
    "records": [],
    "upstream": [],
    "zone": "example.invalid"
  },
  "inner_sha256": "synthetic",
  "links": {
    "applications": "c",
    "carrier": "b",
    "direct": "d",
    "physical": "a"
  },
  "outer_sha256": "synthetic",
  "recovery": {},
  "schema": 1
}
"#;
    assert_eq!(read(chain), inventory);
    let plan = PLAN
        .concat()
        .replace("ROLE_MAIN", &role("owner", "main"))
        .replace("ROLE_WORK", &role("owner", "work"));
    let binding = format!(
        r#"{{
  "files": [
    "file-0",
    "file-2",
    "{chain}"
  ],
  "plan": "{}",
  "schema": 1
}}
"#,
        digest(&(plan + "\n"))
    );
    assert_eq!(read("binding.json"), binding);
    assert_eq!(folder.mode(STAGE), 0o700);
    // The export itself publishes nothing.
    assert_eq!(
        folder.names(""),
        [STAGE, "distribution.yaml", "secrets.yaml"]
    );
}

#[test]
fn recipes_without_external_files_are_refused_before_the_secrets() {
    let inline = r#""files": [{"user": "owner", "workspace": "main", "target": "a",
        "value": {"text": "inline"}}]"#;
    for (recipe, message) in [
        (recipe(&[USERS, r#""confidential": false"#]), PUBLIC),
        (recipe(&[USERS]), NOTHING),
        (recipe(&[USERS, inline]), NOTHING),
    ] {
        let folder = Folder::with(&recipe, SECRETS);
        // An attempt to read this file would have another message.
        fs::remove_file(folder.path("secrets.yaml")).unwrap();
        assert_eq!(folder.export(), refused(message));
        assert!(folder.names(STAGE).is_empty());
    }
}

#[test]
fn an_inventory_alone_is_exported() {
    let folder = Folder::with(&recipe(&[CHAINED]), SECRETS);
    assert_eq!(folder.export(), Ok("OK 1\n".to_owned()));
    assert_eq!(
        folder.names(STAGE),
        ["binding.json", "chain-owner.work.json"]
    );
}

#[test]
fn one_invalid_value_prevents_every_file() {
    for (valid, damaged, message) in [
        ("  token:", "  canary:", UNDECLARED),
        ("  settings:", "  canary:", UNDECLARED),
        ("  token: \"synthetic é\\n\"", "  token: 7", TEXT),
        // The inventory is the last value.
        ("    work:", "    canary:", UNDECLARED),
        ("      schema: 1", "      schema: 2", INVENTORY),
        ("recovery: {}", "canary: {}", INVENTORY),
    ] {
        let secrets = SECRETS.replace(valid, damaged);
        assert_ne!(secrets, SECRETS);
        let folder = Folder::with(&recipe(&[CHAINED, FILES]), &secrets);
        assert_eq!(folder.export(), refused(message));
        assert!(folder.names(STAGE).is_empty());
        folder.save("secrets.yaml", SECRETS);
        assert_eq!(folder.export(), Ok("OK 3\n".to_owned()));
    }
}

#[test]
fn unsuitable_inputs_are_refused() {
    let folder = Folder::with(&recipe(&[CHAINED, FILES]), SECRETS);
    folder.allow("secrets.yaml", 0o640);
    assert_eq!(folder.export(), refused(PRIVATE));
    fs::remove_file(folder.path("secrets.yaml")).unwrap();
    assert_eq!(folder.export(), refused(UNAVAILABLE));
    fs::remove_file(folder.path("distribution.yaml")).unwrap();
    assert_eq!(folder.export(), refused(UNAVAILABLE));
    assert!(folder.names(STAGE).is_empty());
}

#[test]
fn a_stage_must_be_real_private_and_empty() {
    let folder = Folder::with(&recipe(&[CHAINED, FILES]), SECRETS);
    symlink(STAGE, folder.path("link")).unwrap();
    folder.save("file", "keep");
    for name in ["link", "link/", "file", "missing"] {
        assert_eq!(folder.export_to(name), refused(UNAVAILABLE), "{name}");
    }
    for name in ["", ".", "..", "/", "link/.."] {
        assert_eq!(folder.export_to(name), refused(ARGUMENTS), "{name}");
    }
    for mode in [0o755, 0o710, 0o701, 0o500] {
        folder.allow(STAGE, mode);
        assert_eq!(folder.export(), refused(UNAVAILABLE), "{mode:o}");
    }
    folder.allow(STAGE, 0o700);
    assert!(folder.names(STAGE).is_empty());

    // Neither a file nor a link at a generated name is followed or replaced.
    let outside = folder.path("outside");
    for name in ["file-0", "binding.json", ".hidden"] {
        let occupied = folder.path(STAGE).join(name);
        symlink(&outside, &occupied).unwrap();
        assert_eq!(folder.export(), refused(UNAVAILABLE), "{name}");
        assert_eq!(folder.names(STAGE), [name]);
        assert!(!outside.exists());
        fs::remove_file(occupied).unwrap();
    }
    assert_eq!(folder.export(), Ok("OK 3\n".to_owned()));
    // A second export does not continue in the same directory.
    assert_eq!(folder.export(), refused(UNAVAILABLE));
}

#[test]
fn a_stage_is_published_as_a_whole() {
    let folder = Folder::new();
    let absolute = folder.path("absolute").into_os_string();
    for (stage, destination) in [
        (".karyo-seeds-a", OsStr::new("seeds")),
        (".karyo-prepare-b", OsStr::new("-prepared Ключ")),
        (".karyo-prepare-c", absolute.as_os_str()),
    ] {
        folder.directory(stage, 0o700);
        folder.directory(&format!("{stage}/nested"), 0o755);
        folder.save(&format!("{stage}/nested/file"), "content");
        let arguments = [OsStr::new("publish-tree"), OsStr::new(stage), destination];
        assert_eq!(folder.ask(&arguments), accepted());
        assert!(!folder.path(stage).exists());
        let target = folder.path(destination);
        assert_eq!(folder.mode(&target), 0o700);
        assert_eq!(folder.mode(target.join("nested")), 0o755);
        assert_eq!(fs::read(target.join("nested/file")).unwrap(), b"content");
    }
}

#[test]
fn an_existing_destination_is_never_replaced() {
    let folder = Folder::new();
    folder.directory(STAGE, 0o700);
    folder.save(&format!("{STAGE}/file"), "staged");
    folder.directory("empty", 0o700);
    folder.directory("full", 0o700);
    folder.save("full/keep", "existing");
    folder.save("regular", "existing");
    symlink("missing", folder.path("dangling")).unwrap();
    symlink("empty", folder.path("link")).unwrap();
    let before = folder.names("");
    for name in ["empty", "full", "regular", "dangling", "link"] {
        assert_eq!(folder.publish(STAGE, name), refused(EXISTS), "{name}");
        assert_eq!(folder.names(""), before);
        assert_eq!(folder.names(STAGE), ["file"]);
    }
    assert!(folder.names("empty").is_empty());
    assert_eq!(folder.names("full"), ["keep"]);
    assert_eq!(fs::read(folder.path("regular")).unwrap(), b"existing");
    for (name, target) in [("dangling", "missing"), ("link", "empty")] {
        let link = fs::read_link(folder.path(name)).unwrap();
        assert_eq!(link, Path::new(target));
    }
    // Builder can still remove the stage or use it for a vacant name.
    assert_eq!(folder.publish(STAGE, "vacant"), accepted());
}

#[test]
fn only_one_of_several_publications_succeeds() {
    let folder = Folder::new();
    for round in 0..8 {
        let destination = format!("seeds-{round}");
        let stages: Vec<_> = (0..8)
            .map(|index| format!(".karyo-seeds-{round}-{index}"))
            .collect();
        for stage in &stages {
            folder.directory(stage, 0o700);
            folder.save(&format!("{stage}/origin"), stage);
        }
        // All of them run at the same time.
        let running: Vec<_> = stages
            .iter()
            .map(|stage| folder.start(&["publish-tree", stage, &destination]))
            .collect();
        let mut winners = Vec::new();
        for (stage, process) in stages.iter().zip(running) {
            let result = finish(process);
            if result == accepted() {
                assert!(!folder.path(stage).exists());
                winners.push(stage.as_str());
            } else {
                assert_eq!(result, refused(EXISTS));
                assert_eq!(folder.names(stage), ["origin"]);
            }
        }
        assert_eq!(winners.len(), 1);
        let origin = folder.path(destination).join("origin");
        assert_eq!(fs::read_to_string(origin).unwrap(), winners[0]);
    }
}

#[test]
fn only_a_private_stage_beside_the_destination_is_published() {
    let folder = Folder::new();
    folder.directory(STAGE, 0o700);
    folder.directory("ordinary", 0o700);
    folder.directory("other", 0o700);
    folder.directory(".karyo-seeds-", 0o700);
    folder.save(".karyo-seeds-file", "keep");
    symlink(STAGE, folder.path(".karyo-seeds-link")).unwrap();
    let before = folder.names("");
    for (stage, destination) in [
        ("ordinary", "seeds"),
        (".karyo-seeds-", "seeds"),
        (STAGE, "other/seeds"),
        (STAGE, STAGE),
        (STAGE, ""),
        (STAGE, "."),
        (STAGE, ".."),
        (STAGE, "other/.."),
        (STAGE, "/"),
        ("", "seeds"),
        ("/", "seeds"),
    ] {
        let result = folder.publish(stage, destination);
        assert_eq!(result, refused(ARGUMENTS), "{stage} {destination}");
    }
    for (stage, destination) in [
        (".karyo-seeds-file", "seeds"),
        (".karyo-seeds-link", "seeds"),
        (".karyo-seeds-link/", "seeds"),
        (".karyo-seeds-missing", "seeds"),
        (STAGE, "missing/seeds"),
    ] {
        let result = folder.publish(stage, destination);
        assert_eq!(result, refused(UNAVAILABLE), "{stage} {destination}");
    }
    for mode in [0o755, 0o710, 0o701] {
        folder.allow(STAGE, mode);
        assert_eq!(folder.publish(STAGE, "seeds"), refused(UNAVAILABLE));
    }
    assert_eq!(folder.names(""), before);
    assert!(folder.names("other").is_empty());
}

#[test]
fn an_export_is_published_unchanged() {
    let folder = Folder::with(&recipe(&[CHAINED, FILES]), SECRETS);
    assert_eq!(folder.export(), Ok("OK 3\n".to_owned()));
    let names = folder.names(STAGE);
    let binding = fs::read(folder.path(STAGE).join("binding.json")).unwrap();
    assert_eq!(folder.publish(STAGE, "seeds"), accepted());
    assert_eq!(folder.names("seeds"), names);
    assert_eq!(folder.mode("seeds"), 0o700);
    assert_eq!(
        fs::read(folder.path("seeds/binding.json")).unwrap(),
        binding
    );
}

#[test]
fn other_arguments_and_outputs_are_refused() {
    let folder = Folder::with(&recipe(&[CHAINED, FILES]), SECRETS);
    let exporting = ["export-tree", "distribution.yaml", "secrets.yaml", STAGE];
    let publishing = ["publish-tree", STAGE, "seeds"];
    for complete in [&exporting[..], &publishing] {
        let longer = [complete, &["canary"]].concat();
        for arguments in [&complete[..1], &complete[..complete.len() - 1], &longer] {
            assert_eq!(folder.ask(arguments), refused(ARGUMENTS));
        }
        // A pipe is no socket, so nothing is read or written.
        let output = folder.command(complete).output().unwrap();
        assert!(output.stdout.is_empty());
        assert_eq!(output.status.code(), Some(1));
        let message = String::from_utf8(output.stderr).unwrap();
        assert_eq!(message, format!("karyo-builder: {CAPTURE}\n"));
    }
    assert!(folder.names(STAGE).is_empty());
    assert!(!folder.path("seeds").exists());
}

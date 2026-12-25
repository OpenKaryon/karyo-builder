// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs `karyo-recipe compile-tree` the way Builder does. All values are synthetic.
#![cfg(unix)]

use std::collections::BTreeMap;
use std::fs::{self, DirBuilder, File, Permissions};
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::fs::{symlink, DirBuilderExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use sha2::{Digest, Sha256};

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";
const PUBLIC: &str = "Public images cannot request external credentials";
const LIMIT: &str = "Provisioned file exceeds its limit";

const COMPOSITION: &str = "overlay/includes.chroot/etc/karyo-linux/composition";
const MODULES: &str = "overlay/includes.chroot/etc/modules-load.d/karyo-composition.conf";
const HOOK: &str = "overlay/hooks/live/0930-karyo-composition.hook.chroot";

const BASE: &str = r#"{"architecture":"amd64","archive_areas":["main","contrib"],
    "boot_arguments":"boot=live quiet","configuration_directory":"live",
    "distribution":"trixie","edition":"standard","mirror":"https://deb.example.invalid/debian/",
    "packages":["linux-image-amd64"],"schema":1,
    "security_mirror":"https://security.example.invalid/","version":"0.1.0"}"#;

/// The parts of a request that differ between the tests.
struct Example<'a> {
    confidential: bool,
    modules: &'a str,
    chain: &'a str,
    files: &'a str,
    output: &'a str,
}

impl Default for Example<'_> {
    fn default() -> Self {
        Self {
            confidential: true,
            modules: "[]",
            chain: "",
            files: "[]",
            output: "{}",
        }
    }
}

impl Example<'_> {
    fn request(&self) -> String {
        let Self {
            confidential,
            modules,
            chain,
            files,
            output,
        } = self;
        let system = format!(
            r#"{{"archive_areas":["non-free","main"],"foreign_architectures":[],
            "hidden_application_packages":["example-tool"],"hidden_autostart":[],
            "hidden_launchers":["example.desktop"],"masked_services":["example.service"],
            "modules":{modules},"name":"Näh \"Example\"","version":"0.2.0"}}"#
        );
        let users = format!(
            r#"[{{"account":{{"installer":true}},"id":"owner","label":"Owner",
            "workspaces":[{{"id":"main","title":"Main"}},{{"id":"work","title":"Work"{chain}}}]}}]"#
        );
        let recipe = format!(
            r#"{{"confidential":{confidential},"extensions":[],"files":{files},
            "output":{output},"schema":1,"system":{system},"users":{users}}}"#
        );
        format!(
            r#"{{"base":{BASE},"digest":"example-digest","foreign":["i386"],
            "inputs":[{{"path":"packages/a.deb","sha256":"example-sum"}}],
            "recipe":{recipe},"revision":"example-revision",
            "selected":["linux-image-amd64","example-tool=1.0"]}}"#
        )
    }
}

/// A new private directory with an equally private `stage`.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("karyo-plans-{}-{number}", std::process::id());
        let folder = Self(std::env::temp_dir().join(name));
        for path in [folder.0.clone(), folder.path("stage")] {
            DirBuilder::new().mode(0o700).create(path).unwrap();
        }
        folder
    }

    fn path(&self, name: impl AsRef<Path>) -> PathBuf {
        self.0.join(name)
    }

    fn read(&self, name: &str) -> String {
        let path = self.path("stage").join(name);
        String::from_utf8(fs::read(path).unwrap()).unwrap()
    }

    /// Runs the program with a umask, which only a shell can set without unsafe code.
    fn command(&self, umask: &str, arguments: &[&str]) -> Command {
        let mut command = Command::new("/bin/sh");
        command
            .args(["-c", r#"umask "$0" && exec "$@""#, umask])
            .arg(env!("CARGO_BIN_EXE_karyo-recipe"))
            .arg("compile-tree")
            .args(arguments)
            .current_dir(&self.0)
            .stdin(Stdio::null())
            .stderr(Stdio::piped());
        command
    }

    /// Sends some bytes and returns the diagnostic of a refusal.
    fn send(&self, umask: &str, arguments: &[&str], request: &[u8]) -> Result<(), String> {
        let (mut parent, child) = UnixStream::pair().unwrap();
        let process = self
            .command(umask, arguments)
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
            assert_eq!(answer, b"OK\n");
            return Ok(());
        }
        assert_eq!(output.status.code(), Some(1));
        assert!(answer.is_empty());
        let message = message.strip_prefix("karyo-builder: ").unwrap();
        Err(message.strip_suffix('\n').unwrap().to_owned())
    }

    fn compile(&self, example: &Example) -> Result<(), String> {
        self.send("022", &["stage"], &frame(example.request().as_bytes()))
    }

    /// Returns the permissions of everything in the stage.
    fn modes(&self) -> BTreeMap<String, u32> {
        let root = self.path("stage");
        let mut modes = BTreeMap::new();
        let mut pending = vec![root.clone()];
        while let Some(directory) = pending.pop() {
            for entry in fs::read_dir(directory).unwrap() {
                let path = entry.unwrap().path();
                let info = fs::symlink_metadata(&path).unwrap();
                let name = path.strip_prefix(&root).unwrap().to_str().unwrap();
                modes.insert(name.to_owned(), info.permissions().mode() & 0o7777);
                if info.is_dir() {
                    pending.push(path);
                }
            }
        }
        modes
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn frame(data: &[u8]) -> Vec<u8> {
    let length = u32::try_from(data.len()).unwrap();
    [&length.to_be_bytes()[..], data].concat()
}

fn role(user: &str, workspace: &str) -> String {
    let digest = format!("{:x}", Sha256::digest(format!("{user}\0{workspace}")));
    format!("w_{}", &digest[..24])
}

fn file(target: &str, value: &str) -> String {
    format!(r#"{{"target":"{target}","user":"owner","value":{value},"workspace":"main"}}"#)
}

#[test]
fn the_image_and_repository_plans_have_the_bytes_of_python() {
    let folder = Folder::new();
    let key = "A".repeat(40);
    let output = format!(r#"{{"signing_key":"{key}"}}"#);
    let example = Example {
        output: &output,
        ..Example::default()
    };
    assert_eq!(folder.compile(&example), Ok(()));
    let image = r#"{
  "architecture": "amd64",
  "archive_areas": [
    "main",
    "contrib",
    "non-free"
  ],
  "boot_arguments": "boot=live quiet",
  "configuration_directory": "live",
  "distribution": "trixie",
  "edition": "standard",
  "foreign_architectures": [
    "i386"
  ],
  "mirror": "https://deb.example.invalid/debian/",
  "packages": [
    "linux-image-amd64",
    "example-tool=1.0"
  ],
  "schema": 1,
  "security_mirror": "https://security.example.invalid/",
  "version": "0.2.0"
}
"#;
    assert_eq!(folder.read("image.json"), image);
    let repository = r#"{
  "architecture": "amd64",
  "codename": "trixie",
  "component": "main",
  "foreign_architectures": [
    "i386"
  ],
  "inputs": [
    {
      "path": "packages/a.deb",
      "sha256": "example-sum"
    }
  ],
  "label": "Näh \"Example\"",
  "origin": "Näh \"Example\"",
  "schema": 1,
  "validity": {
    "kind": "installation-media"
  }
}
"#;
    assert_eq!(folder.read("repository.json"), repository);
    let build = r#"{
  "confidential": true,
  "configuration": "source.git",
  "input_manifest_sha256": "example-digest",
  "kind": "prepared-distribution",
  "revision": "example-revision",
  "runtime": {
    "package": "karyo-linux-composition",
    "schema": 1
  },
  "schema": 1,
  "signing_key": "KEY"
}
"#;
    assert_eq!(folder.read("build.json"), build.replace("KEY", &key));
}

#[test]
fn the_runtime_plan_binds_payloads_by_position() {
    let folder = Folder::new();
    let files = [
        file(".config/a", r#"{"text":"é\n"}"#),
        file(
            ".config/b",
            r#"{"encoding":"json","secret":"service.canary"}"#,
        ),
        file(
            ".config/c",
            r#"{"json":{"$serde_json::private::RawValue":"[","a":18446744073709551616,"b":[1e+16,{}]}}"#,
        ),
        file(".config/d", r#"{"json":null}"#),
    ];
    let example = Example {
        chain: r#","vpn_chain":{"exit_group":"example","inner":"org.example.Inner","outer":"org.example.Outer","outer_loss":"block"}"#,
        files: &format!("[{}]", files.join(",")),
        ..Example::default()
    };
    assert_eq!(folder.compile(&example), Ok(()));
    let expected = r#"{
  "application_visibility": {
    "hidden_autostart": [],
    "hidden_launchers": [
      "example.desktop"
    ],
    "hidden_packages": [
      "example-tool"
    ]
  },
  "extensions": [],
  "files": [
    {
      "payload": "file-0",
      "target": ".config/a",
      "user": "owner",
      "workspace": "main"
    },
    {
      "external": true,
      "payload": "file-1",
      "target": ".config/b",
      "user": "owner",
      "workspace": "main"
    },
    {
      "payload": "file-2",
      "target": ".config/c",
      "user": "owner",
      "workspace": "main"
    },
    {
      "payload": "file-3",
      "target": ".config/d",
      "user": "owner",
      "workspace": "main"
    }
  ],
  "schema": 2,
  "users": [
    {
      "account": {
        "installer": true
      },
      "id": "owner",
      "label": "Owner",
      "workspaces": [
        {
          "application_role": "ROLE_MAIN",
          "id": "main",
          "title": "Main"
        },
        {
          "application_role": "ROLE_WORK",
          "id": "work",
          "title": "Work",
          "vpn_chain": {
            "exit_group": "example",
            "inner": "org.example.Inner",
            "outer": "org.example.Outer",
            "outer_loss": "block"
          }
        }
      ]
    }
  ]
}
"#
    .replace("ROLE_MAIN", &role("owner", "main"))
    .replace("ROLE_WORK", &role("owner", "work"));
    let composition = |name: &str| folder.read(&format!("{COMPOSITION}/{name}"));
    assert_eq!(composition("plan.json"), expected);
    assert_eq!(composition("payload/file-0"), "é\n");
    let embedded = r#"{
  "$serde_json::private::RawValue": "[",
  "a": 18446744073709551616,
  "b": [
    1e+16,
    {}
  ]
}
"#;
    assert_eq!(composition("payload/file-2"), embedded);
    assert_eq!(composition("payload/file-3"), "null\n");
    let build = folder.read("build.json");
    assert!(build.contains("\"schema\": 2\n  },\n"));
    assert!(build.contains("\"signing_key\": null\n"));
    // The external file leaves neither a payload nor its reference anywhere.
    let modes = folder.modes();
    assert!(!modes.contains_key(&format!("{COMPOSITION}/payload/file-1")));
    for name in modes.keys() {
        if folder.path("stage").join(name).is_file() {
            assert!(!folder.read(name).contains("canary"), "{name}");
        }
    }
}

#[test]
fn permissions_separate_the_private_plan_from_the_image() {
    for (umask, opened, executable) in [("022", 0o644, 0o755), ("077", 0o600, 0o700)] {
        let folder = Folder::new();
        let example = Example {
            modules: r#"["example","second_module"]"#,
            files: &format!("[{}]", file("a", r#"{"text":""}"#)),
            ..Example::default()
        };
        let request = frame(example.request().as_bytes());
        assert_eq!(folder.send(umask, &["stage"], &request), Ok(()));
        let payload = format!("{COMPOSITION}/payload");
        let expected: [(&str, u32); 17] = [
            ("image.json", 0o600),
            ("repository.json", 0o600),
            ("build.json", 0o600),
            ("overlay", 0o700),
            ("overlay/includes.chroot", 0o755),
            ("overlay/includes.chroot/etc", 0o755),
            ("overlay/includes.chroot/etc/karyo-linux", 0o755),
            (COMPOSITION, 0o700),
            (&format!("{COMPOSITION}/plan.json"), 0o600),
            (&format!("{COMPOSITION}/system.json"), 0o600),
            (&payload, 0o700),
            (&format!("{payload}/file-0"), 0o600),
            ("overlay/includes.chroot/etc/modules-load.d", 0o755),
            (MODULES, opened),
            // As before, only the umask decides about these two directories.
            ("overlay/hooks", executable),
            ("overlay/hooks/live", executable),
            (HOOK, executable),
        ];
        let expected = expected.map(|(name, mode)| (name.to_owned(), mode));
        assert_eq!(folder.modes(), BTreeMap::from(expected));
        assert_eq!(folder.read(MODULES), "example\nsecond_module\n");
        assert_eq!(
            folder.read(HOOK),
            "#!/bin/sh\nset -eu\n/usr/sbin/karyo-linux-composition apply-system\n"
        );
        assert_eq!(
            folder.read(&format!("{COMPOSITION}/system.json")),
            "{\n  \"masked_services\": [\n    \"example.service\"\n  ],\n  \"schema\": 1\n}\n"
        );
    }
}

#[test]
fn absent_modules_and_payloads_have_no_directory() {
    let folder = Folder::new();
    let example = Example {
        files: &format!("[{}]", file("a", r#"{"secret":"service.token"}"#)),
        ..Example::default()
    };
    assert_eq!(folder.compile(&example), Ok(()));
    let modes = folder.modes();
    assert!(!modes.contains_key(MODULES));
    assert!(!modes.contains_key("overlay/includes.chroot/etc/modules-load.d"));
    assert!(!modes.contains_key(&format!("{COMPOSITION}/payload")));
}

#[test]
fn payloads_have_at_most_one_mebibyte() {
    let limit = 1024 * 1024;
    // The JSON text has two quotes and a line feed in addition.
    for (field, longest) in [("text", limit), ("json", limit - 3)] {
        for (length, expected) in [(longest, Ok(())), (longest + 1, Err(LIMIT.to_owned()))] {
            let folder = Folder::new();
            let value = format!(r#"{{"{field}":"{}"}}"#, "a".repeat(length));
            let example = Example {
                files: &format!("[{}]", file("a", &value)),
                ..Example::default()
            };
            assert_eq!(folder.compile(&example), expected, "{field}");
        }
    }
}

#[test]
fn a_public_recipe_cannot_name_a_secret() {
    let folder = Folder::new();
    let secret = format!("[{}]", file("a", r#"{"secret":"service.canary"}"#));
    let mut example = Example {
        confidential: false,
        files: &secret,
        ..Example::default()
    };
    assert_eq!(folder.compile(&example), Err(PUBLIC.to_owned()));
    assert!(folder.modes().is_empty());
    example.files = "[]";
    assert_eq!(folder.compile(&example), Ok(()));
    assert!(folder
        .read("build.json")
        .contains("\"confidential\": false"));
}

#[test]
fn existing_names_are_never_followed_or_replaced() {
    for name in ["image.json", "repository.json", "build.json", "overlay"] {
        for target in ["file", "directory", "missing"] {
            let folder = Folder::new();
            fs::write(folder.path("file"), "kept").unwrap();
            fs::create_dir(folder.path("directory")).unwrap();
            let link = folder.path("stage").join(name);
            symlink(folder.path(target), &link).unwrap();
            let result = folder.compile(&Example::default());
            assert_eq!(result, Err(UNAVAILABLE.to_owned()), "{name} {target}");
            assert_eq!(fs::read_link(&link).unwrap(), folder.path(target));
            assert_eq!(fs::read(folder.path("file")).unwrap(), b"kept");
            assert_eq!(fs::read_dir(folder.path("directory")).unwrap().count(), 0);
            assert!(!folder.path("missing").exists());
        }
    }
    let folder = Folder::new();
    folder.compile(&Example::default()).unwrap();
    let before = folder.modes();
    let result = folder.compile(&Example::default());
    assert_eq!(result, Err(UNAVAILABLE.to_owned()));
    assert_eq!(folder.modes(), before);
}

#[test]
fn the_stage_must_be_a_real_private_directory() {
    let folder = Folder::new();
    symlink("stage", folder.path("link")).unwrap();
    fs::write(folder.path("file"), "kept").unwrap();
    let request = frame(Example::default().request().as_bytes());
    for stage in ["link", "link/", "file", "missing"] {
        let result = folder.send("022", &[stage], &request);
        assert_eq!(result, Err(UNAVAILABLE.to_owned()), "{stage}");
    }
    for mode in [0o750, 0o701, 0o777] {
        fs::set_permissions(folder.path("stage"), Permissions::from_mode(mode)).unwrap();
        let result = folder.compile(&Example::default());
        assert_eq!(result, Err(UNAVAILABLE.to_owned()), "{mode:o}");
    }
    assert!(folder.modes().is_empty());
    assert_eq!(fs::read(folder.path("file")).unwrap(), b"kept");
}

#[test]
fn incomplete_or_unsupported_requests_change_nothing() {
    let folder = Folder::new();
    let valid = Example::default().request();
    let whole = frame(valid.as_bytes());
    let refuse = |request: &[u8], message: &str| {
        let result = folder.send("022", &["stage"], request);
        assert_eq!(result, Err(message.to_owned()));
    };
    refuse(&whole[..3], UNAVAILABLE);
    refuse(&whole[..whole.len() - 1], ARGUMENTS);
    let mut large = (64 * 1024 * 1024 + 1_u32).to_be_bytes().to_vec();
    large.extend(valid.as_bytes());
    refuse(&large, ARGUMENTS);
    for request in [
        String::new(),
        "canary".to_owned(),
        "{}".to_owned(),
        format!("{valid} {valid}"),
        valid.replacen('{', r#"{"canary":1,"#, 1),
        valid.replace(r#""digest":"example-digest","#, ""),
        valid.replace(r#""example-revision""#, "1"),
        valid.replace(r#""path":"#, r#""canary":"#),
        valid.replace(r#""masked_services""#, r#""canary""#),
        valid.replace(r#""files":[]"#, r#""files":[{"canary":1}]"#),
        valid.replace(r#""modules":[]"#, r#""modules":[1]"#),
        valid.replace(r#""distribution":"trixie","#, ""),
    ] {
        assert_ne!(request, valid);
        refuse(&frame(request.as_bytes()), ARGUMENTS);
    }
    let unsupported: [&[&str]; 2] = [&[], &["stage", "canary"]];
    for arguments in unsupported {
        let result = folder.send("022", arguments, &whole);
        assert_eq!(result, Err(ARGUMENTS.to_owned()));
    }
    assert!(folder.modes().is_empty());
}

#[test]
fn only_an_anonymous_socket_can_ask() {
    let folder = Folder::new();
    let output = folder
        .command("022", &["stage"])
        .stdout(File::create(folder.path("output")).unwrap())
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let expected = format!("karyo-builder: {CAPTURE}\n");
    assert_eq!(String::from_utf8(output.stderr).unwrap(), expected);
    assert_eq!(fs::read(folder.path("output")).unwrap(), b"");
    assert!(folder.modes().is_empty());
}

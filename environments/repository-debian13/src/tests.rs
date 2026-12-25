// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs the whole generation with synthetic inputs and tools.
use std::cell::RefCell;
use std::fs::Permissions;
use std::os::unix::fs::{symlink, PermissionsExt};

use serde_json::{json, Value};

use super::*;
use crate::scratch::{mode, Scratch};

const RELEASE: &str =
    "PRETTY_NAME=\"Debian GNU/Linux 13 (trixie)\"\nVERSION_ID=\"13\"\nVERSION_CODENAME=trixie\nID=debian\n";

/// Stands in for the packaging tools. The input files are their own control files.
struct Fake {
    calls: RefCell<Vec<Vec<String>>>,
    architecture: &'static str,
    /// The operation of reprepro that fails after it has written its results.
    failure: Option<&'static str>,
}

impl Tools for Fake {
    fn run(&self, program: &str, arguments: &[&OsStr]) -> Result<String, Error> {
        let mut call = vec![program.to_owned()];
        call.extend(
            arguments
                .iter()
                .map(|value| value.to_str().unwrap().to_owned()),
        );
        self.calls.borrow_mut().push(call.clone());
        match program {
            "dpkg" => Ok(format!("{}\n", self.architecture)),
            "dpkg-deb" => Ok(fs::read_to_string(&call[2]).unwrap()),
            "dpkg-query" => Ok("zlib1g:amd64=1:1.3\nadduser=3.152\n".to_owned()),
            "reprepro" if call[1] == "--version" => Ok("reprepro 5.4.6\n".to_owned()),
            "reprepro" => {
                // An ordinary host user cannot empty directories with this mode.
                let pool = Path::new(&call[4]).join("pool/main");
                if !pool.exists() {
                    fs::create_dir_all(&pool).unwrap();
                    fs::set_permissions(&pool, Permissions::from_mode(0o555)).unwrap();
                }
                match self.failure {
                    Some(failure) if call.iter().any(|value| value == failure) => {
                        Err(Error::new("synthetic reprepro failure"))
                    }
                    _ => Ok(String::new()),
                }
            }
            _ => panic!("unexpected program {program}"),
        }
    }
}

struct Case {
    /// Removes the files at the end of the test.
    _scratch: Scratch,
    layout: Layout,
    recipe: Value,
    tools: Fake,
}

impl Case {
    fn new() -> Self {
        let scratch = Scratch::new();
        let root = scratch.path();
        let layout = Layout {
            input: root.join("input"),
            output: root.join("output"),
            home: root.join("home"),
            work: root.join("work"),
            os_release: root.join("os-release"),
        };
        fs::create_dir(&layout.input).unwrap();
        fs::create_dir(&layout.output).unwrap();
        fs::write(&layout.os_release, RELEASE).unwrap();
        Self {
            layout,
            recipe: json!({
                "schema": 1, "codename": "trixie", "component": "main", "architecture": "amd64",
                "origin": "Karyo QA", "label": "Karyo QA",
                "validity": {"kind": "rolling", "days": 7}, "inputs": [],
            }),
            tools: Fake {
                calls: RefCell::default(),
                architecture: "amd64",
                failure: None,
            },
            _scratch: scratch,
        }
    }

    fn input(&mut self, name: &str, data: &str) {
        fs::write(self.layout.input.join(name), data).unwrap();
        let (sha256, bytes) = files::digest(data.as_bytes()).unwrap();
        let input = json!({"file": name, "sha256": sha256, "bytes": bytes});
        self.recipe["inputs"].as_array_mut().unwrap().push(input);
    }

    fn package(&mut self, file: &str, package: &str, version: &str, architecture: &str) {
        let control =
            format!("Package: {package}\nVersion: {version}\nArchitecture: {architecture}\n");
        self.input(file, &control);
    }

    fn run(&self) -> Result<(), Error> {
        let recipe = self.layout.input.join(recipe::FILE);
        fs::write(recipe, self.recipe.to_string()).unwrap();
        run(&self.layout, &self.tools)
    }

    fn failure(&self) -> String {
        let message = self.run().unwrap_err().to_string();
        for record in ["environment.json", "binary-inputs.json"] {
            assert!(!self.layout.output.join(record).exists());
        }
        message
    }

    /// The operations of reprepro, without the options that all of them share.
    fn operations(&self) -> Vec<Vec<String>> {
        let work = self.layout.work.to_str().unwrap();
        let repository = self.layout.repository();
        let shared = [
            "reprepro",
            "--basedir",
            work,
            "--outdir",
            repository.to_str().unwrap(),
        ];
        let calls = self.tools.calls.borrow();
        calls
            .iter()
            .filter(|call| call[0] == "reprepro" && call[1] != "--version")
            .map(|call| {
                assert_eq!(call[..5], shared);
                call[5..].to_vec()
            })
            .collect()
    }

    fn assert_open(&self) {
        let repository = self.layout.repository();
        for folder in ["", "pool", "pool/main"] {
            assert_eq!(mode(&repository.join(folder)), 0o777, "{folder:?}");
        }
    }
}

#[test]
fn binary_and_source_inputs_become_a_checked_repository() {
    let mut case = Case::new();
    case.recipe["foreign_architectures"] = json!(["i386"]);
    case.package("a_1_amd64.deb", "a", "1", "amd64");
    case.package("a_1_i386.deb", "a", "1", "i386");
    case.input("s_1.dsc", "source control");
    case.input("s_1.tar.xz", "source archive");
    case.package("b_2_all.deb", "b", "2", "all");
    case.run().unwrap();

    let path = |name: &str| case.layout.input.join(name).to_str().unwrap().to_owned();
    let include = |operation: &str, name: &str| {
        let options = ["--export=never", operation, "trixie"].map(str::to_owned);
        [&options[..], &[path(name)]].concat()
    };
    assert_eq!(
        case.operations(),
        [
            include("includedeb", "a_1_amd64.deb"),
            include("includedeb", "a_1_i386.deb"),
            include("includedsc", "s_1.dsc"),
            include("includedeb", "b_2_all.deb"),
            vec!["export".to_owned(), "trixie".to_owned()],
            vec!["check".to_owned(), "trixie".to_owned()],
            vec!["checkpool".to_owned()],
        ]
    );
    let configuration = fs::read_to_string(case.layout.work.join("conf/distributions")).unwrap();
    assert!(configuration.contains("\nArchitectures: amd64 i386 source\n"));
    assert!(case.layout.home.is_dir());
    case.assert_open();
}

#[test]
fn records_have_the_format_of_the_manifest() {
    let mut case = Case::new();
    case.package("a_1_all.deb", "a", "1", "all");
    case.run().unwrap();

    let sha256 = case.recipe["inputs"][0]["sha256"].as_str().unwrap();
    let bytes = &case.recipe["inputs"][0]["bytes"];
    let output = &case.layout.output;
    assert_eq!(
        fs::read_to_string(output.join("binary-inputs.json")).unwrap(),
        format!(
            "[\n  {{\n    \"file\": \"a_1_all.deb\",\n    \"sha256\": \"{sha256}\",\n    \
             \"bytes\": {bytes},\n    \"package\": \"a\",\n    \"version\": \"1\",\n    \
             \"architecture\": \"all\"\n  }}\n]\n"
        )
    );
    let program = File::open(env::current_exe().unwrap()).unwrap();
    let (runner, _) = files::digest(program).unwrap();
    assert_eq!(
        fs::read_to_string(output.join("environment.json")).unwrap(),
        format!(
            "{{\n  \"distribution\": {{\n    \"ID\": \"debian\",\n    \"VERSION_ID\": \"13\",\n    \
             \"VERSION_CODENAME\": \"trixie\"\n  }},\n  \"reprepro\": \"reprepro 5.4.6\",\n  \
             \"packages\": [\n    \"adduser=3.152\",\n    \"zlib1g:amd64=1:1.3\"\n  ],\n  \
             \"runner_sha256\": \"{runner}\"\n}}\n"
        )
    );
}

#[test]
fn a_source_repository_has_an_empty_list_of_binaries() {
    let mut case = Case::new();
    case.input("s_1.dsc", "source control");
    case.run().unwrap();
    let records = fs::read_to_string(case.layout.output.join("binary-inputs.json")).unwrap();
    assert_eq!(records, "[]\n");
}

#[test]
fn each_failed_operation_leaves_an_open_tree_without_records() {
    for operation in ["includedeb", "export", "check", "checkpool"] {
        let mut case = Case::new();
        case.package("a_1_all.deb", "a", "1", "all");
        case.tools.failure = Some(operation);
        assert_eq!(case.failure(), "synthetic reprepro failure");
        assert!(case
            .operations()
            .last()
            .unwrap()
            .contains(&operation.to_owned()));
        case.assert_open();
    }
}

#[test]
fn changed_and_linked_inputs_stop_before_any_package_is_read() {
    for linked in [false, true] {
        let mut case = Case::new();
        case.package("a_1_all.deb", "a", "1", "all");
        let path = case.layout.input.join("a_1_all.deb");
        if linked {
            let target = case.layout.input.join("target");
            fs::rename(&path, &target).unwrap();
            symlink(&target, &path).unwrap();
        } else {
            fs::write(&path, "changed").unwrap();
        }
        assert_eq!(case.failure(), "Captured repository input changed");
        let calls = case.tools.calls.borrow();
        assert!(calls.iter().all(|call| call[0] == "dpkg"));
        assert!(!case.layout.repository().exists());
    }
}

#[test]
fn packages_need_a_selected_architecture_and_one_version() {
    let duplicate = "A repository snapshot selects one binary per package/architecture";
    let versions = "Coexisting architectures must select the same package version";
    for (foreign, second, expected) in [
        (json!([]), ("b", "1", "i386"), control::UNEXPECTED),
        (json!(["i386"]), ("b", "1", "arm64"), control::UNEXPECTED),
        (json!(["i386"]), ("a", "1", "amd64"), duplicate),
        (json!(["i386"]), ("a", "2", "amd64"), duplicate),
        (json!(["i386"]), ("a", "2", "i386"), versions),
    ] {
        let mut case = Case::new();
        case.recipe["foreign_architectures"] = foreign;
        case.package("first.deb", "a", "1", "amd64");
        case.package("second.deb", second.0, second.1, second.2);
        assert_eq!(case.failure(), expected, "{second:?}");
        assert!(case.operations().is_empty());
    }
}

#[test]
fn only_the_debian_13_amd64_sdk_is_supported() {
    let mut case = Case::new();
    case.tools.architecture = "arm64";
    assert_eq!(
        case.failure(),
        "Repository generation requires an amd64 SDK"
    );
    let case = Case::new();
    fs::write(&case.layout.os_release, "ID=ubuntu\nVERSION_ID=\"26.04\"\n").unwrap();
    assert_eq!(
        case.failure(),
        "Repository generation requires a native Debian 13 SDK"
    );
}

#[test]
fn release_fields_can_be_quoted_and_must_all_match() {
    assert!(is_supported(RELEASE));
    assert!(is_supported(
        "# comment\nID='debian'\nVERSION_ID=13\nVERSION_CODENAME=\"trixie\"\n"
    ));
    for other in [
        "",
        "ID=debian\nVERSION_ID=13\n",
        "ID=debian\nVERSION_ID=\"13\nVERSION_CODENAME=trixie\n",
        "ID=debian\nVERSION_ID=13\nVERSION_CODENAME=trixie\nID=other\n",
        "ID_LIKE=debian\nVERSION_ID=13\nVERSION_CODENAME=trixie\n",
    ] {
        assert!(!is_supported(other), "{other:?}");
    }
}

#[test]
fn an_existing_repository_is_not_reused() {
    let mut case = Case::new();
    case.package("a_1_all.deb", "a", "1", "all");
    fs::create_dir(case.layout.repository()).unwrap();
    assert!(case.failure().starts_with("Cannot create the repository"));
    assert!(case.operations().is_empty());
}

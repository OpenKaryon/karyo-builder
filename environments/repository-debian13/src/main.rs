// SPDX-License-Identifier: GPL-3.0-or-later
//! Creates unsigned APT indexes with native reprepro in the repository SDK.
//!
//! ```text
//! karyo-apt-index
//! ```
//!
//! It takes no arguments. `/input` has the files that Builder captured together with
//! `repository-recipe.json`. The results are `/output/repository` and, after all checks
//! have passed, the records `/output/environment.json` and `/output/binary-inputs.json`.
//! Input packages are read by the packaging tools, but never installed or executed.
mod control;
mod error;
mod files;
mod recipe;
#[cfg(test)]
mod scratch;
mod tools;

use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::ffi::OsStr;
use std::fs::{self, File};
use std::io;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use serde::Serialize;

use control::Identity;
use error::Error;
use recipe::{Input, Recipe};
use tools::{Native, Tools};

/// The fields of os-release that identify the only supported SDK.
const DISTRIBUTION: Distribution = Distribution {
    id: "debian",
    version_id: "13",
    version_codename: "trixie",
};

/// The paths of the container, which tests replace.
struct Layout {
    input: PathBuf,
    output: PathBuf,
    /// The home directory that Builder selects for the tools.
    home: PathBuf,
    /// The private configuration and database of reprepro.
    work: PathBuf,
    os_release: PathBuf,
}

impl Layout {
    fn container() -> Self {
        Self {
            input: "/input".into(),
            output: "/output".into(),
            home: "/tmp/home".into(),
            work: "/tmp/repository-work".into(),
            os_release: "/etc/os-release".into(),
        }
    }

    fn repository(&self) -> PathBuf {
        self.output.join("repository")
    }
}

#[derive(Serialize)]
struct Distribution {
    #[serde(rename = "ID")]
    id: &'static str,
    #[serde(rename = "VERSION_ID")]
    version_id: &'static str,
    #[serde(rename = "VERSION_CODENAME")]
    version_codename: &'static str,
}

/// The contents of `environment.json`.
#[derive(Serialize)]
struct Environment {
    distribution: Distribution,
    reprepro: String,
    packages: Vec<String>,
    /// The checksum of this program.
    runner_sha256: String,
}

/// One entry of `binary-inputs.json`.
#[derive(Serialize)]
struct Binary<'a> {
    #[serde(flatten)]
    input: &'a Input,
    package: String,
    version: String,
    architecture: String,
}

fn main() -> ExitCode {
    if env::args_os().len() > 1 {
        eprintln!("Usage: karyo-apt-index (without arguments)");
        return ExitCode::from(2);
    }
    match run(&Layout::container(), &Native) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}

/// Generates the repository and opens its directories, also those of a failure.
fn run(layout: &Layout, tools: &dyn Tools) -> Result<(), Error> {
    let result = generate(layout, tools);
    let opened = files::open_directories(&layout.repository())
        .map_err(Error::io("open the repository directories"));
    if let (Err(_), Err(error)) = (&result, &opened) {
        eprintln!("{error}");
    }
    result.and(opened)
}

fn generate(layout: &Layout, tools: &dyn Tools) -> Result<(), Error> {
    let recipe = Recipe::parse(&files::read(&layout.input.join(recipe::FILE))?)?;
    let release = fs::read(&layout.os_release).map_err(Error::io("read the SDK release"))?;
    if !std::str::from_utf8(&release).is_ok_and(is_supported) {
        return Err(Error::new(
            "Repository generation requires a native Debian 13 SDK",
        ));
    }
    let architecture = tools.run("dpkg", &["--print-architecture".as_ref()])?;
    if architecture.trim() != "amd64" {
        return Err(Error::new("Repository generation requires an amd64 SDK"));
    }
    create_home(&layout.home).map_err(Error::io("create the home directory"))?;
    for input in &recipe.inputs {
        files::verify(&layout.input.join(&input.file), input)?;
    }
    let binaries = binaries(layout, tools, &recipe)?;

    configure(&layout.work, &recipe).map_err(Error::io("configure reprepro"))?;
    fs::create_dir(layout.repository()).map_err(Error::io("create the repository"))?;
    let codename: &OsStr = recipe.codename.as_ref();
    for input in &recipe.inputs {
        let operation = if input.is_binary() {
            "includedeb"
        } else if input.is_source() {
            "includedsc"
        } else {
            continue;
        };
        let path = layout.input.join(&input.file);
        let arguments: [&OsStr; 4] = [
            "--export=never".as_ref(),
            operation.as_ref(),
            codename,
            path.as_os_str(),
        ];
        reprepro(layout, tools, &arguments)?;
    }
    reprepro(layout, tools, &["export".as_ref(), codename])?;
    reprepro(layout, tools, &["check".as_ref(), codename])?;
    reprepro(layout, tools, &["checkpool".as_ref()])?;

    let environment = environment(tools)?;
    files::write_record(&layout.output.join("environment.json"), &environment)
        .map_err(Error::io("record the environment"))?;
    files::write_record(&layout.output.join("binary-inputs.json"), &binaries)
        .map_err(Error::io("record the binary inputs"))
}

/// Compares the text of os-release with `DISTRIBUTION`. A later line replaces an earlier
/// one, as in a shell.
fn is_supported(release: &str) -> bool {
    let fields: BTreeMap<&str, &str> = release
        .lines()
        .filter_map(|line| line.trim_ascii_end().split_once('='))
        .map(|(name, value)| (name, unquoted(value)))
        .collect();
    [
        ("ID", DISTRIBUTION.id),
        ("VERSION_ID", DISTRIBUTION.version_id),
        ("VERSION_CODENAME", DISTRIBUTION.version_codename),
    ]
    .iter()
    .all(|(name, expected)| fields.get(name) == Some(expected))
}

fn unquoted(value: &str) -> &str {
    ['"', '\'']
        .into_iter()
        .find_map(|quote| value.strip_prefix(quote)?.strip_suffix(quote))
        .unwrap_or(value)
}

fn create_home(path: &Path) -> io::Result<()> {
    match fs::create_dir(path) {
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists && path.is_dir() => Ok(()),
        result => result,
    }
}

/// Reads the identities of all binary packages and checks that they can coexist.
fn binaries<'a>(
    layout: &Layout,
    tools: &dyn Tools,
    recipe: &'a Recipe,
) -> Result<Vec<Binary<'a>>, Error> {
    let targets = recipe.targets();
    let mut identities = BTreeSet::new();
    let mut versions = BTreeMap::new();
    let mut binaries = Vec::new();
    for input in recipe.inputs.iter().filter(|input| input.is_binary()) {
        let path = layout.input.join(&input.file);
        let text = tools.run("dpkg-deb", &["--field".as_ref(), path.as_os_str()])?;
        let Identity {
            package,
            version,
            architecture,
        } = Identity::parse(&text)?;
        if architecture != "all" && !targets.contains(&architecture.as_str()) {
            return Err(Error::new(control::UNEXPECTED));
        }
        if !identities.insert((package.clone(), architecture.clone())) {
            return Err(Error::new(
                "A repository snapshot selects one binary per package/architecture",
            ));
        }
        let selected = versions
            .entry(package.clone())
            .or_insert_with(|| version.clone());
        if *selected != version {
            return Err(Error::new(
                "Coexisting architectures must select the same package version",
            ));
        }
        binaries.push(Binary {
            input,
            package,
            version,
            architecture,
        });
    }
    Ok(binaries)
}

/// Creates the private directory of reprepro, which must not exist yet.
fn configure(work: &Path, recipe: &Recipe) -> io::Result<()> {
    let folder = work.join("conf");
    fs::create_dir(work)?;
    fs::create_dir(&folder)?;
    let mut file = File::create_new(folder.join("distributions"))?;
    io::Write::write_all(&mut file, recipe.distributions().as_bytes())
}

fn reprepro(layout: &Layout, tools: &dyn Tools, arguments: &[&OsStr]) -> Result<String, Error> {
    let repository = layout.repository();
    let shared: [&OsStr; 4] = [
        "--basedir".as_ref(),
        layout.work.as_os_str(),
        "--outdir".as_ref(),
        repository.as_os_str(),
    ];
    tools.run("reprepro", &[&shared[..], arguments].concat())
}

fn environment(tools: &dyn Tools) -> Result<Environment, Error> {
    let reprepro = tools.run("reprepro", &["--version".as_ref()])?;
    let format = "-f=${binary:Package}=${Version}\n";
    let installed = tools.run("dpkg-query", &["-W".as_ref(), format.as_ref()])?;
    let mut packages: Vec<String> = installed.lines().map(str::to_owned).collect();
    packages.sort_unstable();
    // This link leads to the running file, even if another one has its name now.
    let (runner_sha256, _) = File::open("/proc/self/exe")
        .and_then(files::digest)
        .map_err(Error::io("identify the running program"))?;
    Ok(Environment {
        distribution: DISTRIBUTION,
        reprepro: reprepro.trim().to_owned(),
        packages,
        runner_sha256,
    })
}

#[cfg(test)]
mod tests;

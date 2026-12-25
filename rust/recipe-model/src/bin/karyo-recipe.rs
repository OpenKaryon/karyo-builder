// SPDX-License-Identifier: GPL-3.0-or-later
//! Private helper of `karyo-builder` for distribution recipes. It needs Unix.
//!
//! ```text
//! karyo-recipe validate PATH
//! karyo-recipe plan PATH [OUTPUT_PATH]
//! karyo-recipe capture PATH
//! karyo-recipe check-secrets PATH
//! karyo-recipe export-secrets PATH
//! karyo-recipe inputs OPERATION...
//! karyo-recipe compile-tree STAGE
//! karyo-recipe export-tree PATH SECRETS_PATH STAGE
//! karyo-recipe publish-tree STAGE DESTINATION
//! karyo-recipe temporary OPERATION...
//! karyo-recipe build-flow WORKSPACE OUTPUT WORK_ROOT GNUPG_HOME
//! karyo-recipe record-repository STAGE
//! karyo-recipe sign-apt ...
//! ```
//!
//! All arguments are positional, so a path may begin with a dash. `validate` and
//! `plan` print a line with counts. `plan` can also create a private file with the
//! redacted recipe.
//!
//! `capture` writes confidential data: the length of the file as four bytes in
//! big-endian order, its exact bytes, and the normalized recipe as JSON until the end
//! of the stream. Standard output must be an anonymous Unix socket pair, which a
//! shell does not provide. The reader must discard the data unless the status is 0.
//!
//! The remaining operations need the same kind of socket pair. `check-secrets` and
//! `export-secrets` take the path of a protected YAML file and receive the selected
//! fields through the socket, so that no argument names them. The modules `secrets` and
//! `inputs` describe their data.
//!
//! `compile-tree` and `export-tree` fill a private directory that Builder has created,
//! and `publish-tree` gives such a directory its final name. The modules `plans` and
//! `publish` describe them.
//!
//! `temporary` creates temporary directories, and `build-flow` decides about the order and
//! the results of the stages of one distribution build. The modules `temporary` and `build`
//! describe their protocols.
//!
//! `record-repository` checks and describes a generated unsigned APT repository, and
//! `sign-apt` controls the signing of one. See the modules `repository` and `sign`.
//!
//! Every failure has the status 1 and one line of fixed text on standard error. It
//! contains no path and no value of the recipe or the secrets.
use std::env;
use std::ffi::{OsStr, OsString};
use std::fs::OpenOptions;
use std::io::{self, Write};
use std::os::fd::AsFd;
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::net::{SocketAddr, UnixStream};
use std::panic;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use karyo_distribution_recipe as yaml;
use karyo_recipe_model::{
    render_normalized, render_plan, render_summary, validate_document, PartialDistribution,
};

// The default place is src/bin, where Cargo takes every file for another program.
#[path = "karyo-recipe/build.rs"]
mod build;
#[path = "karyo-recipe/inputs.rs"]
mod inputs;
#[path = "karyo-recipe/plans.rs"]
mod plans;
#[path = "karyo-recipe/publish.rs"]
mod publish;
#[path = "karyo-recipe/repository.rs"]
mod repository;
#[path = "karyo-recipe/secrets.rs"]
mod secrets;
#[path = "karyo-recipe/sign.rs"]
mod sign;
#[path = "karyo-recipe/temporary.rs"]
mod temporary;

const UNAVAILABLE: &str =
    "distribution input or output is unavailable; check the selected local files";
const ARGUMENTS: &str = "the internal recipe helper received unsupported arguments";
const CAPTURE: &str = "recipe capture is available only to Builder itself";
const DEFECT: &str = "the internal recipe helper failed";

/// A complete diagnostic, which never contains input.
struct Failure(String);

impl Failure {
    fn new(message: &str) -> Self {
        Self(message.to_owned())
    }
}

impl From<io::Error> for Failure {
    fn from(_: io::Error) -> Self {
        Self::new(UNAVAILABLE)
    }
}

impl From<yaml::Error> for Failure {
    fn from(error: yaml::Error) -> Self {
        match error {
            yaml::Error::Read(_) => Self::new(UNAVAILABLE),
            error => Self(error.to_string()),
        }
    }
}

impl From<karyo_recipe_model::Error> for Failure {
    fn from(error: karyo_recipe_model::Error) -> Self {
        Self(error.to_string())
    }
}

fn main() -> ExitCode {
    // The default hook prints the message of a panic, even if the parser catches it.
    panic::set_hook(Box::new(|_| {}));
    let arguments: Vec<OsString> = env::args_os().skip(1).collect();
    let result = panic::catch_unwind(|| run(&arguments));
    match result.unwrap_or_else(|_| Err(Failure::new(DEFECT))) {
        Ok(()) => ExitCode::SUCCESS,
        Err(Failure(message)) => {
            // Without standard error, the status still reports the failure.
            let _ = io::stderr().write_all(format!("karyo-builder: {message}\n").as_bytes());
            ExitCode::FAILURE
        }
    }
}

fn run(arguments: &[OsString]) -> Result<(), Failure> {
    match arguments {
        [operation, path] if operation == "validate" || operation == "plan" => inspect(path, None),
        [operation, path, output] if operation == "plan" => inspect(path, Some(output)),
        [operation, path] if operation == "capture" => capture(path),
        [operation, path] if operation == "check-secrets" => {
            secrets::run(secrets::Operation::Check, path, anonymous_socket()?)
        }
        [operation, path] if operation == "export-secrets" => {
            secrets::run(secrets::Operation::Export, path, anonymous_socket()?)
        }
        [operation, rest @ ..] if operation == "inputs" => inputs::run(rest, anonymous_socket()?),
        [operation, rest @ ..] if operation == "compile-tree" => {
            plans::run(rest, anonymous_socket()?)
        }
        [operation, rest @ ..] if operation == "export-tree" || operation == "publish-tree" => {
            publish::run(operation, rest, anonymous_socket()?)
        }
        [operation, rest @ ..] if operation == "temporary" => {
            temporary::run(rest, anonymous_socket()?)
        }
        [operation, rest @ ..] if operation == "build-flow" => {
            build::run(rest, anonymous_socket()?)
        }
        [operation, rest @ ..] if operation == "record-repository" => {
            repository::run(rest, anonymous_socket()?)
        }
        [operation, rest @ ..] if operation == "sign-apt" => sign::run(rest, anonymous_socket()?),
        _ => Err(Failure::new(ARGUMENTS)),
    }
}

/// A valid recipe with the bytes that it comes from.
struct Recipe {
    raw: Vec<u8>,
    document: yaml::Value,
    checked: PartialDistribution,
}

impl Recipe {
    /// Opens the file once, so all fields describe the same bytes.
    fn read(path: &OsStr) -> Result<Self, Failure> {
        let (document, raw) = yaml::read_yaml(&lexical(path), false)?;
        let checked = validate_document(&raw)?;
        Ok(Self {
            raw,
            document,
            checked,
        })
    }
}

fn inspect(path: &OsStr, output: Option<&OsString>) -> Result<(), Failure> {
    let recipe = Recipe::read(path)?;
    if let Some(output) = output {
        let plan = render_plan(&recipe.document, &recipe.checked)?;
        create_private(&lexical(output), plan.as_bytes())?;
    }
    let mut stdout = io::stdout().lock();
    stdout.write_all(render_summary(&recipe.checked).as_bytes())?;
    stdout.flush()?;
    Ok(())
}

fn capture(path: &OsStr) -> Result<(), Failure> {
    // Refuse a wrong destination before the recipe is even opened.
    let mut stream = anonymous_socket()?;
    let recipe = Recipe::read(path)?;
    let normalized = render_normalized(&recipe.document, &recipe.checked)?;
    // The parser accepts at most one MiB.
    let length = u32::try_from(recipe.raw.len()).map_err(|_| Failure::new(DEFECT))?;
    stream.write_all(&length.to_be_bytes())?;
    stream.write_all(&recipe.raw)?;
    stream.write_all(&normalized)?;
    Ok(())
}

/// Returns standard output if it is one end of a connected socket pair.
///
/// A pipe, file or terminal is not a socket. Other Unix sockets have a name at one
/// end, and the addresses of other families are errors here.
fn anonymous_socket() -> Result<UnixStream, Failure> {
    let stream = UnixStream::from(io::stdout().as_fd().try_clone_to_owned()?);
    let unnamed =
        |address: io::Result<SocketAddr>| address.is_ok_and(|address| address.is_unnamed());
    if unnamed(stream.local_addr()) && unnamed(stream.peer_addr()) {
        Ok(stream)
    } else {
        Err(Failure::new(CAPTURE))
    }
}

/// Creates a file that only its owner can access. An existing name is an error, even
/// if it is a dangling link.
fn create_private(path: &Path, data: &[u8]) -> io::Result<()> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)?;
    let result = file.write_all(data);
    if result.is_err() {
        // Leave no partial plan. Removing the name could hit a file of someone else.
        let _ = file.set_len(0);
    }
    result
}

/// Reads a path like Python's `pathlib`: a trailing slash has no meaning, and an empty
/// path is the current directory.
fn lexical(path: &OsStr) -> PathBuf {
    if path.is_empty() {
        PathBuf::from(".")
    } else {
        Path::new(path).components().collect()
    }
}

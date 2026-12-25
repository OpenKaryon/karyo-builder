// SPDX-License-Identifier: GPL-3.0-or-later
//! Archive filter for `karyo-builder source-view`.
//!
//! It reads the compressed snapshot archive from standard input and writes the
//! uncompressed view to standard output. Neither archive is unpacked.
//! `docs/SOURCE_VIEW_STAGE.md` describes the interface and its limits.
mod archive;
mod digest;
mod error;
mod filter;
mod header;
mod interface;
mod links;
mod member;
mod pax;

use std::env;
use std::ffi::OsString;
use std::fs::{self, File};
use std::io::{self, BufWriter, Write};
use std::os::fd::AsFd;
use std::path::Path;
use std::process::ExitCode;

use error::Error;
use interface::{Report, Request};

const USAGE: &str = "Usage: karyo-source-view --request FILE --report FILE < ARCHIVE > VIEW";

fn main() -> ExitCode {
    let arguments: Vec<OsString> = env::args_os().skip(1).collect();
    match run(&arguments) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::from(error.status())
        }
    }
}

fn run(arguments: &[OsString]) -> Result<(), Error> {
    let (request, report) = match arguments {
        [first, request, second, report] if first == "--request" && second == "--report" => {
            (request, Path::new(report))
        }
        _ => return Err(Error::Interface(USAGE.to_owned())),
    };
    let request = fs::read(request).map_err(|error| Error::Io("read the filter request", error))?;
    let request = Request::parse(&request)?;
    let result = filter::filter(
        unbuffered(&io::stdin())?,
        unbuffered(&io::stdout())?,
        &request,
    )?;
    write_report(report, &result).map_err(|error| Error::Io("write the filter report", error))
}

/// Avoids the line buffering of the standard handles for binary archives.
fn unbuffered(stream: &impl AsFd) -> Result<File, Error> {
    let descriptor = stream.as_fd().try_clone_to_owned();
    descriptor
        .map(File::from)
        .map_err(|error| Error::Io("open the standard streams", error))
}

/// Creates the report last, so that its existence implies a complete view.
fn write_report(path: &Path, report: &Report) -> io::Result<()> {
    let mut file = BufWriter::new(File::create_new(path)?);
    serde_json::to_writer(&mut file, report)?;
    file.flush()
}

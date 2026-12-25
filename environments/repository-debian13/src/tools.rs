// SPDX-License-Identifier: GPL-3.0-or-later
//! Runs the native packaging tools and records their output in the build log.
use std::ffi::OsStr;
use std::io::{self, Write};
use std::process::{Command, Output};

use crate::error::Error;

pub trait Tools {
    /// Returns the standard output of a successful command.
    fn run(&self, program: &str, arguments: &[&OsStr]) -> Result<String, Error>;
}

/// The tools of the SDK image.
pub struct Native;

impl Tools for Native {
    fn run(&self, program: &str, arguments: &[&OsStr]) -> Result<String, Error> {
        let result = Command::new(program)
            .args(arguments)
            .output()
            .map_err(|error| Error::new(format!("Cannot run {program}: {error}")))?;
        record(&mut io::stdout().lock(), &result).map_err(Error::io("write the build log"))?;
        if !result.status.success() {
            return Err(Error::new(format!("{program} failed: {}", result.status)));
        }
        String::from_utf8(result.stdout)
            .map_err(|_| Error::new(format!("{program} returned text that is not UTF-8")))
    }
}

/// Writes both streams to one, so that a failure follows the output that led to it.
fn record(log: &mut impl Write, result: &Output) -> io::Result<()> {
    log.write_all(&result.stdout)?;
    log.write_all(&result.stderr)?;
    log.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shell(script: &str) -> Result<String, Error> {
        Native.run("sh", &["-c".as_ref(), script.as_ref()])
    }

    #[test]
    fn a_successful_command_returns_only_its_standard_output() {
        assert_eq!(shell("echo result; echo notice >&2").unwrap(), "result\n");
    }

    #[test]
    fn the_log_has_the_standard_output_before_the_errors() {
        let script = "echo notice >&2; echo result";
        let result = Command::new("sh").args(["-c", script]).output().unwrap();
        let mut log = Vec::new();
        record(&mut log, &result).unwrap();
        assert_eq!(log, b"result\nnotice\n");
    }

    #[test]
    fn a_failure_names_the_program_and_status_but_not_its_arguments() {
        let error = shell("exit 7 # private").unwrap_err().to_string();
        assert_eq!(error, "sh failed: exit status: 7");
    }

    #[test]
    fn missing_programs_and_other_encodings_are_failures() {
        let missing = Native.run("karyo-missing-program", &[]).unwrap_err();
        assert!(missing
            .to_string()
            .starts_with("Cannot run karyo-missing-program"));
        let encoded = shell(r"printf '\377'").unwrap_err();
        assert_eq!(encoded.to_string(), "sh returned text that is not UTF-8");
    }
}

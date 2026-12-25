// SPDX-License-Identifier: GPL-3.0-or-later
//! Lets `tests/test_rust_config_read.py` compare `read_yaml` with Python.
//!
//! The arguments are `public` or `private` and a path. Standard output receives the
//! captured bytes, or standard error the reason of the refusal. This is an example,
//! so that no installation contains it.

#[cfg(unix)]
fn main() -> std::process::ExitCode {
    use std::io::Write;
    use std::path::Path;
    use std::process::ExitCode;

    let arguments: Vec<_> = std::env::args_os().skip(1).collect();
    let [access, path] = arguments.as_slice() else {
        eprintln!("usage: read_driver public|private PATH");
        return ExitCode::from(2);
    };
    match karyo_distribution_recipe::read_yaml(Path::new(path), access == "private") {
        Ok((_, raw)) => match std::io::stdout().write_all(&raw) {
            Ok(()) => ExitCode::SUCCESS,
            Err(_) => ExitCode::from(2),
        },
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(not(unix))]
fn main() {}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Failures, separated by who has to act on them.
use std::fmt;
use std::io::{self, ErrorKind};

#[derive(Debug)]
pub enum Error {
    /// The snapshot breaks the source-view contract.
    Rejected(String),
    /// The caller does not use this version of the filter interface.
    Interface(String),
    /// The operating system refused the named action.
    Io(&'static str, io::Error),
}

impl Error {
    pub fn rejected(reason: impl Into<String>) -> Self {
        Self::Rejected(reason.into())
    }

    /// Separates a damaged archive from a failing disk.
    pub fn archive(error: io::Error) -> Self {
        match error.kind() {
            ErrorKind::UnexpectedEof => Self::rejected("The snapshot archive is truncated"),
            ErrorKind::InvalidInput | ErrorKind::InvalidData => {
                Self::Rejected(format!("The snapshot archive is damaged: {error}"))
            }
            _ => Self::Io("read the snapshot archive", error),
        }
    }

    pub fn output(error: io::Error) -> Self {
        Self::Io("write the view", error)
    }

    /// Exit statuses follow sysexits.h. The Python adapter depends on 65.
    pub fn status(&self) -> u8 {
        match self {
            Self::Interface(_) => 64,
            Self::Rejected(_) => 65,
            Self::Io(..) => 74,
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Rejected(reason) | Self::Interface(reason) => formatter.write_str(reason),
            Self::Io(action, error) => write!(formatter, "Cannot {action}: {error}"),
        }
    }
}

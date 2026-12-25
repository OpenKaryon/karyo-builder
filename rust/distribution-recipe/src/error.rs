// SPDX-License-Identifier: GPL-3.0-or-later
//! Refusals. They carry no input, so that no diagnostic can repeat a secret.
use std::fmt;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Error {
    /// More than `MAX_BYTES` bytes, or a NUL byte.
    Input,
    /// Invalid UTF-8, YAML or surrogate escapes.
    Invalid,
    /// More than `MAX_TOKENS` tokens.
    Tokens,
    /// An alias, an anchor or an explicit tag.
    Unsupported,
    /// More than `MAX_DEPTH` nested collections.
    Depth,
    /// A scalar of more than `MAX_SCALAR` characters.
    Scalar,
    /// An integer of more than `MAX_INTEGER_DIGITS` digits.
    Integer,
    /// A mapping key that is not a string.
    Key,
    DuplicateKey,
    /// An infinite float or NaN.
    NotFinite,
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::Input => "YAML input exceeds its byte or encoding limits",
            Self::Invalid => "Invalid data-only UTF-8 YAML",
            Self::Tokens => "YAML input exceeds its token limit",
            Self::Unsupported => "YAML aliases, anchors and explicit tags are unsupported",
            Self::Depth => "YAML nesting exceeds its limit",
            Self::Scalar => "YAML scalar exceeds its limit",
            Self::Integer => "YAML integer exceeds its limit",
            Self::Key => "YAML mapping keys must be strings",
            Self::DuplicateKey => "Duplicate YAML mapping key",
            Self::NotFinite => "YAML values must be finite JSON-compatible data",
        })
    }
}

impl std::error::Error for Error {}

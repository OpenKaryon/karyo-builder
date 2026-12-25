// SPDX-License-Identifier: GPL-3.0-or-later
//! Bounded data-only YAML that follows `karyo_builder/configuration_yaml.py`.
//!
//! Nothing in Builder uses this crate yet. README.md describes what a switch from
//! the Python loader still needs.
mod directive;
mod error;
mod scalar;
mod skeleton;
mod source;
mod text;
mod value;
mod yaml;

pub use error::Error;
pub use value::{Integer, Mapping, Value};
pub use yaml::{load_yaml, MAX_BYTES, MAX_DEPTH, MAX_INTEGER_DIGITS, MAX_SCALAR, MAX_TOKENS};

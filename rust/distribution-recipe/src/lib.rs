// SPDX-License-Identifier: GPL-3.0-or-later
//! Bounded data-only YAML that follows `karyo_builder/configuration_yaml.py`.
//!
//! `load_yaml` works on bytes on every platform. `read_yaml` also captures the file
//! and needs Unix.
//!
//! The sibling crate `recipe-model` depends on this one. Its program `karyo-recipe`
//! reads every distribution recipe for Builder on Linux, without a fallback to Python.
//! The Python loader still reads secrets and is the reference for the comparison tests.
mod directive;
mod error;
#[cfg(unix)]
mod file;
mod scalar;
mod skeleton;
mod source;
mod text;
mod value;
mod yaml;

pub use error::Error;
#[cfg(unix)]
pub use file::read_yaml;
pub use value::{Integer, Mapping, Value};
pub use yaml::{load_yaml, MAX_BYTES, MAX_DEPTH, MAX_INTEGER_DIGITS, MAX_SCALAR, MAX_TOKENS};

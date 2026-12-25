// SPDX-License-Identifier: GPL-3.0-or-later
//! The JSON-compatible data model of a document.
use std::fmt;

/// Its `Debug` form names only the type, because values can be private.
#[derive(Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Integer(Integer),
    /// Always finite.
    Float(f64),
    String(String),
    Sequence(Vec<Value>),
    Mapping(Mapping),
}

impl fmt::Debug for Value {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::Null => "Null",
            Self::Bool(_) => "Bool",
            Self::Integer(_) => "Integer",
            Self::Float(_) => "Float",
            Self::String(_) => "String",
            Self::Sequence(_) => "Sequence",
            Self::Mapping(_) => "Mapping",
        })
    }
}

/// An integer of any size, like in Python.
#[derive(Clone, Eq, PartialEq)]
pub struct Integer(String);

impl Integer {
    /// Takes digits that already match the JSON grammar.
    pub(crate) fn new(digits: &str) -> Self {
        Self(if digits == "-0" { "0" } else { digits }.to_owned())
    }

    /// The canonical decimal form.
    pub fn as_str(&self) -> &str {
        &self.0
    }

    /// The number, if it fits.
    pub fn to_i64(&self) -> Option<i64> {
        self.0.parse().ok()
    }
}

/// Unique string keys in document order.
#[derive(Clone, Default, PartialEq)]
pub struct Mapping(Vec<(String, Value)>);

impl Mapping {
    /// Takes entries whose keys are already known to be unique.
    pub(crate) fn new(entries: Vec<(String, Value)>) -> Self {
        Self(entries)
    }

    pub fn entries(&self) -> &[(String, Value)] {
        &self.0
    }

    pub fn into_entries(self) -> Vec<(String, Value)> {
        self.0
    }

    pub fn get(&self, key: &str) -> Option<&Value> {
        self.0
            .iter()
            .find_map(|(name, value)| (name == key).then_some(value))
    }
}

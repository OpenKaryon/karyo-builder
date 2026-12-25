// SPDX-License-Identifier: GPL-3.0-or-later
//! Builds the value of a document from the parser events of its skeleton.
use std::collections::HashSet;
use std::vec::IntoIter;

use yaml_rust2::parser::{Event, Parser};
use yaml_rust2::scanner::TScalarStyle;

use crate::error::Error;
use crate::skeleton::Skeleton;
use crate::value::{Mapping, Value};

pub const MAX_BYTES: usize = 1024 * 1024;
pub const MAX_TOKENS: usize = 50_000;
pub const MAX_DEPTH: usize = 48;
/// In characters. Both halves of an escaped surrogate pair count.
pub const MAX_SCALAR: usize = 256 * 1024;
/// Python's default limit for converting text to integers.
pub const MAX_INTEGER_DIGITS: usize = 4300;

/// Reads one document of JSON-compatible data. Empty input is null.
pub fn load_yaml(raw: &[u8]) -> Result<Value, Error> {
    if raw.len() > MAX_BYTES || raw.contains(&0) {
        return Err(Error::Input);
    }
    // This crate has no intended panics. A defect in yaml-rust2 must not become
    // one for the caller either.
    std::panic::catch_unwind(|| build(Skeleton::new(raw)?)).unwrap_or(Err(Error::Invalid))
}

fn build(skeleton: Skeleton) -> Result<Value, Error> {
    let mut nodes = Nodes {
        events: read_events(&skeleton.text)?.into_iter(),
        scalars: skeleton.scalars.into_iter(),
        number: 0,
    };
    let value = if nodes.events.as_slice().is_empty() {
        Value::Null
    } else {
        nodes.build()?
    };
    // yaml-rust2 must not have left out anything.
    if nodes.events.next().is_some() || nodes.scalars.next().is_some() {
        return Err(Error::Invalid);
    }
    Ok(value)
}

/// Collects the nodes of at most one document. The token limit bounds them.
fn read_events(text: &str) -> Result<Vec<Event>, Error> {
    let mut parser = Parser::new_from_str(text);
    let mut events = Vec::new();
    let mut has_document = false;
    loop {
        // The original error can quote the input.
        let (event, _) = parser.next_token().map_err(|_| Error::Invalid)?;
        match event {
            Event::StreamEnd => return Ok(events),
            Event::DocumentStart { .. } if has_document => return Err(Error::Invalid),
            Event::DocumentStart { .. } => has_document = true,
            Event::Nothing | Event::StreamStart | Event::DocumentEnd { .. } => {}
            Event::Alias { .. } => return Err(Error::Unsupported),
            event => events.push(event),
        }
    }
}

struct Nodes {
    events: IntoIter<Event>,
    scalars: IntoIter<Value>,
    /// The number that stands for the next scalar.
    number: usize,
}

impl Nodes {
    /// Builds one node. The depth limit for tokens also bounds this recursion.
    fn build(&mut self) -> Result<Value, Error> {
        match self.events.next() {
            Some(Event::Scalar(text, TScalarStyle::DoubleQuoted, ..)) => {
                if text != self.number.to_string() {
                    return Err(Error::Invalid);
                }
                self.number += 1;
                self.scalars.next().ok_or(Error::Invalid)
            }
            // The skeleton has no plain scalars, so this is a missing node.
            Some(Event::Scalar(text, TScalarStyle::Plain, ..)) if matches!(&*text, "" | "~") => {
                Ok(Value::Null)
            }
            Some(Event::SequenceStart { .. }) => {
                let mut items = Vec::new();
                while !matches!(self.events.as_slice().first(), Some(Event::SequenceEnd)) {
                    items.push(self.build()?);
                }
                self.events.next();
                Ok(Value::Sequence(items))
            }
            Some(Event::MappingStart { .. }) => {
                let mut entries = Vec::new();
                let mut keys = HashSet::new();
                while !matches!(self.events.as_slice().first(), Some(Event::MappingEnd)) {
                    let Value::String(key) = self.build()? else {
                        return Err(Error::Key);
                    };
                    if !keys.insert(key.clone()) {
                        return Err(Error::DuplicateKey);
                    }
                    entries.push((key, self.build()?));
                }
                self.events.next();
                Ok(Value::Mapping(Mapping::new(entries)))
            }
            _ => Err(Error::Invalid),
        }
    }
}

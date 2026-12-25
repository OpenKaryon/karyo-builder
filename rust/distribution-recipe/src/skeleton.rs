// SPDX-License-Identifier: GPL-3.0-or-later
//! Reduces a document to text that yaml-rust2 and PyYAML read alike.
//!
//! yaml-rust2 differs from PyYAML in comments, line breaks, tabs, scalars and flow
//! collections. The skeleton has none of these differences: a number in double
//! quotes stands for every scalar, flow collections are JSON on one line, and there
//! are no comments, directives or document markers. Block collections keep their
//! indicators and columns, so that yaml-rust2 still determines their structure.
//!
//! The limits, and the rules for simple keys that depend on the original text,
//! apply here. Aliases, anchors and tags are refused.
use crate::directive::Directives;
use crate::error::Error;
use crate::scalar::resolve;
use crate::source::{is_blank, Source, END};
use crate::text;
use crate::value::Value;
use crate::yaml::{MAX_DEPTH, MAX_TOKENS};

/// How far PyYAML looks for the colon after a key without a question mark.
const MAX_SIMPLE_KEY: usize = 1024;

pub struct Skeleton {
    pub text: String,
    /// The value for each number in the text.
    pub scalars: Vec<Value>,
}

impl Skeleton {
    pub fn new(raw: &[u8]) -> Result<Self, Error> {
        Reader {
            source: Source::new(raw)?,
            skeleton: Self {
                text: String::new(),
                scalars: Vec::new(),
            },
            document: Document::Unstarted,
            directives: Directives::default(),
            // The start and the end of the stream.
            tokens: 2,
            blocks: Vec::new(),
            flows: Vec::new(),
            previous: Previous::Nothing,
            allows_key: true,
            key: None,
            written_line: None,
            line_start: 0,
            is_aligned: true,
        }
        .read()
    }
}

#[derive(Clone, Copy, Eq, PartialEq)]
enum Document {
    Unstarted,
    /// Directives need a start marker after them.
    Directives,
    Open,
    /// Only further end markers can follow.
    Closed,
}

/// What precedes a token in a block collection.
#[derive(Clone, Copy, Eq, PartialEq)]
enum Previous {
    Nothing,
    /// A dash, question mark or colon.
    Indicator,
    /// A scalar or collection. Another one can only follow as a key.
    Node,
}

/// Where a node starts in the document.
#[derive(Clone, Copy)]
struct Start {
    index: usize,
    line: usize,
    column: usize,
}

impl Start {
    fn new(source: &Source) -> Self {
        Self {
            index: source.index(),
            line: source.line(),
            column: source.column(),
        }
    }

    /// Whether a colon at the current position can still make this node a key.
    fn is_in_reach(self, source: &Source) -> bool {
        self.line == source.line() && source.index() - self.index <= MAX_SIMPLE_KEY
    }
}

/// A node outside flow collections that is a key if a colon follows.
struct Key {
    start: Start,
    is_scalar: bool,
    is_required: bool,
    follows_node: bool,
}

/// How much of an entry of a flow collection has been read.
#[derive(Clone, Copy)]
enum Entry {
    Empty,
    /// Only a question mark.
    ExplicitKey,
    /// A node after a question mark.
    ExplicitNode,
    /// Another node, and its place in the skeleton.
    Node {
        start: Start,
        output: usize,
        is_scalar: bool,
    },
    /// A key and a colon.
    Value,
    Pair,
}

struct Flow {
    is_mapping: bool,
    has_entries: bool,
    entry: Entry,
}

struct Reader {
    source: Source,
    skeleton: Skeleton,
    document: Document,
    directives: Directives,
    /// The number of tokens that PyYAML's scanner returns.
    tokens: usize,
    /// The columns of open block collections, in ascending order.
    blocks: Vec<usize>,
    flows: Vec<Flow>,
    previous: Previous,
    /// Whether a key or a block collection can start outside flow collections.
    allows_key: bool,
    key: Option<Key>,
    /// The line of the document that the last line of the skeleton represents.
    written_line: Option<usize>,
    /// The start of the last line in the skeleton.
    line_start: usize,
    /// Whether the columns in the last line are still those of the document.
    is_aligned: bool,
}

impl Reader {
    fn read(mut self) -> Result<Skeleton, Error> {
        loop {
            self.skip_to_token();
            if self.flows.is_empty() {
                if matches!(&self.key, Some(key) if !key.start.is_in_reach(&self.source)) {
                    self.drop_key()?;
                }
                self.close_blocks();
            }
            let character = self.source.peek(0);
            if character == END {
                return self.finish();
            }
            if self.source.column() == 0 && (character == '%' || self.source.at_marker()) {
                self.document_token(character)?;
            } else {
                self.document = match self.document {
                    Document::Unstarted | Document::Open => Document::Open,
                    Document::Directives | Document::Closed => return Err(Error::Invalid),
                };
                if self.flows.is_empty() {
                    self.block_token(character)?;
                } else {
                    self.flow_token(character)?;
                }
            }
            if self.tokens > MAX_TOKENS {
                return Err(Error::Tokens);
            }
        }
    }

    fn finish(mut self) -> Result<Skeleton, Error> {
        self.drop_key()?;
        if !self.flows.is_empty() || self.document == Document::Directives {
            return Err(Error::Invalid);
        }
        self.skeleton.text.push('\n');
        Ok(self.skeleton)
    }

    /// Passes spaces, comments and line breaks. Tabs are not among them.
    fn skip_to_token(&mut self) {
        loop {
            self.source.skip_spaces();
            if self.source.peek(0) == '#' {
                self.source.skip_line();
            }
            if self.source.take_break().is_none() {
                return;
            }
            if self.flows.is_empty() {
                self.allows_key = true;
            }
        }
    }

    fn document_token(&mut self, character: char) -> Result<(), Error> {
        self.drop_key()?;
        if !self.flows.is_empty() {
            return Err(Error::Invalid);
        }
        self.tokens += 1;
        self.allows_key = false;
        let is_before = matches!(self.document, Document::Unstarted | Document::Directives);
        // Only one document is allowed, and an end marker cannot precede it.
        if is_before != (character != '.') {
            return Err(Error::Invalid);
        }
        if character == '%' {
            self.document = Document::Directives;
            return self.directives.read(&mut self.source);
        }
        self.document = if is_before {
            Document::Open
        } else {
            Document::Closed
        };
        self.source.skip(3);
        Ok(())
    }

    fn block_token(&mut self, character: char) -> Result<(), Error> {
        let is_indicator = is_blank(self.source.peek(1));
        match character {
            '-' | '?' if is_indicator => self.block_indicator(character),
            ':' if is_indicator => self.block_value(),
            '[' | '{' => self.open_flow(character),
            '|' | '>' => self.block_scalar(),
            _ => self.scalar(character),
        }
    }

    /// Reads the dash of a sequence or the question mark of a mapping.
    fn block_indicator(&mut self, character: char) -> Result<(), Error> {
        if !self.allows_key {
            return Err(Error::Invalid);
        }
        self.drop_key()?;
        self.open_block(self.source.column(), self.previous == Previous::Node)?;
        self.write_indicator(character);
        Ok(())
    }

    fn block_value(&mut self) -> Result<(), Error> {
        let Some(key) = self.key.take() else {
            // The key follows a question mark, or is missing.
            return self.block_indicator(':');
        };
        if !key.is_scalar {
            return Err(Error::Key);
        }
        self.open_block(key.start.column, key.follows_node)?;
        // The key and the colon.
        self.tokens += 2;
        self.skeleton.text.push(':');
        self.source.skip(1);
        self.previous = Previous::Indicator;
        self.allows_key = false;
        Ok(())
    }

    fn write_indicator(&mut self, character: char) {
        self.align();
        self.skeleton.text.push(character);
        self.source.skip(1);
        self.tokens += 1;
        self.previous = Previous::Indicator;
        self.allows_key = true;
    }

    /// Starts a block collection, unless one is open in this column.
    fn open_block(&mut self, column: usize, follows_node: bool) -> Result<(), Error> {
        if self.blocks.last().is_some_and(|open| *open >= column) {
            return Ok(());
        }
        if follows_node {
            return Err(Error::Invalid);
        }
        self.blocks.push(column);
        // The start and the end.
        self.tokens += 2;
        self.check_depth()
    }

    /// Ends the block collections that the current column is not part of.
    fn close_blocks(&mut self) {
        let column = self.source.column();
        while self.blocks.last().is_some_and(|open| *open > column) {
            self.blocks.pop();
            self.previous = Previous::Node;
        }
    }

    fn check_depth(&self) -> Result<(), Error> {
        if self.blocks.len() + self.flows.len() > MAX_DEPTH {
            return Err(Error::Depth);
        }
        Ok(())
    }

    /// Gives up a possible key, because no colon follows it.
    fn drop_key(&mut self) -> Result<(), Error> {
        match self.key.take() {
            Some(key) if key.is_required => Err(Error::Invalid),
            _ => Ok(()),
        }
    }

    /// Prepares the skeleton for a token at the current position of a block.
    fn align(&mut self) {
        let line = Some(self.source.line());
        let text = &mut self.skeleton.text;
        if self.written_line != line {
            self.written_line = line;
            if !text.is_empty() {
                text.push('\n');
            }
            self.line_start = text.len();
            self.is_aligned = true;
        }
        let missing = if self.is_aligned {
            let width = text.len() - self.line_start;
            self.source.column().saturating_sub(width)
        } else {
            // No block collection can start after a scalar in the same line.
            1
        };
        text.extend(std::iter::repeat_n(' ', missing));
    }

    /// Prepares the skeleton for a scalar or flow collection.
    fn start_node(&mut self, is_scalar: bool) -> Result<(), Error> {
        self.tokens += 1;
        if !self.flows.is_empty() {
            return self.start_flow_node(is_scalar);
        }
        let start = Start::new(&self.source);
        let follows_node = self.previous == Previous::Node;
        if self.allows_key {
            self.drop_key()?;
            self.key = Some(Key {
                start,
                is_scalar,
                is_required: follows_node || self.blocks.last() == Some(&start.column),
                follows_node,
            });
        } else if follows_node {
            return Err(Error::Invalid);
        }
        self.align();
        self.is_aligned = false;
        self.previous = Previous::Node;
        Ok(())
    }

    /// Reads a quoted or plain scalar.
    fn scalar(&mut self, character: char) -> Result<(), Error> {
        match character {
            '*' | '&' | '!' => return Err(Error::Unsupported),
            '\t' | ',' | '[' | ']' | '{' | '}' | '|' | '>' | '%' | '@' | '`' => {
                return Err(Error::Invalid)
            }
            _ => {}
        }
        self.start_node(true)?;
        let value = if matches!(character, '\'' | '"') {
            self.allows_key = false;
            Value::String(text::quoted(&mut self.source)?)
        } else {
            let min_column = self.min_column();
            let plain = text::plain(&mut self.source, min_column, !self.flows.is_empty())?;
            self.allows_key = plain.ends_line;
            resolve(plain.text)?
        };
        self.write_scalar(value);
        Ok(())
    }

    fn block_scalar(&mut self) -> Result<(), Error> {
        self.drop_key()?;
        match self.previous {
            Previous::Node => return Err(Error::Invalid),
            // PyYAML does not need any indentation between the indicator and the
            // header, but yaml-rust2 would need it before the number.
            Previous::Indicator => self.skeleton.text.push(' '),
            Previous::Nothing => self.align(),
        }
        self.tokens += 1;
        self.is_aligned = false;
        self.previous = Previous::Node;
        self.allows_key = true;
        let min_column = self.min_column().max(1);
        let value = text::block(&mut self.source, min_column)?;
        self.write_scalar(Value::String(value));
        Ok(())
    }

    /// The first column for the content of the innermost block collection.
    fn min_column(&self) -> usize {
        self.blocks.last().map_or(0, |column| column + 1)
    }

    fn write_scalar(&mut self, value: Value) {
        let number = self.skeleton.scalars.len();
        self.skeleton.text.push_str(&format!("\"{number}\""));
        self.skeleton.scalars.push(value);
    }

    fn flow_token(&mut self, character: char) -> Result<(), Error> {
        match character {
            '[' | '{' => self.open_flow(character),
            ']' | '}' => self.close_flow(character),
            ',' => self.flow_comma(),
            '?' => self.flow_key(),
            ':' => self.flow_value(),
            '-' if is_blank(self.source.peek(1)) => Err(Error::Invalid),
            _ => self.scalar(character),
        }
    }

    fn open_flow(&mut self, bracket: char) -> Result<(), Error> {
        self.start_node(false)?;
        self.skeleton.text.push(bracket);
        self.source.skip(1);
        self.flows.push(Flow {
            is_mapping: bracket == '{',
            has_entries: false,
            entry: Entry::Empty,
        });
        self.check_depth()
    }

    fn close_flow(&mut self, bracket: char) -> Result<(), Error> {
        self.finish_entry()?;
        if !matches!(self.flows.pop(), Some(flow) if flow.is_mapping == (bracket == '}')) {
            return Err(Error::Invalid);
        }
        self.skeleton.text.push(bracket);
        self.source.skip(1);
        self.tokens += 1;
        self.allows_key = false;
        Ok(())
    }

    fn flow_comma(&mut self) -> Result<(), Error> {
        self.finish_entry()?;
        let flow = self.flows.last_mut().ok_or(Error::Invalid)?;
        if matches!(flow.entry, Entry::Empty) {
            return Err(Error::Invalid);
        }
        // The skeleton gets its comma with the next entry, if there is one.
        flow.entry = Entry::Empty;
        self.source.skip(1);
        self.tokens += 1;
        Ok(())
    }

    fn flow_key(&mut self) -> Result<(), Error> {
        let flow = self.flows.last_mut().ok_or(Error::Invalid)?;
        if !matches!(flow.entry, Entry::Empty) {
            return Err(Error::Invalid);
        }
        flow.entry = Entry::ExplicitKey;
        self.source.skip(1);
        self.tokens += 1;
        Ok(())
    }

    fn flow_value(&mut self) -> Result<(), Error> {
        let flow = self.flows.last_mut().ok_or(Error::Invalid)?;
        match flow.entry {
            Entry::ExplicitNode => {}
            Entry::Node {
                start,
                output,
                is_scalar,
            } if start.is_in_reach(&self.source) => {
                if !is_scalar {
                    return Err(Error::Key);
                }
                if !flow.is_mapping {
                    // Only the number of the key follows this place.
                    self.skeleton.text.insert(output, '{');
                }
                // The key, which no question mark has counted.
                self.tokens += 1;
            }
            _ => return Err(Error::Invalid),
        }
        flow.entry = Entry::Value;
        self.skeleton.text.push_str(": ");
        self.source.skip(1);
        self.tokens += 1;
        Ok(())
    }

    fn start_flow_node(&mut self, is_scalar: bool) -> Result<(), Error> {
        let flow = self.flows.last_mut().ok_or(Error::Invalid)?;
        let text = &mut self.skeleton.text;
        let is_first = matches!(flow.entry, Entry::Empty | Entry::ExplicitKey);
        if is_first && std::mem::replace(&mut flow.has_entries, true) {
            text.push_str(", ");
        }
        flow.entry = match flow.entry {
            Entry::Empty if flow.is_mapping && !is_scalar => return Err(Error::Key),
            Entry::Empty => Entry::Node {
                start: Start::new(&self.source),
                output: text.len(),
                is_scalar,
            },
            Entry::ExplicitKey if !is_scalar => return Err(Error::Key),
            Entry::ExplicitKey => {
                if !flow.is_mapping {
                    text.push('{');
                }
                Entry::ExplicitNode
            }
            Entry::Value => Entry::Pair,
            Entry::ExplicitNode | Entry::Node { .. } | Entry::Pair => return Err(Error::Invalid),
        };
        Ok(())
    }

    /// Completes the JSON of an entry before a comma or closing bracket.
    fn finish_entry(&mut self) -> Result<(), Error> {
        let flow = self.flows.last().ok_or(Error::Invalid)?;
        let is_mapping = flow.is_mapping;
        match flow.entry {
            Entry::Empty => return Ok(()),
            Entry::Node { .. } if !is_mapping => return Ok(()),
            // A null key.
            Entry::ExplicitKey => return Err(Error::Key),
            Entry::Node { .. } | Entry::ExplicitNode => {
                self.skeleton.text.push_str(": ");
                self.write_scalar(Value::Null);
            }
            Entry::Value => self.write_scalar(Value::Null),
            Entry::Pair => {}
        }
        if !is_mapping {
            self.skeleton.text.push('}');
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flow_collections_become_json() {
        for (document, expected) in [
            ("[a, b,]", r#"["0", "1"]"#),
            ("{a: 1, b, c: ,}", r#"{"0": "1", "2": "3", "4": "5"}"#),
            ("[a: [b: 1], c]", r#"[{"0": [{"1": "2"}]}, "3"]"#),
            ("[? a : b, ?c]", r#"[{"0": "1"}, {"2": "3"}]"#),
            ("{? a\n: b}", r#"{"0": "1"}"#),
            ("[ #x\n'a\n\nb'\n]", r#"["0"]"#),
        ] {
            let skeleton = Skeleton::new(document.as_bytes()).unwrap();
            assert_eq!(skeleton.text.trim_end(), expected);
        }
    }

    #[test]
    fn block_collections_keep_their_columns() {
        for (document, expected) in [
            (
                "a: # x\n\n  -   b: 1\n      c: 2",
                "\"0\":\n  -   \"1\": \"2\"\n      \"3\": \"4\"",
            ),
            (
                "? a b\n:   - c\n    - d",
                "? \"0\"\n:   - \"1\"\n    - \"2\"",
            ),
            ("a:\n|\n x\nb: 'y\nz'", "\"0\": \"1\"\n\"2\": \"3\""),
            ("%FOO\n---\n- a\n...\n", "- \"0\""),
        ] {
            let skeleton = Skeleton::new(document.as_bytes()).unwrap();
            assert_eq!(skeleton.text.trim_end(), expected);
        }
    }
}

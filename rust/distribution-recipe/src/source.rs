// SPDX-License-Identifier: GPL-3.0-or-later
//! The characters of a document and the position of the next one.
use crate::error::Error;

/// Stands for the end of the text. It is never part of the text itself.
pub const END: char = '\0';

pub struct Source {
    chars: Vec<char>,
    index: usize,
    line: usize,
    line_start: usize,
}

impl Source {
    pub fn new(raw: &[u8]) -> Result<Self, Error> {
        let text = std::str::from_utf8(raw).map_err(|_| Error::Invalid)?;
        // Python's utf-8-sig codec removes one byte order mark, PyYAML another.
        let text = text.strip_prefix('\u{FEFF}').unwrap_or(text);
        let text = text.strip_prefix('\u{FEFF}').unwrap_or(text);
        if !text.chars().all(is_printable) {
            return Err(Error::Invalid);
        }
        Ok(Self {
            chars: text.chars().collect(),
            index: 0,
            line: 0,
            line_start: 0,
        })
    }

    pub fn index(&self) -> usize {
        self.index
    }

    pub fn line(&self) -> usize {
        self.line
    }

    pub fn column(&self) -> usize {
        self.index - self.line_start
    }

    /// Looks ahead without a change of the position.
    pub fn peek(&self, offset: usize) -> char {
        self.chars.get(self.index + offset).copied().unwrap_or(END)
    }

    /// Passes characters that are neither line breaks nor the end.
    pub fn skip(&mut self, count: usize) {
        self.index += count;
    }

    /// Returns a character that is neither a line break nor the end.
    pub fn take(&mut self) -> char {
        let character = self.peek(0);
        self.skip(1);
        character
    }

    pub fn skip_spaces(&mut self) -> usize {
        let start = self.index;
        while self.peek(0) == ' ' {
            self.skip(1);
        }
        self.index - start
    }

    /// Passes the rest of the line, but not its line break.
    pub fn skip_line(&mut self) {
        while !is_end(self.peek(0)) {
            self.skip(1);
        }
    }

    /// Returns a line break. All of them are line feeds in values, except for the
    /// line and paragraph separators.
    pub fn take_break(&mut self) -> Option<char> {
        let (length, character) = match (self.peek(0), self.peek(1)) {
            ('\r', '\n') => (2, '\n'),
            ('\r' | '\n' | '\u{85}', _) => (1, '\n'),
            (separator @ ('\u{2028}' | '\u{2029}'), _) => (1, separator),
            _ => return None,
        };
        self.index += length;
        self.line += 1;
        self.line_start = self.index;
        Some(character)
    }

    /// Passes a line that can only contain a comment from here.
    pub fn finish_line(&mut self) -> Result<(), Error> {
        self.skip_spaces();
        if self.peek(0) == '#' {
            self.skip_line();
        }
        if !is_end(self.peek(0)) {
            return Err(Error::Invalid);
        }
        self.take_break();
        Ok(())
    }

    /// Whether a line starts here with a document marker.
    pub fn at_marker(&self) -> bool {
        self.column() == 0
            && matches!(
                (self.peek(0), self.peek(1), self.peek(2)),
                ('-', '-', '-') | ('.', '.', '.')
            )
            && is_blank(self.peek(3))
    }
}

pub fn is_break(character: char) -> bool {
    matches!(character, '\n' | '\r' | '\u{85}' | '\u{2028}' | '\u{2029}')
}

/// Whether a line ends before this character.
pub fn is_end(character: char) -> bool {
    character == END || is_break(character)
}

/// Whether this character separates an indicator from what follows.
pub fn is_blank(character: char) -> bool {
    matches!(character, ' ' | '\t') || is_end(character)
}

/// The characters that PyYAML's reader accepts.
fn is_printable(character: char) -> bool {
    matches!(character,
        '\t' | '\n' | '\r' | ' '..='~' | '\u{85}' | '\u{A0}'..='\u{D7FF}'
        | '\u{E000}'..='\u{FFFD}' | '\u{10000}'..='\u{10FFFF}')
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_line_break_starts_a_line() {
        let mut source = Source::new("\r\n\r\n\n\r\u{85}\u{2028}\u{2029}x".as_bytes()).unwrap();
        let breaks: String = std::iter::from_fn(|| source.take_break()).collect();
        assert_eq!(breaks, "\n\n\n\n\n\u{2028}\u{2029}");
        assert_eq!((source.line(), source.column()), (7, 0));
        assert_eq!((source.take(), source.column()), ('x', 1));
        assert_eq!(source.peek(0), END);
    }

    #[test]
    fn two_byte_order_marks_are_ignored() {
        let source = Source::new("\u{FEFF}\u{FEFF}\u{FEFF}a".as_bytes()).unwrap();
        assert_eq!((source.peek(0), source.peek(1)), ('\u{FEFF}', 'a'));
    }

    #[test]
    fn markers_need_the_first_column_and_a_separator() {
        for (text, expected) in [
            ("---", true),
            ("...\t", true),
            ("---\u{2028}", true),
            ("---a", false),
            ("--", false),
        ] {
            assert_eq!(Source::new(text.as_bytes()).unwrap().at_marker(), expected);
        }
        let mut source = Source::new(b" ---").unwrap();
        source.skip_spaces();
        assert!(!source.at_marker());
    }
}

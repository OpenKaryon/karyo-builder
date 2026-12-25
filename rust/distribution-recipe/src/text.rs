// SPDX-License-Identifier: GPL-3.0-or-later
//! The text of single scalars, with the line folding and escapes of PyYAML.
use crate::error::Error;
use crate::source::{is_blank, is_end, Source, END};
use crate::yaml::MAX_SCALAR;

/// Collects a value in UTF-16, because escapes can contain halves of characters.
#[derive(Default)]
struct Text {
    units: Vec<u16>,
    /// Both halves of an escaped surrogate pair count, unlike a literal character.
    length: usize,
}

impl Text {
    fn push(&mut self, character: char) {
        self.units
            .extend_from_slice(character.encode_utf16(&mut [0; 2]));
        self.length += 1;
    }

    fn extend(&mut self, characters: impl IntoIterator<Item = char>) {
        for character in characters {
            self.push(character);
        }
    }

    /// Adds an escaped code point, which can be a surrogate.
    fn push_code(&mut self, code: u32) -> Result<(), Error> {
        if let Some(character) = char::from_u32(code) {
            self.push(character);
        } else {
            self.units
                .push(u16::try_from(code).map_err(|_| Error::Invalid)?);
            self.length += 1;
        }
        Ok(())
    }

    /// Joins surrogates like Python's UTF-16 codec. An unpaired one is an error.
    fn finish(self) -> Result<String, Error> {
        if self.length > MAX_SCALAR {
            return Err(Error::Scalar);
        }
        String::from_utf16(&self.units).map_err(|_| Error::Invalid)
    }
}

pub struct Plain {
    pub text: String,
    /// Whether at least one line break after the scalar has been passed.
    pub ends_line: bool,
}

/// Reads a plain scalar. In block collections, its other lines must start at the
/// given column or after it.
pub fn plain(source: &mut Source, min_column: usize, in_flow: bool) -> Result<Plain, Error> {
    let mut text = Text::default();
    let mut gap = Vec::new();
    let mut ends_line = false;
    while source.peek(0) != '#' && !ends_plain(source, in_flow) {
        text.extend(std::mem::take(&mut gap));
        while !ends_plain(source, in_flow) {
            text.push(source.take());
        }
        let spaces = source.skip_spaces();
        let first = source.take_break();
        ends_line = first.is_some();
        gap = match first {
            None => vec![' '; spaces],
            Some(first) => match empty_lines(source, false) {
                Some(empty) => fold(first, empty),
                None => break,
            },
        };
        if gap.is_empty() || !in_flow && source.column() < min_column {
            break;
        }
    }
    Ok(Plain {
        text: text.finish()?,
        ends_line,
    })
}

fn ends_plain(source: &Source, in_flow: bool) -> bool {
    let is_separator = |character| {
        is_blank(character) || in_flow && matches!(character, ',' | '[' | ']' | '{' | '}')
    };
    match source.peek(0) {
        ':' => is_separator(source.peek(1)),
        '?' => in_flow,
        character => is_separator(character),
    }
}

/// Reads a scalar in single or double quotes.
pub fn quoted(source: &mut Source) -> Result<String, Error> {
    let mut text = Text::default();
    let quote = source.take();
    loop {
        match source.peek(0) {
            END => return Err(Error::Invalid),
            '\'' if quote == '\'' && source.peek(1) == '\'' => {
                text.push('\'');
                source.skip(2);
            }
            character if character == quote => {
                source.skip(1);
                return text.finish();
            }
            '\\' if quote == '"' => escape(source, &mut text)?,
            character if is_blank(character) => {
                let mut blanks = Vec::new();
                while matches!(source.peek(0), ' ' | '\t') {
                    blanks.push(source.take());
                }
                // Blanks beside a line break are not part of the value.
                text.extend(match source.take_break() {
                    None => blanks,
                    Some(first) => fold(first, empty_lines(source, true).ok_or(Error::Invalid)?),
                });
            }
            _ => text.push(source.take()),
        }
    }
}

fn escape(source: &mut Source, text: &mut Text) -> Result<(), Error> {
    source.skip(1);
    if source.take_break().is_some() {
        text.extend(empty_lines(source, true).ok_or(Error::Invalid)?);
        return Ok(());
    }
    let kind = source.peek(0);
    let digits = match kind {
        'x' => 2,
        'u' => 4,
        'U' => 8,
        _ => {
            text.push(replacement(kind).ok_or(Error::Invalid)?);
            source.skip(1);
            return Ok(());
        }
    };
    source.skip(1);
    let mut code = 0;
    for _ in 0..digits {
        let digit = source.peek(0).to_digit(16).ok_or(Error::Invalid)?;
        code = (code << 4) | digit;
        source.skip(1);
    }
    text.push_code(code)
}

fn replacement(kind: char) -> Option<char> {
    Some(match kind {
        '0' => '\0',
        'a' => '\u{7}',
        'b' => '\u{8}',
        't' | '\t' => '\t',
        'n' => '\n',
        'v' => '\u{B}',
        'f' => '\u{C}',
        'r' => '\r',
        'e' => '\u{1B}',
        ' ' | '"' | '\\' | '/' => kind,
        'N' => '\u{85}',
        '_' => '\u{A0}',
        'L' => '\u{2028}',
        'P' => '\u{2029}',
        _ => return None,
    })
}

/// Passes empty lines after a line break and returns their breaks. A document
/// marker interrupts them, which yields nothing.
fn empty_lines(source: &mut Source, with_tabs: bool) -> Option<Vec<char>> {
    let mut breaks = Vec::new();
    while !source.at_marker() {
        while source.peek(0) == ' ' || with_tabs && source.peek(0) == '\t' {
            source.skip(1);
        }
        match source.take_break() {
            Some(character) => breaks.push(character),
            None => return Some(breaks),
        }
    }
    None
}

/// What a line break and the empty lines after it become in a value. Only a line
/// feed folds, but not a line or paragraph separator.
fn fold(first: char, mut empty: Vec<char>) -> Vec<char> {
    if first != '\n' {
        empty.insert(0, first);
    } else if empty.is_empty() {
        empty.push(' ');
    }
    empty
}

/// Reads a literal or folded block scalar, whose content must start at the given
/// column or after it.
pub fn block(source: &mut Source, min_column: usize) -> Result<String, Error> {
    let mut text = Text::default();
    let is_folded = source.take() == '>';
    let mut keeps_breaks = None;
    let mut increment = None;
    for _ in 0..2 {
        match source.peek(0) {
            sign @ ('+' | '-') if keeps_breaks.is_none() => keeps_breaks = Some(sign == '+'),
            digit @ '1'..='9' if increment.is_none() => increment = Some(digit as usize - 0x30),
            _ => break,
        }
        source.skip(1);
    }
    if source.peek(0) != ' ' && !is_end(source.peek(0)) {
        return Err(Error::Invalid);
    }
    source.finish_line()?;

    let (column, mut empty) = match increment {
        Some(increment) => {
            let column = min_column + increment - 1;
            (column, block_breaks(source, column))
        }
        None => {
            let mut column = min_column;
            let mut empty = Vec::new();
            loop {
                if source.skip_spaces() > 0 {
                    column = column.max(source.column());
                }
                match source.take_break() {
                    Some(character) => empty.push(character),
                    None => break (column, empty),
                }
            }
        }
    };
    let has_content = |source: &Source| source.column() == column && source.peek(0) != END;
    let mut last = None;
    while has_content(source) {
        text.extend(empty);
        let is_indented = matches!(source.peek(0), ' ' | '\t');
        while !is_end(source.peek(0)) {
            text.push(source.take());
        }
        last = source.take_break();
        empty = block_breaks(source, column);
        if !has_content(source) {
            break;
        }
        // Lines fold only between two that do not start with a blank.
        if is_folded && last == Some('\n') && !is_indented && !matches!(source.peek(0), ' ' | '\t')
        {
            if empty.is_empty() {
                text.push(' ');
            }
        } else {
            text.extend(last);
        }
    }
    if keeps_breaks != Some(false) {
        text.extend(last);
    }
    if keeps_breaks == Some(true) {
        text.extend(empty);
    }
    text.finish()
}

/// Passes empty lines and the indentation of the next line up to a column.
fn block_breaks(source: &mut Source, column: usize) -> Vec<char> {
    let mut breaks = Vec::new();
    loop {
        while source.column() < column && source.peek(0) == ' ' {
            source.skip(1);
        }
        match source.take_break() {
            Some(character) => breaks.push(character),
            None => return breaks,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn source(text: &str) -> Source {
        Source::new(text.as_bytes()).unwrap()
    }

    #[test]
    fn quoted_scalars_fold_and_unescape() {
        for (text, expected) in [
            ("'a\t \n \tb'", "a b"),
            ("'a \t b'", "a \t b"),
            ("'a\n\n\tb'", "a\nb"),
            ("'it''s \\n \"'", "it's \\n \""),
            ("\"a\\\tb\\\n  c\"", "a\tbc"),
            ("\"a\\ \n b\"", "a  b"),
            ("\"a\u{2028}b\"", "a\u{2028}b"),
            ("\"a \u{2028}\n b\"", "a\u{2028}\nb"),
            ("\"a\n\u{2029} b\"", "a\u{2029}b"),
            ("\"a\\\u{2028} b\"", "ab"),
            (r#""\ud83d\U0000DE00\x41""#, "\u{1F600}A"),
        ] {
            assert_eq!(quoted(&mut source(text)).as_deref(), Ok(expected));
        }
        for text in [
            "'a",
            "\"a\\",
            r#""\q""#,
            r#""\x4""#,
            r#""\ud83d""#,
            r#""\ude00\ud83d""#,
            r#""\U00110000""#,
            r#""\UFFFFFFFF""#,
            "'a\n--- b'",
            "\"a\\\n... b\"",
        ] {
            assert_eq!(quoted(&mut source(text)).err(), Some(Error::Invalid));
        }
    }

    #[test]
    fn plain_scalars_end_where_pyyaml_ends_them() {
        for (text, min_column, in_flow, expected, ends_line) in [
            ("a b  # c", 0, false, "a b", false),
            ("a#b: c", 0, false, "a#b", false),
            ("a\n\n  b\nc", 1, false, "a\nb", true),
            ("a\u{2028} b", 1, false, "a\u{2028}b", false),
            ("a\n--- b", 0, false, "a", true),
            ("a\tb", 0, false, "a", false),
            ("a:b?c,d]", 0, false, "a:b?c,d]", false),
            ("a:b?c", 0, true, "a:b", false),
            ("a:]", 0, true, "a", false),
            ("a\nb]", 9, true, "a b", false),
        ] {
            let result = plain(&mut source(text), min_column, in_flow).unwrap();
            assert_eq!(
                (result.text.as_str(), result.ends_line),
                (expected, ends_line)
            );
        }
    }

    #[test]
    fn block_scalars_keep_or_fold_their_lines() {
        for (text, min_column, expected) in [
            ("|\n x\n\n", 1, "x\n"),
            ("|-\n x\n\n", 1, "x"),
            ("|+\n x\n\n", 1, "x\n\n"),
            ("|2+\n   x\n  y", 1, " x\ny"),
            ("|\n  x\n  ", 1, "x\n"),
            ("|\n  x\n    ", 1, "x\n  "),
            ("|\n  x\n  # text", 1, "x\n# text"),
            ("|\n# comment\n", 1, ""),
            ("|+ # comment\n\n", 1, "\n"),
            (">\n x\n y\n\n z\n", 1, "x y\nz\n"),
            (">\n x \ty\n", 1, "x \ty\n"),
            (">\n x\n \ty\n z\n", 1, "x\n\ty\nz\n"),
            (">\n x\u{2028} y\n", 1, "x\u{2028}y\n"),
            ("|\u{2028} x\u{2029}", 1, "x\u{2029}"),
        ] {
            assert_eq!(
                block(&mut source(text), min_column).as_deref(),
                Ok(expected)
            );
        }
        for text in [
            "|0\n x", "|12\n x", "|+-\n x", "|x\n", "|#c\n", "|\t\n", "| x\n",
        ] {
            assert_eq!(block(&mut source(text), 1).err(), Some(Error::Invalid));
        }
    }
}

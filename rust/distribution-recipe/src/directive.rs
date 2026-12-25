// SPDX-License-Identifier: GPL-3.0-or-later
//! Checks directives like PyYAML. None of them changes a value, because the tags
//! that a `%TAG` directive abbreviates are refused.
use std::collections::HashSet;

use crate::error::Error;
use crate::source::{is_end, Source};
use crate::yaml::MAX_INTEGER_DIGITS;

/// The directives before one document.
#[derive(Default)]
pub struct Directives {
    has_version: bool,
    handles: HashSet<String>,
}

impl Directives {
    /// Reads the line of one directive from its percent sign.
    pub fn read(&mut self, source: &mut Source) -> Result<(), Error> {
        source.skip(1);
        let name = name(source);
        if name.is_empty() {
            return Err(Error::Invalid);
        }
        end_word(source)?;
        let is_new = match name.as_str() {
            "YAML" => {
                version(source)?;
                !std::mem::replace(&mut self.has_version, true)
            }
            "TAG" => {
                let handle = handle(source)?;
                prefix(source)?;
                self.handles.insert(handle)
            }
            // PyYAML ignores reserved directives.
            _ => {
                source.skip_line();
                true
            }
        };
        if !is_new {
            return Err(Error::Invalid);
        }
        source.finish_line()
    }
}

fn end_word(source: &Source) -> Result<(), Error> {
    match source.peek(0) {
        ' ' => Ok(()),
        character if is_end(character) => Ok(()),
        _ => Err(Error::Invalid),
    }
}

fn expect(source: &mut Source, character: char) -> Result<(), Error> {
    if source.peek(0) != character {
        return Err(Error::Invalid);
    }
    source.skip(1);
    Ok(())
}

fn take_while(source: &mut Source, is_part: impl Fn(char) -> bool) -> String {
    let mut text = String::new();
    while is_part(source.peek(0)) {
        text.push(source.take());
    }
    text
}

fn name(source: &mut Source) -> String {
    take_while(source, |character| {
        character.is_ascii_alphanumeric() || matches!(character, '-' | '_')
    })
}

/// Reads a version. PyYAML supports every 1.x.
fn version(source: &mut Source) -> Result<(), Error> {
    source.skip_spaces();
    let major = version_number(source)?;
    expect(source, '.')?;
    version_number(source)?;
    if major.trim_start_matches('0') != "1" {
        return Err(Error::Invalid);
    }
    end_word(source)
}

fn version_number(source: &mut Source) -> Result<String, Error> {
    let digits = take_while(source, |character| character.is_ascii_digit());
    // Python refuses to convert more digits.
    if digits.is_empty() || digits.len() > MAX_INTEGER_DIGITS {
        return Err(Error::Invalid);
    }
    Ok(digits)
}

/// Reads `!`, `!!` or `!name!` and the space after it.
fn handle(source: &mut Source) -> Result<String, Error> {
    source.skip_spaces();
    expect(source, '!')?;
    let mut handle = "!".to_owned();
    if source.peek(0) != ' ' {
        handle.push_str(&name(source));
        expect(source, '!')?;
        handle.push('!');
    }
    expect(source, ' ')?;
    Ok(handle)
}

fn prefix(source: &mut Source) -> Result<(), Error> {
    source.skip_spaces();
    let mut is_empty = true;
    loop {
        match source.peek(0) {
            '%' => uri_escapes(source)?,
            character if is_uri(character) => source.skip(1),
            _ if is_empty => return Err(Error::Invalid),
            _ => return end_word(source),
        }
        is_empty = false;
    }
}

fn is_uri(character: char) -> bool {
    character.is_ascii_alphanumeric() || "-;/?:@&=+$,_.!~*'()[]".contains(character)
}

/// Reads adjacent escapes, which must be UTF-8 together.
fn uri_escapes(source: &mut Source) -> Result<(), Error> {
    let mut bytes = Vec::new();
    while source.peek(0) == '%' {
        source.skip(1);
        let mut byte = 0;
        for _ in 0..2 {
            let digit = source.peek(0).to_digit(16).ok_or(Error::Invalid)?;
            byte = (byte << 4) | digit as u8;
            source.skip(1);
        }
        bytes.push(byte);
    }
    std::str::from_utf8(&bytes).map_err(|_| Error::Invalid)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(lines: &str) -> Result<(), Error> {
        let mut source = Source::new(lines.as_bytes())?;
        let mut directives = Directives::default();
        while source.peek(0) == '%' {
            directives.read(&mut source)?;
        }
        Ok(())
    }

    #[test]
    fn directives_are_checked_but_ignored() {
        for lines in [
            "%YAML 1.1",
            "%YAML   01.99 # comment\n%FOO",
            "%TAG ! tag:example.invalid,2000:\n%TAG !! x%C3%A9y\n%TAG !e-1! !",
            "%FOO bar # baz \t\n%FOO bar",
            "%yaml 7\u{2028}%TAGS\r\n%x",
        ] {
            assert_eq!(read(lines), Ok(()), "{lines}");
        }
    }

    #[test]
    fn invalid_directives_are_refused() {
        for lines in [
            "%",
            "% FOO",
            "%FOO\tbar",
            "%F\u{e9}",
            "%YAML",
            "%YAML 1",
            "%YAML 1.",
            "%YAML 1.x",
            "%YAML 2.0",
            "%YAML 1.1 x",
            "%YAML 1.1#x",
            "%YAML 1.1\n%YAML 1.1",
            "%TAG",
            "%TAG e x",
            "%TAG !e x",
            "%TAG !e!",
            "%TAG !e! ",
            "%TAG !e!x",
            "%TAG !e! a#b",
            "%TAG !e! a b",
            "%TAG !e! %C3",
            "%TAG !e! %zz",
            "%TAG !e! a\n%TAG !e! b",
        ] {
            assert_eq!(read(lines), Err(Error::Invalid), "{lines}");
        }
        let long = "1".repeat(MAX_INTEGER_DIGITS + 1);
        assert_eq!(read(&format!("%YAML 1.{long}")), Err(Error::Invalid));
    }
}

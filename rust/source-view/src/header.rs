// SPDX-License-Identifier: GPL-3.0-or-later
//! One POSIX ustar header block, laid out like CPython's `tarfile`.
use std::ops::Range;

use crate::error::Error;

pub const BLOCK: usize = 512;

const NAME: Range<usize> = 0..100;
const MODE: Range<usize> = 100..108;
const UID: Range<usize> = 108..116;
const GID: Range<usize> = 116..124;
const SIZE: Range<usize> = 124..136;
const MTIME: Range<usize> = 136..148;
const CHECKSUM: Range<usize> = 148..156;
const TYPEFLAG: usize = 156;
const LINK: Range<usize> = 157..257;
const MAGIC: Range<usize> = 257..265;
const UNAME: Range<usize> = 265..297;
const GNAME: Range<usize> = 297..329;
const PREFIX: Range<usize> = 345..500;

/// Magic and version. GNU archives differ here and in their number format.
const POSIX_MAGIC: [u8; 8] = *b"ustar\x0000";

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Header {
    pub name: String,
    pub mode: u64,
    pub uid: u64,
    pub gid: u64,
    pub size: u64,
    pub mtime: u64,
    pub typeflag: u8,
    pub link: String,
    pub uname: String,
    pub gname: String,
}

impl Header {
    pub fn decode(block: &[u8; BLOCK]) -> Result<Self, Error> {
        if number(&block[CHECKSUM])? != checksum(block) {
            return Err(Error::rejected(
                "A snapshot archive header has a wrong checksum",
            ));
        }
        if block[MAGIC] != POSIX_MAGIC {
            return Err(Error::rejected(
                "The snapshot archive is not in POSIX ustar or PAX format",
            ));
        }
        let typeflag = block[TYPEFLAG];
        let mut name = text(&block[NAME])?;
        // CPython trims the names of directories before it adds a prefix.
        if typeflag == b'5' {
            name.truncate(name.trim_end_matches('/').len());
        }
        let prefix = text(&block[PREFIX])?;
        if !prefix.is_empty() {
            name = format!("{prefix}/{name}");
        }
        Ok(Self {
            name,
            mode: number(&block[MODE])?,
            uid: number(&block[UID])?,
            gid: number(&block[GID])?,
            size: number(&block[SIZE])?,
            mtime: number(&block[MTIME])?,
            typeflag,
            link: text(&block[LINK])?,
            uname: text(&block[UNAME])?,
            gname: text(&block[GNAME])?,
        })
    }

    /// Follows `TarInfo._create_header` for `USTAR_FORMAT`. The caller moves
    /// numbers that do not fit into PAX records first.
    pub fn encode(&self) -> [u8; BLOCK] {
        let mut block = [0; BLOCK];
        put_text(&mut block[NAME], &self.name);
        put_number(&mut block[MODE], self.mode & 0o7777);
        put_number(&mut block[UID], self.uid);
        put_number(&mut block[GID], self.gid);
        put_number(&mut block[SIZE], self.size);
        put_number(&mut block[MTIME], self.mtime);
        block[TYPEFLAG] = self.typeflag;
        put_text(&mut block[LINK], &self.link);
        block[MAGIC].copy_from_slice(&POSIX_MAGIC);
        put_text(&mut block[UNAME], &self.uname);
        put_text(&mut block[GNAME], &self.gname);
        seal(&mut block);
        block
    }
}

/// Stores the checksum as six digits, a NUL and a space.
fn seal(block: &mut [u8; BLOCK]) {
    let sum = format!("{:06o}\0 ", checksum(block));
    block[CHECKSUM].copy_from_slice(sum.as_bytes());
}

/// Adds up all bytes, reading the checksum field itself as spaces.
fn checksum(block: &[u8; BLOCK]) -> u64 {
    let sum = |bytes: &[u8]| bytes.iter().map(|byte| u64::from(*byte)).sum::<u64>();
    sum(block) - sum(&block[CHECKSUM]) + sum(&[b' '; 8])
}

/// The part of a field before its first NUL.
fn content(field: &[u8]) -> &[u8] {
    let end = field.iter().position(|byte| *byte == 0);
    &field[..end.unwrap_or(field.len())]
}

fn text(field: &[u8]) -> Result<String, Error> {
    String::from_utf8(content(field).to_vec())
        .map_err(|_| Error::rejected("A snapshot archive header contains text that is not UTF-8"))
}

fn number(field: &[u8]) -> Result<u64, Error> {
    content(field)
        .trim_ascii()
        .iter()
        .try_fold(0_u64, |value, digit| match digit {
            b'0'..=b'7' => Some(value * 8 + u64::from(digit - b'0')),
            _ => None,
        })
        .ok_or_else(|| Error::rejected("A snapshot archive header contains an invalid number"))
}

/// Writes text like Python's `encode("ascii", "replace")`, cut to the field.
fn put_text(field: &mut [u8], text: &str) {
    for (byte, character) in field.iter_mut().zip(text.chars()) {
        *byte = if character.is_ascii() {
            character as u8
        } else {
            b'?'
        };
    }
}

fn put_number(field: &mut [u8], value: u64) {
    let digits = field.len() - 1;
    field[..digits].copy_from_slice(format!("{value:0digits$o}").as_bytes());
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample() -> Header {
        Header {
            name: "src/main.c".to_owned(),
            mode: 0o755,
            size: 15,
            mtime: 1_700_000_000,
            typeflag: b'0',
            ..Header::default()
        }
    }

    fn altered(field: Range<usize>, value: &[u8]) -> [u8; BLOCK] {
        let mut block = sample().encode();
        block[field].copy_from_slice(value);
        seal(&mut block);
        block
    }

    #[test]
    fn layout_matches_a_written_out_header() {
        // 007667 is the octal sum of all other fields and a blank checksum.
        let mut expected = [0; BLOCK];
        for (offset, field) in [
            (0, "src/main.c"),
            (100, "0000755"),
            (108, "0000000"),
            (116, "0000000"),
            (124, "00000000017"),
            (136, "14524770400"),
            (148, "007667\0 0"),
            (257, "ustar\x0000"),
        ] {
            expected[offset..offset + field.len()].copy_from_slice(field.as_bytes());
        }
        assert_eq!(sample().encode(), expected);
        assert_eq!(Header::decode(&expected).unwrap(), sample());
    }

    #[test]
    fn text_is_cut_and_replaced_per_character() {
        let header = Header {
            name: "a".repeat(101),
            link: "файл".to_owned(),
            ..sample()
        };
        let decoded = Header::decode(&header.encode()).unwrap();
        assert_eq!(decoded.name, "a".repeat(100));
        assert_eq!(decoded.link, "????");
    }

    #[test]
    fn a_prefix_is_joined_to_the_trimmed_name() {
        let mut block = altered(PREFIX.start..PREFIX.start + 6, b"vendor");
        assert_eq!(Header::decode(&block).unwrap().name, "vendor/src/main.c");
        // The remaining slash makes such a member path invalid.
        block[NAME].fill(0);
        block[0] = b'/';
        block[TYPEFLAG] = b'5';
        seal(&mut block);
        assert_eq!(Header::decode(&block).unwrap().name, "vendor/");
    }

    #[test]
    fn damaged_and_foreign_headers_are_refused() {
        let mut damaged = sample().encode();
        damaged[0] ^= 1;
        assert!(Header::decode(&damaged).is_err());
        let cases: [(Range<usize>, &[u8]); 5] = [
            (MAGIC, b"ustar  \0"),
            (SIZE, b"\x80\0\0\0\0\0\0\0\0\0\0\x0f"),
            (MODE, b"0000789\0"),
            (UID, b"+000001\0"),
            (0..2, b"\xff\xfe"),
        ];
        for (field, value) in cases {
            assert!(Header::decode(&altered(field, value)).is_err(), "{value:?}");
        }
    }
}

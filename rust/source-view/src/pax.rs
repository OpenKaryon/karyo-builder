// SPDX-License-Identifier: GPL-3.0-or-later
//! PAX extended header records, kept in the order in which they were read.
use std::str;

use crate::error::Error;

/// The type of an extended header that describes only the next member.
pub const TYPEFLAG: u8 = b'x';

/// The fields that `tarfile` applies to a member. Any other record would need
/// parity rules of its own, so it stops the export.
const KEYWORDS: [&str; 8] = [
    "path", "linkpath", "uname", "gname", "uid", "gid", "size", "mtime",
];

#[derive(Debug, Clone, Default)]
pub struct Records(Vec<(String, String)>);

impl Records {
    pub fn parse(mut data: &[u8]) -> Result<Self, Error> {
        let mut records = Self::default();
        while !data.is_empty() {
            let (keyword, value, rest) = split_record(data).ok_or_else(|| {
                Error::rejected("The snapshot archive contains a malformed PAX record")
            })?;
            if !KEYWORDS.contains(&keyword) || records.get(keyword).is_some() {
                return Err(Error::Rejected(format!(
                    "Unsupported or repeated PAX record in the snapshot archive: {keyword}"
                )));
            }
            records.0.push((keyword.to_owned(), value.to_owned()));
            data = rest;
        }
        Ok(records)
    }

    pub fn get(&self, keyword: &str) -> Option<&str> {
        self.0
            .iter()
            .find(|(name, _)| name == keyword)
            .map(|(_, value)| value.as_str())
    }

    /// Records that were read keep their priority over generated ones.
    pub fn insert_missing(&mut self, keyword: &str, value: &str) {
        if self.get(keyword).is_none() {
            self.0.push((keyword.to_owned(), value.to_owned()));
        }
    }

    pub fn encode(&self) -> Vec<u8> {
        let mut data = Vec::new();
        for (keyword, value) in &self.0 {
            // A space, an equals sign and a newline surround the two texts.
            let length = record_length(keyword.len() + value.len() + 3);
            data.extend_from_slice(format!("{length} {keyword}={value}\n").as_bytes());
        }
        data
    }
}

/// Splits `LENGTH KEYWORD=VALUE\n` from the front of an extended header.
fn split_record(data: &[u8]) -> Option<(&str, &str, &[u8])> {
    let space = data.iter().position(|byte| *byte == b' ')?;
    let digits = str::from_utf8(&data[..space]).ok()?;
    if !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    let (record, rest) = data.split_at_checked(digits.parse().ok()?)?;
    let body = str::from_utf8(record.get(space + 1..)?.strip_suffix(b"\n")?).ok()?;
    let (keyword, value) = body.split_once('=')?;
    if keyword.is_empty() || value.contains('\0') {
        return None;
    }
    Some((keyword, value, rest))
}

/// The length field counts its own digits. Like CPython, this searches upwards
/// and so returns the smallest consistent length.
fn record_length(rest: usize) -> usize {
    let mut length = 0_usize;
    loop {
        let next = rest + length.to_string().len();
        if next == length {
            return length;
        }
        length = next;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn length_includes_its_own_digits() {
        // Growing past 9, 99 or 999 bytes adds a digit that counts as well.
        for (size, length) in [
            (1, 9),
            (2, 11),
            (90, 99),
            (91, 101),
            (989, 999),
            (990, 1001),
        ] {
            let value = "a".repeat(size);
            let mut records = Records::default();
            records.insert_missing("path", &value);
            let data = records.encode();
            assert_eq!(data, format!("{length} path={value}\n").as_bytes());
            assert_eq!(data.len(), length);
            assert_eq!(Records::parse(&data).unwrap().get("path"), Some(&*value));
        }
    }

    #[test]
    fn records_keep_their_order_and_priority() {
        let data = "12 uid=1000\n17 path=файл\n".as_bytes();
        let mut records = Records::parse(data).unwrap();
        records.insert_missing("path", "generated");
        assert_eq!(records.encode(), data);
        records.insert_missing("size", "1");
        assert!(records.encode().ends_with(b"\n9 size=1\n"));
    }

    #[test]
    fn unexpected_records_are_refused() {
        let cases: [&[u8]; 11] = [
            b"9 path=a",
            b"8 path=a\n",
            b"+9 path=a\n",
            b" path=a\n",
            b"7 path\n",
            b"5 =a\n",
            b"9 path=\xff\n",
            b"9 path=\0\n",
            b"13 comment=a\n",
            b"21 hdrcharset=BINARY\n",
            b"9 path=a\n9 path=b\n",
        ];
        for data in cases {
            assert!(Records::parse(data).is_err(), "{data:?}");
        }
    }
}

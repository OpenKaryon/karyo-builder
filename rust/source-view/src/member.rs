// SPDX-License-Identifier: GPL-3.0-or-later
//! One archive member, read and rewritten like CPython's `TarInfo`.
use crate::error::Error;
use crate::header::{Header, BLOCK};
use crate::pax::{self, Records};

/// The first values that do not fit seven and eleven octal digits.
const ID_LIMIT: u64 = 8_u64.pow(7);
const SIZE_LIMIT: u64 = 8_u64.pow(11);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    File,
    Directory,
    Symlink,
}

#[derive(Debug)]
pub struct Member {
    pub kind: Kind,
    /// Plain header fields, already replaced by their PAX records.
    header: Header,
    records: Records,
}

impl Member {
    pub fn new(mut header: Header, records: Records) -> Result<Self, Error> {
        let kind = match header.typeflag {
            b'0' => Kind::File,
            b'2' => Kind::Symlink,
            b'5' => Kind::Directory,
            _ => return Err(Error::rejected("Unsupported source snapshot member type")),
        };
        for (keyword, field) in [
            ("path", &mut header.name),
            ("linkpath", &mut header.link),
            ("uname", &mut header.uname),
            ("gname", &mut header.gname),
        ] {
            if let Some(value) = records.get(keyword) {
                *field = value.to_owned();
            }
        }
        for (keyword, field) in [
            ("uid", &mut header.uid),
            ("gid", &mut header.gid),
            ("size", &mut header.size),
            ("mtime", &mut header.mtime),
        ] {
            if let Some(value) = records.get(keyword) {
                *field = decimal(value).ok_or_else(|| {
                    Error::Rejected(format!(
                        "Unsupported PAX {keyword} in the snapshot archive: {value}"
                    ))
                })?;
            }
        }
        // CPython trims every PAX path, but plain names only for directories.
        if records.get("path").is_some() {
            header
                .name
                .truncate(header.name.trim_end_matches('/').len());
        }
        if kind != Kind::File && header.size != 0 {
            return Err(Error::rejected(
                "Only regular snapshot members may contain data",
            ));
        }
        Ok(Self {
            kind,
            header,
            records,
        })
    }

    /// The path that policies match and manifests record.
    pub fn path(&self) -> Result<&str, Error> {
        let name = self.header.name.as_str();
        let path = name.strip_prefix("./").unwrap_or(name);
        if path.starts_with('/') || path.split('/').any(|part| part == "..") {
            return Err(Error::rejected("Snapshot contains a non-relative member"));
        }
        // An unusual spelling must not carry a member past an exclusion.
        if path.split('/').any(|part| part.is_empty() || part == ".") {
            return Err(Error::Rejected(format!(
                "Snapshot member path is not canonical: {path}"
            )));
        }
        Ok(path)
    }

    /// The recorded mode, including bits that the rewritten header drops.
    pub fn mode(&self) -> u64 {
        self.header.mode
    }

    pub fn size(&self) -> u64 {
        self.header.size
    }

    pub fn link(&self) -> &str {
        &self.header.link
    }

    /// Follows `TarInfo.create_pax_header`. An extended header comes first when
    /// a value does not fit the plain one, or when the input recorded it so.
    pub fn encode(&self) -> Vec<u8> {
        let mut header = self.header.clone();
        let mut records = self.records.clone();
        if self.kind == Kind::Directory {
            header.name.push('/');
        }
        for (keyword, value, limit) in [
            ("path", &header.name, 100),
            ("linkpath", &header.link, 100),
            ("uname", &header.uname, 32),
            ("gname", &header.gname, 32),
        ] {
            if !value.is_ascii() || value.len() > limit {
                records.insert_missing(keyword, value);
            }
        }
        for (keyword, value, limit) in [
            ("uid", &mut header.uid, ID_LIMIT),
            ("gid", &mut header.gid, ID_LIMIT),
            ("size", &mut header.size, SIZE_LIMIT),
            ("mtime", &mut header.mtime, SIZE_LIMIT),
        ] {
            if *value >= limit {
                records.insert_missing(keyword, &value.to_string());
                *value = 0;
            }
        }
        let mut blocks: Vec<u8> = Vec::new();
        let data = records.encode();
        if !data.is_empty() {
            let extended = Header {
                name: "././@PaxHeader".to_owned(),
                size: data.len() as u64,
                typeflag: pax::TYPEFLAG,
                ..Header::default()
            };
            blocks.extend_from_slice(&extended.encode());
            blocks.extend_from_slice(&data);
            blocks.resize(blocks.len().next_multiple_of(BLOCK), 0);
        }
        blocks.extend_from_slice(&header.encode());
        blocks
    }
}

/// Reads a plain decimal number. Python would also take signs, underscores and
/// fractions, none of which the snapshot stage writes.
fn decimal(value: &str) -> Option<u64> {
    let plain = value.bytes().all(|byte| byte.is_ascii_digit());
    value.parse().ok().filter(|_| plain)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::archive::ArchiveReader;

    fn header(name: &str, typeflag: u8) -> Header {
        Header {
            name: name.to_owned(),
            mode: 0o100_644,
            typeflag,
            ..Header::default()
        }
    }

    fn member(header: Header) -> Member {
        Member::new(header, Records::default()).unwrap()
    }

    /// Reads encoded blocks back through the archive reader.
    fn reread(blocks: &[u8]) -> Member {
        let member = ArchiveReader::new(blocks).next_member();
        member.unwrap().expect("one encoded member")
    }

    #[test]
    fn fitting_members_keep_a_single_header() {
        for (typeflag, name, written) in [
            (b'0', "a".repeat(100), "a".repeat(100)),
            (b'5', "a".repeat(99), format!("{}/", "a".repeat(99))),
            (b'2', "link".to_owned(), "link".to_owned()),
        ] {
            let mut plain = header(&name, typeflag);
            plain.uid = ID_LIMIT - 1;
            plain.mtime = SIZE_LIMIT - 1;
            let blocks = member(plain.clone()).encode();
            plain.name = written;
            assert_eq!(blocks, plain.encode());
            let reread = reread(&blocks);
            assert_eq!(reread.path().unwrap(), name);
            assert_eq!(reread.mode(), 0o644);
        }
        assert_eq!(member(header("file", b'0')).mode(), 0o100_644);
    }

    #[test]
    fn unfitting_text_moves_to_records() {
        let long = "a".repeat(100);
        for (typeflag, name, record) in [
            (b'0', format!("{long}b"), format!("111 path={long}b\n")),
            (b'5', long.clone(), format!("111 path={long}/\n")),
            (b'0', "файл".to_owned(), "17 path=файл\n".to_owned()),
        ] {
            let blocks = member(header(&name, typeflag)).encode();
            assert_eq!(blocks.len(), 3 * BLOCK);
            assert!(blocks.starts_with(b"././@PaxHeader\0"));
            assert!(blocks[BLOCK..].starts_with(record.as_bytes()));
            assert_eq!(blocks[BLOCK + record.len()], 0);
            let reread = reread(&blocks);
            assert_eq!(reread.path().unwrap(), name);
            assert_eq!(reread.encode(), blocks);
        }
    }

    #[test]
    fn unfitting_numbers_move_to_records_in_cpython_order() {
        let mut large = header("large", b'0');
        large.gid = ID_LIMIT;
        large.size = SIZE_LIMIT;
        large.mtime = SIZE_LIMIT;
        let blocks = member(large).encode();
        let records = b"15 gid=2097152\n19 size=8589934592\n20 mtime=8589934592\n\0";
        assert!(blocks[BLOCK..].starts_with(records));
        let last: &[u8; BLOCK] = blocks[2 * BLOCK..].try_into().unwrap();
        let plain = Header::decode(last).unwrap();
        assert_eq!((plain.gid, plain.size, plain.mtime), (0, 0, 0));
        assert_eq!(reread(&blocks).size(), SIZE_LIMIT);
        assert_eq!(reread(&blocks).encode(), blocks);
    }

    #[test]
    fn only_canonical_relative_paths_are_accepted() {
        for (name, path) in [("./src/a", "src/a"), ("src/..a/.b", "src/..a/.b")] {
            assert_eq!(member(header(name, b'0')).path().unwrap(), path);
        }
        for name in ["/a", "..", "a/../b", "", ".", "a//b", "a/./b", "a/"] {
            assert!(member(header(name, b'0')).path().is_err(), "{name}");
        }
    }

    #[test]
    fn unexpected_types_and_values_are_refused() {
        for typeflag in *b"\x001346g7LS" {
            assert!(Member::new(header("a", typeflag), Records::default()).is_err());
        }
        let mut link = header("a", b'2');
        link.size = 1;
        assert!(Member::new(link, Records::default()).is_err());
        for value in ["", "-1", "+1", "1.5", "1_0", "18446744073709551616"] {
            let mut records = Records::default();
            records.insert_missing("mtime", value);
            assert!(Member::new(header("a", b'0'), records).is_err(), "{value}");
        }
    }
}

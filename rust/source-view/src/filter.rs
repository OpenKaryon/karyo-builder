// SPDX-License-Identifier: GPL-3.0-or-later
//! Streams a compressed snapshot archive into an uncompressed, filtered one.
use std::collections::BTreeSet;
use std::io::{self, BufRead, BufReader, BufWriter, Read, Write};

use flate2::bufread::GzDecoder;

use crate::archive::ArchiveReader;
use crate::digest::{Hashed, Identity};
use crate::error::Error;
use crate::header::BLOCK;
use crate::interface::{Content, Report, Request, Retained};
use crate::links;
use crate::member::{Kind, Member};

/// CPython fills the end of an archive up to a multiple of this size.
const RECORD: usize = 20 * BLOCK;

/// Writes the view while reading the snapshot. The written bytes only become a
/// valid result once this function has returned its report.
pub fn filter(snapshot: impl Read, view: impl Write, request: &Request) -> Result<Report, Error> {
    let compressed = BufReader::new(Hashed::new(snapshot));
    let mut archive = ArchiveReader::new(GzDecoder::new(compressed));
    let mut output = Hashed::new(BufWriter::new(view));
    let mut matched = BTreeSet::new();
    let mut excluded = 0;
    let mut retained = Vec::new();
    while let Some(member) = archive.next_member()? {
        let path = member.path()?;
        if let Some(directory) = request.excluding(path) {
            matched.insert(directory.to_owned());
            excluded += 1;
            archive.copy_data(member.size(), &mut io::sink())?;
            continue;
        }
        output.write_all(&member.encode()).map_err(Error::output)?;
        let mut data = Hashed::new(&mut output);
        archive.copy_data(member.size(), &mut data)?;
        let identity = data.finish();
        pad(&mut output, BLOCK)?;
        retained.push(Retained {
            path: path.to_owned(),
            mode: member.mode(),
            content: content(&member, identity),
        });
    }
    output.write_all(&[0; 2 * BLOCK]).map_err(Error::output)?;
    pad(&mut output, RECORD)?;
    output.flush().map_err(Error::output)?;

    let input = finish_input(archive.into_inner().into_inner())?;
    // Links may refer to later members, so this needs the complete view.
    links::check(request, &matched, &retained)?;
    Ok(Report::new(
        input,
        output.finish(),
        matched,
        excluded,
        retained,
    ))
}

fn content(member: &Member, identity: Identity) -> Content {
    match member.kind {
        Kind::File => Content::File(identity),
        Kind::Directory => Content::Directory,
        Kind::Symlink => Content::Symlink {
            target: member.link().to_owned(),
        },
    }
}

/// Fills the archive with zeros up to a multiple of a block or record.
fn pad(output: &mut Hashed<impl Write>, unit: usize) -> Result<(), Error> {
    let used = (output.bytes() % unit as u64) as usize;
    if used != 0 {
        let zeros = [0; RECORD];
        output
            .write_all(&zeros[..unit - used])
            .map_err(Error::output)?;
    }
    Ok(())
}

/// Identifies the whole input. Nothing may follow its single gzip stream, so
/// the digest covers exactly the bytes that produced the view.
fn finish_input(mut compressed: BufReader<Hashed<impl Read>>) -> Result<Identity, Error> {
    let rest = compressed.fill_buf().map_err(Error::archive)?;
    if !rest.is_empty() {
        return Err(Error::rejected(
            "The snapshot archive continues after its gzip stream",
        ));
    }
    Ok(compressed.into_inner().finish())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::header::Header;
    use flate2::{write::GzEncoder, Compression};

    fn compress(data: &[u8]) -> Vec<u8> {
        let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
        encoder.write_all(data).unwrap();
        encoder.finish().unwrap()
    }

    fn identity(data: &[u8]) -> Identity {
        let mut digest = Hashed::new(io::sink());
        digest.write_all(data).unwrap();
        digest.finish()
    }

    /// A header with its data and padding.
    fn member(typeflag: u8, name: &str, data: &[u8]) -> Vec<u8> {
        let header = Header {
            name: name.to_owned(),
            mode: 0o644,
            size: data.len() as u64,
            typeflag,
            ..Header::default()
        };
        let mut blocks = header.encode().to_vec();
        blocks.extend_from_slice(data);
        blocks.resize(blocks.len().next_multiple_of(BLOCK), 0);
        blocks
    }

    /// Members with an end marker and record padding.
    fn archive(members: &[Vec<u8>]) -> Vec<u8> {
        let mut data = members.concat();
        data.resize((data.len() + 2 * BLOCK).next_multiple_of(RECORD), 0);
        data
    }

    fn run(snapshot: &[u8]) -> (Vec<u8>, Result<Report, Error>) {
        let request = br#"{"schema": 1, "exclude_directories": ["drop"], "external_symlinks": {}}"#;
        let mut view = Vec::new();
        let report = filter(snapshot, &mut view, &Request::parse(request).unwrap());
        (view, report)
    }

    #[test]
    fn a_view_contains_the_unchanged_retained_members() {
        // More data than one copy buffer and not a multiple of a block.
        let large: Vec<u8> = (0..200_001_u32).map(|value| value as u8).collect();
        let members = [
            member(b'0', "LICENSE", b"license\n"),
            member(b'5', "drop/", b""),
            member(b'0', "drop/large", &large),
            member(b'0', "drop_not", &large),
            member(b'0', "empty", b""),
        ];
        let snapshot = compress(&archive(&members));
        let (view, report) = run(&snapshot);
        let report = report.unwrap();
        let expected = [members[0].clone(), members[3].clone(), members[4].clone()];
        assert!(view == archive(&expected));
        assert_eq!(report.input, identity(&snapshot));
        assert_eq!(report.output, identity(&view));
        assert_eq!(
            report.matched_directories,
            BTreeSet::from(["drop".to_owned()])
        );
        assert_eq!(report.excluded_members, 2);
        let retained: Vec<_> = report
            .retained_members
            .iter()
            .map(|member| match &member.content {
                Content::File(identity) => (member.path.as_str(), identity),
                other => panic!("unexpected member {other:?}"),
            })
            .collect();
        assert_eq!(
            retained,
            [
                ("LICENSE", &identity(b"license\n")),
                ("drop_not", &identity(&large)),
                ("empty", &identity(b"")),
            ]
        );
    }

    #[test]
    fn incomplete_and_ambiguous_archives_are_refused() {
        let kept = member(b'0', "kept", b"kept");
        let complete = archive(&[kept.clone()]);
        let snapshot = compress(&complete);
        let mut damaged = complete.clone();
        damaged[0] ^= 1;
        let mut padding = complete.clone();
        padding[2 * BLOCK - 1] = 1;
        let mut checksum = snapshot.clone();
        let trailer = checksum.len() - 8;
        checksum[trailer] ^= 1;
        let marker = 2 * BLOCK;
        for (reason, snapshot) in [
            ("truncated", Vec::new()),
            ("truncated", snapshot[..snapshot.len() - 4].to_vec()),
            // flate2 may call a cut within the data truncated or damaged.
            (
                "The snapshot archive",
                snapshot[..snapshot.len() / 2].to_vec(),
            ),
            ("damaged", complete.clone()),
            ("damaged", checksum),
            ("after its gzip stream", [&snapshot[..], b"\0"].concat()),
            ("wrong checksum", compress(&damaged)),
            ("block padding", compress(&padding)),
            ("truncated", compress(&kept)),
            ("truncated", compress(&complete[..marker + BLOCK])),
            ("end marker", compress(&[&complete[..], &kept].concat())),
            ("no member", compress(&archive(&[member(b'x', "", b"")]))),
        ] {
            let error = run(&snapshot).1.unwrap_err();
            assert!(matches!(error, Error::Rejected(_)), "{reason}: {error}");
            assert!(error.to_string().contains(reason), "{reason}: {error}");
        }
    }
}

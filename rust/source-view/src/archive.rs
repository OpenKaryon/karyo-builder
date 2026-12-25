// SPDX-License-Identifier: GPL-3.0-or-later
//! Sequential reader for archives written by the source-snapshot stage.
use std::io::{Read, Write};

use crate::error::Error;
use crate::header::{Header, BLOCK};
use crate::member::Member;
use crate::pax::{self, Records};

/// Real paths and link targets are far shorter than this.
const MAX_EXTENDED_HEADER: u64 = 1024 * 1024;
const COPY_BUFFER: usize = 64 * 1024;

pub struct ArchiveReader<R> {
    stream: R,
    buffer: Vec<u8>,
}

impl<R: Read> ArchiveReader<R> {
    pub fn new(stream: R) -> Self {
        Self {
            stream,
            buffer: vec![0; COPY_BUFFER],
        }
    }

    pub fn into_inner(self) -> R {
        self.stream
    }

    /// Reads up to the data of the next member, which `copy_data` must consume
    /// before the following call. `None` means a complete, verified end.
    pub fn next_member(&mut self) -> Result<Option<Member>, Error> {
        let Some(header) = self.next_header()? else {
            return Ok(None);
        };
        if header.typeflag != pax::TYPEFLAG {
            return Member::new(header, Records::default()).map(Some);
        }
        if header.size > MAX_EXTENDED_HEADER {
            return Err(Error::rejected(
                "The snapshot archive contains an oversized PAX header",
            ));
        }
        let mut data = Vec::new();
        self.copy_data(header.size, &mut data)?;
        let records = Records::parse(&data)?;
        match self.next_header()? {
            Some(header) if header.typeflag != pax::TYPEFLAG => {
                Member::new(header, records).map(Some)
            }
            _ => Err(Error::rejected(
                "A PAX header in the snapshot archive describes no member",
            )),
        }
    }

    /// Copies member data and consumes the padding of its last block.
    pub fn copy_data(&mut self, size: u64, target: &mut impl Write) -> Result<(), Error> {
        let mut remaining = size;
        while remaining > 0 {
            let length = remaining.min(self.buffer.len() as u64) as usize;
            let part = &mut self.buffer[..length];
            self.stream.read_exact(part).map_err(Error::archive)?;
            target.write_all(part).map_err(Error::output)?;
            remaining -= length as u64;
        }
        let padding = size.next_multiple_of(BLOCK as u64) - size;
        let padding = &mut self.buffer[..padding as usize];
        self.stream.read_exact(padding).map_err(Error::archive)?;
        if !is_zero(padding) {
            return Err(Error::rejected(
                "The snapshot archive hides data in block padding",
            ));
        }
        Ok(())
    }

    /// CPython takes a damaged header after the first one for the end of the
    /// archive. Here only the end marker ends it.
    fn next_header(&mut self) -> Result<Option<Header>, Error> {
        let mut block = [0; BLOCK];
        self.stream.read_exact(&mut block).map_err(Error::archive)?;
        if is_zero(&block) {
            self.expect_end()?;
            return Ok(None);
        }
        Header::decode(&block).map(Some)
    }

    /// Requires the second zero block and nothing but zero padding after it.
    fn expect_end(&mut self) -> Result<(), Error> {
        let mut data = vec![0; BLOCK];
        self.stream.read_exact(&mut data).map_err(Error::archive)?;
        while !data.is_empty() {
            if !is_zero(&data) {
                return Err(Error::rejected(
                    "The snapshot archive continues after its end marker",
                ));
            }
            data.clear();
            let mut part = self.stream.by_ref().take(COPY_BUFFER as u64);
            part.read_to_end(&mut data).map_err(Error::archive)?;
        }
        Ok(())
    }
}

fn is_zero(data: &[u8]) -> bool {
    data.iter().all(|byte| *byte == 0)
}

// SPDX-License-Identifier: GPL-3.0-or-later
//! Streams that identify the bytes passing through them.
use std::io::{self, Read, Write};

use serde::Serialize;
use sha2::{Digest, Sha256};

/// The size and checksum recorded in manifests.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Identity {
    pub bytes: u64,
    pub sha256: String,
}

pub struct Hashed<T> {
    stream: T,
    digest: Sha256,
    bytes: u64,
}

impl<T> Hashed<T> {
    pub fn new(stream: T) -> Self {
        Self {
            stream,
            digest: Sha256::new(),
            bytes: 0,
        }
    }

    pub fn bytes(&self) -> u64 {
        self.bytes
    }

    pub fn finish(self) -> Identity {
        Identity {
            bytes: self.bytes,
            sha256: format!("{:x}", self.digest.finalize()),
        }
    }

    fn record(&mut self, data: &[u8]) {
        self.digest.update(data);
        self.bytes += data.len() as u64;
    }
}

impl<R: Read> Read for Hashed<R> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let length = self.stream.read(buffer)?;
        self.record(&buffer[..length]);
        Ok(length)
    }
}

impl<W: Write> Write for Hashed<W> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        let length = self.stream.write(data)?;
        self.record(&data[..length]);
        Ok(length)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn both_directions_identify_the_transferred_bytes() {
        // The one-block message from the SHA-256 examples in FIPS 180-2.
        let expected = Identity {
            bytes: 3,
            sha256: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad".to_owned(),
        };
        let mut reader = Hashed::new(&b"abc"[..]);
        let mut writer = Hashed::new(Vec::new());
        io::copy(&mut reader, &mut writer).unwrap();
        assert_eq!(writer.stream, b"abc");
        assert_eq!(reader.finish(), expected);
        assert_eq!(writer.finish(), expected);
    }
}

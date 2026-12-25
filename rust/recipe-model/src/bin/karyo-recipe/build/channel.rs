// SPDX-License-Identifier: GPL-3.0-or-later
//! Messages between Builder and the build flow, which signing uses as well.
//!
//! Each message is a length as four bytes in big-endian order and as many bytes of data:
//! one JSON object of at most 64 KiB, unless the operation has another limit. The two sides
//! take turns, so data that arrives before its request is an error. Otherwise it could count
//! as the answer for a later stage.
use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::time::{Duration, Instant};

use serde::de::DeserializeOwned;
use serde::Serialize;

use super::super::{Failure, ARGUMENTS, UNAVAILABLE};

const MAX_MESSAGE: usize = 64 * 1024;
/// The limit for the transfer of one message, not for the work of a stage.
const TIMEOUT: Duration = Duration::from_secs(120);

/// A stream and the largest message in both directions.
pub(crate) struct Channel(UnixStream, usize);

impl Channel {
    pub(crate) fn new(stream: UnixStream) -> io::Result<Self> {
        Self::with_limit(stream, MAX_MESSAGE)
    }

    pub(crate) fn with_limit(stream: UnixStream, largest: usize) -> io::Result<Self> {
        stream.set_write_timeout(Some(TIMEOUT))?;
        Ok(Self(stream, largest))
    }

    /// Receives the message that Builder sends without a request.
    pub(crate) fn begin<T: DeserializeOwned>(&mut self) -> Result<T, Failure> {
        let mut size = [0; 4];
        let deadline = Instant::now() + TIMEOUT;
        self.fill(&mut size, deadline)?;
        self.message(size, deadline)
    }

    /// Requests a stage and waits for its answer as long as the stage takes.
    pub(crate) fn ask<T: DeserializeOwned>(
        &mut self,
        request: &impl Serialize,
    ) -> Result<T, Failure> {
        if !self.is_open()? {
            return Err(Failure::new(UNAVAILABLE));
        }
        self.send(request)?;
        let mut size = [0; 4];
        let (first, rest) = size.split_at_mut(1);
        self.0.set_read_timeout(None)?;
        self.0.read_exact(first)?;
        // The stage is over now, so the rest of the message must follow soon.
        let deadline = Instant::now() + TIMEOUT;
        self.fill(rest, deadline)?;
        self.message(size, deadline)
    }

    /// Sends the last message. Builder does not have to keep its own direction open.
    pub(crate) fn finish(mut self, message: &impl Serialize) -> Result<(), Failure> {
        self.is_open()?;
        self.send(message)
    }

    /// Whether the other side can still send. Data that nobody has requested is an error.
    fn is_open(&mut self) -> Result<bool, Failure> {
        self.0.set_nonblocking(true)?;
        let result = self.0.read(&mut [0]);
        self.0.set_nonblocking(false)?;
        match result {
            Ok(0) => Ok(false),
            Ok(_) => Err(Failure::new(ARGUMENTS)),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => Ok(true),
            Err(error) => Err(error.into()),
        }
    }

    fn send(&mut self, message: &impl Serialize) -> Result<(), Failure> {
        let data = serde_json::to_vec(message).map_err(io::Error::from)?;
        let size = u32::try_from(data.len())
            .ok()
            .filter(|_| data.len() <= self.1)
            .ok_or_else(|| Failure::new(ARGUMENTS))?;
        let mut frame = size.to_be_bytes().to_vec();
        frame.extend(data);
        self.0.write_all(&frame)?;
        Ok(())
    }

    fn message<T: DeserializeOwned>(
        &mut self,
        size: [u8; 4],
        deadline: Instant,
    ) -> Result<T, Failure> {
        let size = u32::from_be_bytes(size) as usize;
        if size > self.1 {
            return Err(Failure::new(ARGUMENTS));
        }
        let mut data = vec![0; size];
        self.fill(&mut data, deadline)?;
        object(&data).ok_or_else(|| Failure::new(ARGUMENTS))
    }

    /// Like `read_exact`, but the time limit applies to all parts together.
    fn fill(&mut self, mut buffer: &mut [u8], deadline: Instant) -> io::Result<()> {
        while !buffer.is_empty() {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(io::ErrorKind::TimedOut.into());
            }
            self.0.set_read_timeout(Some(remaining))?;
            match self.0.read(buffer) {
                Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
                Ok(count) => buffer = &mut buffer[count..],
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }
}

/// Reads one JSON object. Its errors could quote the data, so there is only `None`.
pub(crate) fn object<T: DeserializeOwned>(data: &[u8]) -> Option<T> {
    // Without this check, an array could have the fields of a struct in their order.
    if data.starts_with(b"{") {
        serde_json::from_slice(data).ok()
    } else {
        None
    }
}

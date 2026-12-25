// SPDX-License-Identifier: GPL-3.0-or-later
//! The part of Python's `urllib.parse.urlsplit` that decides about recipe URLs.
//!
//! A general URL parser accepts and normalizes other input than Python does. This
//! port keeps oddities such as an unchecked port or an empty user name.
use std::net::Ipv6Addr;

use crate::error::Error;
use crate::fields::shaped;

/// Python's own messages can quote the URL with its credentials. All of them become
/// this one.
const MALFORMED: Error = Error::rule("Distribution URL is malformed");

/// Characters that compatibility normalization (NFKC) turns into text with one of
/// `/?#@:`. Python rejects them, because they could change the host later.
///
/// None of the five delimiters combines with other characters, so this list is
/// equivalent to normalizing. The differential tests derive it from Python.
const EXPANDING: [char; 19] = [
    '\u{2047}', '\u{2048}', '\u{2049}', '\u{2100}', '\u{2101}', '\u{2105}', '\u{2106}', '\u{2a74}',
    '\u{fe13}', '\u{fe16}', '\u{fe55}', '\u{fe56}', '\u{fe5f}', '\u{fe6b}', '\u{ff03}', '\u{ff0f}',
    '\u{ff1a}', '\u{ff1f}', '\u{ff20}',
];

/// The properties of a URL that recipes restrict. It lacks `Debug`, because the user
/// name may be private.
pub(crate) struct Url {
    /// In lowercase, or empty.
    pub(crate) scheme: String,
    /// Empty if absent, which Python's rules do not distinguish.
    pub(crate) username: String,
    /// Whether there is a host, but no password, query or fragment.
    pub(crate) plain: bool,
}

impl Url {
    pub(crate) fn split(text: &str) -> Result<Self, Error> {
        let text = text
            .trim_start_matches(|character: char| character <= ' ')
            .replace(['\t', '\r', '\n'], "");
        let (scheme, rest) = match text.split_once(':') {
            Some((scheme, rest)) if is_scheme(scheme) => (scheme, rest),
            _ => ("", text.as_str()),
        };
        let (authority, rest) = match rest.strip_prefix("//") {
            Some(rest) => rest.split_at(rest.find(['/', '?', '#']).unwrap_or(rest.len())),
            None => ("", rest),
        };
        let (userinfo, hostinfo) = authority.rsplit_once('@').unwrap_or(("", authority));
        let brackets_match = match (authority.contains('['), authority.contains(']')) {
            (false, false) => true,
            // Python also ends up here for brackets in the user name only.
            (true, true) => has_bracketed_host(hostinfo),
            _ => false,
        };
        if !brackets_match || authority.contains(EXPANDING) {
            return Err(MALFORMED);
        }
        let (username, password) = userinfo.split_once(':').unwrap_or((userinfo, ""));
        let (rest, fragment) = rest.split_once('#').unwrap_or((rest, ""));
        let query = rest.split_once('?').map_or("", |(_, query)| query);
        Ok(Self {
            scheme: scheme.to_ascii_lowercase(),
            username: username.to_owned(),
            plain: !host(hostinfo).is_empty()
                && password.is_empty()
                && query.is_empty()
                && fragment.is_empty(),
        })
    }
}

fn is_scheme(text: &str) -> bool {
    shaped(text, usize::MAX, u8::is_ascii_alphabetic, |byte| {
        byte.is_ascii_alphanumeric() || b"+-.".contains(byte)
    })
}

/// Returns the host without its port or brackets.
fn host(hostinfo: &str) -> &str {
    let (text, end) = match hostinfo.split_once('[') {
        Some((_, bracketed)) => (bracketed, ']'),
        None => (hostinfo, ':'),
    };
    text.split_once(end).map_or(text, |(host, _)| host)
}

/// Whether nothing but a port surrounds the brackets, and the host is an IPv6 or
/// future address.
fn has_bracketed_host(hostinfo: &str) -> bool {
    if let Some((before, bracketed)) = hostinfo.split_once('[') {
        let after = bracketed.split_once(']').map_or("", |(_, after)| after);
        if !before.is_empty() || !(after.is_empty() || after.starts_with(':')) {
            return false;
        }
    }
    let host = host(hostinfo);
    if let Some(future) = host.strip_prefix('v') {
        return future.split_once('.').is_some_and(|(version, address)| {
            shaped(
                version,
                usize::MAX,
                u8::is_ascii_hexdigit,
                u8::is_ascii_hexdigit,
            ) && !address.is_empty()
        });
    }
    // Ipv6Addr has the syntax of Python's ipaddress, except for the zone.
    let (address, zone) = match host.split_once('%') {
        Some((address, zone)) => (address, Some(zone)),
        None => (host, None),
    };
    address.parse::<Ipv6Addr>().is_ok()
        && zone.is_none_or(|zone| !zone.is_empty() && !zone.contains('%'))
}

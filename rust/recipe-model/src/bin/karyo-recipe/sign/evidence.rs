// SPDX-License-Identifier: GPL-3.0-or-later
//! What the output of GnuPG proves about a key, a signature and an exported keyring.

/// The packets of a secret key and a secret subkey in OpenPGP.
const SECRET_PACKETS: [u8; 2] = [5, 7];
/// The packet of a public primary key, with which every exported key begins.
const PRIMARY_PACKET: u8 = 6;
/// A signature, a user identity, a public subkey and a user attribute, which can follow.
const PUBLIC_PACKETS: [u8; 4] = [2, 13, 14, 17];
/// A part of the first line of an armored secret key.
const SECRET_ARMOR: &[u8] = b"PRIVATE KEY BLOCK";
/// Statuses of a signature that must not count, even if GnuPG calls it valid as well.
const REFUSED: [&str; 5] = ["BADSIG", "ERRSIG", "EXPSIG", "EXPKEYSIG", "REVKEYSIG"];

/// Whether this is a complete fingerprint in the form that GnuPG prints.
pub(super) fn is_fingerprint(text: &str) -> bool {
    matches!(text.len(), 40 | 64)
        && text
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'A'..=b'F'))
}

/// Whether a listing with colons has the primary key or a subkey with this fingerprint.
pub(super) fn lists(listing: &str, fingerprint: &str) -> bool {
    listing
        .lines()
        .filter(|line| line.starts_with("fpr:"))
        .any(|line| line.split(':').nth(9) == Some(fingerprint))
}

/// Whether the listing of a keyring has one public primary key, no secret key and all of
/// these fingerprints.
pub(super) fn identifies<'a>(
    listing: &str,
    mut fingerprints: impl Iterator<Item = &'a str>,
) -> bool {
    let count = |kind: &str| {
        listing
            .lines()
            .filter(|line| line.split(':').next() == Some(kind))
            .count()
    };
    count("pub") == 1
        && count("sec") == 0
        && count("ssb") == 0
        && fingerprints.all(|fingerprint| lists(listing, fingerprint))
}

/// Returns the fingerprint of the only valid signature if it binds the selected key.
///
/// The selected key can be the one that has signed, or the primary key of that subkey.
pub(super) fn signer(status: &str, selected: &str) -> Option<String> {
    let mut found = None;
    for line in status.lines() {
        let Some(line) = line.strip_prefix("[GNUPG:] ") else {
            continue;
        };
        let fields: Vec<&str> = line.split_whitespace().collect();
        match fields.as_slice() {
            ["VALIDSIG", signer, rest @ ..] => {
                let primary = rest.last().unwrap_or(signer);
                let bound = [*signer, *primary].contains(&selected);
                if found.is_some() || !bound || !is_fingerprint(signer) {
                    return None;
                }
                found = Some((*signer).to_owned());
            }
            [status, ..] if REFUSED.contains(status) => return None,
            _ => {}
        }
    }
    found
}

pub(super) enum Keyring {
    Public,
    Secret,
    /// Anything else, such as armored, damaged or empty data or several keys.
    Invalid,
}

/// Checks that an exported keyring has the packets of exactly one public key in binary form.
///
/// This does not look into the packets. GnuPG has to tell which key they describe.
pub(super) fn inspect(data: &[u8]) -> Keyring {
    if data
        .windows(SECRET_ARMOR.len())
        .any(|part| part == SECRET_ARMOR)
    {
        return Keyring::Secret;
    }
    let mut rest = data;
    let mut first = true;
    let mut valid = !data.is_empty();
    while !rest.is_empty() {
        let Some((tag, next)) = packet(rest) else {
            return Keyring::Invalid;
        };
        // A secret key is reported as such even behind other unexpected packets.
        if SECRET_PACKETS.contains(&tag) {
            return Keyring::Secret;
        }
        valid &= if first {
            tag == PRIMARY_PACKET
        } else {
            PUBLIC_PACKETS.contains(&tag)
        };
        first = false;
        rest = next;
    }
    if valid {
        Keyring::Public
    } else {
        Keyring::Invalid
    }
}

/// Returns the type of the first packet and the data after it, see RFC 9580, section 4.2.
/// Keys never have a partial or indeterminate length.
fn packet(data: &[u8]) -> Option<(u8, &[u8])> {
    let first = *data.first()?;
    if first & 0x80 == 0 {
        return None;
    }
    let (tag, start, length) = if first & 0x40 == 0 {
        let size = match first & 3 {
            0 => 1,
            1 => 2,
            2 => 4,
            _ => return None,
        };
        ((first >> 2) & 15, 1 + size, number(data.get(1..=size)?))
    } else {
        let (start, length) = match *data.get(1)? {
            short @ 0..=191 => (2, usize::from(short)),
            long @ 192..=223 => {
                let low = usize::from(*data.get(2)?);
                (3, (usize::from(long) - 192) * 256 + low + 192)
            }
            255 => (6, number(data.get(2..6)?)),
            _ => return None,
        };
        (first & 63, start, length)
    };
    Some((tag, data.get(start.checked_add(length)?..)?))
}

fn number(bytes: &[u8]) -> usize {
    bytes
        .iter()
        .fold(0, |value, byte| (value << 8) | usize::from(*byte))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn valid(signer: &str, primary: &str) -> String {
        format!("[GNUPG:] VALIDSIG {signer} 2026-01-01 1767225600 0 4 0 22 10 00 {primary}\n")
    }

    #[test]
    fn a_listing_names_primary_keys_and_subkeys() {
        let (primary, subkey) = ("A".repeat(40), "B".repeat(40));
        let listing = format!(
            "tru::1\npub:u:255:22:AAAA:1:::u:::scESC\nfpr:::::::::{primary}:\n\
             uid:u::::1::0::Example fpr:::::::::{0}:\nsub:u\nfpr:::::::::{subkey}:\nfpr:\n",
            "C".repeat(40)
        );
        assert!(lists(&listing, &primary) && lists(&listing, &subkey));
        assert!(!lists(&listing, &"C".repeat(40)));
        assert!(!lists(&listing, &primary[..16]));
        assert!(!lists("", &primary));
    }

    #[test]
    fn one_valid_signature_must_bind_the_selected_key() {
        let (primary, subkey, other) = ("A".repeat(40), "B".repeat(40), "C".repeat(64));
        let status = format!(
            "[GNUPG:] NEWSIG\n[GNUPG:] GOODSIG BBBB Example\n{}[GNUPG:] TRUST_ULTIMATE 0 pgp\n",
            valid(&subkey, &primary)
        );
        for selected in [&primary, &subkey] {
            assert_eq!(signer(&status, selected).as_ref(), Some(&subkey));
        }
        assert_eq!(signer(&status, &other), None);
        let direct = valid(&other, &other);
        assert_eq!(signer(&direct, &other).as_ref(), Some(&other));
        // Some versions could leave out the primary key.
        let short = format!("[GNUPG:] VALIDSIG {primary}");
        assert_eq!(signer(&short, &primary).as_ref(), Some(&primary));

        for refused in [
            String::new(),
            "[GNUPG:] VALIDSIG".to_owned(),
            format!("gpg: {}", valid(&subkey, &primary)),
            format!("[GNUPG:] GOODSIG {primary}"),
            status.repeat(2),
            valid(&"b".repeat(40), &primary),
            format!("{status}[GNUPG:] EXPKEYSIG BBBB Example\n"),
            format!("[GNUPG:] REVKEYSIG BBBB Example\n{status}"),
            format!("{status}[GNUPG:] BADSIG BBBB Example\n"),
        ] {
            assert_eq!(signer(&refused, &primary), None, "{refused}");
        }
    }

    #[test]
    fn an_exported_keyring_is_one_public_key() {
        let (primary, subkey, other) = ("A".repeat(40), "B".repeat(40), "C".repeat(40));
        let listing = format!(
            "pub:-:255:22:AAAA:1:::-:::scESC\nfpr:::::::::{primary}:\nuid:-::::1::0::sec:\n\
             sub:-\nfpr:::::::::{subkey}:\n"
        );
        let both = [primary.as_str(), subkey.as_str()];
        assert!(identifies(&listing, both.into_iter()));
        assert!(!identifies(&listing, [other.as_str()].into_iter()));
        assert!(!identifies(
            &listing,
            [&primary, &other].map(String::as_str).into_iter()
        ));
        for refused in [
            String::new(),
            listing.repeat(2),
            listing.replace("pub:", "sec:"),
            listing.replace("sub:", "ssb:"),
            format!("fpr:::::::::{primary}:\nfpr:::::::::{subkey}:\n"),
        ] {
            assert!(!identifies(&refused, both.into_iter()), "{refused}");
        }
    }

    #[test]
    fn only_the_packets_of_one_public_key_are_accepted() {
        // Old and new headers of a key, identities, signatures and subkeys.
        let public: &[&[u8]] = &[
            b"\x99\x00\x02kk",
            b"\xb4\x01u",
            b"\x88\x01s",
            b"\xb8\x01k",
            b"\xba\x00\x00\x00\x01k",
            b"\xcd\x02\x05\x07",
            b"\xce\xff\x00\x00\x00\x01k",
            &[&b"\xc2\xc0\x01"[..], &[7; 193]].concat(),
        ];
        let public = public.concat();
        assert!(matches!(inspect(&public), Keyring::Public));
        for minimal in [&b"\x98\x01k"[..], b"\xc6\x01k"] {
            assert!(matches!(inspect(minimal), Keyring::Public));
        }
        for refused in [
            &b""[..],
            b"synthetic",
            b"\0",
            b"\xff\xff\xff\xff",
            b"-----BEGIN PGP PUBLIC KEY BLOCK-----",
            // A signature, an identity or a subkey alone is no key.
            b"\x88\x01s",
            b"\xb4\x01u",
            b"\xb8\x01k",
            // The key must come first.
            b"\xb4\x01u\x98\x01k",
        ] {
            assert!(matches!(inspect(refused), Keyring::Invalid), "{refused:?}");
        }
        for secret in [
            &b"\x94\x01s"[..],
            b"\x9c\x01s",
            b"\xc5\x01s",
            b"\xc7\x01s",
            b"-----BEGIN PGP PRIVATE KEY BLOCK-----",
        ] {
            assert!(matches!(inspect(secret), Keyring::Secret));
            let hidden = [&public[..], secret].concat();
            assert!(matches!(inspect(&hidden), Keyring::Secret));
        }
        for damage in [
            &b"\x98"[..],
            b"\x98\x02k",
            b"\x9bk",
            b"\xc6\xe0k",
            b"\xc6\xff\x00",
            b"text",
            // Another key, literal data, and trust, which GnuPG never exports.
            b"\x98\x01k",
            b"\xcb\x01d",
            b"\xb0\x01t",
        ] {
            let damaged = [&public[..], damage].concat();
            assert!(matches!(inspect(&damaged), Keyring::Invalid), "{damage:?}");
        }
        let hidden = b"\x98\x01k\xcb\x01d\x94\x01s";
        assert!(matches!(inspect(hidden), Keyring::Secret));
    }
}

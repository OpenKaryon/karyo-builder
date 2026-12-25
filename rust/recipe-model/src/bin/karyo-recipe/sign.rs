// SPDX-License-Identifier: GPL-3.0-or-later
//! Decides about the signing of one repository and verifies its result.
//!
//! ```text
//! karyo-recipe sign-apt SNAPSHOT OUTPUT GNUPG_HOME
//! ```
//!
//! All paths are absolute and resolved. Builder performs each stage when this program
//! requests it, with messages as in the module `build::channel`:
//!
//! ```text
//! Builder                                      this program
//! {"fingerprint": KEY, "job": JOB,
//!  "builder_version": TEXT,
//!  "signer_sha256": DIGEST}                    {"stage": "keys"}
//! {"output": LISTING}                          {"stage": "capture"}
//! {"output": ""}                               {"stage": "clearsign"}
//! {"output": ""}                               {"stage": "verify-clearsigned"}
//! {"output": STATUS}                           {"stage": "detach-sign"}
//! {"output": ""}                               {"stage": "verify-detached"}
//! {"output": STATUS}                           {"stage": "export"}
//! {"output": ""}                               {"stage": "show-export"}
//! {"output": LISTING}                          {"stage": "version"}
//! {"output": TEXT}                             {"stage": "record", "manifest": TEXT,
//!                                               "checksums": TEXT}
//! {"output": ""}                               {"stage": "done"}
//! ```
//!
//! A request never has a command, an argument or a path: Builder alone knows how it runs
//! GnuPG, and this program never sees a passphrase or a secret key. `capture` copies the
//! snapshot to `OUTPUT/.partial-signing-JOB`, and Builder gives this directory its final
//! name after `done` and the success of this program. If a stage fails, Builder closes the
//! socket and keeps the directory as a failed attempt.
use std::ffi::{OsStr, OsString};
use std::fs::{self, File, Permissions};
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Component, Path, PathBuf};

use rustix::fs::FileType;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};

use super::build::channel::Channel;
use super::inputs::files::{transfer, Bounds, Directory, Fault};
use super::inputs::refused;
use super::{lexical, Failure, ARGUMENTS, DEFECT};

#[path = "sign/evidence.rs"]
mod evidence;
#[path = "sign/record.rs"]
mod record;

use evidence::{identifies, inspect, is_fingerprint, lists, signer, Keyring};
use record::{checksums, Manifest, Record, Signature, Signing, Validation};

/// The limit of a message. The signed manifest contains parts of the unsigned one.
const MAX_MESSAGE: usize = 256 * 1024 * 1024;
const MAX_MANIFEST: u64 = 64 * 1024 * 1024;
const MAX_KEYRING: u64 = 16 * 1024 * 1024;
const MAX_FILES: usize = 256 * 1024;
const MAX_DEPTH: usize = 128;

const REPOSITORY: &str = "repository";
const MANIFEST: &str = "manifest.json";
const UNSIGNED_MANIFEST: &str = "unsigned-manifest.json";
const CHECKSUMS: &str = "SHA256SUMS";
/// The only supported distribution, which is also a part of the following paths.
const CODENAME: &str = "trixie";
const RELEASE: &str = "dists/trixie/Release";
const CLEARSIGNED: &str = "dists/trixie/InRelease";
const DETACHED: &str = "dists/trixie/Release.gpg";
const KEYRING: &str = "archive-keyring.gpg";
/// Everything that signing adds to a repository.
const ADDED: [&str; 3] = [CLEARSIGNED, DETACHED, KEYRING];

const UNSIGNED: &str = "Signing requires a successful unsigned repository snapshot";
const MISMATCH: &str = "Repository snapshot no longer matches its manifest";
const LINK: &str = "Repository artifacts must not contain symlinks";
const SPECIAL: &str = "Repository artifacts must be regular files and directories";
const NAME: &str = "Repository file names must be UTF-8 text";
const LIMIT: &str = "Repository snapshot exceeds its limits";
const FINGERPRINT: &str = "Select a complete signing-key fingerprint";
const HOME: &str = "An explicit existing GnuPG home is required";
const KEY: &str = "The requested public signing key is unavailable";
const OUTSIDE: &str = "Signed output must be outside the unsigned snapshot";
const SEPARATE: &str = "Signing key storage and output must remain separate";
const CAPTURE: &str = "Repository changed during signing capture";
const DISTRIBUTION: &str = "Unknown repository distribution";
const NO_RELEASE: &str = "The repository has no Release index";
const OCCUPIED: &str = "The unsigned repository already contains signing output";
const BINDING: &str = "Signature does not bind the selected signing key";
const EXPORT: &str = "Signing changed the Release input or did not export its public key";
const SECRET: &str = "The exported keyring contains secret key material";
const IDENTITY: &str = "The exported keyring does not belong to the selected signing key";
const PAYLOAD: &str = "Signing changed an unsigned repository payload";
const VERSION: &str = "The selected GnuPG executable did not report its version";
const RECORDS: &str = "Signing records differ from the verified result";

/// What Builder has to do next. The order of the fields is part of the protocol.
#[derive(Serialize)]
#[serde(tag = "stage", rename_all = "kebab-case")]
enum Request<'a> {
    Keys,
    Capture,
    Clearsign,
    VerifyClearsigned,
    DetachSign,
    VerifyDetached,
    Export,
    ShowExport,
    Version,
    Record {
        manifest: &'a str,
        checksums: &'a str,
    },
    Done,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Selection {
    fingerprint: String,
    job: String,
    builder_version: String,
    signer_sha256: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Answer {
    output: String,
}

pub(super) fn run(args: &[OsString], stream: UnixStream) -> Result<(), Failure> {
    let places = Places::parse(args)?;
    let mut channel = Channel::with_limit(stream, MAX_MESSAGE)?;
    let selection: Selection = channel.begin()?;
    if !is_job(&selection.job) || !is_digest(&selection.signer_sha256) {
        return Err(Failure::new(ARGUMENTS));
    }
    let snapshot = Snapshot::read(&places.snapshot)?;
    let key = selection.fingerprint.as_str();
    require(is_fingerprint(key), FINGERPRINT)?;
    require(fs::metadata(&places.keys)?.is_dir(), HOME)?;
    let listing = ask(&mut channel, &Request::Keys)?;
    require(lists(&listing, key), KEY)?;
    places.check()?;

    ask(&mut channel, &Request::Capture)?;
    let name = format!(".partial-signing-{}", selection.job);
    let staged = Directory::open(&places.output.join(name))?;
    require(inventory(&staged, CAPTURE)? == snapshot.files, CAPTURE)?;
    let (configuration, inputs) = snapshot.origin()?;
    let release = find(&snapshot.files, RELEASE).ok_or_else(|| Failure::new(NO_RELEASE))?;
    // GnuPG would refuse to replace these, but nothing would tell the reason.
    let occupied = ADDED
        .iter()
        .any(|name| find(&snapshot.files, name).is_some());
    require(!occupied, OCCUPIED)?;

    let mut signatures = Vec::new();
    for (sign, verify, file) in [
        (Request::Clearsign, Request::VerifyClearsigned, CLEARSIGNED),
        (Request::DetachSign, Request::VerifyDetached, DETACHED),
    ] {
        ask(&mut channel, &sign)?;
        let status = ask(&mut channel, &verify)?;
        signatures.push(Signature {
            file: file.to_owned(),
            signing_fingerprint: signer(&status, key).ok_or_else(|| Failure::new(BINDING))?,
        });
    }
    ask(&mut channel, &Request::Export)?;

    let files = inventory(&staged, PAYLOAD)?;
    require(find(&files, RELEASE) == Some(release), EXPORT)?;
    check_keyring(&staged, &files)?;
    let payload = files
        .iter()
        .filter(|record| !ADDED.contains(&record.file.as_str()));
    require(payload.eq(&snapshot.files), PAYLOAD)?;
    let complete = ADDED.iter().all(|name| find(&files, name).is_some());
    require(complete, BINDING)?;
    let listing = ask(&mut channel, &Request::ShowExport)?;
    // A consumer needs the selected key as well as the subkeys that have really signed.
    let signers = signatures
        .iter()
        .map(|signature| signature.signing_fingerprint.as_str());
    require(identifies(&listing, signers.chain([key])), IDENTITY)?;
    // GnuPG must have read the same keyring that the manifest records.
    check_keyring(&staged, &files)?;
    // Image capture keeps these modes, and the sandbox user of APT reads its copy, so they
    // must not follow the umask. The enclosing result and its records still do.
    publish(&staged.enter(OsStr::new(REPOSITORY))?)?;
    snapshot.keep(&staged)?;

    let version = ask(&mut channel, &Request::Version)?;
    let version = version.lines().next().unwrap_or_default();
    require(!version.is_empty(), VERSION)?;
    let manifest = Manifest {
        schema: 1,
        kind: "signed-apt-repository",
        status: "success",
        signatures: "verified",
        builder_version: &selection.builder_version,
        signer_sha256: &selection.signer_sha256,
        native_signer_sha256: &own_digest()?,
        unsigned_manifest_sha256: &snapshot.sha256,
        configuration,
        inputs,
        signing: Signing {
            requested_fingerprint: key,
            signatures: &signatures,
            gpg_version: version,
            private_keys_in_output: false,
        },
        validation: Validation {
            release_signatures: "passed",
            apt_install: "not-run",
        },
        files: &files,
    };
    let manifest = manifest.text().map_err(|_| Failure::new(DEFECT))?;
    let sha256 = digest(&manifest);
    let records = [
        (UNSIGNED_MANIFEST, snapshot.sha256.as_str()),
        (MANIFEST, sha256.as_str()),
    ];
    let checksums = checksums(&files, records);
    let request = Request::Record {
        manifest: &manifest,
        checksums: &checksums,
    };
    ask(&mut channel, &request)?;
    check_records(&staged, &manifest, &checksums)?;
    channel.finish(&Request::Done)
}

fn ask(channel: &mut Channel, request: &Request) -> Result<String, Failure> {
    let answer: Answer = channel.ask(request)?;
    Ok(answer.output)
}

fn require(valid: bool, message: &str) -> Result<(), Failure> {
    if valid {
        Ok(())
    } else {
        Err(Failure::new(message))
    }
}

struct Places {
    snapshot: PathBuf,
    output: PathBuf,
    keys: PathBuf,
}

impl Places {
    /// Accepts only paths whose parts can be compared.
    fn parse(args: &[OsString]) -> Result<Self, Failure> {
        let [snapshot, output, keys] = args else {
            return Err(Failure::new(ARGUMENTS));
        };
        let resolved = |path: &OsString| {
            let path = lexical(path);
            let parents = path.components().any(|part| part == Component::ParentDir);
            require(path.is_absolute() && !parents, ARGUMENTS).map(|()| path)
        };
        Ok(Self {
            snapshot: resolved(snapshot)?,
            output: resolved(output)?,
            keys: resolved(keys)?,
        })
    }

    fn check(&self) -> Result<(), Failure> {
        require(!overlap(&self.output, &self.snapshot), OUTSIDE)?;
        require(!overlap(&self.output, &self.keys), SEPARATE)
    }
}

fn overlap(first: &Path, second: &Path) -> bool {
    first.starts_with(second) || second.starts_with(first)
}

/// The unsigned repository, whose files matched its manifest.
struct Snapshot {
    manifest: File,
    raw: Vec<u8>,
    sha256: String,
    files: Vec<Record>,
}

#[derive(Deserialize)]
struct Status {
    schema: u64,
    kind: String,
    status: String,
    signatures: String,
}

#[derive(Deserialize)]
struct Contents {
    files: Vec<Record>,
}

#[derive(Deserialize)]
struct Origin<'a> {
    #[serde(borrow)]
    configuration: &'a RawValue,
    #[serde(borrow)]
    inputs: &'a RawValue,
}

#[derive(Deserialize)]
struct Configuration {
    codename: String,
}

const MANIFEST_BOUNDS: Bounds = Bounds {
    largest: MAX_MANIFEST,
    ..Bounds::NONE
};

impl Snapshot {
    fn read(path: &Path) -> Result<Self, Failure> {
        let folder = Directory::open(path)?;
        let mut raw = Vec::new();
        let (manifest, identity) = folder
            .regular(OsStr::new(MANIFEST))
            .and_then(|file| {
                let identity = transfer(&file, &mut raw, &MANIFEST_BOUNDS)?;
                Ok((file, identity))
            })
            .map_err(|fault| refused(fault, UNSIGNED))?;
        let status: Status = object(&raw).ok_or_else(|| Failure::new(UNSIGNED))?;
        let unsigned = status.schema == 1
            && status.kind == "apt-repository"
            && status.status == "success"
            && status.signatures == "absent";
        require(unsigned, UNSIGNED)?;
        let contents: Contents = object(&raw).ok_or_else(|| Failure::new(MISMATCH))?;
        let mut files = contents.files;
        files.sort_by(|first, second| first.file.cmp(&second.file));
        require(inventory(&folder, MISMATCH)? == files, MISMATCH)?;
        Ok(Self {
            manifest,
            raw,
            sha256: identity.sha256,
            files,
        })
    }

    /// Returns the parts of the manifest that the signed one repeats.
    fn origin(&self) -> Result<(&RawValue, &RawValue), Failure> {
        let origin: Origin = object(&self.raw).ok_or_else(|| Failure::new(UNSIGNED))?;
        let configuration: Option<Configuration> = object(origin.configuration.get().as_bytes());
        let known = configuration.is_some_and(|value| value.codename == CODENAME);
        require(known, DISTRIBUTION)?;
        Ok((origin.configuration, origin.inputs))
    }

    /// Copies exactly the manifest that has been checked.
    fn keep(&self, staged: &Directory) -> Result<(), Failure> {
        let name = OsStr::new(UNSIGNED_MANIFEST);
        staged
            .store(name, &self.manifest, &MANIFEST_BOUNDS, &self.sha256)
            .map_err(|fault| refused(fault, MISMATCH))?;
        Ok(())
    }
}

/// Reads one JSON object. Its errors could quote the data, so there is only `None`.
fn object<'a, T: Deserialize<'a>>(data: &'a [u8]) -> Option<T> {
    // Without this check, an array could have the fields of a struct in their order.
    if data.trim_ascii_start().starts_with(b"{") {
        serde_json::from_slice(data).ok()
    } else {
        None
    }
}

/// Lists all files of the repository in a snapshot or a result, sorted by their path.
/// Without a repository there are none, which no manifest of a real one matches.
fn inventory(folder: &Directory, changed: &str) -> Result<Vec<Record>, Failure> {
    let mut records = Vec::new();
    let name = OsStr::new(REPOSITORY);
    match folder.kind(name) {
        Ok(FileType::Directory) => walk(&folder.enter(name)?, "", 0, changed, &mut records)?,
        Ok(FileType::Symlink) => return Err(Failure::new(LINK)),
        Ok(_) => return Err(Failure::new(SPECIAL)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    // The bytes of UTF-8 have the same order as the characters that Python compares.
    records.sort_by(|first, second| first.file.cmp(&second.file));
    Ok(records)
}

fn walk(
    directory: &Directory,
    prefix: &str,
    depth: usize,
    changed: &str,
    records: &mut Vec<Record>,
) -> Result<(), Failure> {
    require(depth <= MAX_DEPTH, LIMIT)?;
    for name in directory.names()? {
        let kind = directory.kind(&name)?;
        require(kind != FileType::Symlink, LINK)?;
        let file = name.to_str().ok_or_else(|| Failure::new(NAME))?;
        let file = format!("{prefix}{file}");
        match kind {
            FileType::Directory => {
                let folder = directory.enter(&name)?;
                walk(&folder, &format!("{file}/"), depth + 1, changed, records)?;
            }
            FileType::RegularFile => {
                require(records.len() < MAX_FILES, LIMIT)?;
                let identity = directory
                    .regular(&name)
                    .and_then(|file| transfer(&file, io::sink(), &Bounds::NONE))
                    .map_err(|fault| refused(fault, changed))?;
                records.push(Record {
                    file,
                    sha256: identity.sha256,
                    bytes: identity.bytes,
                });
            }
            _ => return Err(Failure::new(SPECIAL)),
        }
    }
    Ok(())
}

fn find<'a>(files: &'a [Record], name: &str) -> Option<&'a Record> {
    files
        .binary_search_by(|record| record.file.as_str().cmp(name))
        .ok()
        .map(|index| &files[index])
}

/// Requires that the recorded keyring still exists and has the form of one public key.
fn check_keyring(staged: &Directory, files: &[Record]) -> Result<(), Failure> {
    let recorded = find(files, KEYRING)
        .filter(|record| record.bytes > 0)
        .ok_or_else(|| Failure::new(EXPORT))?;
    let bounds = Bounds {
        largest: MAX_KEYRING,
        ..Bounds::NONE
    };
    let mut data = Vec::new();
    let identity = staged
        .enter(OsStr::new(REPOSITORY))?
        .regular(OsStr::new(KEYRING))
        .and_then(|file| transfer(&file, &mut data, &bounds))
        .map_err(|fault| refused(fault, EXPORT))?;
    require(identity.sha256 == recorded.sha256, EXPORT)?;
    match inspect(&data) {
        Keyring::Public => Ok(()),
        Keyring::Secret => Err(Failure::new(SECRET)),
        Keyring::Invalid => Err(Failure::new(EXPORT)),
    }
}

/// Makes a verified repository readable for every user.
fn publish(directory: &Directory) -> Result<(), Failure> {
    for name in directory.names()? {
        if directory.kind(&name)? == FileType::Directory {
            publish(&directory.enter(&name)?)?;
        } else {
            let file = directory
                .regular(&name)
                .map_err(|fault| refused(fault, PAYLOAD))?;
            file.set_permissions(Permissions::from_mode(0o644))?;
        }
    }
    Ok(directory.open_to_everyone()?)
}

/// Requires that the result has exactly the requested records and nothing else.
fn check_records(staged: &Directory, manifest: &str, checksums: &str) -> Result<(), Failure> {
    // These are in the order of their bytes.
    let expected = [CHECKSUMS, MANIFEST, REPOSITORY, UNSIGNED_MANIFEST];
    require(staged.names()? == expected, RECORDS)?;
    for (name, text) in [(MANIFEST, manifest), (CHECKSUMS, checksums)] {
        let identity = staged
            .regular(OsStr::new(name))
            .and_then(|file| transfer(&file, io::sink(), &Bounds::NONE))
            .map_err(|fault| refused(fault, RECORDS))?;
        require(identity.sha256 == digest(text), RECORDS)?;
    }
    Ok(())
}

/// Returns the checksum of the file that this process runs, even if it was replaced.
fn own_digest() -> Result<String, Failure> {
    let program = File::open("/proc/self/exe").map_err(Fault::from);
    program
        .and_then(|file| transfer(&file, io::sink(), &Bounds::NONE))
        .map(|identity| identity.sha256)
        .map_err(|fault| refused(fault, DEFECT))
}

fn digest(text: &str) -> String {
    format!("{:x}", Sha256::digest(text))
}

fn is_digest(text: &str) -> bool {
    text.len() == 64 && text.bytes().all(is_hex)
}

fn is_hex(byte: u8) -> bool {
    matches!(byte, b'0'..=b'9' | b'a'..=b'f')
}

/// Whether this has the format `20260101T000000Z-0a1b2c3d`.
fn is_job(text: &str) -> bool {
    text.len() == 25
        && text.bytes().enumerate().all(|(index, byte)| match index {
            8 => byte == b'T',
            15 => byte == b'Z',
            16 => byte == b'-',
            17.. => is_hex(byte),
            _ => byte.is_ascii_digit(),
        })
}

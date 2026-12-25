// SPDX-License-Identifier: GPL-3.0-or-later
//! Controls the stages of one distribution build and checks their results.
//!
//! ```text
//! karyo-recipe build-flow WORKSPACE OUTPUT WORK_ROOT GNUPG_HOME
//! ```
//!
//! All paths are absolute and resolved; only the name of the workspace itself must still
//! be free. Builder performs each stage when this program requests it. Both directions of
//! the socket pair at standard output carry the messages that the module `channel`
//! describes:
//!
//! ```text
//! Builder                               this program
//! {"configuration_sha256": DIGEST}      {"stage": "fetch"}
//! {"configuration_sha256": DIGEST}      {"stage": "prepare", "sha256": DIGEST}
//! {"ok": true}                          {"stage": "repository"}
//! {"ok": true}                          {"stage": "sign", "snapshot": NAME}
//! {"ok": true}                          {"stage": "image", "snapshot": NAME,
//!                                        "sha256": DIGEST, "revision": COMMIT}
//! {"ok": true}                          {"stage": "done"}
//! ```
//!
//! The first digest is that of the recipe which Builder has validated, and the second that
//! of the recipe which it has captured. The other digests are those of the capture manifest
//! and of the manifest of the signed repository.
//!
//! A stage that fails has no answer: Builder closes the socket, and no further stage
//! follows. The workspace always remains, because it has the inputs and logs of the
//! failure. This program receives no key, no fingerprint and no part of the recipe.
use std::ffi::OsString;
use std::os::unix::net::UnixStream;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{Failure, ARGUMENTS};

#[path = "build/channel.rs"]
pub(super) mod channel;
#[path = "build/placement.rs"]
mod placement;
#[path = "build/workspace.rs"]
mod workspace;

use channel::Channel;
use placement::Paths;
use workspace::{incomplete, Folder};

/// The limit of the manifests, which list every file of a stage.
const MAX_MANIFEST: u64 = 64 * 1024 * 1024;
/// The limit of `build.json`, which has only a few short fields.
const MAX_PLAN: u64 = 64 * 1024;

const CHANGED: &str = "Distribution configuration changed after build preflight";

/// What Builder has to do next. The order of the fields is part of the protocol.
#[derive(Serialize)]
#[serde(tag = "stage", rename_all = "lowercase")]
enum Request<'a> {
    Fetch,
    Prepare {
        sha256: &'a str,
    },
    Repository,
    Sign {
        snapshot: &'a str,
    },
    Image {
        snapshot: &'a str,
        sha256: &'a str,
        revision: &'a str,
    },
    Done,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Configuration {
    configuration_sha256: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Completed {
    ok: bool,
}

/// The part of `build.json` that later stages depend on.
#[derive(Deserialize)]
struct Plan {
    revision: String,
    /// The capture that the plans were made from.
    input_manifest_sha256: Option<String>,
}

pub(super) fn run(args: &[OsString], stream: UnixStream) -> Result<(), Failure> {
    let paths = Paths::parse(args)?;
    let mut channel = Channel::new(stream)?;
    let validated: Configuration = channel.begin()?;
    if validated.configuration_sha256.len() != 64 || !is_hex(&validated.configuration_sha256) {
        return Err(Failure::new(ARGUMENTS));
    }
    // Later stages have the same rules, but would leave partial results.
    paths.check()?;
    let workspace = Folder::workspace(&paths.workspace)?;

    let captured: Configuration = channel.ask(&Request::Fetch)?;
    if captured.configuration_sha256 != validated.configuration_sha256 {
        return Err(Failure::new(CHANGED));
    }
    let manifest = workspace
        .enter("inputs")?
        .read("capture.json", MAX_MANIFEST)?;
    let capture = digest(&manifest);

    perform(&mut channel, &Request::Prepare { sha256: &capture })?;
    let plan = workspace.enter("prepared")?.read("build.json", MAX_PLAN)?;
    let revision = revision(&plan, &capture)?;

    workspace.create("unsigned")?;
    perform(&mut channel, &Request::Repository)?;
    let (unsigned, _) = result(&workspace, "unsigned")?;

    workspace.create("signed")?;
    let request = Request::Sign {
        snapshot: &unsigned,
    };
    perform(&mut channel, &request)?;
    let (signed, manifest) = result(&workspace, "signed")?;

    let request = Request::Image {
        snapshot: &signed,
        sha256: &digest(&manifest),
        revision: &revision,
    };
    perform(&mut channel, &request)?;
    channel.finish(&Request::Done)
}

fn perform(channel: &mut Channel, request: &Request) -> Result<(), Failure> {
    let answer: Completed = channel.ask(request)?;
    if answer.ok {
        Ok(())
    } else {
        Err(Failure::new(ARGUMENTS))
    }
}

/// Returns the name and the manifest of the only complete result of a stage.
fn result(workspace: &Folder, stage: &str) -> Result<(String, Vec<u8>), Failure> {
    let stage = workspace.enter(stage)?;
    let name = stage.only_directory()?;
    let result = stage.enter(&name)?;
    if !result.has("manifest.json")? {
        return Err(incomplete());
    }
    let manifest = result.read("manifest.json", MAX_MANIFEST)?;
    Ok((name, manifest))
}

/// Returns the commit of the prepared source, in the format that the capture accepts.
fn revision(plan: &[u8], capture: &str) -> Result<String, Failure> {
    let plan: Plan = channel::object(plan).ok_or_else(incomplete)?;
    let origin = plan.input_manifest_sha256;
    if (40..=64).contains(&plan.revision.len())
        && is_hex(&plan.revision)
        && origin.is_none_or(|origin| origin == capture)
    {
        Ok(plan.revision)
    } else {
        Err(incomplete())
    }
}

fn is_hex(text: &str) -> bool {
    text.bytes()
        .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn digest(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

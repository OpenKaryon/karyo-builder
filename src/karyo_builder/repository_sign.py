# SPDX-License-Identifier: GPL-3.0-or-later
"""Sign a verified repository using an explicitly selected local GnuPG context."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from . import __version__
from .cli import command, discard_success, sha256
from .repository import file_inventory


def sign_repository(args):
    source = Path(args.snapshot).resolve(strict=True)
    raw = (source / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if (manifest.get("schema"), manifest.get("kind"), manifest.get("status"), manifest.get("signatures")) != (
            1, "apt-repository", "success", "absent"):
        raise ValueError("Signing requires a successful unsigned repository snapshot")
    original = file_inventory(source / "repository")
    if original != sorted(manifest["files"], key=lambda item: item["file"]):
        raise ValueError("Repository snapshot no longer matches its manifest")
    fingerprint = args.key.upper()
    if not re.fullmatch(r"[A-F0-9]{40}|[A-F0-9]{64}", fingerprint):
        raise ValueError("Select a complete signing-key fingerprint")
    home = Path(args.gnupg_home).resolve(strict=True)
    if not home.is_dir():
        raise ValueError("An explicit existing GnuPG home is required")
    gpg = shutil.which(args.gpg)
    if gpg is None:
        raise ValueError("The selected GnuPG executable is unavailable")
    prefix = [gpg, "--homedir", str(home), "--batch", "--no-tty", "--pinentry-mode", "error"]
    keys = command([*prefix, "--with-colons", "--fingerprint", "--list-keys", fingerprint])
    if fingerprint not in {line.split(":")[9] for line in keys.splitlines() if line.startswith("fpr:")}:
        raise ValueError("The requested public signing key is unavailable")
    output = Path(args.output).resolve()
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("Signed output must be outside the unsigned snapshot")
    if home.is_relative_to(output) or output.is_relative_to(home):
        raise ValueError("Signing key storage and output must remain separate")
    output.mkdir(parents=True, exist_ok=True)
    job = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    staged = output / (".partial-signing-" + job)
    staged.mkdir()
    try:
        target = staged / "repository"
        shutil.copytree(source / "repository", target)
        if file_inventory(target) != original:
            raise ValueError("Repository changed during signing capture")
        codename = manifest["configuration"]["codename"]
        if codename != "trixie":
            raise ValueError("Unknown repository distribution")
        release = target / "dists" / codename / "Release"
        if not release.is_file():
            raise ValueError("The repository has no Release index")
        release_hash = sha256(release)
        signed = []
        for name, mode in (("InRelease", "--clearsign"), ("Release.gpg", "--detach-sign")):
            artifact = release.with_name(name)
            command([*prefix, "--local-user", fingerprint, "--output", str(artifact), mode, str(release)])
            status = command([*prefix, "--status-fd=1", "--verify", str(artifact), *(
                [str(release)] if name == "Release.gpg" else [])])
            rows = [line.split() for line in status.splitlines() if line.startswith("[GNUPG:] VALIDSIG ")]
            if len(rows) != 1 or fingerprint not in (rows[0][2], rows[0][-1]):
                raise ValueError("Signature does not bind the selected signing key")
            signed.append({"file": artifact.relative_to(target).as_posix(), "signing_fingerprint": rows[0][2]})
        keyring = target / "archive-keyring.gpg"
        command([*prefix, "--output", str(keyring), "--export", fingerprint])
        if not keyring.is_file() or keyring.stat().st_size == 0 or sha256(release) != release_hash:
            raise ValueError("Signing changed the Release input or did not export its public key")
        expected = {item["file"]: item for item in original}
        artifacts = file_inventory(target)
        if {item["file"]: item for item in artifacts if item["file"] in expected} != expected:
            raise ValueError("Signing changed an unsigned repository payload")
        # Image capture keeps these modes and APT's sandbox user reads its copy, so they
        # must not follow the umask. The enclosing result and its records still do.
        for path in (target, *target.rglob("*")):
            path.chmod(0o755 if path.is_dir() else 0o644)
        (staged / "unsigned-manifest.json").write_bytes(raw)
        result = {"schema": 1, "kind": "signed-apt-repository", "status": "success", "signatures": "verified",
                  "builder_version": __version__, "signer_sha256": sha256(Path(__file__)),
                  "unsigned_manifest_sha256": hashlib.sha256(raw).hexdigest(),
                  "configuration": manifest["configuration"], "inputs": manifest["inputs"],
                  "signing": {"requested_fingerprint": fingerprint, "signatures": signed,
                              "gpg_version": command([gpg, "--version"]).splitlines()[0],
                              "private_keys_in_output": False},
                  "validation": {"release_signatures": "passed", "apt_install": "not-run"}, "files": artifacts}
        (staged / "manifest.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        checksums = [f'{item["sha256"]}  repository/{item["file"]}' for item in artifacts]
        checksums.append(sha256(staged / "unsigned-manifest.json") + "  unsigned-manifest.json")
        checksums.append(sha256(staged / "manifest.json") + "  manifest.json")
        (staged / "SHA256SUMS").write_text("\n".join(checksums) + "\n", encoding="utf-8")
        staged.rename(output / ("karyo-signed-repository-" + job))
    except BaseException:
        # An interruption after the final rename finds nothing staged: that result is complete.
        if staged.exists():
            discard_success(staged)
            staged.rename(output / (".failed-signing-" + job))
        raise
    print(f"Signed repository and verification record: {output / ('karyo-signed-repository-' + job)}")
    return 0

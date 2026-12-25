# SPDX-License-Identifier: GPL-3.0-or-later
"""Sign a verified repository using an explicitly selected local GnuPG context.

The packaged recipe program decides and verifies, see native_sign.py. This module runs the
fixed GnuPG commands and keeps the files of a successful, failed or interrupted attempt.
"""
from datetime import datetime, timezone
from pathlib import Path
import shutil
import uuid

from . import __version__
from .cli import command, discard_success, sha256
from .native_sign import coordinate


class _Stages:
    """What the program can ask for. None of it depends on the text of a request."""

    def __init__(self, source, staged, gpg, home, fingerprint):
        self.source, self.staged, self.gpg, self.home = source, staged, gpg, home
        self.fingerprint = fingerprint
        self.executable = None
        self.created = False
        self.repository = staged / "repository"
        # The program refuses any other distribution before the first signature.
        self.release = self.repository / "dists/trixie/Release"
        self.keyring = self.repository / "archive-keyring.gpg"

    def functions(self):
        inline, detached = (self.release.with_name(name) for name in ("InRelease", "Release.gpg"))
        return {
            "keys": self.keys,
            "capture": self.capture,
            "clearsign": lambda: self.sign("--clearsign", inline),
            "verify-clearsigned": lambda: self.verify(inline),
            "detach-sign": lambda: self.sign("--detach-sign", detached),
            "verify-detached": lambda: self.verify(detached, self.release),
            "export": self.export,
            "show-export": self.show_export,
            "version": lambda: command([self.executable, "--version"]),
            "record": self.record}

    def run(self, *arguments):
        return command([self.executable, "--homedir", str(self.home), "--batch", "--no-tty",
                        "--pinentry-mode", "error", *map(str, arguments)])

    def keys(self):
        self.executable = shutil.which(self.gpg)
        if self.executable is None:
            raise ValueError("The selected GnuPG executable is unavailable")
        return self.run("--with-colons", "--fingerprint", "--with-subkey-fingerprint", "--list-keys", self.fingerprint)

    def capture(self):
        self.staged.parent.mkdir(parents=True, exist_ok=True)
        self.staged.mkdir()
        self.created = True
        shutil.copytree(self.source / "repository", self.repository)

    def sign(self, mode, artifact):
        self.run("--local-user", self.fingerprint, "--output", artifact, mode, self.release)

    def verify(self, *files):
        return self.run("--status-fd=1", "--verify", *files)

    def export(self):
        self.run("--output", self.keyring, "--export", self.fingerprint)

    def show_export(self):
        """List the keys of the exported file itself. This does not import them."""
        return self.run("--with-colons", "--with-subkey-fingerprint", "--show-keys", self.keyring)

    def record(self, manifest, checksums):
        (self.staged / "manifest.json").write_text(manifest, encoding="utf-8")
        (self.staged / "SHA256SUMS").write_text(checksums, encoding="utf-8")


def sign_repository(args):
    source = Path(args.snapshot).resolve(strict=True)
    home, output = Path(args.gnupg_home).resolve(), Path(args.output).resolve()
    fingerprint = args.key.upper()
    job = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    # The program finds the copy below the same name.
    staged = output / (".partial-signing-" + job)
    final = output / ("karyo-signed-repository-" + job)
    stages = _Stages(source, staged, args.gpg, home, fingerprint)
    try:
        coordinate(source, output, home, {
            "fingerprint": fingerprint, "job": job, "builder_version": __version__,
            "signer_sha256": sha256(Path(__file__))}, stages.functions())
        staged.rename(final)
    except BaseException:
        # An interruption after the final rename finds nothing staged: that result is complete.
        if stages.created and staged.exists():
            discard_success(staged)
            staged.rename(output / (".failed-signing-" + job))
        raise
    print(f"Signed repository and verification record: {final}")
    return 0

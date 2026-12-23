# SPDX-License-Identifier: GPL-3.0-or-later
"""Reject inconsistent native build receipts before publishing them."""
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder.source_package import build_source_package, validate_receipt, validate_source_image
from test_recipe import mode, mounts


class SourceReceiptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.spec = {"source": {"version": "1.0-1"},
                     "patches": [{"file": "one.patch"}, {"file": "two.patch"}],
                     "build": {"revision": "qa1", "binaries": ["fixture"], "distribution": "trixie"}}
        (self.root / "distribution.json").write_text(json.dumps({
            "ID": "debian", "VERSION_ID": "13", "VERSION_CODENAME": "trixie"}))
        artifacts = []
        for name in ("fixture.deb", "fixture.buildinfo", "fixture.changes"):
            data = ("fixture " + name).encode()
            (self.root / name).write_bytes(data)
            record = {"file": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            if name.endswith(".deb"):
                record["package"] = "fixture"
            artifacts.append(record)
        self.receipt = {"version": "1.0-1+qa1", "patch_order": ["karyo-001-one.patch", "karyo-002-two.patch"],
                        "binaries": {"fixture": "fixture.deb"}, "artifacts": artifacts}

    def test_complete_receipt_matches_captured_recipe(self):
        artifacts, distro = validate_receipt(self.receipt, self.spec, self.root)
        self.assertEqual(artifacts, self.receipt["artifacts"])
        self.assertEqual(distro["ID"], "debian")

    def test_native_i386_receipt_cannot_substitute_amd64_packages(self):
        self.spec["build"]["architecture"] = "i386"
        with self.assertRaisesRegex(ValueError, "architecture"):
            validate_receipt(self.receipt, self.spec, self.root)
        self.receipt["architecture"] = "i386"
        with self.assertRaisesRegex(ValueError, "architecture"):
            validate_receipt(self.receipt, self.spec, self.root)
        self.receipt["artifacts"][0]["architecture"] = "amd64"
        with self.assertRaisesRegex(ValueError, "architecture"):
            validate_receipt(self.receipt, self.spec, self.root)
        self.receipt["artifacts"][0]["architecture"] = "i386"
        validate_receipt(self.receipt, self.spec, self.root)
        self.receipt["artifacts"][0]["architecture"] = "all"
        validate_receipt(self.receipt, self.spec, self.root)

    def test_source_image_must_match_native_recipe_architecture(self):
        image = {"Id": "sha256:" + "a" * 64, "Os": "linux", "Architecture": "386"}
        self.assertEqual(validate_source_image(image, "i386"), image["Id"])
        for architecture in ("amd64", "arm64", "all"):
            with self.subTest(architecture=architecture), self.assertRaises(ValueError):
                validate_source_image(image, architecture)
        image["Architecture"] = "amd64"
        self.assertEqual(validate_source_image(image, "amd64"), image["Id"])
        image["Os"] = "windows"
        with self.assertRaises(ValueError):validate_source_image(image, "amd64")

    def test_inconsistent_receipts_are_rejected(self):
        variants = []
        for key, value in (("version", "2.0-1+qa1"), ("patch_order", []),
                           ("binaries", {"fixture": "different.deb"})):
            item = copy.deepcopy(self.receipt)
            item[key] = value
            variants.append(item)
        item = copy.deepcopy(self.receipt)
        item["artifacts"].append(item["artifacts"][0])
        variants.append(item)
        item = copy.deepcopy(self.receipt)
        item["artifacts"].pop()
        variants.append(item)
        item = copy.deepcopy(self.receipt)
        item["artifacts"][0]["file"] = "../fixture.deb"
        variants.append(item)
        item = copy.deepcopy(self.receipt)
        item["artifacts"][1]["package"] = "invented"
        variants.append(item)
        for item in variants:
            with self.subTest(item=item), self.assertRaises(ValueError):
                validate_receipt(item, self.spec, self.root)

    def test_modified_artifact_is_rejected(self):
        (self.root / "fixture.deb").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            validate_receipt(self.receipt, self.spec, self.root)

    def test_foreign_distribution_receipt_is_rejected(self):
        (self.root / "distribution.json").write_text(json.dumps({
            "ID": "ubuntu", "VERSION_ID": "26.04", "VERSION_CODENAME": "resolute"}))
        with self.assertRaisesRegex(ValueError, "different distribution"):
            validate_receipt(self.receipt, self.spec, self.root)

    def build(self, output, interrupted=None, status=0):
        """Run the host stage with a stand-in for the container's /output writes."""
        write_text, rename = Path.write_text, Path.rename

        def capture(recipe, inputs):
            inputs.mkdir()
            (inputs / "original-recipe.json").write_bytes(b"{}\n")
            return self.spec, "a" * 64

        def native(invocation, **options):
            shared = mounts(invocation)
            inputs, exchange = shared["/input"], shared["/output"]
            self.modes = ([mode(exchange.parent), mode(exchange)],
                          {(path.is_dir(), mode(path)) for path in (inputs, *inputs.rglob("*"))})
            for path in self.root.iterdir():
                if path.is_file():
                    shutil.copyfile(path, exchange / path.name)
            (exchange / "environment.json").write_bytes(b'["fixture=1"]\n')
            (exchange / "result.json").write_bytes(json.dumps(self.receipt).encode())
            return subprocess.CompletedProcess(invocation, status)

        def interrupted_write(path, data, **options):
            if path.name != interrupted:
                return write_text(path, data, **options)
            write_text(path, data[:len(data) // 2], **options)
            raise OSError("synthetic interruption")

        def interrupted_rename(path, target):
            if interrupted == "publication" and target.name.startswith("karyo-source-package-"):
                raise OSError("synthetic interruption")
            return rename(path, target)

        image = json.dumps([{"Id": "sha256:" + "a" * 64, "Os": "linux", "Architecture": "amd64"}])
        args = SimpleNamespace(recipe="recipe.json", output=output, image="fixture", jobs=1)
        with (patch("karyo_builder.source_package.capture_recipe", side_effect=capture),
              patch("karyo_builder.source_package.command", return_value=image),
              patch("subprocess.run", side_effect=native),
              patch.object(Path, "write_text", interrupted_write),
              patch.object(Path, "rename", interrupted_rename),
              contextlib.redirect_stdout(io.StringIO())):
            build_source_package(args)

    def test_complete_build_publishes_every_binary_package(self):
        self.spec["source"]["version"] = "1:1.0-1"
        self.receipt["version"] = "1:1.0-1+qa1"
        name, data = "fixture-data_1.0-1+qa1_all.deb", b"shared data"
        (self.root / name).write_bytes(data)
        self.receipt["artifacts"].append({"file": name, "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data), "package": "fixture-data", "architecture": "all"})
        self.receipt["binaries"]["fixture-data"] = name
        self.build(self.root / "out")
        published, = (self.root / "out").iterdir()
        self.assertTrue(published.name.startswith("karyo-source-package-"))
        manifest = json.loads((published / "manifest.json").read_text())
        self.assertEqual((manifest["status"], manifest["version"]), ("success", "1:1.0-1+qa1"))
        self.assertEqual(manifest["binaries"], {"fixture": "fixture.deb", "fixture-data": name})
        self.assertEqual((published / "SHA256SUMS").read_text().splitlines(),
                         [item["sha256"] + "  " + item["file"] for item in self.receipt["artifacts"]])

    @unittest.skipIf(os.name == "nt", "native output permissions")
    def test_foreign_container_uid_reads_inputs_and_writes_only_a_private_exchange(self):
        previous = os.umask(0o077)
        try:
            self.build(self.root / "out")
        finally:
            os.umask(previous)
        self.assertEqual(self.modes, ([0o700, 0o733], {(True, 0o755), (False, 0o644)}))
        published, = (self.root / "out").iterdir()
        self.assertTrue((published / "manifest.json").is_file())
        self.assertFalse((published / ".exchange").exists())

    def test_failed_container_keeps_partial_packages_and_its_status(self):
        with self.assertRaisesRegex(RuntimeError, "exited with status 7"):
            self.build(self.root / "out", status=7)
        failed, = (self.root / "out").iterdir()
        self.assertTrue(failed.name.startswith(".failed-source-"))
        self.assertTrue((failed / "fixture.deb").is_file())
        for name in (".exchange", "manifest.json"):
            self.assertFalse((failed / name).exists())

    def test_interrupted_publication_does_not_retain_a_success_manifest(self):
        for interrupted in ("manifest.json", "SHA256SUMS", "publication"):
            with self.subTest(interrupted=interrupted):
                output = self.root / ("out-" + interrupted)
                with self.assertRaisesRegex(OSError, "synthetic interruption"):
                    self.build(output, interrupted)
                failed, = output.iterdir()
                self.assertTrue(failed.name.startswith(".failed-source-"))
                self.assertFalse((failed / "manifest.json").exists())
                for name in ("build.log", "result.json", "fixture.deb"):
                    self.assertTrue((failed / name).is_file())

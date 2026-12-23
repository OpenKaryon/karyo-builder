# SPDX-License-Identifier: GPL-3.0-or-later
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder import repository_container
from karyo_builder.repository import build_repository
from karyo_builder.repository_recipe import capture_recipe
from test_recipe import mode, mounts


class RepositoryInputsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.recipe = {"schema": 1, "codename": "trixie", "component": "main", "architecture": "amd64",
                       "origin": "Karyo QA", "label": "Karyo QA", "inputs": []}

    def input(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        value = {"path": name, "sha256": hashlib.sha256(data).hexdigest()}
        self.recipe["inputs"].append(value)
        return value

    def capture(self):
        path = self.root / "input.json"
        path.write_text(json.dumps(self.recipe))
        return capture_recipe(path, self.root / "captured")

    def test_exact_binary_capture_is_independent_of_later_source_changes(self):
        self.input("fixture_1.0_all.deb", b"fixture control is validated by native dpkg-deb")
        result, digest = self.capture()
        (self.root / "fixture_1.0_all.deb").write_bytes(b"later input")
        self.assertEqual(result["inputs"][0]["file"], "fixture_1.0_all.deb")
        self.assertEqual((self.root / "captured/fixture_1.0_all.deb").read_bytes(),
                         b"fixture control is validated by native dpkg-deb")
        self.assertEqual(digest, hashlib.sha256((self.root / "input.json").read_bytes()).hexdigest())
        self.assertNotIn(str(self.root), json.dumps(result))

    def test_secondary_architecture_is_preserved_in_the_captured_contract(self):
        self.input("fixture_1.0_i386.deb", b"native validation reads the control later")
        self.recipe["foreign_architectures"] = ["i386"]
        result, _ = self.capture()
        self.assertEqual(result["architecture"], "amd64")
        self.assertEqual(result["foreign_architectures"], ["i386"])

    def test_foreign_architecture_typo_is_not_silently_ignored(self):
        self.input("fixture_1.0_all.deb", b"fixture")
        self.recipe["foreign_architectures"] = ["i368"]
        with self.assertRaisesRegex(ValueError, "foreign_architectures"):
            self.capture()

    def test_default_repository_is_a_seven_day_rolling_snapshot(self):
        self.input("fixture_1.0_all.deb", b"fixture")
        result, _ = self.capture()
        self.assertEqual(result["validity"], {"kind": "rolling", "days": 7})

    def test_media_validity_is_an_explicit_distinct_policy(self):
        self.input("fixture_1.0_all.deb", b"fixture")
        self.recipe["validity"] = {"kind": "installation-media"}
        result, _ = self.capture()
        self.assertEqual(result["validity"], {"kind": "installation-media"})

    def test_media_policy_does_not_silently_ignore_a_rolling_expiry(self):
        self.input("fixture_1.0_all.deb", b"fixture")
        self.recipe["validity"] = {"kind": "installation-media", "days": 7}
        with self.assertRaisesRegex(ValueError, "exactly"):
            self.capture()

    def source(self):
        data = b"source archive fixture"
        archive = self.input("fixture_1.0.tar.xz", data)
        self.input("fixture_1.0.dsc", ("Format: 3.0 (native)\nSource: fixture\nVersion: 1.0\n"
                   "Checksums-Sha256:\n " + archive["sha256"] + " " + str(len(data)) +
                   " fixture_1.0.tar.xz\n").encode())

    def test_source_descriptor_closure_is_captured(self):
        self.source()
        result, _ = self.capture()
        self.assertEqual({v["file"] for v in result["inputs"]}, {"fixture_1.0.dsc", "fixture_1.0.tar.xz"})

    def test_missing_source_archive_is_reported_before_native_generation(self):
        self.source()
        self.recipe["inputs"].pop(0)
        with self.assertRaisesRegex(ValueError, "explicit captured"):
            self.capture()

    def test_artifact_inventory_has_platform_independent_order(self):
        from karyo_builder.repository import file_inventory
        folder = self.root / "repository"
        (folder / "dists/trixie/main").mkdir(parents=True)
        (folder / "dists/trixie/Release").write_text("release")
        (folder / "dists/trixie/main/Packages").write_text("packages")
        self.assertEqual([item["file"] for item in file_inventory(folder)],
                         ["dists/trixie/Release", "dists/trixie/main/Packages"])

    def test_wrong_input_checksum_is_reported(self):
        self.input("fixture_1.0_all.deb", b"fixture")["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            self.capture()


@unittest.skipIf(os.name == "nt", "native output permissions")
class RepositoryStageTest(unittest.TestCase):
    files = ["dists/trixie/Release", "dists/trixie/main/binary-amd64/Packages",
             "pool/main/f/fixture/fixture_1.0_all.deb"]

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "fixture_1.0_all.deb").write_bytes(b"fixture")
        self.recipe = self.root / "recipe.json"
        self.recipe.write_text(json.dumps({
            "schema": 1, "codename": "trixie", "component": "main", "architecture": "amd64",
            "origin": "Karyo QA", "label": "Karyo QA",
            "inputs": [{"path": "fixture_1.0_all.deb", "sha256": hashlib.sha256(b"fixture").hexdigest()}]}))

    def build(self, status=0, killed=False):
        """Run the host stage around the real runner entry with synthetic reprepro output."""
        def generate(output):
            for name in self.files:
                (output / name).parent.mkdir(parents=True)
                (output / name).write_bytes(b"fixture")
            # An ordinary host user cannot empty these, like directories of another owner.
            for path in (output, *output.rglob("*")):
                if path.is_dir():
                    path.chmod(0o555)
            if status:
                raise RuntimeError("synthetic reprepro failure")
            (output.parent / "environment.json").write_text("{}")
            (output.parent / "binary-inputs.json").write_text("[]")

        def native(invocation, **options):
            shared = mounts(invocation)
            inputs, exchange = shared["/input"], shared["/output"]
            self.modes = ([mode(exchange.parent), mode(exchange)],
                          {(path.is_dir(), mode(path)) for path in (inputs, *inputs.rglob("*"))})
            with patch.object(repository_container, "generate", generate), contextlib.suppress(RuntimeError):
                # A killed runner never reaches its own final step.
                (generate if killed else repository_container.main)(exchange / "repository")
            return subprocess.CompletedProcess(invocation, status)

        image = json.dumps([{"Id": "sha256:" + "a" * 64, "Os": "linux", "Architecture": "amd64"}])
        output, error = Path(tempfile.mkdtemp(dir=self.root)), None
        args = SimpleNamespace(recipe=self.recipe, output=output, image="fixture")
        previous = os.umask(0o077)
        try:
            with (patch("karyo_builder.repository.command", return_value=image),
                  patch("subprocess.run", side_effect=native), contextlib.redirect_stdout(io.StringIO())):
                build_repository(args)
        except RuntimeError as caught:
            error = caught
        finally:
            os.umask(previous)
        retained, = output.iterdir()
        return retained, error

    def test_nested_foreign_directories_become_an_ordinary_public_repository(self):
        published, error = self.build()
        self.assertIsNone(error)
        self.assertEqual(self.modes, ([0o700, 0o733], {(True, 0o755), (False, 0o644)}))
        self.assertTrue(published.name.startswith("karyo-repository-"))
        self.assertEqual({path.name for path in published.iterdir()},
                         {"build.log", "repository", "environment.json", "binary-inputs.json",
                          "manifest.json", "SHA256SUMS"})
        manifest = json.loads((published / "manifest.json").read_text())
        self.assertEqual([item["file"] for item in manifest["files"]], self.files)
        repository = published / "repository"
        self.assertEqual({(path.is_dir(), mode(path)) for path in (repository, *repository.rglob("*"))},
                         {(True, 0o755), (False, 0o644)})

    def test_failed_generation_keeps_partial_indexes_and_its_status(self):
        for status, killed in ((1, False), (137, True)):
            with self.subTest(status=status):
                failed, error = self.build(status, killed)
                self.assertIn(f"exited with status {status}", str(error))
                self.assertTrue(failed.name.startswith(".failed-repository-"))
                self.assertEqual((failed / "repository" / self.files[0]).read_bytes(), b"fixture")
                self.assertFalse((failed / "manifest.json").exists())
                if not killed:
                    self.assertFalse((failed / ".exchange").exists())

    def test_interrupted_publication_does_not_retain_a_success_manifest(self):
        rename = Path.rename

        def interrupt(path, target):
            if target.name.startswith("karyo-repository-"):
                self.assertTrue((path / "manifest.json").is_file())
                raise RuntimeError("interrupted publication")
            return rename(path, target)

        with patch.object(Path, "rename", interrupt):
            failed, error = self.build()
        self.assertIn("interrupted publication", str(error))
        self.assertTrue((failed / "build.log").is_file())
        self.assertFalse((failed / "manifest.json").exists())
        self.assertFalse((failed / "SHA256SUMS").exists())


if __name__ == "__main__":
    unittest.main()

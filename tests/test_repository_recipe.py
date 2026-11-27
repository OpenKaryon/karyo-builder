# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from karyo_builder.repository_recipe import capture_recipe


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


if __name__ == "__main__":
    unittest.main()

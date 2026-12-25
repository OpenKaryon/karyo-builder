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

from karyo_builder.image import capture_repository
from karyo_builder.repository import build_repository, file_inventory
from karyo_builder.repository_recipe import capture_recipe
from karyo_builder.repository_sign import sign_repository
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
    # What the runner of the SDK image reports, including its own identity.
    environment = {"distribution": {"ID": "debian", "VERSION_ID": "13", "VERSION_CODENAME": "trixie"},
                   "reprepro": "reprepro: synthetic", "packages": ["dpkg=1.0", "reprepro=1.0"],
                   "runner_sha256": "b" * 64}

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
        """Run the host stage around a double of the SDK runner with synthetic reprepro output."""
        def generate(output):
            output.mkdir()
            for name in self.files:
                (output / name).parent.mkdir(parents=True)
                (output / name).write_bytes(b"fixture")
            # An ordinary host user cannot empty these, like directories of another owner.
            for path in (output, *output.rglob("*")):
                if path.is_dir():
                    path.chmod(0o555)
            if status:
                raise RuntimeError("synthetic reprepro failure")
            (output.parent / "environment.json").write_text(json.dumps(self.environment))
            (output.parent / "binary-inputs.json").write_text("[]")

        def runner(output):
            """Like the program in the SDK image, open all directories even after a failure."""
            try:
                generate(output)
            finally:
                for path in (output, *output.rglob("*")):
                    if path.is_dir():
                        path.chmod(0o777)

        def native(invocation, **options):
            self.invocation = invocation
            shared = mounts(invocation)
            inputs, exchange = shared["/input"], shared["/output"]
            self.modes = ([mode(exchange.parent), mode(exchange)],
                          {(path.is_dir(), mode(path)) for path in (inputs, *inputs.rglob("*"))})
            with contextlib.suppress(RuntimeError):
                # A killed runner never reaches its own final step.
                (generate if killed else runner)(exchange / "repository")
            return subprocess.CompletedProcess(invocation, status)

        image = json.dumps([{"Id": "sha256:" + "a" * 64, "Os": "linux", "Architecture": "amd64"}])
        output, error = Path(tempfile.mkdtemp(dir=self.root)), None
        args = SimpleNamespace(recipe=self.recipe, output=output, image="fixture")
        previous = os.umask(0o077)
        try:
            with (patch("karyo_builder.repository.command", return_value=image),
                  patch("subprocess.run", side_effect=native), contextlib.redirect_stdout(io.StringIO())):
                build_repository(args)
        except (RuntimeError, ValueError) as caught:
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
        # The runner is a program of the image and has another identity than the image itself.
        image = "sha256:" + "a" * 64
        self.assertEqual(self.invocation[-3:], ["--entrypoint", "/usr/local/bin/karyo-apt-index", image])
        self.assertEqual(manifest["runner_sha256"], "b" * 64)
        reported = {key: value for key, value in self.environment.items() if key != "runner_sha256"}
        self.assertEqual(manifest["environment"], {"image_id": image, **reported})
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

    def test_interruption_after_the_final_rename_keeps_the_result(self):
        rename = Path.rename

        def interrupt(path, target):
            rename(path, target)
            if target.name.startswith("karyo-repository-"):
                raise RuntimeError("late interruption")

        with patch.object(Path, "rename", interrupt):
            published, error = self.build()
        self.assertIn("late interruption", str(error))
        self.assertTrue(published.name.startswith("karyo-repository-"))
        self.assertTrue((published / "manifest.json").is_file())
        self.assertTrue((published / "SHA256SUMS").is_file())

    def test_a_runner_without_a_valid_identity_is_no_success(self):
        valid = self.environment
        for runner in (None, "", "B" * 64, "b" * 63, "sha256:" + "b" * 64, 1):
            with self.subTest(runner=runner):
                self.environment = dict(valid, runner_sha256=runner)
                if runner is None:
                    del self.environment["runner_sha256"]
                self.assert_unrecorded("rebuild the SDK image")

    def test_a_runner_cannot_replace_the_image_identity(self):
        self.environment = dict(self.environment, image_id="sha256:" + "c" * 64)
        self.assert_unrecorded("invalid build record")

    def test_signed_or_empty_output_is_no_unsigned_repository(self):
        for files in ([], ["dists/trixie/Release", "dists/trixie/main/InRelease"],
                      ["dists/trixie/Release.gpg"]):
            with self.subTest(files=files):
                self.files = files
                self.assert_unrecorded("must produce unsigned package indexes")

    def assert_unrecorded(self, message):
        """Expect a retained failure although the container itself has succeeded."""
        failed, error = self.build()
        self.assertIn(message, str(error))
        self.assertTrue(failed.name.startswith(".failed-repository-"))
        self.assertEqual({path.name for path in failed.iterdir()},
                         {"build.log", "repository", "environment.json", "binary-inputs.json"})


FINGERPRINT = "A" * 40


def fake_gpg(args):
    """Stand in for gpg: the fixtures contain no keys or real signatures."""
    if "--output" in args:
        # An exported key begins with a public-key packet, here one with a single byte.
        data = b"\x98\x01k" if "--export" in args else b"synthetic"
        Path(args[args.index("--output") + 1]).write_bytes(data)
    if "--show-keys" in args:
        return "pub" + ":" * 10 + "\nfpr" + ":" * 9 + FINGERPRINT + ":\n"
    return "fpr" + ":" * 9 + FINGERPRINT + "\n[GNUPG:] VALIDSIG " + FINGERPRINT


class SigningStageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.snapshot, self.output = self.root / "snapshot", self.root / "signed"
        for name in RepositoryStageTest.files:
            path = self.snapshot / "repository" / name
            path.parent.mkdir(parents=True)
            path.write_bytes(b"fixture")
        (self.snapshot / "manifest.json").write_text(json.dumps({
            "schema": 1, "kind": "apt-repository", "status": "success", "signatures": "absent",
            "configuration": {"codename": "trixie", "component": "main", "architecture": "amd64"},
            "inputs": [], "files": file_inventory(self.snapshot / "repository")}))
        for path in (self.output, self.root / "gnupg"):
            path.mkdir()

    def sign(self, interrupted=None):
        """Sign the synthetic snapshot and return the only directory this run added."""
        write_text, rename = Path.write_text, Path.rename

        def interrupted_write(path, data, **options):
            if path.name != interrupted:
                return write_text(path, data, **options)
            write_text(path, data[:len(data) // 2], **options)
            raise KeyboardInterrupt

        def interrupted_rename(path, target):
            final = target.name.startswith("karyo-signed-repository-")
            if final and interrupted == "before rename":
                raise KeyboardInterrupt
            rename(path, target)
            if final and interrupted == "after rename":
                raise KeyboardInterrupt

        args = SimpleNamespace(snapshot=self.snapshot, output=self.output, gnupg_home=self.root / "gnupg",
                               key=FINGERPRINT, gpg="gpg")
        existing = set(self.output.iterdir())
        with (patch("karyo_builder.repository_sign.shutil.which", return_value="gpg"),
              patch("karyo_builder.repository_sign.command", side_effect=fake_gpg),
              patch.object(Path, "write_text", interrupted_write),
              patch.object(Path, "rename", interrupted_rename),
              self.assertRaises(KeyboardInterrupt) if interrupted else contextlib.nullcontext(),
              contextlib.redirect_stdout(io.StringIO())):
            sign_repository(args)
        added, = set(self.output.iterdir()) - existing
        return added

    def capture(self, signed, expected):
        """Hand the result to the capture shared by the image and publication stages."""
        with patch("karyo_builder.image.command"):
            capture_repository(signed, expected, self.root / "captured")

    def test_interrupted_signing_keeps_its_inputs_but_no_capturable_success(self):
        completed = self.sign()
        contents = file_inventory(completed)
        # The record is reproducible, so a retained copy would match this selected hash.
        expected = hashlib.sha256((completed / "manifest.json").read_bytes()).hexdigest()
        for interrupted in ("manifest.json", "SHA256SUMS", "before rename"):
            with self.subTest(interrupted=interrupted):
                failed = self.sign(interrupted)
                self.assertTrue(failed.name.startswith(".failed-signing-"))
                self.assertEqual({path.name for path in failed.iterdir()},
                                 {"repository", "unsigned-manifest.json"})
                self.assertEqual(file_inventory(failed / "repository"), file_inventory(completed / "repository"))
                with self.assertRaises(FileNotFoundError):
                    self.capture(failed, expected)
        self.assertEqual(file_inventory(completed), contents)

    def test_interruption_after_the_final_rename_propagates_and_keeps_the_result(self):
        earlier = self.sign()
        contents = file_inventory(earlier)
        completed = self.sign("after rename")
        self.assertTrue(completed.name.startswith("karyo-signed-repository-"))
        for result in (earlier, completed):
            self.assertEqual(file_inventory(result), contents)

    @unittest.skipIf(os.name == "nt", "native output permissions")
    def test_restrictive_umask_leaves_the_captured_repository_readable_by_apt(self):
        def modes(tree):
            return {(path.is_dir(), mode(path)) for path in (tree, *tree.rglob("*"))}

        for path in (self.snapshot, *self.snapshot.rglob("*")):
            path.chmod(0o700 if path.is_dir() else 0o600)
        previous = os.umask(0o077)
        try:
            published = self.sign()
            self.capture(published, hashlib.sha256((published / "manifest.json").read_bytes()).hexdigest())
        finally:
            os.umask(previous)
        for tree in (published / "repository", self.root / "captured"):
            self.assertEqual(modes(tree), {(True, 0o755), (False, 0o644)})
        # Neither the selected snapshot nor the enclosing result is opened to other users.
        self.assertEqual(modes(self.snapshot), {(True, 0o700), (False, 0o600)})
        self.assertEqual(mode(published), 0o700)


if __name__ == "__main__":
    unittest.main()

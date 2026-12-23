# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.recipe import load_recipe
from karyo_builder.cli import main


class PackageRecipeTest(unittest.TestCase):
    def setUp(self):
        self.valid = json.loads(
            (Path(__file__).resolve().parents[1] / "examples/ui-foundation.json").read_text())

    def load(self, recipe):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "package.json"
            path.write_text(json.dumps(recipe), encoding="utf-8")
            return load_recipe(path), path.parent

    def test_paths_resolve_from_recipe(self):
        self.valid["source"]["path"] = "sources with spaces"
        recipe, folder = self.load(self.valid)
        self.assertEqual(recipe["source"]["path"], str((folder / "sources with spaces").resolve()))

    def test_source_head_default_and_explicit_tag(self):
        self.valid["source"].pop("revision", None)
        recipe, _ = self.load(self.valid)
        self.assertEqual(recipe["source"]["revision"], "HEAD")
        self.valid["source"]["revision"] = "v0.1.0"
        recipe, _ = self.load(self.valid)
        self.assertEqual(recipe["source"]["revision"], "v0.1.0")

    def test_explicit_cmake_targets_are_captured_without_changing_default_builds(self):
        self.valid["build"]["targets"] = ["example-app", "example-app-test"]
        recipe, _ = self.load(self.valid)
        self.assertEqual(recipe["build"]["targets"], ["example-app", "example-app-test"])

    def test_target_selection_must_be_a_distinct_nonempty_name_list(self):
        for targets in ([], "all", ["example", "example"], ["two words"], ["--target"], [None]):
            with self.subTest(targets=targets):
                self.valid["build"]["targets"] = targets
                with self.assertRaisesRegex(ValueError, "build.targets"):
                    self.load(self.valid)

    def test_invalid_contracts(self):
        for section, key, value in (
            ("package", "name", "../escape"),
            ("package", "version", "1\nDepends: injected"),
            ("package", "depends", ["qt6-base-dev\nDescription: injected"]),
            ("package", "architecture", "arm64"),
            ("build", "directory", "../outside"),
            ("build", "directory", "/absolute"),
            ("build", "component", ""),
            ("source", "revision", "HEAD\nother"),
        ):
            with self.subTest(section=section, key=key):
                recipe = copy.deepcopy(self.valid)
                recipe[section][key] = value
                with self.assertRaises(ValueError):
                    self.load(recipe)

    def test_unknown_fields_and_schema(self):
        recipe = copy.deepcopy(self.valid)
        recipe["unexpected"] = True
        with self.assertRaises(ValueError):
            self.load(recipe)
        self.valid["schema"] = True
        with self.assertRaises(ValueError):
            self.load(self.valid)

    def test_missing_recipe_has_clear_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = main_with_args([
                "package", str(Path(temporary) / "absent.json"), "--output", temporary])
            self.assertEqual(result, 1)
            self.assertEqual(list(Path(temporary).iterdir()), [])


class CommandArgumentsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output = self.root / "out"
        (self.root / "source").mkdir()
        recipe = json.loads((Path(__file__).resolve().parent / "fixtures/runtime.json").read_text())
        recipe["source"] = {"path": "source", "revision": "v0.1.0"}
        self.recipe = self.root / "package.json"
        self.recipe.write_text(json.dumps(recipe), encoding="utf-8")

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = main_with_args([str(arg) for arg in args])
        return result, stdout.getvalue(), stderr.getvalue()

    def fake_command(self, args):
        if args[0] == "docker":
            return json.dumps([{"Os": "linux", "Architecture": "amd64", "Id": "sha256:" + "0" * 64}])
        operation = args[3]
        if operation == "archive":
            archive = next(arg.removeprefix("--output=") for arg in args if arg.startswith("--output="))
            with tarfile.open(archive, "w") as tar:
                for name, kind, permissions in (("tools", tarfile.DIRTYPE, 0o775),
                                                ("tools/generate", tarfile.REGTYPE, 0o775),
                                                ("tools/template", tarfile.REGTYPE, 0o664)):
                    entry = tarfile.TarInfo(name)
                    entry.type, entry.mode = kind, permissions
                    tar.addfile(entry)
        return {"rev-parse": "a" * 40, "show": "0"}.get(operation, "")

    def build(self, stage, recipes, native):
        """Run one host stage with a stand-in for its container."""
        output = Path(tempfile.mkdtemp(dir=self.root))
        with patch("karyo_builder.cli.command", side_effect=self.fake_command), \
                patch("karyo_builder.cli.subprocess.run", side_effect=native):
            result, _, stderr = self.invoke(stage, *recipes, "--output", output)
        retained, = output.iterdir()
        return result, stderr, retained

    def test_empty_source_overrides_fail_instead_of_using_the_recipe(self):
        for stage in ("package", "package-set"):
            for option in ("--source", "--revision"):
                with self.subTest(stage=stage, option=option), \
                        patch("karyo_builder.cli.command", side_effect=self.fake_command) as command:
                    result, _, stderr = self.invoke(
                        stage, self.recipe, option, "", "--output", self.output)
                    self.assertEqual(result, 1)
                    self.assertEqual(stderr, f"karyo-builder: {option} must not be empty\n")
                    command.assert_not_called()
                    self.assertFalse(self.output.exists())

    def test_test_regex_reaches_the_runner_as_one_argument(self):
        for stage in ("package", "package-set"):
            for expression in ("^unit$", "-smoke$"):
                with self.subTest(stage=stage, expression=expression), \
                        patch("karyo_builder.cli.command", side_effect=self.fake_command), \
                        patch("karyo_builder.cli.subprocess.run",
                              return_value=subprocess.CompletedProcess([], 7)) as run:
                    result, _, stderr = self.invoke(
                        stage, self.recipe, f"--test-regex={expression}", "--output", self.output)
                    self.assertEqual(result, 1)
                    self.assertIn("Package build exited with status 7", stderr)
                    invocation = run.call_args.args[0]
                    runner_args = invocation[invocation.index("/input/container.py") + 1:]
                    self.assertEqual(runner_args, ["--jobs", "2", f"--test-regex={expression}"])

    @unittest.skipIf(os.name == "nt", "native output permissions")
    def test_foreign_container_uid_reads_inputs_and_writes_only_a_private_exchange(self):
        recipe = json.loads(self.recipe.read_text(encoding="utf-8"))
        names = [recipe["package"]["name"], "fixture-doc"]
        recipe["package"]["name"] = names[1]
        other = self.root / "other.json"
        other.write_text(json.dumps(recipe), encoding="utf-8")
        for stage, recipes, folders in (("package", [self.recipe], ["."]),
                                        ("package-set", [self.recipe, other], names)):
            def native(invocation, **options):
                self.assertIn("--cap-drop=ALL", invocation)
                self.assertFalse([item for item in invocation
                                  if item.startswith(("--cap-add", "--user", "--privileged"))])
                shared = mounts(invocation)
                exchange = shared["/output"]
                self.assertEqual(mode(exchange.parent), 0o700)
                self.assertEqual({mode(exchange / folder) for folder in (".", *folders)}, {0o733})
                for root in (shared["/source"], shared["/input"]):
                    for path in (root, *root.rglob("*")):
                        executable = path.is_dir() or path.name == "generate"
                        self.assertEqual(mode(path), 0o755 if executable else 0o644, path.name)
                for name in ("distribution.json", "environment.json", "validation.json"):
                    (exchange / name).write_text("{}")
                for name, folder in zip(names, folders):
                    for result in (name + "_0.1.0-1_amd64.deb", "dependencies.json", "maintainer-scripts.json"):
                        (exchange / folder / result).write_text("{}")
                return subprocess.CompletedProcess(invocation, 0)

            with self.subTest(stage=stage):
                previous = os.umask(0o077)
                try:
                    result, stderr, published = self.build(stage, recipes, native)
                finally:
                    os.umask(previous)
                self.assertEqual((result, stderr), (0, ""))
                self.assertFalse(published.name.startswith("."))
                expected = {"build.log", "distribution.json", "environment.json", "validation.json",
                            "manifest.json", "SHA256SUMS", *folders} - {"."}
                for name, folder in zip(names, folders):
                    artifact = Path(folder) / (name + "_0.1.0-1_amd64.deb")
                    self.assertEqual(mode(published / artifact), 0o644)
                    expected.update((Path(folder) / item).as_posix() for item in (
                        artifact.name, "dependencies.json", "maintainer-scripts.json", "manifest.json", "SHA256SUMS"))
                self.assertEqual({path.relative_to(published).as_posix() for path in published.rglob("*")}, expected)

    def test_interrupted_publication_clears_package_and_set_manifests(self):
        rename = Path.rename
        name = json.loads(self.recipe.read_text())["package"]["name"]

        def interrupt(path, target):
            if target.name.startswith((name + "-", "karyo-package-set-")):
                self.assertTrue((path / "manifest.json").is_file())
                raise RuntimeError("interrupted publication")
            return rename(path, target)

        for stage in ("package", "package-set"):
            def native(invocation, **options):
                output = mounts(invocation)["/output"]
                folder = output if stage == "package" else output / name
                for leaf in ("environment.json", "distribution.json", "validation.json"):
                    (output / leaf).write_text("{}")
                for leaf in (name + "_0.1.0-1_amd64.deb", "dependencies.json", "maintainer-scripts.json"):
                    (folder / leaf).write_text("{}")
                return subprocess.CompletedProcess(invocation, 0)

            with self.subTest(stage=stage), patch.object(Path, "rename", interrupt):
                result, stderr, retained = self.build(stage, [self.recipe], native)
                self.assertEqual(result, 1)
                self.assertIn("interrupted publication", stderr)
                self.assertEqual(len(list(retained.rglob("*.deb"))), 1)
                self.assertFalse(list(retained.rglob("manifest.json")))
                self.assertFalse(list(retained.rglob("SHA256SUMS")))

    def test_failed_container_keeps_partial_results_and_its_status(self):
        def native(invocation, **options):
            (mounts(invocation)["/output"] / "distribution.json").write_text("{}")
            return subprocess.CompletedProcess(invocation, 7)

        result, stderr, failed = self.build("package", [self.recipe], native)
        self.assertEqual(result, 1)
        self.assertIn("Package build exited with status 7", stderr)
        self.assertTrue(failed.name.startswith(".failed-"))
        self.assertEqual({path.name for path in failed.iterdir()}, {"build.log", "distribution.json"})

    def test_interrupted_container_keeps_partial_results(self):
        def native(invocation, **options):
            (mounts(invocation)["/output"] / "distribution.json").write_text("{}")
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.build("package", [self.recipe], native)
        failed, = self.root.glob("*/.failed-*")
        self.assertEqual({path.name for path in failed.iterdir()}, {"build.log", "distribution.json"})

    def test_uncollectable_output_is_never_published_or_reported_over_a_failure(self):
        for status, message in ((0, "File exists"), (7, "Package build exited with status 7")):
            def native(invocation, **options):
                exchange = mounts(invocation)["/output"]
                for name in ("build.log", "distribution.json"):
                    (exchange / name).write_text("container output")
                return subprocess.CompletedProcess(invocation, status)

            with self.subTest(status=status):
                result, stderr, failed = self.build("package", [self.recipe], native)
                self.assertEqual(result, 1)
                self.assertIn(message, stderr)
                self.assertTrue(failed.name.startswith(".failed-"))
                self.assertFalse((failed / "manifest.json").exists())
                self.assertEqual((failed / "build.log").read_bytes(), b"")
                self.assertTrue((failed / ".exchange/output/distribution.json").is_file())

    @unittest.skipIf(os.name == "nt", "native symlink fixture")
    def test_linked_container_output_is_rejected_before_copying(self):
        def native(invocation, **options):
            exchange = mounts(invocation)["/output"]
            (exchange / "distribution.json").write_text("{}")
            (exchange / "validation.json").symlink_to(self.recipe)
            return subprocess.CompletedProcess(invocation, 0)

        result, stderr, failed = self.build("package", [self.recipe], native)
        self.assertEqual(result, 1)
        self.assertIn("only regular files", stderr)
        self.assertEqual({path.name for path in failed.iterdir()}, {"build.log", ".exchange"})

    def test_plan_rejects_an_empty_output_but_keeps_it_optional(self):
        configuration = self.root / "distro.yaml"
        configuration.write_text(json.dumps({
            "schema": 1,
            "system": {"name": "Example", "version": "1.0",
                       "base": {"repository": "/srv/example", "ref": "HEAD", "recipe": "image.json"}},
            "users": [{"id": "person", "account": {"installer": True},
                       "workspaces": [{"id": "main", "title": "Main"}]}],
        }), encoding="utf-8")
        result, stdout, _ = self.invoke("plan", configuration)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(stdout)["status"], "valid")
        result, stdout, stderr = self.invoke("plan", configuration, "--output", "")
        self.assertEqual(result, 1)
        self.assertEqual(stdout, "")
        self.assertIn("input or output is unavailable", stderr)


def main_with_args(args):
    with patch("sys.argv", ["karyo-builder", *args]):
        return main()


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def mounts(invocation):
    """Map container paths to the host directories bound there."""
    rows = [item.removeprefix("type=bind,source=").removesuffix(",readonly").split(",target=")
            for item in invocation if item.startswith("type=bind,")]
    return {target: Path(source) for source, target in rows}


if __name__ == "__main__":
    unittest.main()

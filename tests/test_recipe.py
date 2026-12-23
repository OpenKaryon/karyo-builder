# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
from pathlib import Path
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
            tarfile.open(archive, "w").close()
        return {"rev-parse": "a" * 40, "show": "0"}.get(operation, "")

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


if __name__ == "__main__":
    unittest.main()

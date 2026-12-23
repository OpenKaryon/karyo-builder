# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.cli import resolve_inputs
from karyo_builder.container import install_maintainer_scripts
from karyo_builder.recipe import parse_recipe, validate_package


class ScriptRecipeTest(unittest.TestCase):
    def setUp(self):
        self.recipe = json.loads((Path(__file__).resolve().parent / "fixtures/runtime.json").read_text())

    def test_optional_empty_and_explicit_scripts_keep_original_recipe_compatible(self):
        original = parse_recipe(json.dumps(self.recipe).encode(), Path.cwd())
        self.assertNotIn("maintainer_scripts", original["package"])
        self.recipe["package"]["maintainer_scripts"] = {"postinst": "profiles/package/postinst"}
        parsed = parse_recipe(json.dumps(self.recipe).encode(), Path.cwd())
        self.assertEqual(parsed["package"]["maintainer_scripts"], {"postinst": "profiles/package/postinst"})

    def test_unknown_roles_and_script_container_types_are_rejected(self):
        for value in (None, False, [], "postinst", {"triggers": "input"}, {"control": "input"}):
            with self.subTest(value=value):
                self.recipe["package"]["maintainer_scripts"] = value
                with self.assertRaises(ValueError):
                    parse_recipe(json.dumps(self.recipe).encode(), Path.cwd())

    def test_paths_cannot_escape_be_noncanonical_or_encode_inline_shell(self):
        for value in (None, False, "", "/root/postinst", "../postinst", "a/../postinst", "a//postinst", "./script",
                      "-script", "C:/script", "a\\script", "echo done", "a;script", "a\nscript", "x" * 257):
            with self.subTest(value=value):
                self.recipe["package"]["maintainer_scripts"] = {"postinst": value}
                with self.assertRaises(ValueError):
                    parse_recipe(json.dumps(self.recipe).encode(), Path.cwd())


class PackageMetadataTest(unittest.TestCase):
    def setUp(self):
        self.recipe = json.loads((Path(__file__).resolve().parent / "fixtures/runtime.json").read_text())
        self.package = self.recipe["package"]

    def parse(self):
        return parse_recipe(json.dumps(self.recipe).encode(), Path.cwd())["package"]

    def test_repeated_fields_are_rejected_in_single_and_set_recipes(self):
        self.package["maintainer_scripts"] = {"postinst": "hooks/second"}
        valid = json.dumps(self.recipe)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            good, bad = root / "good.json", root / "bad.json"
            other = json.loads(valid)
            other["package"]["name"] = "fixture-other"
            good.write_text(json.dumps(other), encoding="utf-8")
            for key, original, repeated in (
                ("depends", '"depends": []', '"depends": ["libc6"], "depends": []'),
                ("postinst", '"postinst": "hooks/second"',
                 '"postinst": "hooks/first", "postinst": "hooks/second"'),
            ):
                self.assertIn(original, valid)
                bad.write_text(valid.replace(original, repeated), encoding="utf-8")
                for paths in ([bad], [good, bad]):
                    with (self.subTest(key=key, count=len(paths)),
                          patch("karyo_builder.cli.command", return_value="fixture-revision"),
                          self.assertRaisesRegex(ValueError, "Duplicate package recipe field: " + key)):
                        resolve_inputs(paths, source_override=root)

    def test_version_structure_is_checked_without_rejecting_ordinary_forms(self):
        for version in ("0", "0.1.0-1", "1:2.0-1", "1.0~rc1-1+b1", "1.0-rc1-2", "1:2:3-1"):
            with self.subTest(version=version):
                self.package["version"] = version
                self.assertEqual(self.parse()["version"], version)
        for version in ("1:", "1.0-", "1.0:2", "1a:2", "1:beta"):
            with self.subTest(version=version):
                self.package["version"] = version
                with self.assertRaisesRegex(ValueError, "package version"):
                    self.parse()

    def test_dependency_syntax_is_checked_without_rejecting_ordinary_forms(self):
        valid = ["libc6", "libc6 (>= 2.34)", "libc6(>=2.34)", "python3:any (>= 3.12~)",
                 "default-mta | mail-transport-agent", "libc6 (>= 2.34), libstdc++6",
                 "karyo-data (= 1:0.1.0-1)", "legacy (> 1)", "legacy (1)"]
        self.package["depends"] = valid
        self.assertEqual(self.parse()["depends"], valid)
        for entry in ("libc6 >= 2.34", "libc6 (>= 2.34", "libc6 (=> 2.34)", "libc6 (>= )", "libc6 (>= 1:)",
                      "libc6,", "libc6 || musl", "libc6 [amd64]", "${shlibs:Depends}", "two words"):
            with self.subTest(entry=entry):
                self.package["depends"] = [entry]
                with self.assertRaisesRegex(ValueError, "package.depends entry"):
                    self.parse()

    def test_versioned_provides_requires_equality(self):
        for operator in (">=", "<<", ""):
            with self.subTest(operator=operator):
                self.package["provides"] = [f"fixture-tool, fixture-api ({operator} 1.0)"]
                with self.assertRaisesRegex(ValueError, "exact version"):
                    validate_package(self.package, relationships=("provides",))

    def test_optional_relationships_reject_alternatives_and_bad_syntax(self):
        for key in ("provides", "conflicts"):
            with self.subTest(key=key):
                self.package[key] = ["fixture-api (= 1.0)", "fixture-tool"]
                validate_package(self.package, relationships=(key,))
                for entry in ("fixture-api | fixture-tool", "fixture-api (= )"):
                    self.package[key] = [entry]
                    with self.assertRaisesRegex(ValueError, f"package.{key} entry"):
                        validate_package(self.package, relationships=(key,))
                del self.package[key]


class ScriptStagingTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.control = self.root / "DEBIAN"
        self.control.mkdir()
        self.folder = self.source / "hooks"
        self.folder.mkdir()

    def stage(self, scripts):
        return install_maintainer_scripts({"maintainer_scripts": scripts}, self.source, self.control)

    def test_exact_scripts_are_hashed_executable_and_never_executed(self):
        data = b"#!/bin/sh\nset -eu\nexit 73\n"
        (self.folder / "postinst").write_bytes(data)
        records = self.stage({"postinst": "hooks/postinst"})
        self.assertEqual((self.control / "postinst").read_bytes(), data)
        if os.name != "nt":
            self.assertEqual((self.control / "postinst").stat().st_mode & 0o777, 0o755)
        self.assertEqual(records, [{"role": "postinst", "source": "hooks/postinst",
                                   "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}])

    def test_all_inputs_are_checked_before_control_mutation(self):
        (self.folder / "good").write_bytes(b"#!/bin/sh\nexit 0\n")
        (self.folder / "bad").write_bytes(b"#!/usr/bin/env python3\n")
        with self.assertRaises(ValueError):
            self.stage({"postinst": "hooks/good", "prerm": "hooks/bad"})
        self.assertEqual(list(self.control.iterdir()), [])

    def test_only_bounded_utf8_lf_shell_scripts_can_enter_debian_control(self):
        for data in (b"", b"#!/bin/bash\n", b"#!/bin/sh\r\n", b"#!/bin/sh\n\0", b"#!/bin/sh\n\xff",
                     b"#!/bin/sh\n" + b"x" * 65536):
            with self.subTest(data=data[:30]):
                (self.folder / "script").write_bytes(data)
                with self.assertRaises(ValueError):
                    self.stage({"postinst": "hooks/script"})
                self.assertEqual(list(self.control.iterdir()), [])

    def test_existing_control_file_is_never_overwritten(self):
        (self.folder / "script").write_bytes(b"#!/bin/sh\nexit 0\n")
        (self.control / "postinst").write_text("existing")
        with self.assertRaises(FileExistsError):
            self.stage({"postinst": "hooks/script"})
        self.assertEqual((self.control / "postinst").read_text(), "existing")

    def test_directories_hardlinks_and_unknown_roles_fail(self):
        with self.assertRaises(ValueError):
            self.stage({"postinst": "hooks"})
        (self.folder / "script").write_bytes(b"#!/bin/sh\n")
        os.link(self.folder / "script", self.folder / "alias")
        with self.assertRaises(ValueError):
            self.stage({"postinst": "hooks/alias"})
        with self.assertRaises(ValueError):
            self.stage({"other": "hooks/script"})

    @unittest.skipIf(os.name == "nt", "native Linux symlink validation is required separately")
    def test_file_and_parent_symlinks_are_refused_even_inside_source(self):
        (self.folder / "script").write_bytes(b"#!/bin/sh\n")
        (self.folder / "link").symlink_to("script")
        (self.source / "redirect").symlink_to("hooks", target_is_directory=True)
        for relative in ("hooks/link", "redirect/script"):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.stage({"postinst": relative})


if __name__ == "__main__":
    unittest.main()

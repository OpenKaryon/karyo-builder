# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.cli import resolve_inputs
from karyo_builder.container import build_package, claim_payload, configure_command


class PackageSetInputsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.source = self.root / "sources with spaces"
        self.source.mkdir()
        self.hooks = self.root / "empty-hooks"
        self.hooks.mkdir()
        self.git("init", "-q", "--initial-branch=main", "--template=" + str(self.hooks))
        (self.source / "source.txt").write_text("first source\n")
        self.commit()
        self.git("tag", "--no-sign", "fixture-v1")
        self.template = json.loads((Path(__file__).resolve().parent / "fixtures/runtime.json").read_text())
        self.template["source"] = {"path": str(self.source)}
        self.template["build"]["directory"] = "."

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.source), "-c", "user.name=Builder QA",
            "-c", "user.email=qa@openkaryon.invalid", "-c", "core.hooksPath=" + str(self.hooks),
            *args], text=True, stderr=subprocess.STDOUT).strip()

    def commit(self):
        self.git("add", "source.txt")
        self.git("commit", "--no-gpg-sign", "-qm", "Disposable package-set fixture",
                 "-m", "Co-Authored-By: Codex <noreply@openai.com>")

    def recipe(self, name, *, reference=None, directory=".", source=None):
        recipe = json.loads(json.dumps(self.template))
        recipe["package"]["name"] = name
        recipe["build"]["directory"] = directory
        if reference is not None:
            recipe["source"]["revision"] = reference
        if source is not None:
            recipe["source"]["path"] = str(source)
        path = self.root / (name + ".json")
        path.write_text(json.dumps(recipe), encoding="utf-8")
        return path

    def test_same_commit_references_and_captured_recipe_hash(self):
        first = self.recipe("fixture-one")
        second = self.recipe("fixture-two", reference="fixture-v1", directory="./.")
        original = first.read_bytes()
        items = resolve_inputs([first, second])
        self.assertEqual(items[0].revision, self.git("rev-parse", "HEAD"))
        self.assertEqual(items[0].revision, items[1].revision)
        self.assertEqual(items[0].sha256, hashlib.sha256(original).hexdigest())
        first.write_text("changed after input resolution")
        self.assertEqual(items[0].recipe["package"]["name"], "fixture-one")
        self.assertEqual(items[0].sha256, hashlib.sha256(original).hexdigest())
        self.assertEqual(items[1].recipe["build"]["directory"], ".")

    def test_one_head_snapshot_even_if_the_reference_moves(self):
        paths = [self.recipe("fixture-one"), self.recipe("fixture-two")]
        with patch("karyo_builder.cli.command", side_effect=["first-head", "later-head"]) as resolver:
            items = resolve_inputs(paths)
        self.assertEqual([item.revision for item in items], ["first-head", "first-head"])
        self.assertEqual(resolver.call_count, 1)

    def test_distinct_commits_are_rejected_or_explicitly_overridden(self):
        paths = [self.recipe("fixture-one"), self.recipe("fixture-two", reference="fixture-v1")]
        (self.source / "source.txt").write_text("second source\n")
        self.commit()
        with self.assertRaisesRegex(ValueError, "one resolved source commit"):
            resolve_inputs(paths)
        items = resolve_inputs(paths, revision_override="fixture-v1")
        self.assertEqual(items[0].revision, items[1].revision)
        self.assertEqual(items[0].revision, self.git("rev-parse", "fixture-v1"))

    def test_incompatible_sets_fail_before_building(self):
        first = self.recipe("fixture-one")
        for other in (self.recipe("fixture-two", directory="subdir"),
                      self.recipe("fixture-three", source=self.root)):
            with self.assertRaisesRegex(ValueError, "one source repository and CMake directory"):
                resolve_inputs([first, other])
        with self.assertRaisesRegex(ValueError, "distinct package names"):
            resolve_inputs([first, first])
        with self.assertRaisesRegex(ValueError, "At least one"):
            resolve_inputs([])


class PackageOwnershipTest(unittest.TestCase):
    def test_shared_directories_are_allowed_but_duplicate_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            one, two = root / "one", root / "two"
            for payload, name in ((one, "one"), (two, "two")):
                (payload / "usr/bin").mkdir(parents=True)
                (payload / "usr/bin" / name).write_text("own payload")
            owners = {}
            claim_payload(one, "one", owners)
            claim_payload(two, "two", owners)
            (two / "usr/bin/one").write_text("even identical data must not have two owners")
            with self.assertRaisesRegex(ValueError, "payload collision"):
                claim_payload(two, "two", {key: value for key, value in owners.items() if value[0] == "one"})

    def test_file_directory_prefix_collisions_are_rejected_in_both_orders(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            one, two = root / "one", root / "two"
            (one / "usr").mkdir(parents=True)
            (one / "usr/shared").write_text("regular file")
            (two / "usr/shared").mkdir(parents=True)
            (two / "usr/shared/nested").write_text("nested payload")
            for first, second in ((one, two), (two, one)):
                owners = {}
                claim_payload(first, "first", owners)
                with self.assertRaisesRegex(ValueError, "payload collision"):
                    claim_payload(second, "second", owners)


class PackageStagingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source, self.build = self.root / "source", self.root / "build"
        self.source.mkdir()

    def stage(self, install):
        """Stage one component with synthetic native tools."""
        recipe = {"package": {"name": "fixture-dev", "version": "1:2.0-1", "architecture": "amd64",
                              "maintainer": "Builder QA <qa@example.invalid>", "description": "Fixture",
                              "section": "libdevel", "depends": ["fixture (= 1:2.0-1)"]},
                  "build": {"directory": ".", "component": "development"}}
        commands, owners = [], {}

        def run(args, **kwargs):
            commands.append(list(map(str, args)))
            if commands[-1][:2] == ["cmake", "--install"]:
                install(Path(kwargs["env"]["DESTDIR"]))

        with patch("karyo_builder.container.run", side_effect=run):
            build_package(recipe, self.source, self.build, self.root / "output", "amd64", owners)
        return commands, owners

    @unittest.skipIf(os.name == "nt", "native Linux symlink staging is required separately")
    def test_component_with_only_a_cross_package_link_is_packaged(self):
        def install(payload):
            (payload / "usr/lib").mkdir(parents=True)
            (payload / "usr/lib/libfixture.so").symlink_to("libfixture.so.2")

        commands, owners = self.stage(install)
        self.assertEqual(owners["usr/lib/libfixture.so"], ("fixture-dev", False))
        control = (self.build / "debian/fixture-dev/DEBIAN/control").read_text(encoding="utf-8")
        self.assertIn("\nVersion: 1:2.0-1\n", control)
        self.assertIn("\nDepends: fixture (= 1:2.0-1)\n", control)
        self.assertIn(["dpkg-deb", "--build", "--root-owner-group", str(self.build / "debian/fixture-dev"),
                       str(self.root / "output/fixture-dev_1%3a2.0-1_amd64.deb")], commands)

    def test_component_with_only_directories_is_still_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "produced no files"):
            self.stage(lambda payload: (payload / "usr/lib").mkdir(parents=True))

    def test_system_directories_are_absolute_in_every_test_mode(self):
        for build_only, testing in ((False, "ON"), (True, "OFF")):
            with self.subTest(build_only=build_only):
                command = configure_command(self.source, self.build, build_only)
                self.assertIn("-DCMAKE_INSTALL_SYSCONFDIR=/etc", command)
                self.assertIn("-DCMAKE_INSTALL_LOCALSTATEDIR=/var", command)
                self.assertIn("-DBUILD_TESTING=" + testing, command)

    @unittest.skipUnless(os.name != "nt" and shutil.which("cmake") and shutil.which("ninja"),
                         "CMake and Ninja are required")
    def test_gnu_install_directories_stage_outside_usr(self):
        (self.source / "data.txt").write_text("fixture\n")
        (self.source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.21)\nproject(Fixture LANGUAGES NONE)\ninclude(GNUInstallDirs)\n"
            "install(FILES data.txt DESTINATION ${CMAKE_INSTALL_SYSCONFDIR}/fixture COMPONENT runtime)\n"
            "install(FILES data.txt DESTINATION ${CMAKE_INSTALL_LOCALSTATEDIR}/lib/fixture COMPONENT runtime)\n")
        payload = self.root / "payload"
        subprocess.run(list(map(str, configure_command(self.source, self.build, True))),
                       check=True, capture_output=True)
        subprocess.run(["cmake", "--install", str(self.build), "--component", "runtime"], check=True,
                       capture_output=True, env=dict(os.environ, DESTDIR=str(payload)))
        self.assertEqual(sorted(path.relative_to(payload).as_posix() for path in payload.rglob("*") if path.is_file()),
                         ["etc/fixture/data.txt", "var/lib/fixture/data.txt"])


if __name__ == "__main__":
    unittest.main()

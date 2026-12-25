# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the sdist, wheel and editable install, then use the programs in them.

Everything happens offline in a copy of the checkout. The programs are compiled
twice, so these tests take longer than the others.
"""
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import unittest
import zipfile

from karyo_builder.distribution_recipe import parse_distribution
from karyo_builder.source_view_filter import VARIABLE
from test_source_view_filter import DROPPED, KEPT, ViewTest, link, packed

ROOT = Path(__file__).resolve().parents[1]
CRATES = ('rust/source-view', 'rust/recipe-model', 'rust/distribution-recipe')
FILTER = 'karyo_builder/karyo-source-view'
RECIPE = 'karyo_builder/karyo-recipe'
PROGRAMS = (FILTER, RECIPE)
HOOK = 'import sys; from setuptools import build_meta; getattr(build_meta, sys.argv[1])(sys.argv[2])'
ABSENT = [name for name in ('pip', 'setuptools') if find_spec(name) is None]
ABSENT += [name for name in ('cargo',) if shutil.which(name) is None]

# Synthetic. The large number is lost if anything reads it as a float.
PRIVATE = 'Private example'
DOCUMENT = f'''\
# Comments and block collections show that this is not read as JSON.
schema: 1
system:
  name: Example
  version: "1.0"
  base:
    repository: https://code.example.invalid/base.git
    ref: main
    recipe: images/standard.json
users:
  - id: owner
    account: {{installer: true}}
    workspaces:
      - id: main
        title: Пример
        desktops: [One, Two]
files:
  - user: owner
    workspace: main
    target: note.txt
    value: {{text: "{PRIVATE}"}}
  - user: owner
    workspace: main
    target: settings.json
    value:
      json: {{number: 123456789012345678901234567890}}
'''.encode()
SUMMARY = ('{"status": "valid", "schema": 1, "confidential": true, "users": 1, "workspaces": 1, "desktops": 2, '
           '"repositories": 0, "files": 2, "extensions": 0}\n')
# How fetch, prepare, build and export-seeds read a recipe.
LOAD = '''
import json, sys
from karyo_builder.distribution_recipe import load_distribution
value, raw = load_distribution(sys.argv[1])
print(json.dumps([value, raw.decode()]))
'''
REFUSAL = '#!/bin/sh\necho "karyo-builder: Only distribution schema 1 is supported" >&2\nexit 1\n'


def run(*command, **options):
    """Finish one build step, or fail with its complete log."""
    process = subprocess.run(list(map(str, command)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors='replace', **options)
    if process.returncode:
        raise RuntimeError(f'{command} failed:\n{process.stdout}')


def build(hook, source, output):
    """Call one hook of the build backend like pip does, and return its only file."""
    run(sys.executable, '-c', HOOK, hook, output, cwd=source)
    [result] = output.iterdir()
    return result


def canonical(value):
    """Compare data without the order of its fields, but unlike == tell true from 1."""
    return json.dumps(value, sort_keys=True)


@unittest.skipIf(os.name == 'nt', 'native programs')
@unittest.skipIf(ABSENT, 'building distributions needs ' + ', '.join(ABSENT))
class DistributionTest(ViewTest):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        checkout = root / 'checkout'
        # Only in src are these names programs. In rust, karyo-recipe is a folder of modules.
        for name, ignored in (('src', ('__pycache__', '*.egg-info', *(Path(program).name for program in PROGRAMS))),
                              ('rust', ('target', 'Cargo.lock'))):
            shutil.copytree(ROOT / name, checkout / name, ignore=shutil.ignore_patterns(*ignored))
        for name in ('LICENSE', 'README.md', 'pyproject.toml', 'setup.py'):
            shutil.copy(ROOT / name, checkout)
        # Leftovers of builds in the checkout must not reach a distribution.
        for name in (*(f'src/{program}' for program in PROGRAMS),
                     *(f'{crate}/{name}' for crate in CRATES for name in ('Cargo.lock', 'target/stale.rs'))):
            (checkout / name).parent.mkdir(exist_ok=True)
            (checkout / name).write_text('stale')
        cls.sdist = build('build_sdist', checkout, root / 'sdist')
        with tarfile.open(cls.sdist) as archive:
            cls.files = {member.name.partition('/')[2] for member in archive.getmembers() if member.isfile()}
            archive.extractall(root, filter='data')
        cls.source = root / cls.sdist.name.removesuffix('.tar.gz')
        cls.wheel = build('build_wheel', cls.source, root / 'wheel')
        cls.site = root / 'site'
        run(sys.executable, '-m', 'pip', 'install', '--no-index', '--no-deps', '--target', cls.site, cls.wheel)

    def execute(self, path, *command, **variables):
        """Run a new process that imports Builder from one directory."""
        environment = {name: value for name, value in os.environ.items() if name != VARIABLE}
        return subprocess.run(command, env={**environment, 'PYTHONPATH': str(path), **variables},
                              cwd=self.root, capture_output=True, text=True)

    def builder(self, path, *arguments, **variables):
        """Run the command of one installation."""
        script = Path(path, 'bin/karyo-builder')
        command = [script] if script.is_file() else [sys.executable, '-m', 'karyo_builder']
        return self.execute(path, *command, *arguments, **variables)

    def without(self, program):
        """Copy the installed wheel and move one program to the only added directory of PATH."""
        site, tools = self.root / 'site', self.root / 'tools'
        shutil.copytree(self.site, site)
        tools.mkdir()
        moved = (site / program).rename(tools / Path(program).name)
        return site, moved, {'PATH': f'{tools}{os.pathsep}{os.environ["PATH"]}'}

    def source_view(self, path, **variables):
        """Return the inputs and the finished process of one export."""
        args = self.snapshot(packed(KEPT, link('kept'), DROPPED))
        return args, self.builder(path, 'source-view', args.recipe, '--snapshot', args.snapshot,
                                  '--output', args.output, **variables)

    def assert_exports(self, path, program, **variables):
        """Expect an exact view that records this program."""
        args, process = self.source_view(path, **variables)
        self.assertEqual((process.returncode, process.stderr), (0, ''))
        [folder] = args.output.iterdir()
        self.assert_exact_view(args, folder, program)

    def recipe(self):
        """Return the path of the recipe and an unused path for its plan."""
        folder = Path(tempfile.mkdtemp(dir=self.root))
        (folder / 'distro.yaml').write_bytes(DOCUMENT)
        return folder / 'distro.yaml', folder / 'plan.json'

    def assert_reads_recipes(self, path):
        """Expect the results of the Python validation from every reader of a recipe."""
        recipe, plan = self.recipe()
        for arguments in (('validate', recipe), ('plan', recipe), ('plan', recipe, '--output', plan)):
            with self.subTest(arguments=arguments):
                process = self.builder(path, *arguments)
                self.assertEqual((process.returncode, process.stdout, process.stderr), (0, SUMMARY, ''))
        process = self.execute(path, sys.executable, '-c', LOAD, recipe)
        self.assertEqual((process.returncode, process.stderr), (0, ''))
        value, raw = json.loads(process.stdout)
        self.assertEqual(raw.encode(), DOCUMENT)
        expected = parse_distribution(DOCUMENT)
        self.assertEqual(canonical(value), canonical(expected))
        for item in expected['files']:
            item['value'] = {'redacted': True}
        self.assertEqual(plan.stat().st_mode & 0o777, 0o600)
        self.assertEqual(canonical(json.loads(plan.read_bytes())), canonical(
            {'kind': 'distribution-plan', 'base_resolved': False, 'configuration': expected}))

    def assert_refuses_recipes(self, path, **variables):
        """Expect a safe error from every reader of a recipe that is actually valid."""
        recipe, plan = self.recipe()
        for arguments in (('validate', recipe), ('plan', recipe), ('plan', recipe, '--output', plan)):
            with self.subTest(arguments=arguments):
                process = self.builder(path, *arguments, **variables)
                self.assertEqual((process.returncode, process.stdout), (1, ''))
                self.assertRegex(process.stderr, r'\Akaryo-builder: [^\n]+\n\Z')
                self.assertNotIn(PRIVATE, process.stderr)
                self.assertNotIn(str(recipe), process.stderr)
        self.assertFalse(plan.exists())
        process = self.execute(path, sys.executable, '-c', LOAD, recipe, **variables)
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(process.stdout, '')

    def test_sdist_has_all_sources_and_no_build_results(self):
        sources = {path.relative_to(ROOT).as_posix() for crate in CRATES for folder in ('src', 'tests', 'examples')
                   for path in (ROOT / crate / folder).rglob('*.rs')}
        sources.update(f'{crate}/Cargo.toml' for crate in CRATES)
        self.assertEqual({name for name in self.files if name.startswith('rust/')}, sources)
        self.assertLessEqual({'pyproject.toml', 'setup.py'}, self.files)
        self.assertFalse({f'src/{program}' for program in PROGRAMS} & self.files)

    def test_wheel_fits_this_platform_and_every_python(self):
        platform = sysconfig.get_platform().replace('-', '_').replace('.', '_')
        self.assertTrue(self.wheel.name.endswith(f'-py3-none-{platform}.whl'), self.wheel.name)
        with zipfile.ZipFile(self.wheel) as archive:
            for program in PROGRAMS:
                self.assertTrue(archive.getinfo(program).external_attr >> 16 & 0o100, program)
            [metadata] = [name for name in archive.namelist() if name.endswith('.dist-info/WHEEL')]
            self.assertIn('Root-Is-Purelib: false', archive.read(metadata).decode())

    def test_installed_wheel_uses_its_own_program(self):
        self.assert_exports(self.site, self.site / FILTER)

    def test_installed_wheel_reads_recipes(self):
        self.assert_reads_recipes(self.site)

    def test_incomplete_installation_ignores_a_program_on_path(self):
        site, program, search = self.without(FILTER)
        args, process = self.source_view(site, **search)
        self.assertEqual((process.returncode, process.stdout), (1, ''))
        self.assertIn(f'{site / FILTER} is missing', process.stderr)
        self.assertFalse(args.output.exists())
        # The other stages do not need the program.
        self.assertEqual(self.builder(site, 'package', '--help', **search).returncode, 0)
        # Only its absolute path selects a program outside the package.
        self.assert_exports(site, program, **search, **{VARIABLE: str(program)})

    def test_recipes_have_no_fallback(self):
        """Neither PATH nor Python may replace a missing or failed recipe program."""
        site, _, search = self.without(RECIPE)
        self.assert_refuses_recipes(site, **search)
        (site / RECIPE).write_text(REFUSAL)
        (site / RECIPE).chmod(0o755)
        self.assert_refuses_recipes(site, **search)

    def test_editable_install_builds_the_programs_in_place(self):
        for program in PROGRAMS:
            self.assertFalse((self.source / 'src' / program).exists())
        wheel = build('build_editable', self.source, self.root / 'editable')
        with zipfile.ZipFile(wheel) as archive:
            self.assertFalse(set(PROGRAMS) & set(archive.namelist()))
            [path] = [archive.read(name).decode().strip() for name in archive.namelist() if name.endswith('.pth')]
        self.assertEqual(Path(path), self.source / 'src')
        self.assert_exports(path, self.source / 'src' / FILTER)
        self.assert_reads_recipes(path)
        # Cargo must not leave a lock file or its results beside the sources.
        self.assertEqual({item.relative_to(self.source).as_posix()
                          for item in (self.source / 'rust').rglob('*') if item.is_file()},
                         {name for name in self.files if name.startswith('rust/')})

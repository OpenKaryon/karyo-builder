# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the sdist, wheel and editable install, then export views with them.

Everything happens offline in a copy of the checkout. The filter is compiled
twice, so these tests take longer than the others.
"""
from importlib.util import find_spec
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

from karyo_builder.source_view_filter import VARIABLE
from test_source_view_filter import DROPPED, KEPT, ViewTest, link, packed

ROOT = Path(__file__).resolve().parents[1]
CRATE = 'rust/source-view'
PROGRAM = 'karyo_builder/karyo-source-view'
HOOK = 'import sys; from setuptools import build_meta; getattr(build_meta, sys.argv[1])(sys.argv[2])'
ABSENT = [name for name in ('pip', 'setuptools') if find_spec(name) is None]
ABSENT += [name for name in ('cargo',) if shutil.which(name) is None]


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


@unittest.skipIf(os.name == 'nt', 'native filter process')
@unittest.skipIf(ABSENT, 'building distributions needs ' + ', '.join(ABSENT))
class DistributionTest(ViewTest):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        checkout = root / 'checkout'
        for name in ('src', 'rust'):
            shutil.copytree(ROOT / name, checkout / name, ignore=shutil.ignore_patterns(
                '__pycache__', '*.egg-info', 'target', 'Cargo.lock', Path(PROGRAM).name))
        for name in ('LICENSE', 'README.md', 'pyproject.toml', 'setup.py'):
            shutil.copy(ROOT / name, checkout)
        # Leftovers of builds in the checkout must not reach a distribution.
        for name in (f'src/{PROGRAM}', f'{CRATE}/Cargo.lock'):
            (checkout / name).write_text('stale')
        cls.sdist = build('build_sdist', checkout, root / 'sdist')
        with tarfile.open(cls.sdist) as archive:
            archive.extractall(root, filter='data')
        cls.source = root / cls.sdist.name.removesuffix('.tar.gz')
        cls.wheel = build('build_wheel', cls.source, root / 'wheel')
        cls.site = root / 'site'
        run(sys.executable, '-m', 'pip', 'install', '--no-index', '--no-deps', '--target', cls.site, cls.wheel)

    def builder(self, path, *arguments, **variables):
        """Run the command in a new process that imports Builder from one directory."""
        script = Path(path, 'bin/karyo-builder')
        command = [script] if script.is_file() else [sys.executable, '-m', 'karyo_builder']
        environment = {name: value for name, value in os.environ.items() if name != VARIABLE}
        return subprocess.run([*command, *arguments], env={**environment, 'PYTHONPATH': str(path), **variables},
                              cwd=self.root, capture_output=True, text=True)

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

    def test_sdist_has_all_sources_and_no_build_results(self):
        with tarfile.open(self.sdist) as archive:
            names = {name.partition('/')[2] for name in archive.getnames()}
        crate = {path.relative_to(ROOT).as_posix() for path in (ROOT / CRATE).glob('*/*.rs')}
        self.assertLessEqual({'pyproject.toml', 'setup.py', f'{CRATE}/Cargo.toml', *crate}, names)
        self.assertFalse({f'src/{PROGRAM}', f'{CRATE}/Cargo.lock'} & names)

    def test_wheel_fits_this_platform_and_every_python(self):
        platform = sysconfig.get_platform().replace('-', '_').replace('.', '_')
        self.assertTrue(self.wheel.name.endswith(f'-py3-none-{platform}.whl'), self.wheel.name)
        with zipfile.ZipFile(self.wheel) as archive:
            self.assertTrue(archive.getinfo(PROGRAM).external_attr >> 16 & 0o100)
            [metadata] = [name for name in archive.namelist() if name.endswith('.dist-info/WHEEL')]
            self.assertIn('Root-Is-Purelib: false', archive.read(metadata).decode())

    def test_installed_wheel_uses_its_own_program(self):
        self.assert_exports(self.site, self.site / PROGRAM)

    def test_incomplete_installation_ignores_a_program_on_path(self):
        site, tools = self.root / 'site', self.root / 'tools'
        shutil.copytree(self.site, site)
        tools.mkdir()
        program = (site / PROGRAM).rename(tools / Path(PROGRAM).name)
        search = {'PATH': f'{tools}{os.pathsep}{os.environ["PATH"]}'}
        args, process = self.source_view(site, **search)
        self.assertEqual((process.returncode, process.stdout), (1, ''))
        self.assertIn(f'{site / PROGRAM} is missing', process.stderr)
        self.assertFalse(args.output.exists())
        # The other stages do not need the program.
        self.assertEqual(self.builder(site, 'package', '--help', **search).returncode, 0)
        # Only its absolute path selects a program outside the package.
        self.assert_exports(site, program, **search, **{VARIABLE: str(program)})

    def test_editable_install_builds_the_program_in_place(self):
        program = self.source / 'src' / PROGRAM
        self.assertFalse(program.exists())
        wheel = build('build_editable', self.source, self.root / 'editable')
        with zipfile.ZipFile(wheel) as archive:
            self.assertNotIn(PROGRAM, archive.namelist())
            [path] = [archive.read(name).decode().strip() for name in archive.namelist() if name.endswith('.pth')]
        self.assertEqual(Path(path), self.source / 'src')
        self.assert_exports(path, program)
        # Cargo must not leave a lock file or its results beside the sources.
        self.assertEqual({path.name for path in (self.source / CRATE).iterdir()}, {'Cargo.toml', 'src', 'tests'})

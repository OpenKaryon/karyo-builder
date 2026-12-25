# SPDX-License-Identifier: GPL-3.0-or-later
"""Compile Builder's Rust programs and install them inside the Python package.

All other metadata is in pyproject.toml. Cargo works offline, so the crates must
already be available. docs/SOURCE_VIEW_STAGE.md describes the packaged ones.
"""
import os
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_ext import build_ext

# The crate of each program, followed by the sibling crates that it depends on.
PROGRAMS = {
    'karyo-source-view': ('source-view',),
    'karyo-recipe': ('recipe-model', 'distribution-recipe'),
}


def crate_sources(crate):
    """List what an sdist needs of one crate, without lock files or build results."""
    folder = Path('rust', crate)
    modules = [path for name in ('src', 'tests', 'examples') for path in (folder / name).rglob('*.rs')]
    return [str(path) for path in (folder / 'Cargo.toml', *sorted(modules))]


class BuildProgram(build_ext):
    """Build a program with Cargo in the place of an extension module.

    setuptools then puts it into wheels and next to the modules of an editable
    install, and adds its sources to the sdist, without any rules of our own.
    """

    def get_ext_filename(self, fullname):
        return os.path.join(*fullname.split('.'))

    def build_extension(self, ext):
        name = ext.name.rpartition('.')[2]
        crate = Path('rust', PROGRAMS[name][0])
        # Unlike `cargo build`, this neither reads nor writes a Cargo.lock beside
        # the sources: each distribution determines the versions of its crates.
        # Cargo's own default target directory would be inside the crate.
        target = os.environ.get('CARGO_TARGET_DIR') or os.path.join(self.build_temp, 'cargo')
        self.spawn(['cargo', 'install', '--offline', '--path', str(crate), '--root', self.build_temp,
                    '--target-dir', target, '--no-track', '--force'])
        program = self.get_ext_fullpath(ext.name)
        self.mkpath(os.path.dirname(program))
        self.copy_file(os.path.join(self.build_temp, 'bin', name), program)


class PlatformWheel(bdist_wheel):
    """Tag wheels for one platform, but not for one version of Python."""

    def get_tag(self):
        return 'py3', 'none', super().get_tag()[2]


setup(
    ext_modules=[Extension(
        f'karyo_builder.{name}',
        [source for crate in crates for source in crate_sources(crate)],
        # The programs need Unix. Elsewhere only the commands that run them are missing.
        optional=os.name != 'posix',
    ) for name, crates in PROGRAMS.items()],
    cmdclass={'build_ext': BuildProgram, 'bdist_wheel': PlatformWheel},
)

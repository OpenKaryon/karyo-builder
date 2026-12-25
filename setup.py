# SPDX-License-Identifier: GPL-3.0-or-later
"""Compile the source view filter and install it inside the Python package.

All other metadata is in pyproject.toml. Cargo works offline, so the crates must
already be available. docs/SOURCE_VIEW_STAGE.md describes the packaged ones.
"""
import os
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_ext import build_ext

CRATE = Path('rust/source-view')
PROGRAM = 'karyo-source-view'


class BuildProgram(build_ext):
    """Build a program with Cargo in the place of an extension module.

    setuptools then puts it into wheels and next to the modules of an editable
    install, and adds its sources to the sdist, without any rules of our own.
    """

    def get_ext_filename(self, fullname):
        return os.path.join(*fullname.split('.'))

    def build_extension(self, ext):
        # Unlike `cargo build`, this neither reads nor writes a Cargo.lock beside
        # the sources: each distribution determines the versions of its crates.
        # Cargo's own default target directory would be inside the crate.
        target = os.environ.get('CARGO_TARGET_DIR') or os.path.join(self.build_temp, 'cargo')
        self.spawn(['cargo', 'install', '--offline', '--path', str(CRATE), '--root', self.build_temp,
                    '--target-dir', target, '--no-track', '--force'])
        program = self.get_ext_fullpath(ext.name)
        self.mkpath(os.path.dirname(program))
        self.copy_file(os.path.join(self.build_temp, 'bin', PROGRAM), program)


class PlatformWheel(bdist_wheel):
    """Tag wheels for one platform, but not for one version of Python."""

    def get_tag(self):
        return 'py3', 'none', super().get_tag()[2]


setup(
    ext_modules=[Extension(
        f'karyo_builder.{PROGRAM}',
        [str(path) for path in (CRATE / 'Cargo.toml', *sorted(CRATE.glob('src/*.rs')),
                                *sorted(CRATE.glob('tests/*.rs')))],
        # The crate needs Unix. Elsewhere only the source-view stage is missing.
        optional=os.name != 'posix',
    )],
    cmdclass={'build_ext': BuildProgram, 'bdist_wheel': PlatformWheel},
)

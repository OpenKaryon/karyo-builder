# SPDX-License-Identifier: GPL-3.0-or-later
from pathlib import Path
import os
import subprocess
import tempfile
import unittest

from karyo_builder.image import capture_configuration


class ImageConfigurationTest(unittest.TestCase):
    def test_rootfs_policy_is_captured_from_committed_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source'
            source.mkdir()
            subprocess.run(['git', 'init', '-q', str(source)], check=True)
            def git(*args):
                return subprocess.run(['git', '-C', str(source), *args], check=True,
                                      capture_output=True, text=True)
            git('config', 'core.autocrlf', 'false')
            config = source / 'live/preview/rootfs'
            config.mkdir(parents=True)
            exclusions = 'var/cache/apt/pkgcache.bin\nvar/cache/apt/srcpkgcache.bin\n'
            (config / 'excludes').write_text(exclusions)
            git('add', '.')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                'commit', '-m', 'Capture fixture\n\nCo-Authored-By: Codex <noreply@openai.com>')
            revision = git('rev-parse', 'HEAD').stdout.strip()
            (config / 'excludes').write_text('uncommitted-edit\n')
            previous = os.umask(0o077)
            try:
                captured, binding = capture_configuration(source, 'HEAD', 'live/preview', root / 'captured')
                if os.name == 'posix':
                    self.assertEqual((captured/'rootfs').stat().st_mode & 0o777, 0o755)
            finally:
                os.umask(previous)
            self.assertEqual(binding['revision'], revision)
            self.assertEqual((captured / 'rootfs/excludes').read_text(), exclusions)
            self.assertEqual(len(binding['archive_sha256']), 64)

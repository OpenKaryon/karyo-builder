# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.image import capture_repository, install_media_archive
from karyo_builder.image_inputs import installed_identities, sha256, verify_media_access
from karyo_builder.image_size import package_sizes
from karyo_builder.repository import file_inventory


class InstalledIdentitiesTest(unittest.TestCase):
    def test_held_packages_are_counted_consistently_with_the_size_report(self):
        states = {'plain': 'install ok installed', 'held': 'hold ok installed',
                  'removed': 'deinstall ok config-files', 'held-config': 'hold ok config-files',
                  'purged': 'purge ok not-installed', 'unpacked': 'install ok unpacked',
                  'broken': 'hold reinstreq installed'}
        status = '\n'.join(f'Package: {name}\nStatus: {state}\nVersion: 1\nArchitecture: amd64\n'
                           for name, state in states.items())
        with patch('karyo_builder.image_inputs.subprocess.check_output', return_value=status):
            installed = installed_identities('fixture')
        self.assertEqual(installed, [('held', '1', 'amd64'), ('plain', '1', 'amd64')])
        packages, missing = package_sizes(status)
        self.assertEqual(sorted(row['package'] for row in packages + missing), ['held', 'plain'])


@unittest.skipUnless(os.name == 'posix', 'native filesystem modes')
class MediaDirectoryTest(unittest.TestCase):
    empty = 'squashfs-root/opt/karyo/archive/pool/empty'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'source'
        payload = source / 'repository'
        (payload / 'pool/empty').mkdir(parents=True)
        (payload / 'archive-keyring.gpg').write_bytes(b'fixture')
        manifest = source / 'manifest.json'
        manifest.write_text(json.dumps({
            'kind': 'signed-apt-repository', 'status': 'success', 'signatures': 'verified',
            'configuration': {'codename': 'trixie', 'architecture': 'amd64'},
            'files': file_inventory(payload)}))
        self.repository = root / 'captured'
        with patch('karyo_builder.image.command'):
            capture_repository(source, sha256(manifest), self.repository)
        include = root / 'include'
        install_media_archive(include, self.repository, 'main')
        include.chmod(0o755)
        self.tree = {(Path('squashfs-root') / path.relative_to(include)).as_posix():
                     stat.filemode(path.stat().st_mode) for path in (include, *include.rglob('*'))}

    def verify(self, tree):
        listing = '\n'.join(f'{mode} 0/0 4 2026-01-01 11:30 {path}' for path, mode in tree.items())
        with patch('karyo_builder.image_inputs.subprocess.check_output', return_value=listing):
            verify_media_access('filesystem.squashfs', self.repository)

    def test_captured_empty_directory_is_accepted(self):
        self.assertIn(self.empty, self.tree)
        self.verify(self.tree)

    def test_empty_directory_mode_type_and_presence_are_checked(self):
        for mode in ('drwx------', 'drwxrwxrwx', '-rw-r--r--'):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'Unexpected media path'):
                self.verify({**self.tree, self.empty: mode})
        with self.assertRaisesRegex(ValueError, 'Missing media path'):
            self.verify({path: mode for path, mode in self.tree.items() if path != self.empty})

    def test_paths_absent_from_the_capture_are_rejected(self):
        for name, mode in (('extra', 'drwxr-xr-x'), ('extra.deb', '-rw-r--r--')):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Unexpected media path'):
                self.verify({**self.tree, 'squashfs-root/opt/karyo/archive/pool/' + name: mode})

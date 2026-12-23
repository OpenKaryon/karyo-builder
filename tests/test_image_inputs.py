# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.image import capture_repository, install_media_archive
from karyo_builder.image_inputs import installed_identities, is_installed, resolved_inputs, sha256, verify_media_access
from karyo_builder.image_packages import reconcile
from karyo_builder.image_size import package_sizes
from karyo_builder.repository import file_inventory


class InstalledIdentitiesTest(unittest.TestCase):
    def test_only_complete_installed_states_are_counted(self):
        self.assertTrue(is_installed({'Status': 'unknown  ok installed'}))
        for value in ('invalid ok installed', 'ok installed', 'purge ok config-files',
                      'install reinstreq installed', 'install ok half-installed'):
            with self.subTest(value=value):
                self.assertFalse(is_installed({'Status': value}))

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


class ResolvedInputsTest(unittest.TestCase):
    states = {('library', '1:1.0', 'amd64'): 'install ok installed',
              ('library', '1:1.0', 'i386'): 'deinstall ok installed',
              ('library-data', '2', 'all'): 'purge ok installed',
              ('library-dev', '1:1.0', 'amd64'): 'deinstall ok config-files'}
    status = '\n'.join(f'Package: {name}\nStatus: {state}\nVersion: {version}\nArchitecture: {architecture}\n'
                       for (name, version, architecture), state in states.items())
    # An absent Status never describes an installed package.
    status += '\nPackage: library-doc\nArchitecture: all\n'

    def resolve(self, identities):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        build, repository = Path(temporary.name) / 'build', Path(temporary.name) / 'repository'
        cache = build / 'cache/packages.chroot'
        cache.mkdir(parents=True)
        (repository / 'pool').mkdir(parents=True)
        for index, identity in enumerate(identities):
            (cache / f'{index}.deb').write_text('\t'.join(identity) + '\n')

        def native(arguments, **_):
            return Path(arguments[-1]).read_text() if arguments[0] == 'dpkg-deb' else self.status
        with patch('karyo_builder.image_inputs.subprocess.check_output', side_effect=native):
            return resolved_inputs(build, repository)

    def test_pending_removal_selection_does_not_hide_a_shipped_package(self):
        record = self.resolve(self.states)
        def identities(rows):
            return [(row['package'], row['version'], row['architecture']) for row in rows]
        self.assertEqual(identities(record['installed']), list(self.states)[:3])
        self.assertEqual(identities(record['additional_build_inputs']), list(self.states)[3:])
        packages, missing = package_sizes(self.status)
        self.assertEqual(len(packages + missing), len(record['installed']))
        matches = reconcile(['library', 'library:i386=1:1.0', 'library-data=2'], record['installed'], 'amd64')
        self.assertEqual(identities(matches), list(self.states)[:3])

    def test_pending_removal_selection_still_requires_the_exact_binary(self):
        with self.assertRaisesRegex(ValueError, 'Missing exact native binaries.*library:1:1.0:i386'):
            self.resolve([identity for identity in self.states if identity[2] != 'i386'])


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

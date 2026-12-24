# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.image import capture_repository, install_media_archive
from karyo_builder.image_inputs import (binary_identity, installed_identities, is_installed, resolved_inputs,
                                        sha256, verify_media_access)
from karyo_builder.image_packages import reconcile
from karyo_builder.image_size import package_sizes
from karyo_builder.repository import file_inventory
from test_recipe import main_with_args

DIAGNOSTIC = "printf 'synthetic diagnostic\\n' >&2\n"


def answer(text):
    return 'printf %s ' + shlex.quote(text) + '\n'


@contextmanager
def quiet_tools(scripts):
    """Put shell stand-ins on PATH and fail if one of them reaches the terminal.

    Observe descriptor 2 itself: a child never sees redirected Python streams.
    """
    with (tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile() as screen,
          redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
          patch.dict(os.environ, PATH=directory)):
        for name, script in scripts.items():
            path = Path(directory) / name
            path.write_text('#!/bin/sh\n' + script)
            path.chmod(0o700)
        terminal = os.dup(2)
        try:
            os.dup2(screen.fileno(), 2)
            yield
        finally:
            os.dup2(terminal, 2)
            os.close(terminal)
            screen.seek(0)
            leaked = screen.read()
            if leaked:
                raise AssertionError(f'Native diagnostics reached the terminal: {leaked!r}')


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
        with patch('karyo_builder.image_inputs.subprocess.check_output', return_value=status.encode()):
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
            return Path(arguments[-1]).read_bytes() if arguments[0] == 'dpkg-deb' else self.status.encode()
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
        with patch('karyo_builder.image_inputs.subprocess.check_output', return_value=listing.encode()):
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


@unittest.skipUnless(os.name == 'posix', 'native tool descriptors')
class NativeDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.path = root / 'private builds/fixture'
        tree = {Path(name): '-rw-r--r--' for name in (
            'etc/apt/sources.list.d/karyo-media.sources', 'usr/share/keyrings/karyo-archive.gpg')}
        tree.update({parent: 'drwxr-xr-x' for path in tree for parent in path.parents})
        listing = '\n'.join(f'{mode} 0/0 4 2026-01-01 11:30 squashfs-root/{path}' for path, mode in tree.items())
        status = 'Package: tool\nStatus: install ok installed\nVersion: 1\nArchitecture: amd64\n'
        # Every native call of the module, with its tool and acceptable output.
        self.calls = (('dpkg-deb', 'tool\t1\tamd64\n', lambda: binary_identity(self.path)),
                      ('unsquashfs', status, lambda: installed_identities(self.path)),
                      ('unsquashfs', listing, lambda: verify_media_access(self.path, root)))

    def test_every_call_captures_diagnostics_on_success_and_failure(self):
        for tool, output, call in self.calls:
            with self.subTest(tool=tool, output=output):
                with quiet_tools({tool: answer(output) + DIAGNOSTIC}):
                    call()
                with (quiet_tools({tool: answer(output) + DIAGNOSTIC + 'exit 3\n'}),
                      self.assertRaises(subprocess.CalledProcessError) as caught):
                    call()
                error = caught.exception
                self.assertEqual((error.returncode, error.stderr), (3, None))
                self.assertEqual(error.__context__.stderr, b'synthetic diagnostic\n')
                self.assertIn(str(self.path), error.__context__.cmd)

    def test_absent_tools_and_malformed_output_differ_from_a_failed_exit(self):
        for tool, output, call in self.calls:
            with self.subTest(tool=tool, output=output):
                with quiet_tools({}), self.assertRaises(FileNotFoundError) as caught:
                    call()
                self.assertEqual(caught.exception.filename, tool)
                with quiet_tools({tool: answer('malformed') + DIAGNOSTIC}), self.assertRaises(ValueError) as caught:
                    call()
                self.assertNotIn(str(self.path), str(caught.exception))

    def test_command_line_prints_tool_and_status_without_paths_or_arguments(self):
        reason = '''printf "dpkg-deb: error: '%s' is damaged: Input/output error\\n" "$3" >&2
printf "dpkg-deb: error: parsing file '/tmp/private tree/control' near line 3\\n" >&2
'''
        expected = "Command 'dpkg-deb' returned non-zero exit status 2."
        for script in (reason, '', DIAGNOSTIC):
            with (self.subTest(script=script), quiet_tools({'dpkg-deb': script + 'exit 2\n'}),
                  patch('karyo_builder.image.build_image', side_effect=lambda _: binary_identity(self.path))):
                self.assertEqual(main_with_args([
                    'image', 'recipe.json', '--configuration', '.', '--repository', '.',
                    '--repository-manifest-sha256', '0', '--work-root', '.', '--output', '.']), 1)
                self.assertEqual(sys.stderr.getvalue(), f'karyo-builder: {expected}\n')

    def test_undecodable_diagnostics_do_not_replace_the_result(self):
        tool, output, call = self.calls[1]
        undecodable = "printf '\\377\\n' >&2\n"
        with quiet_tools({tool: answer(output) + undecodable}):
            self.assertEqual(call(), [('tool', '1', 'amd64')])
        with quiet_tools({tool: undecodable + 'exit 1\n'}), self.assertRaises(subprocess.CalledProcessError):
            call()
        # The parsed output itself must still be valid text.
        with quiet_tools({tool: answer(output) + "printf '\\377'\n"}), self.assertRaises(UnicodeDecodeError):
            call()

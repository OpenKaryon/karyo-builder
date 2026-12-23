# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import chdir, redirect_stderr
import io
import json
from pathlib import Path
import os
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder.image import build_image, capture_configuration

HOOK = 'hooks/normal/0100-fixture.hook.chroot'
SETTINGS = 'includes.chroot/etc/réglages du poste.conf'


def git(source, *args):
    return subprocess.run(['git', '-C', str(source), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(source):
    git(source, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
        '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'Synthetic configuration')


def repository(root):
    source = root / 'source'
    source.mkdir()
    git(source, 'init', '-q')
    git(source, 'config', 'core.autocrlf', 'false')
    for name, content, mode in ((HOOK, '#!/bin/sh\ntrue\n', 0o755), (SETTINGS, 'first\nsecond\n', 0o644)):
        path = source / 'live/preview' / name
        path.parent.mkdir(parents=True)
        path.write_bytes(content.encode())
        path.chmod(mode)
    git(source, 'add', '.')
    commit(source)
    return source


def tree(folder):
    return {path.relative_to(folder).as_posix():
            (stat.S_IMODE(path.stat().st_mode), None if path.is_dir() else path.read_bytes())
            for path in folder.rglob('*')}


class ImageConfigurationTest(unittest.TestCase):
    def workspace(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    @unittest.skipUnless(os.name == 'posix', 'native filesystem modes')
    def test_capture_ignores_local_git_state_and_invocation_directory(self):
        root = self.workspace()
        source = repository(root)
        for name in ('before', 'after'):
            (root / name).mkdir()
        config, binding = capture_configuration(source, 'HEAD', 'live/preview', root / 'before/captured')
        expected = tree(config)
        self.assertEqual(expected[HOOK], (0o755, b'#!/bin/sh\ntrue\n'))
        self.assertEqual(expected[SETTINGS], (0o644, b'first\nsecond\n'))

        git(source, 'config', 'core.autocrlf', 'true')
        git(source, 'config', 'tar.umask', '0077')
        (source / '.git/info').mkdir(exist_ok=True)
        (source / '.git/info/attributes').write_text('*.hook.chroot export-ignore\n')
        (source / 'live/preview' / HOOK).unlink()
        (source / 'live/preview' / SETTINGS).write_text('uncommitted\n')
        (source / 'live/preview/untracked').write_text('uncommitted\n')
        with chdir(root / 'after'), patch.dict(os.environ, GIT_DIR=str(root / 'unrelated.git')):
            config, repeated = capture_configuration('../source', 'HEAD', 'live/preview', Path('captured'))
            self.assertEqual(tree(config), expected)
        self.assertEqual(repeated, binding)
        self.assertEqual(sorted(path.name for path in (root / 'after').iterdir()),
                         ['captured', 'configuration.tar'])

    def test_bare_capture_matches_working_repository(self):
        root = self.workspace()
        source = repository(root)
        bare = root / 'source.git'
        git(root, 'init', '--bare', str(bare))
        git(bare, 'fetch', '--depth=1', str(source), 'HEAD:refs/heads/captured')
        expected, binding = capture_configuration(source, 'HEAD', 'live/preview', root / 'expected')
        config, actual = capture_configuration(bare, 'refs/heads/captured', 'live/preview', root / 'captured')
        self.assertEqual(tree(config), tree(expected))
        self.assertEqual(actual, binding)

    def test_source_may_be_a_repository_subdirectory(self):
        root = self.workspace()
        config, binding = capture_configuration(repository(root) / 'live', 'HEAD', 'preview', root / 'captured')
        self.assertEqual((config / SETTINGS).read_bytes(), b'first\nsecond\n')
        self.assertEqual(binding['directory'], 'preview')

    def test_submodule_is_not_captured_as_an_empty_directory(self):
        root = self.workspace()
        source = repository(root)
        git(source, 'update-index', '--add', '--cacheinfo',
            '160000,' + git(source, 'rev-parse', 'HEAD') + ',live/preview/includes.chroot/vendor')
        commit(source)
        with self.assertRaisesRegex(ValueError, 'submodules'):
            capture_configuration(source, 'HEAD', 'live/preview', root / 'captured')

    def test_lfs_pointer_is_not_captured_as_file_content(self):
        root = self.workspace()
        source = repository(root)
        (source / 'live/preview' / SETTINGS).write_text(
            'version https://git-lfs.github.com/spec/v1\noid sha256:' + '0' * 64 + '\nsize 1\n')
        git(source, 'add', '.')
        commit(source)
        with self.assertRaisesRegex(ValueError, 'LFS'):
            capture_configuration(source, 'HEAD', 'live/preview', root / 'captured')

    @unittest.skipUnless(os.name == 'posix', 'native hook links')
    def test_committed_hook_replaces_stock_link_without_changing_its_target(self):
        root = self.workspace()
        source = repository(root)
        stock = root / 'stock-hook'
        stock.write_text('stock\n')
        recipe = root / 'recipe.json'
        recipe.write_text(json.dumps({
            'schema': 1, 'distribution': 'trixie', 'architecture': 'amd64', 'edition': 'standard-preview',
            'version': '0.1.0', 'configuration_directory': 'live/preview', 'archive_areas': ['main'],
            'packages': ['linux-image-amd64'], 'boot_arguments': 'boot=live',
            'mirror': 'https://mirror.example.test/debian',
            'security_mirror': 'https://mirror.example.test/security'}))

        def signed_repository(_source, _expected, destination):
            destination.mkdir()
            (destination / 'archive-keyring.gpg').write_bytes(b'fixture')
            return {'configuration': {'component': 'main'}}, b'{}'

        def native_stage(arguments, build, _log):
            if arguments[:2] == ['lb', 'config']:
                hook = build / 'config' / HOOK
                hook.parent.mkdir(parents=True)
                hook.symlink_to(stock)
                hook.with_name('0200-stock.hook.chroot').symlink_to(stock)
            else:
                raise RuntimeError('synthetic stop before the native build')

        args = SimpleNamespace(recipe=recipe, configuration=source, revision='HEAD', repository=root,
                               repository_manifest_sha256='0' * 64, work_root=root / 'work', output=root / 'output')
        with patch('karyo_builder.image.native_environment', return_value={}), \
                patch('karyo_builder.image.capture_repository', side_effect=signed_repository), \
                patch('karyo_builder.image.run_image_stage', side_effect=native_stage), \
                redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'synthetic stop'):
            build_image(args)
        config, = (root / 'work').glob('karyo-image-*/live/config')
        self.assertEqual(stock.read_text(), 'stock\n')
        self.assertFalse((config / HOOK).is_symlink())
        self.assertEqual((config / HOOK).read_bytes(), b'#!/bin/sh\ntrue\n')
        self.assertEqual(stat.S_IMODE((config / HOOK).stat().st_mode), 0o755)
        self.assertTrue((config / HOOK).with_name('0200-stock.hook.chroot').is_symlink())
        self.assertEqual((config / SETTINGS).read_bytes(), b'first\nsecond\n')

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

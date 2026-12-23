# SPDX-License-Identifier: GPL-3.0-or-later
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from karyo_builder import distribution_prepare
from karyo_builder.distribution_build import build_distribution
from karyo_builder.distribution_inputs import encoded, sha256_bytes, write
from karyo_builder.distribution_prepare import export_seeds


class DistributionBuildTest(unittest.TestCase):
    def test_stage_order_signing_context_and_overlay_classification(self):
        # The real native image stage is deliberately replaced: this checks the
        # single-entry orchestration without constructing an ISO or signing data.
        for confidential in (True, False):
            with self.subTest(confidential=confidential), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                value = {'schema': 1, 'confidential': confidential, 'system': {'name': 'Example', 'version': '0.1.0',
                    'base': {'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
                    'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [{'id': 'primary', 'title': 'Primary'}]}],
                    'output': {'signing_key': 'A' * 40}}
                configuration = root / 'distribution.yaml'
                raw = encoded(value);configuration.write_bytes(raw)
                args = SimpleNamespace(configuration=configuration, workspace=root / 'job', cache=None, base_checkout=None,
                    secrets=None, sdk_image='example-sdk', gnupg_home=root / 'external-keys', gpg='gpg',
                    work_root=root / 'native', output=root / 'results')
                calls = []
                def fetch(configuration, destination, **kwargs):
                    calls.append('fetch');destination.mkdir();(destination / 'capture.json').write_text('{}')
                    return {'configuration_sha256': sha256_bytes(raw)}
                def prepare(configuration, inputs, expected, destination, **kwargs):
                    calls.append('prepare');destination.mkdir()
                    (destination / 'build.json').write_text(json.dumps({'revision': 'b' * 40}))
                def repository(stage):
                    calls.append('repository');path = stage.output / 'archive';path.mkdir()
                    (path / 'manifest.json').write_text('{}')
                def sign(stage):
                    calls.append('sign');self.assertEqual(stage.key, 'A' * 40)
                    self.assertEqual(stage.gnupg_home, args.gnupg_home)
                    path = stage.output / 'signed';path.mkdir();(path / 'manifest.json').write_text('{}')
                def image(stage):
                    calls.append('image');self.assertEqual(stage.revision, 'b' * 40)
                    self.assertEqual(bool(stage.private_overlay), confidential)
                    self.assertEqual(bool(stage.configuration_overlay), not confidential)
                result = build_distribution(args, fetch=fetch, prepare=prepare, repository=repository, sign=sign,
                                            image=image, native=lambda: calls.append('native'))
                self.assertEqual(calls, ['native', 'fetch', 'prepare', 'repository', 'sign', 'image'])
                self.assertEqual(result['confidential'], confidential)

    def test_native_gate_precedes_reading_distribution_inputs(self):
        def native():
            raise ValueError('wrong host')
        with self.assertRaisesRegex(ValueError, 'wrong host'):
            build_distribution(SimpleNamespace(), native=native)


class SeedExportTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'seeds'
        patcher = mock.patch('os.geteuid', return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        value = {'schema': 1, 'confidential': True, 'system': {'name': 'Example', 'version': '0.1.0',
            'base': {'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
            'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [
                {'id': 'primary', 'title': 'Primary'},
                {'id': 'work', 'title': 'Work', 'vpn_chain': {
                    'outer': 'org.example.outer', 'inner': 'org.example.inner', 'exit_group': 'example'}}]}],
            'files': [{'user': 'owner', 'workspace': 'primary', 'target': '.config/example/' + name,
                       'value': {'secret': 'example.' + name}} for name in ('first', 'second')]}
        (self.root / 'distribution.yaml').write_bytes(encoded(value))
        self.values = {'example': {'first': 'synthetic-one', 'second': 'synthetic-two'},
            'vpn_chains': {'owner': {'work': {'schema': 1,
                'links': {'physical': 'a', 'carrier': 'b', 'applications': 'c', 'direct': 'd'},
                'dns': {'zone': 'example.invalid', 'upstream': [], 'records': []},
                'inner_sha256': '0' * 64, 'outer_sha256': '1' * 64, 'recovery': {}}}}}
        self.save(self.values)

    def save(self, values):
        path = self.root / 'secrets.yaml'
        path.write_bytes(encoded(values))
        path.chmod(0o600)

    def export(self):
        return export_seeds(self.root / 'distribution.yaml', self.root / 'secrets.yaml', self.output)

    def assert_clean(self):
        self.assertEqual({path.name for path in self.root.iterdir()}, {'distribution.yaml', 'secrets.yaml'})

    def assert_exported(self):
        self.assertEqual(self.export(), {'status': 'exported', 'files': 3})
        names = ['file-0', 'file-1', 'chain-owner.work.json']
        self.assertEqual(json.loads((self.output / 'binding.json').read_bytes())['files'], names)
        self.assertEqual({path.name for path in self.output.iterdir()}, {*names, 'binding.json'})
        self.assertEqual((self.output / 'file-1').read_text(), 'synthetic-two')
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for path in self.output.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual({path.name for path in self.root.iterdir()}, {'distribution.yaml', 'secrets.yaml', 'seeds'})

    def test_invalid_fields_create_nothing_and_corrected_retry_succeeds(self):
        def drop_file(values): del values['example']['second']
        def mistype_file(values): values['example']['second'] = 7
        def drop_chain_field(values): del values['vpn_chains']['owner']['work']['recovery']
        for damage in (drop_file, mistype_file, drop_chain_field):
            with self.subTest(damage=damage.__name__):
                values = copy.deepcopy(self.values)
                damage(values)
                self.save(values)
                with (mock.patch.object(distribution_prepare.tempfile, 'mkdtemp') as staging,
                      self.assertRaises(ValueError)):
                    self.export()
                staging.assert_not_called()
                self.assert_clean()
        self.save(self.values)
        self.assert_exported()

    def test_write_failure_removes_staged_data_and_allows_retry(self):
        def fail_last(path, data):
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertFalse(self.output.exists())
            if path.name == 'binding.json':
                raise OSError('synthetic full disk')
            write(path, data)
        with (mock.patch.object(distribution_prepare, 'write', side_effect=fail_last),
              self.assertRaisesRegex(OSError, 'synthetic full disk')):
            self.export()
        self.assert_clean()
        self.assert_exported()

    def test_publication_failure_leaves_nothing_and_allows_retry(self):
        with (mock.patch.object(distribution_prepare, '_rename_new', side_effect=OSError('synthetic rename failure')),
              self.assertRaisesRegex(OSError, 'synthetic rename failure')):
            self.export()
        self.assert_clean()
        self.assert_exported()

    def test_dangling_output_link_is_neither_followed_nor_replaced(self):
        elsewhere = self.root / 'elsewhere'
        self.output.symlink_to(elsewhere)
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertTrue(self.output.is_symlink())
        self.assertFalse(elsewhere.exists())

    def test_existing_output_is_never_replaced(self):
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(list(self.output.iterdir()), [])
        (self.output / 'keep').write_text('existing')
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual([path.name for path in self.output.iterdir()], ['keep'])

    def test_output_created_during_staging_is_preserved(self):
        def compete(path, data):
            write(path, data)
            if path.name == 'binding.json':
                self.output.mkdir()
        with (mock.patch.object(distribution_prepare, 'write', side_effect=compete),
              self.assertRaises(FileExistsError)):
            self.export()
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual({path.name for path in self.root.iterdir()}, {'distribution.yaml', 'secrets.yaml', 'seeds'})

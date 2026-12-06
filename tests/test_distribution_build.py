# SPDX-License-Identifier: GPL-3.0-or-later
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from karyo_builder.distribution_build import build_distribution
from karyo_builder.distribution_inputs import encoded, sha256_bytes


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

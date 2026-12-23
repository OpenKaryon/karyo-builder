# SPDX-License-Identifier: GPL-3.0-or-later
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from karyo_builder import distribution_inputs
from karyo_builder.distribution_inputs import encoded, fetch_distribution, freeze_packages, selections
from karyo_builder.distribution_recipe import validate_distribution
from test_distribution_recipe import configuration


class EncryptionSelectionsTest(unittest.TestCase):
    def test_encrypted_home_keeps_the_explicit_new_runtime_version(self):
        value = configuration()
        value['packages'] = {'install': ['karyo-profile-encryption=0.2.0-1']}
        selected = selections(validate_distribution(value), {'packages': []})
        self.assertEqual(selected['karyo-profile-encryption'], '0.2.0-1')
        self.assertIn('fscrypt', selected)

    def test_automatic_runtime_is_resolved_from_the_captured_cohort(self):
        value = validate_distribution(configuration())
        selected = selections(value, {'packages': []})
        self.assertEqual(selected['karyo-profile-encryption'], '')
        selected = selections(value, {'packages': ['karyo-profile-encryption=0.3.0-2']})
        self.assertEqual(selected['karyo-profile-encryption'], '0.3.0-2')

    def test_deferred_selections_distinguish_pins_from_available_packages(self):
        value = validate_distribution(configuration())
        selected = selections(value, {'packages': ['karyo-profile-encryption=0.3.0-2']})
        packages = [{'package': 'fscrypt', 'architecture': 'all'},
                    {'package': 'karyo-profile-encryption', 'architecture': 'i386'}]
        deferred = distribution_inputs.deferred_packages(selected, packages)
        self.assertIn('karyo-profile-encryption=0.3.0-2', deferred)
        self.assertNotIn('fscrypt', deferred)
        packages.append({'package': 'karyo-profile-encryption', 'architecture': 'amd64'})
        self.assertNotIn('karyo-profile-encryption=0.3.0-2',
                         distribution_inputs.deferred_packages(selected, packages))


class AmbiguousPackagesTest(unittest.TestCase):
    def test_conflicting_selectors_fail_in_either_order(self):
        for base, install in (('1.0', '2.0'), ('2.0', '1.0')):
            with self.subTest(base=base):
                value = configuration()
                value['packages'] = {'install': ['example-tool=' + install]}
                with self.assertRaisesRegex(ValueError, 'version conflicts'):
                    selections(validate_distribution(value), {'packages': ['example-tool=' + base]})

    def test_local_versions_are_diagnosed_independently_of_capture_order(self):
        value = configuration()
        value['packages'] = {'require_local': ['example-tool=2.0']}
        records = [{'package': 'example-tool', 'version': version, 'architecture': 'amd64',
                    'file': 'local-packages/example-tool_' + version + '_amd64.deb'} for version in ('1.0', '2.0')]
        reports = []
        for local in (records, records[::-1]):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / 'distribution.yaml').write_bytes(encoded(value))
                with (mock.patch('os.geteuid', return_value=0),
                      mock.patch.object(distribution_inputs, 'freeze_base', return_value=({'packages': []}, {})),
                      mock.patch.object(distribution_inputs, 'capture_local', return_value=local),
                      self.assertRaisesRegex(ValueError, 'conflicting-inputs.json')):
                    fetch_distribution(root / 'distribution.yaml', root / 'inputs')
                self.assertFalse((root / 'inputs/missing-inputs.json').exists())
                reports.append((root / 'inputs/conflicting-inputs.json').read_bytes())
        self.assertEqual(reports[0], reports[1])
        conflict, = json.loads(reports[0])['conflicts']
        self.assertEqual(conflict['package'], 'example-tool')
        self.assertEqual([row['version'] for row in conflict['inputs']], ['1.0', '2.0'])

    def test_required_local_input_honors_a_pin_from_any_selection(self):
        class RepositoryStage(Exception):
            pass

        def attempt(root, name, base, local_version):
            local = [{'package': 'example-tool', 'version': local_version, 'architecture': 'amd64',
                      'file': 'local-packages/example-tool.deb'}]
            with (mock.patch('os.geteuid', return_value=0),
                  mock.patch.object(distribution_inputs, 'freeze_base', return_value=({'packages': base}, {})),
                  mock.patch.object(distribution_inputs, 'capture_local', return_value=local),
                  mock.patch.object(distribution_inputs, 'catalog_for', side_effect=RepositoryStage)):
                fetch_distribution(root / 'distribution.yaml', root / name)

        pin = 'example-tool=2.0'
        for source, base, install, applications in (
                ('base', [pin], [], []), ('install', [], [pin], []), ('application', [], [], [pin])):
            for required in ('example-tool', 'example-tool:amd64'):
                with self.subTest(source=source, required=required), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    value = configuration()
                    value['packages'] = {'install': install, 'require_local': [required]}
                    value['users'][0]['workspaces'][0]['applications'] = applications
                    (root / 'distribution.yaml').write_bytes(encoded(value))
                    with self.assertRaisesRegex(ValueError, 'missing-inputs.json'):
                        attempt(root, 'rejected', base, '1.0')
                    report = json.loads((root / 'rejected/missing-inputs.json').read_bytes())
                    self.assertEqual(report['required_local'], [required + '=2.0'])
                    # A corrected retry in a fresh directory reaches the repository stage.
                    with self.assertRaises(RepositoryStage):
                        attempt(root, 'corrected', base, '2.0')
                    self.assertFalse((root / 'corrected/missing-inputs.json').exists())

    def freeze(self, identities, selected):
        """Freeze synthetic files; the mapping replaces dpkg-deb inspection."""
        value = validate_distribution(configuration())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in identities:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'synthetic')
            def identity(path):
                version, architecture = identities[path.relative_to(root).as_posix()]
                return {'package': 'example-tool', 'version': version, 'architecture': architecture}
            with mock.patch.object(distribution_inputs, 'package_identity', side_effect=identity):
                return freeze_packages(root, value, selected)

    def test_ambiguity_precedes_the_exact_version_check(self):
        for local, remote in (('1.0', '2.0'), ('2.0', '1.0'), ('2.0', '2.0')):
            with self.subTest(local=local, remote=remote), self.assertRaisesRegex(ValueError, 'Select one version'):
                self.freeze({'local-packages/a.deb': (local, 'amd64'), 'apt/packages/b.deb': (remote, 'all')},
                            {'example-tool': '2.0'})

    def test_single_package_checks_are_preserved(self):
        selected = {'example-tool': ''}
        row, = self.freeze({'local-packages/a.deb': ('2.0', 'amd64')}, selected)
        self.assertEqual((row['file'], row['version'], row['bytes']), ('local-packages/a.deb', '2.0', 9))
        self.assertEqual(selected, {'example-tool': '2.0'})
        with self.assertRaisesRegex(ValueError, 'selected exact version'):
            self.freeze({'local-packages/a.deb': ('1.0', 'amd64')}, {'example-tool': '2.0'})
        with self.assertRaisesRegex(ValueError, 'enabled package architecture'):
            self.freeze({'local-packages/a.deb': ('1.0', 'i386')}, {})


if __name__ == '__main__':
    unittest.main()

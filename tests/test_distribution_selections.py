# SPDX-License-Identifier: GPL-3.0-or-later
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from karyo_builder import distribution_inputs
from karyo_builder.distribution_inputs import encoded, fetch_distribution, freeze_packages, selections, write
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
            for name in ('example-tool', 'example-tool:i386'):
                with self.subTest(base=base, name=name):
                    value = configuration()
                    value['packages'] = {'install': [name + '=' + install]}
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

    def test_vendor_and_local_architectures_share_one_version(self):
        with self.assertRaisesRegex(ValueError, 'conflicting-inputs.json'):
            self.freeze({'local-packages/a.deb': ('1.0', 'i386'), 'apt/packages/b.deb': ('2.0', 'amd64')}, {})

    def test_single_package_checks_are_preserved(self):
        selected = {'example-tool': ''}
        row, = self.freeze({'local-packages/a.deb': ('2.0', 'amd64')}, selected)
        self.assertEqual((row['file'], row['version'], row['bytes']), ('local-packages/a.deb', '2.0', 9))
        self.assertEqual(selected, {'example-tool': '2.0'})
        with self.assertRaisesRegex(ValueError, 'selected exact version'):
            self.freeze({'local-packages/a.deb': ('1.0', 'amd64')}, {'example-tool': '2.0'})
        with self.assertRaisesRegex(ValueError, 'enabled package architecture'):
            self.freeze({'local-packages/a.deb': ('1.0', 'i386')}, {})


class VendorStage(Exception):
    """The first contact with a declared repository."""


class EarlyCaptureTest(unittest.TestCase):
    """The base, local copies and repositories are synthetic; only their order matters."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.configuration = self.root / 'distribution.yaml'
        self.packages = self.root / 'packages'

    def binary(self, version, architecture):
        return {'package': 'example-tool', 'version': version, 'architecture': architecture,
                'file': f'local-packages/example-tool_{version}_{architecture}.deb'}

    def attempt(self, value, output, *, base=(), local=()):
        """Return the failure and whether the base, local and vendor stages were reached."""
        self.configuration.write_bytes(encoded(value))
        with (mock.patch('os.geteuid', return_value=0),
              mock.patch.object(distribution_inputs, 'freeze_base',
                                return_value=({'packages': [], **dict(base)}, {})) as source,
              mock.patch.object(distribution_inputs, 'capture_local', return_value=list(local)) as copies,
              mock.patch.object(distribution_inputs, 'catalog_for', side_effect=VendorStage) as vendor,
              self.assertRaises((ValueError, FileExistsError, VendorStage)) as caught):
            fetch_distribution(self.configuration, output)
        self.assertNotIn(str(self.root), str(caught.exception))
        return caught.exception, [stage.called for stage in (source, copies, vendor)]

    def test_disabled_i386_stops_before_local_copies_and_repositories(self):
        selector = 'example-tool:i386'
        for name, packages, applications in (('install', {'install': [selector]}, []),
                                             ('required', {'require_local': [selector]}, []),
                                             ('application', {}, [selector])):
            value = configuration()
            value['packages'] = packages
            value['users'][0]['workspaces'][0]['applications'] = applications
            with self.subTest(source=name):
                error, reached = self.attempt(value, self.root / name)
                self.assertRegex(str(error), 'require i386 in system.foreign_architectures')
                self.assertEqual(reached, [True, False, False])
                # The same recipe is valid with a base that enables the architecture.
                error, _ = self.attempt(value, self.root / (name + '-enabled'), local=[self.binary('1.0', 'i386')],
                                        base={'foreign_architectures': ['i386']})
                self.assertIsInstance(error, VendorStage)
        error, reached = self.attempt(configuration(), self.root / 'unselected', local=[self.binary('1.0', 'i386')])
        self.assertRegex(str(error), 'require i386 in system.foreign_architectures')
        self.assertEqual(reached, [True, True, False])

    def test_mixed_architecture_versions_stop_before_repositories(self):
        value = configuration()
        value['system']['foreign_architectures'] = ['i386']
        output = self.root / 'mixed'
        error, reached = self.attempt(value, output, local=[self.binary('2.0', 'i386'), self.binary('1.0', 'amd64')])
        self.assertIn('conflicting-inputs.json', str(error))
        self.assertEqual(reached, [True, True, False])
        conflicts = json.loads((output / 'conflicting-inputs.json').read_bytes())['conflicts']
        self.assertEqual([(row['package'], [item['version'] for item in row['inputs']]) for row in conflicts],
                         [('example-tool', ['1.0']), ('example-tool:i386', ['2.0'])])
        error, _ = self.attempt(value, self.root / 'matching',
                                local=[self.binary('1.0', 'i386'), self.binary('1.0', 'amd64')])
        self.assertIsInstance(error, VendorStage)

    def test_local_pin_conflict_stops_before_repository_access(self):
        value = configuration()
        value['system']['foreign_architectures'] = ['i386']
        value['packages'] = {'install': ['example-tool=1.0']}
        for architecture in ('amd64', 'i386'):
            with self.subTest(architecture=architecture):
                error, reached = self.attempt(value, self.root / architecture,
                                              local=[self.binary('2.0', architecture)])
                self.assertIn('selected exact version', str(error))
                self.assertEqual(reached, [True, True, False])

    def test_output_inside_the_package_directory_changes_nothing(self):
        for existing in (False, True):
            if existing:
                self.packages.mkdir()
            for output in (self.packages, self.packages / 'inputs'):
                with self.subTest(existing=existing, output=output.name):
                    error, reached = self.attempt(configuration(), output)
                    self.assertRegex(str(error), 'outside the local package directory')
                    self.assertEqual(reached, [False] * 3)
                    self.assertEqual(self.packages.exists(), existing)
                    self.assertFalse((self.packages / 'inputs').exists())

    def test_an_occupied_output_is_neither_followed_nor_replaced(self):
        existing, absent = self.root / 'existing', self.root / 'absent'
        for name, create in (('existing', Path.mkdir), ('file', Path.touch),
                             ('link', lambda path: path.symlink_to(existing)),
                             ('dangling', lambda path: path.symlink_to(absent))):
            output = self.root / name
            create(output)
            before = output.lstat()
            with self.subTest(name=name):
                error, reached = self.attempt(configuration(), output)
                self.assertIsInstance(error, FileExistsError)
                self.assertEqual(reached, [False] * 3)
                self.assertEqual((output.lstat().st_ino, output.lstat().st_mode), (before.st_ino, before.st_mode))
                self.assertFalse(absent.exists())
                self.assertEqual(list(existing.iterdir()), [])

    def test_restrictions_apply_to_the_resolved_parent_and_to_aliases(self):
        self.packages.mkdir()
        (self.root / 'project/.git').mkdir(parents=True)
        (self.root / 'real').mkdir()
        for name, target in (('packages-alias', 'packages'), ('packages-dangling', 'packages/inputs'),
                             ('git-alias', 'project'), ('alias', 'real')):
            (self.root / name).symlink_to(self.root / target)
        (self.packages / 'outward').symlink_to(self.root / 'real')
        packages, git = 'outside the local package directory', 'outside Git'
        for output, message in ((self.root / 'packages-alias', packages), (self.root / 'packages-alias/inputs', packages),
                                (self.root / 'packages-dangling', packages), (self.packages / 'outward', packages),
                                (self.root / 'git-alias', git), (self.root / 'git-alias/inputs', git),
                                (self.root / '..', 'Select a new'), ('/', 'Select a new'), ('', 'Select a new')):
            with self.subTest(output=str(output)):
                error, reached = self.attempt(configuration(), output)
                self.assertIsInstance(error, ValueError)
                self.assertRegex(str(error), message)
                self.assertEqual(reached, [False] * 3)
                self.assertEqual([path.name for path in self.packages.iterdir()], ['outward'])
        self.assertEqual(list((self.root / 'real').iterdir()), [])
        # A link is still allowed as the parent of a new directory.
        error, _ = self.attempt(configuration(), self.root / 'alias/inputs')
        self.assertIsInstance(error, VendorStage)
        self.assertTrue((self.root / 'real/inputs').is_dir())

    def test_unavailable_local_inputs_are_reported_before_the_base_is_captured(self):
        value, output = configuration(), self.root / 'inputs'
        self.packages.symlink_to(self.root / 'absent')
        error, reached = self.attempt(value, output)
        self.assertRegex(str(error), 'ordinary directory')
        self.assertEqual(reached, [False] * 3)
        self.packages.unlink()
        # An absent directory is still the documented way to have no local packages.
        optional = distribution_inputs.capture_local(self.configuration, validate_distribution(value), output)
        self.assertEqual(optional, [])
        value['packages'] = {'snapshots': [{'directory': name, 'manifest_sha256': '0' * 64}
                                           for name in ('first', 'second')]}
        write(self.packages / 'first/manifest.json', b'{}')
        error, reached = self.attempt(value, output)
        self.assertRegex(str(error), 'snapshots are unavailable')
        self.assertEqual(reached, [False] * 3)
        self.assertFalse(output.exists())
        write(self.packages / 'second/manifest.json', b'{}')
        error, _ = self.attempt(value, output)
        self.assertIsInstance(error, VendorStage)


if __name__ == '__main__':
    unittest.main()

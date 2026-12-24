# SPDX-License-Identifier: GPL-3.0-or-later
import unittest
from karyo_builder.image_packages import package_plan


class ImagePackagePlanTest(unittest.TestCase):
    def test_architecture_and_epoch_remain_separate_from_exact_versions(self):
        plan = package_plan({'packages': ['libwine:amd64=10.0~repack-6+karyo4',
            'libwine:i386=10.0~repack-6+karyo4', 'docker-ce=5:29.10.1-1~debian.13~trixie',
            'linux-image-amd64']})
        self.assertEqual(plan['packages'], ['libwine:amd64', 'libwine:i386', 'docker-ce', 'linux-image-amd64'])
        self.assertIn('Package: libwine:i386\nPin: version 10.0~repack-6+karyo4', plan['build_apt_preferences'])
        self.assertIn('Package: docker-ce\nPin: version 5:29.10.1-1~debian.13~trixie', plan['build_apt_preferences'])
        self.assertEqual(plan['build_apt_preferences'].count('Pin-Priority: -1'), 3)

    def test_unpinned_list_keeps_the_native_candidate_selection(self):
        plan = package_plan({'packages': ['linux-image-amd64', 'chromium']})
        self.assertEqual(plan['packages'], ['linux-image-amd64', 'chromium'])
        self.assertEqual(plan['build_apt_preferences'], '')

    def test_contradictory_versions_are_not_silently_dropped(self):
        with self.assertRaisesRegex(ValueError, 'Conflicting exact image versions'):
            package_plan({'packages': ['example=1.0', 'example=2.0']})

    def test_native_qualifier_does_not_hide_contradictory_versions(self):
        for packages in (['example=1', 'example:amd64=2'], ['example:amd64=2', 'example=1']):
            with self.assertRaisesRegex(ValueError, 'Conflicting exact image versions for example:amd64'):
                package_plan({'architecture': 'amd64', 'packages': packages})

    def test_equal_native_and_distinct_foreign_versions_remain_allowed(self):
        packages = ['example=1', 'example:amd64=1', 'example:i386=2']
        plan = package_plan({'architecture': 'amd64', 'packages': packages})
        self.assertEqual(plan['packages'], ['example', 'example:amd64', 'example:i386'])
        self.assertIn('Package: example:i386\nPin: version 2\n', plan['build_apt_preferences'])

    def test_unpinned_repeat_keeps_the_exact_pin_and_original_selectors(self):
        for packages in (['example', 'example=1'], ['example=1', 'example']):
            recipe = {'architecture': 'amd64', 'packages': list(packages)}
            plan = package_plan(recipe)
            self.assertEqual(plan['packages'], ['example'])
            self.assertEqual(plan['selectors'], packages)
            self.assertEqual(plan['build_apt_preferences'].count('Pin: version 1\n'), 1)
            self.assertEqual(recipe['packages'], packages)

    def test_build_rejects_conflicting_pins_before_creating_outputs(self):
        from pathlib import Path
        from types import SimpleNamespace
        import tempfile
        from unittest.mock import patch
        from karyo_builder.image import build_image
        recipe = {'architecture': 'amd64', 'packages': ['example=1', 'example:amd64=2']}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'recipe.json').write_text('{}')
            args = SimpleNamespace(recipe=root / 'recipe.json', output=root / 'output',
                                   work_root=root / 'work', configuration=root)
            with patch('karyo_builder.image.native_environment', return_value={}), \
                    patch('karyo_builder.image.parse_image_recipe', return_value=recipe), \
                    self.assertRaisesRegex(ValueError, 'Conflicting exact image versions'):
                build_image(args)
            self.assertEqual([path.name for path in root.iterdir()], ['recipe.json'])


class FinalInventoryTest(unittest.TestCase):
    def check(self, selectors, installed):
        from karyo_builder.image_packages import reconcile
        return reconcile(selectors, installed, 'amd64')

    def test_equal_counts_do_not_hide_missing_kernel_wrong_architecture_or_version(self):
        rows = [dict(package='other', architecture='amd64', version='1'),
                dict(package='tool', architecture='amd64', version='2'),
                dict(package='library', architecture='amd64', version='1')]
        with self.assertRaisesRegex(ValueError, 'linux-image-amd64.*tool=1.*library:i386'):
            self.check(['linux-image-amd64', 'tool=1', 'library:i386'], rows)
        with self.assertRaises(ValueError):
            self.check(['tool'], [dict(rows[1], architecture='i386')])

    def test_all_and_explicit_foreign_architecture_and_epoch(self):
        rows = [dict(package='tool', architecture='all', version='2:1.0'),
                dict(package='library', architecture='i386', version='1')]
        matched = self.check(['tool=2:1.0', 'library:i386'], rows)
        self.assertEqual([row['architecture'] for row in matched], ['all', 'i386'])

    def test_provider_cannot_excuse_a_conflicting_installed_package(self):
        provider = dict(package='provider', architecture='amd64', version='5', provides='tool (= 1)')
        self.assertEqual(self.check(['tool=1'], [provider])[0]['package'], 'provider')
        for conflict in (dict(package='tool', architecture='amd64', version='2'),
                         dict(package='tool', architecture='i386', version='1')):
            for rows in ([provider, conflict], [conflict, provider]):
                with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, 'tool=1 .found tool:'):
                    self.check(['tool=1'], rows)

    def test_same_name_architectures_match_their_own_versions(self):
        rows = [dict(package='library', architecture='i386', version='2'),
                dict(package='library', architecture='amd64', version='1')]
        matched = self.check(['library=1', 'library:i386=2'], rows)
        self.assertEqual([(row['architecture'], row['version']) for row in matched], [('amd64', '1'), ('i386', '2')])
        with self.assertRaisesRegex(ValueError, 'library=2'):
            self.check(['library=2'], rows)

    def test_only_declared_provides_can_satisfy_virtual_packages(self):
        from unittest.mock import patch
        from karyo_builder.image_inputs import installed_identities
        status = ('Package: provider\nStatus: install ok installed\nArchitecture: amd64\nVersion: 5\n'
                  'Provides: alias,\n feature (= 2:1)\nReplaces: legacy\n\n')
        provides = {}
        with patch('subprocess.check_output', return_value=status.encode()):
            key, = installed_identities('fixture', provides)
        rows = [dict(package=key[0], version=key[1], architecture=key[2], provides=provides[key])]
        matched = self.check(['alias', 'feature=2:1'], rows)
        self.assertEqual(matched[1]['match'], 'provides')
        self.assertEqual(matched[1]['package'], 'provider')
        for selector in ('legacy', 'alias=5', 'feature=5', 'feature:i386'):
            with self.assertRaises(ValueError):self.check([selector], rows)

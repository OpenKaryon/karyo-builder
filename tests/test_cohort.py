# SPDX-License-Identifier: GPL-3.0-or-later
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest

from karyo_builder.cohort import check_cohort, check_release


@unittest.skipUnless(shutil.which('dpkg'), 'Debian version comparison')
class CohortTest(unittest.TestCase):
    def setUp(self):
        self.recipes = [{'package': dict(name='karyo-tool', version='1', architecture='amd64',
                                         depends=['karyo-data (= 1+2)'])},
                        {'package': dict(name='karyo-data', version='1+2', architecture='all', depends=[])}]
        self.images = [dict(edition=name, packages=['karyo-tool=1'], architecture='amd64')
                       for name in ('standard', 'workstation')]

    def test_require_the_second_editions_pin_and_every_exact_dependency(self):
        self.assertEqual(check_cohort(self.recipes, self.images)['required_binaries'], 2)
        self.images[1]['packages'] = ['karyo-tool=1+3']
        with self.assertRaisesRegex(ValueError, 'workstation selector'):
            check_cohort(self.recipes, self.images)
        self.recipes[1]['package']['version'] = '1+1'
        with self.assertRaisesRegex(ValueError, 'needs'):
            check_cohort(self.recipes, self.images)

    def test_network_index_must_also_cover_transitive_dependencies(self):
        tool = 'Package: karyo-tool\nVersion: 1\nArchitecture: amd64\n'
        data = 'Package: karyo-data\nVersion: 1+2\nArchitecture: all\n'
        with self.assertRaisesRegex(ValueError, 'karyo-data'):
            check_cohort(self.recipes, self.images, [tool])
        self.assertEqual(check_cohort(self.recipes, self.images, [tool, data])['index_comparison'], 'matched')

    def test_versioned_alternatives_need_one_viable_choice(self):
        for relation, binaries in (('karyo-gone | karyo-data (>= 1)', 2),
                                   ('karyo-data(>=1)|debconf-2.0', 2),
                                   ('karyo-data (>= 2) | debconf-2.0', 1)):
            with self.subTest(relation=relation):
                self.recipes[0]['package']['depends'] = [relation]
                self.assertEqual(check_cohort(self.recipes, self.images)['required_binaries'], binaries)
        self.recipes[0]['package']['depends'] = ['karyo-gone | karyo-data (>= 2)']
        with self.assertRaisesRegex(ValueError, 'absent recipe: karyo-gone; .*selected 1\\+2'):
            check_cohort(self.recipes, self.images)

    def test_a_version_mismatch_after_an_external_clause_is_rejected(self):
        self.recipes[0]['package']['depends'] = ['libc6 (>= 2.41), karyo-data (>= 2)']
        with self.assertRaisesRegex(ValueError, 'needs karyo-data'):
            check_cohort(self.recipes, self.images)


class CohortRelationsTest(unittest.TestCase):
    """Relations without version operators need no native dpkg."""

    def recipe(self, name, *depends):
        return {'package': dict(name=name, version='1', architecture='amd64', depends=list(depends))}

    def image(self, *packages, edition='standard'):
        return dict(edition=edition, packages=list(packages), architecture='amd64')

    def required(self, recipes, *images):
        return check_cohort(recipes, images)['required_binaries']

    def test_absent_recipes_cannot_hide_inside_an_entry(self):
        for relation in ('libc6 (>= 2.41), karyo-gone', ' karyo-gone', 'karyo-gone | karyo-lost'):
            with self.subTest(relation=relation), self.assertRaisesRegex(ValueError, 'absent recipe: karyo-gone'):
                self.required([self.recipe('karyo-tool', relation)], self.image('karyo-tool=1'))

    def test_malformed_local_expressions_remain_rejected(self):
        for relation in ('karyo-data [amd64]', 'karyo-data (1)', 'karyo-data |', 'libc6 | karyo-data (~ 1)'):
            with self.subTest(relation=relation), self.assertRaisesRegex(ValueError, 'Unsupported local'):
                self.required([self.recipe('karyo-tool', relation), self.recipe('karyo-data')],
                              self.image('karyo-tool=1'))

    def test_architecture_qualifiers_match_native_recipes_only(self):
        data = self.recipe('karyo-data')
        for architecture in ('amd64', 'all'):
            data['package']['architecture'] = architecture
            self.assertEqual(self.required([self.recipe('karyo-tool', 'karyo-data:amd64'), data],
                                           self.image('karyo-tool=1')), 2)
            for qualifier in ('any', 'i386'):
                with self.subTest(architecture=architecture, qualifier=qualifier), \
                        self.assertRaisesRegex(ValueError, 'native recipe'):
                    self.required([self.recipe('karyo-tool', 'karyo-data:' + qualifier), data],
                                  self.image('karyo-tool=1'))

    def test_alternatives_are_resolved_separately_for_each_edition(self):
        recipes = [self.recipe('karyo-tool', 'karyo-a | karyo-b'), self.recipe('karyo-a'), self.recipe('karyo-b')]
        chosen = self.image('karyo-tool=1', 'karyo-b=1')
        default = self.image('karyo-tool=1', edition='workstation')
        self.assertEqual(self.required(recipes, chosen), 2)
        self.assertEqual(self.required(recipes, default), 2)
        self.assertEqual(self.required(recipes, chosen, default), 3)

    def test_mandatory_dependencies_settle_alternatives_in_any_recipe_order(self):
        recipes = [self.recipe('karyo-tool', 'karyo-a | karyo-b', 'karyo-c'), self.recipe('karyo-a'),
                   self.recipe('karyo-b'), self.recipe('karyo-c', 'karyo-b')]
        index = '\n\n'.join(f'Package: {name}\nVersion: 1\nArchitecture: amd64'
                            for name in ('karyo-tool', 'karyo-b', 'karyo-c'))
        for ordered in (recipes, recipes[::-1]):
            report = check_cohort(ordered, [self.image('karyo-tool=1')], [index])
            self.assertEqual(report['required_binaries'], 3)

    def test_image_selection_can_supply_an_unversioned_native_alternative(self):
        for relation, selector, binaries in (('karyo-data | vendor-data', 'vendor-data=1', 1),
                                             ('karyo-data | vendor-data', 'vendor-data:i386=1', 2),
                                             ('karyo-data | vendor-data (>= 2)', 'vendor-data=1', 2),
                                             ('vendor-data | karyo-data', 'linux-image-amd64', 1)):
            with self.subTest(relation=relation, selector=selector):
                recipes = [self.recipe('karyo-tool', relation), self.recipe('karyo-data')]
                self.assertEqual(self.required(recipes, self.image('karyo-tool=1', selector)), binaries)

    def test_index_records_may_repeat_but_not_conflict(self):
        recipes, images = [self.recipe('karyo-tool')], [self.image('karyo-tool=1')]
        record = 'Package: karyo-tool\nVersion: 1\nArchitecture: amd64\nSHA256: '
        other = 'Package: unrelated\nVersion: 1\nArchitecture: amd64\nSHA256: '
        repeated = '\n' + other + 'a' * 64 + '\n\n\n' + record + 'a' * 64 + '\n\n' + other + 'b' * 64 + '\n'
        self.assertEqual(check_cohort(recipes, images, [repeated, record + 'a' * 64])['index_comparison'], 'matched')
        with self.assertRaisesRegex(ValueError, 'Conflicting release binaries.*karyo-tool'):
            check_cohort(recipes, images, [repeated, record + 'b' * 64])


class ReleaseInputsTest(unittest.TestCase):
    """The public package fixtures have no dependencies, so no native dpkg is needed."""

    def test_an_unavailable_recipe_directory_is_never_skipped(self):
        fixtures = Path(__file__).resolve().parent / 'fixtures'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image, empty, absent = root / 'image.json', root / 'empty', root / 'absent'
            empty.mkdir()
            image.write_text(json.dumps({
                'schema': 1, 'distribution': 'trixie', 'architecture': 'amd64', 'edition': 'standard',
                'version': '0.1.0', 'configuration_directory': 'live', 'archive_areas': ['main'],
                'packages': ['linux-image-amd64', 'karyo-builder-runtime-check=0.1.0-1'], 'boot_arguments': 'boot=live',
                'mirror': 'https://deb.example.invalid/debian/',
                'security_mirror': 'https://deb.example.invalid/security/'}))

            def check(*folders):
                return check_release(SimpleNamespace(recipes=folders, images=[image], indexes=[]))

            self.assertEqual(check(fixtures, empty)['recipes'], 2)
            for folders, position in (((fixtures, absent), 2), ((absent, fixtures), 1), ((fixtures, image), 2)):
                with self.subTest(position=position, folder=folders[position - 1].name):
                    with self.assertRaises(ValueError) as caught:
                        check(*folders)
                    self.assertEqual(str(caught.exception),
                                     f'Package recipe directory {position} is missing or unreadable')

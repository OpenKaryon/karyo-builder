# SPDX-License-Identifier: GPL-3.0-or-later
import shutil
import unittest

from karyo_builder.cohort import check_cohort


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

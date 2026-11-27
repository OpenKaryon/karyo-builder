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

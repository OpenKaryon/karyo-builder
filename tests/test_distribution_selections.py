# SPDX-License-Identifier: GPL-3.0-or-later
import unittest

from karyo_builder.distribution_inputs import selections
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

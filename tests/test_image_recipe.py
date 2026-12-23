# SPDX-License-Identifier: GPL-3.0-or-later
import json
import unittest

from karyo_builder.image_recipe import image_filename, parse_image_recipe


class ImageContractTest(unittest.TestCase):
    def setUp(self):
        self.recipe = dict(schema=1, distribution='trixie', architecture='amd64', edition='standard-preview',
            version='0.1.0', configuration_directory='live/preview', archive_areas=['main'],
            packages=['linux-image-amd64', 'karyo-session'], boot_arguments='boot=live components',
            mirror='https://deb.debian.org/debian/', security_mirror='https://security.debian.org/debian-security/')

    def parse(self):
        return parse_image_recipe(json.dumps(self.recipe))

    def test_preview_and_both_editions_keep_distribution_prefix(self):
        for edition, name in [('standard-preview', 'karyo-linux-standard-preview-0.1.0-amd64.iso'),
                              ('standard', 'karyo-linux-0.1.0-amd64.iso'),
                              ('workstation', 'karyo-linux-workstation-0.1.0-amd64.iso')]:
            self.recipe['edition'] = edition
            self.assertEqual(image_filename(self.parse()), name)

    def test_foreign_packages_require_an_explicit_secondary_architecture(self):
        self.recipe['packages'].append('libwine:i386=10.0~repack-6+karyo4')
        with self.assertRaisesRegex(ValueError, 'explicitly enabled'):
            self.parse()
        self.recipe['foreign_architectures'] = ['i386']
        self.assertEqual(self.parse()['foreign_architectures'], ['i386'])

    def test_foreign_architectures_do_not_change_the_native_boot_target(self):
        for value in ('i386', ['amd64'], ['i386', 'i386'], ['arm64']):
            with self.subTest(value=value):
                self.recipe['foreign_architectures'] = value
                with self.assertRaisesRegex(ValueError, 'foreign_architectures'):
                    self.parse()

    def test_mirror_with_credentials_is_not_an_image_input(self):
        self.recipe['mirror'] = 'https://user:password@example.test/debian/'
        with self.assertRaisesRegex(ValueError, 'credentials'):
            self.parse()

    def test_package_list_is_literal_and_kernel_is_stock(self):
        self.recipe['packages'].append('! run-something')
        with self.assertRaisesRegex(ValueError, 'Invalid image packages'):
            self.parse()
        self.recipe['packages'] = ['karyo-session']
        with self.assertRaisesRegex(ValueError, 'stock amd64 kernel'):
            self.parse()

    def test_native_qualifier_still_selects_the_stock_kernel(self):
        for selector in ('linux-image-amd64:amd64', 'linux-image-amd64:amd64=6.12.1-1'):
            with self.subTest(selector=selector):
                self.recipe['packages'] = [selector]
                self.assertEqual(self.parse()['packages'], [selector])
        self.recipe['foreign_architectures'] = ['i386']
        self.recipe['packages'] = ['linux-image-amd64:i386']
        with self.assertRaisesRegex(ValueError, 'stock amd64 kernel'):
            self.parse()

    def test_configuration_stays_in_the_captured_git_tree(self):
        self.recipe['configuration_directory'] = '../untracked'
        with self.assertRaisesRegex(ValueError, 'relative Git directory'):
            self.parse()


if __name__ == '__main__':
    unittest.main()

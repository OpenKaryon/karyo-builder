# SPDX-License-Identifier: GPL-3.0-or-later
import unittest

from karyo_builder.image_size import package_sizes, regular_files


class ImageSizeTest(unittest.TestCase):
    def test_native_numeric_listing_preserves_space_paths_and_skips_other_objects(self):
        result = regular_files("""drwxr-xr-x 0/0 302 2026-11-26 17:59 squashfs-root
lrwxrwxrwx 0/0 7 2026-11-26 17:59 squashfs-root/bin -> usr/bin
crw-rw-rw- 0/0 5, 1 2026-11-26 17:59 squashfs-root/dev/console
-rw-r--r-- 0/0 42 2026-11-26 17:59 squashfs-root/usr/share/a file
""")
        self.assertEqual(result, [{'file':'usr/share/a file', 'bytes':42}])

    def test_only_installed_packages_contribute_and_absent_sizes_are_explicit(self):
        status = """Package: first
Status: install ok installed
Version: 1
Architecture: amd64
Installed-Size: 120

Package: absent
Status: deinstall ok config-files
Installed-Size: 900

Package: metapackage
Status: install ok installed
Version: 2
Architecture: all
"""
        packages, missing = package_sizes(status)
        self.assertEqual(sum(v['installed_size_kib'] for v in packages), 120)
        self.assertEqual([v['package'] for v in missing], ['metapackage'])

    def test_held_packages_contribute_but_held_configuration_does_not(self):
        row = 'Package: {}\nStatus: {}\nVersion: 1\nArchitecture: amd64\nInstalled-Size: {}\n'
        packages, missing = package_sizes('\n'.join((
            row.format('first', 'install ok installed', 120),
            row.format('held', 'hold ok installed', 30),
            row.format('removed', 'hold ok config-files', 900))))
        self.assertEqual([(v['package'], v['installed_size_kib']) for v in packages],
                         [('first', 120), ('held', 30)])
        self.assertEqual(missing, [])

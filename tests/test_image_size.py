# SPDX-License-Identifier: GPL-3.0-or-later
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from karyo_builder.image_size import image_size_report, package_sizes, regular_files
from test_image_inputs import DIAGNOSTIC, answer, quiet_tools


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


@unittest.skipUnless(os.name == 'posix', 'native tool descriptors')
class NativeDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.build = Path(temporary.name)
        self.image = self.build / 'binary/live/filesystem.squashfs'
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(b'fixture')

    def report(self, override=''):
        """Answer both native calls, unless an earlier shell case overrides one."""
        script = (DIAGNOSTIC + 'case $1 in\n' + override +
                  '-lln) ' + answer('-rw-r--r-- 0/0 42 2026-11-26 17:59 squashfs-root/usr/share/file\n') + ';;\n' +
                  '-cat) ' + answer('Package: tool\nStatus: install ok installed\nVersion: 1\n'
                                    'Architecture: amd64\n') + ';;\nesac\n')
        with quiet_tools({'unsquashfs': script}):
            return image_size_report(self.build, self.image)

    def test_report_is_complete_while_both_calls_emit_diagnostics(self):
        report = self.report()
        self.assertEqual((report['rootfs']['regular_paths'], report['installed_packages']), (1, 1))

    def test_absent_failed_and_malformed_calls_remain_distinct(self):
        with quiet_tools({}), self.assertRaises(FileNotFoundError) as caught:
            image_size_report(self.build, self.image)
        self.assertEqual(caught.exception.filename, 'unsquashfs')
        failure = ') printf "%s: cannot read squashfs-root/private tree/file, stopping\\n" "$2" >&2; exit 1;;\n'
        for mode in ('-lln', '-cat'):
            with self.subTest(mode=mode):
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    self.report(mode + failure)
                self.assertEqual(str(caught.exception), "Command 'unsquashfs' returned non-zero exit status 1.")
                self.assertIsNone(caught.exception.stderr)
                self.assertIn(b'cannot read squashfs-root/private tree/file', caught.exception.__context__.stderr)
                with self.assertRaises(ValueError):
                    self.report(mode + ') ;;\n')

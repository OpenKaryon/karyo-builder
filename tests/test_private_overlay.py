# SPDX-License-Identifier: GPL-3.0-or-later
from pathlib import Path
import json
import os
import stat
import tempfile
import unittest

from karyo_builder.private_overlay import capture_private_overlay, merge_private_overlay, protect_private_artifacts


class PrivateOverlayTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / 'local-secret-input'
        self.source.mkdir(mode=0o700)
        self.secret = self.source / 'includes.chroot/var/lib/private-seed/token'
        self.secret.parent.mkdir(parents=True, mode=0o700)
        self.secret.write_bytes(b'fake-sensitive-value-for-tests')
        self.secret.chmod(0o600)

    def test_secret_capture_preserves_payload_without_disclosing_names_or_hashes(self):
        captured = self.root / 'captured'
        record = capture_private_overlay(self.source, captured)
        public = json.dumps(record)
        for forbidden in ('fake-sensitive', 'token', 'local-secret-input', 'sha256', str(self.root)):
            self.assertNotIn(forbidden, public)
        self.assertTrue(record['confidential'])
        self.assertEqual(record['files'], 1)
        self.assertEqual((captured / self.secret.relative_to(self.source)).read_bytes(), self.secret.read_bytes())
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE((captured / self.secret.relative_to(self.source)).stat().st_mode), 0o600)

    def test_base_file_cannot_be_overwritten(self):
        base = self.root / 'configuration'
        target = base / self.secret.relative_to(self.source)
        target.parent.mkdir(parents=True)
        target.write_bytes(b'base-content')
        with self.assertRaisesRegex(ValueError, 'cannot replace'):
            merge_private_overlay(self.source, base)
        self.assertEqual(target.read_bytes(), b'base-content')

    @unittest.skipUnless(os.name == 'posix', 'native filesystem protections')
    def test_rejects_public_input_permissions(self):
        self.source.chmod(0o755)
        with self.assertRaisesRegex(ValueError, '0700'):
            capture_private_overlay(self.source, self.root / 'captured')

    @unittest.skipUnless(os.name == 'posix', 'native filesystem protections')
    def test_neither_input_links_nor_base_directory_links_are_followed(self):
        link = self.secret.with_name('linked')
        link.symlink_to(self.secret)
        with self.assertRaisesRegex(ValueError, 'without links'):
            capture_private_overlay(self.source, self.root / 'captured')
        link.unlink()
        base = self.root / 'base'
        base.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        (base / 'includes.chroot').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            merge_private_overlay(self.source, base)
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'native filesystem protections')
    def test_rejects_hardlinks_and_special_files(self):
        os.link(self.secret, self.root / 'other-link')
        with self.assertRaisesRegex(ValueError, 'without links'):
            capture_private_overlay(self.source, self.root / 'captured')

    def test_rejects_unknown_top_level_and_nested_capture(self):
        (self.source / 'unexpected').mkdir()
        with self.assertRaisesRegex(ValueError, 'supports'):
            capture_private_overlay(self.source, self.root / 'captured')
        with self.assertRaisesRegex(ValueError, 'separate'):
            capture_private_overlay(self.source, self.source / 'nested')

    @unittest.skipUnless(os.name == 'posix', 'native filesystem protections')
    def test_all_result_artifacts_are_private_including_failed_logs(self):
        result = self.root / 'failed'
        (result / 'nested').mkdir(parents=True)
        (result / 'build.log').write_text('private log')
        (result / 'nested/PRIVATE-image.iso').write_bytes(b'iso')
        protect_private_artifacts(result)
        self.assertEqual(stat.S_IMODE(result.stat().st_mode), 0o700)
        for item in result.rglob('*'):
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o700 if item.is_dir() else 0o600)

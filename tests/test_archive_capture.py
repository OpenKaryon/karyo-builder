# SPDX-License-Identifier: GPL-3.0-or-later
"""The installed helper handles both archive consumers. No real signing keys here."""
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.cli import sha256
from karyo_builder.image import capture_repository
from karyo_builder.native_inputs import exchange
from karyo_builder.repository import file_inventory
from karyo_builder.repository_publication import retain_previous


class ArchiveCaptureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'signed'
        self.payload = self.source / 'repository'
        self.target = self.root / 'copy'
        (self.payload / 'pool/empty').mkdir(parents=True)
        self.package = self.payload / 'pool/tool.deb'
        self.package.write_bytes(b'package' * 100000)
        self.manifest = self.source / 'manifest.json'
        self.value = dict(kind='signed-apt-repository', status='success', signatures='verified',
                          configuration=dict(codename='trixie', architecture='amd64'),
                          files=file_inventory(self.payload))
        self.save()

    def save(self):
        self.raw = (json.dumps(self.value, indent=2) + '\n').encode()
        self.manifest.write_bytes(self.raw)
        self.digest = hashlib.sha256(self.raw).hexdigest()

    def capture(self):
        return capture_repository(self.source, self.digest, self.target)

    def test_exact_manifest_independent_copy_and_signature_checks(self):
        self.package.chmod(0o600)
        self.package.parent.chmod(0o700)
        with patch('karyo_builder.image.command') as command:
            self.assertEqual(self.capture(), (self.value, self.raw))
        self.assertEqual([call.args[0][-1] for call in command.call_args_list],
                         [str(self.target / 'dists/trixie' / name) for name in ('InRelease', 'Release')])
        self.assertTrue((self.target / 'pool/empty').is_dir())
        copy = self.target / 'pool/tool.deb'
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(copy.parent.stat().st_mode), 0o700)
        self.assertEqual(file_inventory(self.target), self.value['files'])
        self.package.write_bytes(b'changed later')
        self.assertEqual(sha256(copy), self.value['files'][0]['sha256'])

    def test_unselected_manifest_is_not_parsed(self):
        self.manifest.write_bytes(b'not JSON')
        with self.assertRaisesRegex(ValueError, 'manifest SHA256'):
            self.capture()
        self.assertFalse(self.target.exists())

    def test_repeated_or_malformed_rows_and_extra_files_are_refused(self):
        row, = self.value['files']
        for index, files in enumerate(([row, row], [], [list(row.values())], [dict(row, bytes=1)],
                                      [dict(row, file='../tool.deb')])):
            self.target = self.root / str(index)
            self.value['files'] = files
            self.save()
            with self.subTest(files=files), patch('karyo_builder.image.command') as verify:
                with self.assertRaises(ValueError):
                    self.capture()
                verify.assert_not_called()

    def test_mismatch_discards_the_incomplete_file(self):
        self.package.write_bytes(b'x' * self.package.stat().st_size)
        with self.assertRaisesRegex(ValueError, 'changed after signing'):
            self.capture()
        self.assertFalse((self.target / 'pool/tool.deb').exists())

    def test_no_overwrite_of_an_existing_directory(self):
        self.target.mkdir()
        (self.target / 'own').write_text('keep')
        with self.assertRaises(OSError):
            self.capture()
        self.assertEqual(file_inventory(self.target)[0]['file'], 'own')

    def test_links_and_pipes_never_supply_data(self):
        link = self.payload / 'link'
        link.symlink_to(self.package)
        with self.assertRaisesRegex(ValueError, 'symlinks'):
            self.capture()
        link.unlink()
        self.target = self.root / 'second'
        os.mkfifo(link)
        with self.assertRaisesRegex(ValueError, 'changed after signing'):
            self.capture()

    def prepare_site(self):
        site = self.source / 'site'
        site.mkdir()
        self.payload.rename(site / 'apt')
        for tree in (site, self.target):
            dist = tree / 'apt/dists/trixie'
            dist.mkdir(parents=True)
            (dist / 'Release').write_text('Date: Thu, 01 Jan 2026 00:00:00 +0000\n')
        self.value = dict(kind='apt-publication', status='prepared', files=file_inventory(site))
        self.save()
        return site

    def test_existing_pool_entry_never_gets_overwritten(self):
        self.prepare_site()
        current = self.target / 'apt/pool/tool.deb'
        current.parent.mkdir()
        current.write_bytes(b'keep')
        with self.assertRaisesRegex(ValueError, 'conflicting contents'):
            retain_previous(self.source, self.digest, self.target)
        self.assertEqual(current.read_bytes(), b'keep')

    def test_retention_rejects_a_link_in_the_new_site(self):
        self.prepare_site()
        (self.target / 'apt/pool').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            retain_previous(self.source, self.digest, self.target)
        self.assertFalse((self.root / 'tool.deb').exists())

    def test_retention_rechecks_the_pinned_manifest_after_date_check(self):
        self.prepare_site()
        exchange('previous', self.source, request=self.digest)
        self.manifest.write_bytes(b'{}')
        with self.assertRaisesRegex(ValueError, 'manifest does not match'):
            exchange('retain', self.source, self.target, request=self.digest)
        self.assertFalse((self.target / 'apt/pool').exists())

    def test_http_dates_distinguish_same_size_metadata_within_one_second(self):
        previous = self.prepare_site()
        old = previous / 'apt/dists/trixie/InRelease'
        new = self.target / 'apt/dists/trixie/InRelease'
        old.write_bytes(b'first')
        new.write_bytes(b'other')
        for path in (old, new):
            os.utime(path, (1700000000, 1700000000))
        self.value['files'] = file_inventory(previous)
        self.save()
        self.assertEqual(retain_previous(self.source, self.digest, self.target), ['apt/pool/tool.deb'])
        self.assertEqual(int(old.stat().st_mtime), 1700000000)
        self.assertGreater(int(new.stat().st_mtime), int(old.stat().st_mtime))
        self.assertEqual(new.read_bytes(), b'other')

    def test_future_http_date_does_not_delay_publication(self):
        previous = self.prepare_site()
        old = previous / 'apt/dists/trixie/Release'
        new = self.target / 'apt/dists/trixie/Release'
        new.write_bytes(new.read_bytes() + b'Suite: trixie\n')
        future = int(new.stat().st_mtime) + 10
        os.utime(old, (future, future))
        with self.assertRaisesRegex(ValueError, 'future modification time'):
            retain_previous(self.source, self.digest, self.target)
        self.assertEqual(int(old.stat().st_mtime), future)

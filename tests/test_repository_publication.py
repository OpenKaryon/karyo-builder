# SPDX-License-Identifier: GPL-3.0-or-later
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import hashlib
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from karyo_builder.repository import file_inventory
from karyo_builder.repository_publication import add_hash_indexes, public_base, retain_previous, rolling_release


class PublicationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = datetime(2026, 11, 29, tzinfo=timezone.utc)

    def release(self, *, days=7, created=None, expiry=True):
        date = created or self.now
        value = 'Date: '+format_datetime(date)+'\n'
        if expiry:value += 'Valid-Until: '+format_datetime(date+timedelta(days=days))+'\n'
        return value.encode()

    def test_fresh_rolling_release_has_an_explicit_expiry(self):
        fields, expires = rolling_release(self.release(), now=self.now)
        self.assertEqual(expires, '2026-12-06T00:00:00+00:00')
        self.assertIn('Valid-Until', fields)

    def test_media_archive_does_not_silently_become_a_permanent_online_channel(self):
        with self.assertRaisesRegex(ValueError, 'expiring'):
            rolling_release(self.release(expiry=False), now=self.now)

    def test_operator_gets_time_to_publish_before_expiry(self):
        with self.assertRaisesRegex(ValueError, 'fresh'):
            rolling_release(self.release(created=self.now-timedelta(days=6, hours=12)), now=self.now)

    def test_source_configuration_preserves_the_explicit_https_base(self):
        self.assertEqual(public_base('https://archive.example/apt/'), 'https://archive.example/apt/')
        with self.assertRaises(ValueError):public_base('http://archive.example/apt/')

    def test_hashed_index_has_the_bytes_named_by_the_signed_release(self):
        repo = self.root/'repo';directory=repo/'dists/trixie/main/binary-amd64';directory.mkdir(parents=True)
        original=directory/'Packages';original.write_bytes(b'Package: ordinary-example\n\n')
        digest=hashlib.sha256(original.read_bytes()).hexdigest()
        release=repo/'dists/trixie/Release'
        release.write_text('SHA256:\n '+digest+' '+str(original.stat().st_size)+' main/binary-amd64/Packages\n')
        paths=add_hash_indexes(repo, release)
        self.assertEqual(len(paths),1)
        self.assertEqual((repo/paths[0]).read_bytes(), original.read_bytes())
        self.assertEqual(sha256(repo/paths[0]), digest)

    def test_retained_pool_and_hashes_survive_without_replacing_current_release(self):
        previous=self.root/'previous';old=previous/'site/apt'
        (old/'pool/main').mkdir(parents=True);(old/'dists/trixie/by-hash/SHA256').mkdir(parents=True)
        (old/'pool/main/old.deb').write_bytes(b'old package')
        (old/'dists/trixie/by-hash/SHA256/old').write_bytes(b'old index')
        (old/'dists/trixie/Release').write_bytes(b'old Release')
        value={'kind':'apt-publication','status':'prepared','files':file_inventory(previous/'site')}
        (previous/'manifest.json').write_text(json.dumps(value))
        site=self.root/'site';(site/'apt/dists/trixie').mkdir(parents=True)
        (site/'apt/dists/trixie/Release').write_bytes(b'new Release')
        retained=retain_previous(previous,sha256(previous/'manifest.json'),site)
        self.assertEqual(len(retained),2)
        self.assertEqual((site/'apt/pool/main/old.deb').read_bytes(),b'old package')
        self.assertEqual((site/'apt/dists/trixie/Release').read_bytes(),b'new Release')

    def test_native_compressed_only_source_index_reproduces_signed_plain_content(self):
        repo=self.root/'repo';directory=repo/'dists/trixie/main/source';directory.mkdir(parents=True)
        content=b'Package: ordinary-source\n\n';compressed=directory/'Sources.gz'
        compressed.write_bytes(gzip.compress(content))
        digest=hashlib.sha256(content).hexdigest()
        release=repo/'dists/trixie/Release'
        release.write_text('SHA256:\n '+digest+' '+str(len(content))+' main/source/Sources\n')
        add_hash_indexes(repo,release)
        self.assertEqual((directory/'Sources').read_bytes(),content)
        self.assertEqual((directory/'by-hash/SHA256'/digest).read_bytes(),content)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

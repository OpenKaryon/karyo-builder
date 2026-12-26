# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import hashlib
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder.repository import file_inventory
from karyo_builder.repository_publication import (add_hash_indexes, check_release_order, prepare_publication,
                                                  public_base, retain_previous, rolling_release)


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

    def test_conflicting_dates_are_ambiguous(self):
        with self.assertRaisesRegex(ValueError, 'one valid Date'):
            rolling_release(self.release() + self.release(created=self.now-timedelta(days=1)), now=self.now)

    def test_operator_gets_time_to_publish_before_expiry(self):
        with self.assertRaisesRegex(ValueError, 'fresh'):
            rolling_release(self.release(created=self.now-timedelta(days=6, hours=12)), now=self.now)

    def test_source_configuration_preserves_the_explicit_https_base(self):
        self.assertEqual(public_base('https://archive.example/apt/'), 'https://archive.example/apt/')
        with self.assertRaises(ValueError):public_base('http://archive.example/apt/')

    def test_base_url_must_reach_the_prepared_archive_directory(self):
        for value in ('https://archive.example:8443/apt/', 'https://archive.example/project/apt/'):
            self.assertEqual(public_base(value), value)
        for value in ('https://archive.example/', 'https://archive.example/project/', 'https://apt/',
                      'https://archive.example/apt', 'https://archive.example/apt/?',
                      'https://archive.example:port/apt/', 'https://archive.example:70000/apt/',
                      'https://archive.example:0/apt/', '\x01https://archive.example/apt/'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                public_base(value)

    def test_expiry_must_be_one_representable_date(self):
        single = self.release()
        for extra in ('Valid-Until: '+format_datetime(self.now-timedelta(days=1))+'\n',
                      'Valid-Until: '+format_datetime(self.now+timedelta(days=30))+'\n'):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, 'expiring'):
                rolling_release(single+extra.encode(), now=self.now)
        huge = self.release(expiry=False)+b'Valid-Until: Sun, 06 Dec '+b'9'*30+b' 00:00:00 UTC\n'
        with self.assertRaisesRegex(ValueError, 'expiring'):
            rolling_release(huge, now=self.now)

    def test_native_utc_zone_name_is_accepted(self):
        data = b'Date: Sun, 29 Nov 2026 00:00:00 UTC\nValid-Until: Sun, 06 Dec 2026 00:00:00 UTC\n'
        self.assertEqual(rolling_release(data, now=self.now)[1], '2026-12-06T00:00:00+00:00')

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
        (old/'dists/trixie/Release').write_bytes(self.release(created=self.now-timedelta(days=1)))
        value={'kind':'apt-publication','status':'prepared','files':file_inventory(previous/'site')}
        (previous/'manifest.json').write_text(json.dumps(value))
        site=self.root/'site';(site/'apt/dists/trixie').mkdir(parents=True)
        (site/'apt/dists/trixie/Release').write_bytes(self.release())
        retained=retain_previous(previous,sha256(previous/'manifest.json'),site)
        self.assertEqual(len(retained),2)
        self.assertEqual((site/'apt/pool/main/old.deb').read_bytes(),b'old package')
        self.assertEqual((site/'apt/dists/trixie/Release').read_bytes(),self.release())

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


FINGERPRINT = 'A'*40


def fake_gpgv(args):
    """Stand in for gpgv: the fixtures contain no keys or real signatures."""
    if '--output' in args:
        plain = Path(args[args.index('--output')+1])
        plain.write_bytes(Path(args[-1]).with_name('Release').read_bytes())
    return '[GNUPG:] VALIDSIG '+FINGERPRINT


class PublicationSequenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output = self.root/'out/publication'
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def snapshot(self, name, *, hours, indexes=('main/binary-amd64',), **configuration):
        """Create a synthetic signed snapshot dated the given hours ago."""
        source = self.root/name;repo = source/'repository';dist = repo/'dists/trixie'
        (repo/'pool/main').mkdir(parents=True)
        (repo/'pool/main'/(name+'.deb')).write_bytes(name.encode())
        packages = ('Package: '+name+'\n\n').encode()
        for index in indexes:
            (dist/index).mkdir(parents=True);(dist/index/'Packages').write_bytes(packages)
        created = self.now-timedelta(hours=hours)
        (dist/'Release').write_text(
            'Codename: trixie\nDate: '+format_datetime(created)+
            '\nValid-Until: '+format_datetime(created+timedelta(days=7))+
            '\nSHA256:\n'+''.join(' '+hashlib.sha256(packages).hexdigest()+' '+str(len(packages))+
                                  ' '+index+'/Packages\n' for index in indexes))
        for path in (dist/'InRelease', dist/'Release.gpg', repo/'archive-keyring.gpg'):
            path.write_bytes(b'synthetic')
        (source/'manifest.json').write_text(json.dumps({
            'kind':'signed-apt-repository', 'status':'success', 'signatures':'verified',
            'configuration':{'codename':'trixie', 'architecture':'amd64', 'component':'main',
                             'validity':{'kind':'rolling'}, **configuration},
            'files':file_inventory(repo)}))
        return source

    def results(self):
        return set(self.output.glob('karyo-apt-publication-*'))

    def prepare(self, snapshot, previous=None, *, output=None, previous_hash=None):
        if previous and previous_hash is None:
            manifest = previous/'manifest.json'
            previous_hash = sha256(manifest) if manifest.is_file() else '0'*64
        before = self.results()
        with (patch('karyo_builder.image.command', side_effect=fake_gpgv),
              patch('karyo_builder.repository_publication.command', side_effect=fake_gpgv),
              redirect_stdout(io.StringIO())):
            prepare_publication(SimpleNamespace(
                snapshot=snapshot, manifest_sha256=sha256(snapshot/'manifest.json'), key=FINGERPRINT,
                base_url='https://archive.example/apt/', output=output or self.output,
                previous=previous, previous_manifest_sha256=previous_hash, max_bytes=10**6))
        result, = self.results()-before
        return result

    def assert_rejected(self, message, snapshot, previous, **options):
        """A rejected run adds no result, leaves no partial and keeps the previous bytes."""
        results, contents = self.results(), file_inventory(previous)
        with self.assertRaisesRegex(ValueError, message):
            self.prepare(snapshot, previous, **options)
        self.assertEqual(self.results(), results)
        self.assertEqual(file_inventory(previous), contents)
        self.assertEqual(list(self.output.glob('.partial-publication-*')), [])

    def test_consumer_source_and_receipt_match_the_signed_release(self):
        result = self.prepare(self.snapshot('multiarch', hours=1, foreign_architectures=['i386'],
                                            indexes=('main/binary-amd64', 'main/binary-i386')))
        source = (result/'consumer/karyo.sources').read_text().splitlines()
        for line in ('URIs: https://archive.example/apt/', 'Suites: trixie', 'Components: main',
                     'Architectures: amd64 i386'):
            self.assertIn(line, source)
        receipt = json.loads((result/'manifest.json').read_text())
        self.assertEqual(receipt['base_url'], 'https://archive.example/apt/')
        self.assertEqual(receipt['valid_until'],
                         (self.now-timedelta(hours=1)+timedelta(days=7)).isoformat())

    def test_consumer_source_never_selects_an_index_missing_from_the_release(self):
        for name, configuration, missing in (
                ('component', {'component':'extra'}, 'extra amd64'),
                ('architecture', {'foreign_architectures':['i386']}, 'main i386')):
            snapshot = self.snapshot(name, hours=1, **configuration)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'no package index for '+missing):
                self.prepare(snapshot)
        self.assertEqual(self.results(), set())

    def test_sequence_in_one_output_accumulates_every_previous_payload(self):
        previous, retained = None, set()
        for name, hours in (('first', 3), ('second', 2), ('third', 1)):
            contents = file_inventory(previous) if previous else None
            result = self.prepare(self.snapshot(name, hours=hours), previous)
            if previous:
                self.assertEqual(file_inventory(previous), contents)
            files = {(row['file'], row['sha256']) for row in file_inventory(result/'site')
                     if '/pool/' in row['file'] or '/by-hash/' in row['file']}
            self.assertLess(retained, files)
            previous, retained = result, files
        self.assertEqual(len(retained), 6)
        self.assertEqual(set(self.output.iterdir()), self.results())

    def test_same_date_retry_is_accepted(self):
        snapshot = self.snapshot('first', hours=1)
        first = self.prepare(snapshot)
        contents = file_inventory(first)
        retry = self.prepare(snapshot, first)
        self.assertEqual(file_inventory(retry/'site'), file_inventory(first/'site'))
        self.assertEqual(file_inventory(first), contents)

    def test_older_release_is_rejected(self):
        current = self.prepare(self.snapshot('current', hours=1))
        self.assert_rejected('older than the previous', self.snapshot('older', hours=2), current)
        failed, = self.output.glob('.failed-publication-*')
        self.assertFalse((failed/'site/apt/pool/main/current.deb').exists())

    def test_interrupted_publication_does_not_retain_a_prepared_receipt(self):
        snapshot = self.snapshot('first', hours=1)
        write_text, rename = Path.write_text, Path.rename

        def interrupted_write(path, data, **options):
            if path.name != interrupted:
                return write_text(path, data, **options)
            write_text(path, data[:len(data)//2], **options)
            raise KeyboardInterrupt

        def interrupted_rename(path, target):
            if interrupted == 'publication' and target.name.startswith('karyo-apt-publication-'):
                self.assertEqual(json.loads((path/'manifest.json').read_text())['status'], 'prepared')
                self.assertTrue((path/'SHA256SUMS').is_file())
                raise KeyboardInterrupt
            return rename(path, target)

        for interrupted in ('manifest.json', 'SHA256SUMS', 'publication'):
            output = self.root/('out-'+interrupted)
            with (self.subTest(interrupted=interrupted),
                  patch.object(Path, 'write_text', interrupted_write),
                  patch.object(Path, 'rename', interrupted_rename)):
                with self.assertRaises(KeyboardInterrupt):
                    self.prepare(snapshot, output=output)
                failed, = output.iterdir()
                self.assertTrue(failed.name.startswith('.failed-publication-'))
                self.assertEqual({path.name for path in failed.iterdir()},
                                 {'site', 'consumer', 'signed-manifest.json'})

    def test_interruption_after_rename_keeps_the_complete_publication(self):
        snapshot = self.snapshot('first', hours=1)
        rename = Path.rename

        def finish_then_interrupt(path, target):
            result = rename(path, target)
            if target.name.startswith('karyo-apt-publication-'):
                raise KeyboardInterrupt
            return result

        with patch.object(Path, 'rename', finish_then_interrupt), self.assertRaises(KeyboardInterrupt):
            self.prepare(snapshot)
        complete, = self.output.iterdir()
        self.assertTrue(complete.name.startswith('karyo-apt-publication-'))
        self.assertEqual(json.loads((complete/'manifest.json').read_text())['status'], 'prepared')
        self.assertIn(sha256(complete/'manifest.json'), (complete/'SHA256SUMS').read_text())

    @unittest.skipIf(os.name == 'nt', 'native output permissions')
    def test_private_umask_opens_only_the_public_trees(self):
        private, public = {(True, 0o700), (False, 0o600)}, {(True, 0o755), (False, 0o644)}
        self.addCleanup(os.umask, os.umask(0o077))
        previous = self.prepare(self.snapshot('first', hours=2))
        # An earlier result may still have the modes of its own private umask.
        for path in (previous, *previous.rglob('*')):
            path.chmod(0o700 if path.is_dir() else 0o600)
        update = self.snapshot('second', hours=1)
        result = self.prepare(update, previous)
        self.assertEqual((result/'site/apt/pool/main/first.deb').read_bytes(), b'first')
        for name in ('site', 'consumer'):
            deployed = shutil.copytree(result/name, self.root/'deployed'/name)
            self.assertEqual(modes(deployed, *deployed.rglob('*')), public)
        for tree in (update, previous):
            self.assertEqual(modes(tree, *tree.rglob('*')), private)
        receipts = [result/name for name in ('manifest.json', 'signed-manifest.json', 'SHA256SUMS')]
        self.assertEqual(modes(self.output.parent, self.output, result, *receipts), private)

    def test_expired_previous_release_only_supplies_its_date(self):
        old, new = (self.snapshot(name, hours=hours) for name, hours in (('old', 24*30), ('new', 1)))
        previous = self.root/'expired';(previous/'site').mkdir(parents=True)
        (old/'repository').rename(previous/'site/apt')
        check_release_order((previous/'site/apt/dists/trixie/Release').read_bytes(),
                            new/'repository/dists/trixie/Release')

    def test_unverified_or_undated_previous_is_rejected(self):
        previous = self.prepare(self.snapshot('first', hours=2))
        update = self.snapshot('second', hours=1)
        self.assert_rejected('does not match', update, previous, previous_hash='0'*64)
        release = previous/'site/apt/dists/trixie/Release'
        release.write_text('Codename: trixie\n')
        self.assert_rejected('changed after preparation', update, previous)
        manifest = previous/'manifest.json';value = json.loads(manifest.read_text())
        value['files'] = file_inventory(previous/'site');manifest.write_text(json.dumps(value))
        self.assert_rejected('valid Date', update, previous)

    def test_only_a_completed_sibling_may_share_the_output(self):
        first = self.prepare(self.snapshot('first', hours=2))
        update = self.snapshot('second', hours=1)
        for name in ('.failed-publication-old', '.partial-publication-old', 'unrelated'):
            (self.output/name).mkdir()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'retained inputs'):
                self.prepare(update, self.output/name)
        contents = set(self.output.iterdir())
        for previous, output in ((self.output, self.output), (first/'site', self.output),
                                 (first, first), (first, first/'nested')):
            with self.subTest(previous=previous, output=output), \
                    self.assertRaisesRegex(ValueError, 'retained inputs'):
                self.prepare(update, previous, output=output)
        for previous in (update, update/'repository'):
            with self.subTest(previous=previous), self.assertRaisesRegex(ValueError, 'signed input'):
                self.prepare(update, previous)
        self.assertEqual(set(self.output.iterdir()), contents)
        self.assertFalse((first/'nested').exists())


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def modes(*paths):
    return {(path.is_dir(), stat.S_IMODE(path.stat().st_mode)) for path in paths}

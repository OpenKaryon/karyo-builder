# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder.apt_sources import Catalog, capture, captured_packages, install, sha256
from karyo_builder.native_temporary import Temporary


class AptSourcesTest(unittest.TestCase):
    def fixture(self, root):
        # Structural public-key fixture, never used to authenticate an archive.
        key = b'-----BEGIN PGP PUBLIC KEY BLOCK-----\nfixture\n-----END PGP PUBLIC KEY BLOCK-----\n'
        (root/'keys').mkdir();(root/'keys/tools.asc').write_bytes(key)
        row = {'id':'tools','uri':'https://packages.example.invalid/tools','suite':'stable',
               'components':['main'],'source_file':'tools.sources','key_file':'tools.asc',
               'keyring':'/usr/share/keyrings/tools.asc','key_sha256':hashlib.sha256(key).hexdigest(),
               'fingerprint':'A'*40,'packages':['example-tool']}
        path=root/'catalog.json';path.write_text(json.dumps({'schema':1,'architecture':'amd64','repositories':[row]}))
        return path,row

    def test_scoped_runtime_sources_preserve_existing_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,row=self.fixture(root);catalog=Catalog.load(path)
            output=root/'payload';install(output,catalog)
            source=output/'etc/apt/sources.list.d/tools.sources'
            self.assertIn('Signed-By: '+row['keyring'],source.read_text())
            prefs=(output/'etc/apt/preferences.d/karyo-vendors.pref').read_text()
            self.assertIn('Pin-Priority: -1',prefs);self.assertNotIn('version ',prefs)
            install(output,catalog);source.write_text('operator data')
            with self.assertRaisesRegex(ValueError,'conflicts'):install(output,catalog)
            self.assertEqual(source.read_text(),'operator data')

    def test_capture_is_bound_to_catalog_and_exact_package_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,row=self.fixture(root);catalog=Catalog.load(path)
            output=root/'capture';(output/'packages').mkdir(parents=True)
            package=output/'packages/example-tool_1_all.deb';package.write_bytes(b'package fixture')
            record={'package':'example-tool','file':'packages/'+package.name,'sha256':sha256(package),'bytes':package.stat().st_size}
            manifest=output/'capture.json';manifest.write_text(json.dumps({'schema':1,'status':'captured','catalog_sha256':catalog.digest,'packages':[record]}))
            digest=sha256(manifest);self.assertEqual(captured_packages(output,digest,catalog),[package])
            package.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'changed'):captured_packages(output,digest,catalog)

    def test_package_owned_sources_keep_scope_without_overwriting_package_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,row=self.fixture(root);catalog=Catalog.load(path)
            output=root/'payload'
            install(output,catalog,source_ids=[])
            self.assertFalse((output/'etc/apt/sources.list.d').exists())
            self.assertFalse((output/row['keyring'].lstrip('/')).exists())
            prefs=(output/'etc/apt/preferences.d/karyo-vendors.pref').read_text()
            self.assertIn('Package: example-tool',prefs)
            self.assertIn('Pin-Priority: -1',prefs)
            with self.assertRaisesRegex(ValueError,'captured catalog'):
                install(output,catalog,source_ids=['undeclared'])

    @unittest.skipIf(os.name == 'nt', 'native APT capture')
    def test_same_uri_suites_select_their_declared_release_in_c_locale(self):
        releases={'stable':'1','testing':'2'};updates=[]

        def native(args, **options):
            if args[0]=='gpg':
                return subprocess.CompletedProcess(args,0,'pub:\nfpr'+':'*9+'A'*40+':\n')
            self.assertEqual(options['env']['LC_ALL'],'C')
            if args[0]=='dpkg-deb':
                name,version,_=Path(args[2]).stem.split('_')
                return subprocess.CompletedProcess(args,0,f'Package: {name}\nVersion: {version}\nArchitecture: all\n')
            # Like APT, offer the highest version from every visible source.
            settings=dict(arg.split('=',1) for arg in args if '::' in arg)
            self.assertEqual(settings['Dir::Cache::pkgcache'],'')
            self.assertEqual(settings['Dir::Cache::srcpkgcache'],'')
            selected=settings['Dir::Etc::sourcelist']
            sources=([Path(selected)] if selected!='-'
                     else sorted(Path(settings['Dir::Etc::sourceparts']).glob('*.sources')))
            suites={re.search('^Suites: (.+)$',source.read_text(),re.M)[1] for source in sources}
            version=max(releases[suite] for suite in suites)
            name=args[-1].partition('=')[0];data=(name+version).encode();output=''
            filename=f'{name}_{version}_all.deb'
            if 'update' in args:updates.append(suites)
            elif 'policy' in args:output=f'{name}:\n  Installed: (none)\n  Candidate: {version}\n'
            elif '--print-uris' in args:output=f"'https://packages.example.invalid/tools/pool/{filename}' {filename}\n"
            elif 'show' in args:
                output=(f'Package: {name}\nVersion: {version}\nArchitecture: all\nSize: {len(data)}\n'
                        f'SHA256: {hashlib.sha256(data).hexdigest()}\n\n')
            else:(Path(options['cwd'])/filename).write_bytes(data)
            return subprocess.CompletedProcess(args,0,output)

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,row=self.fixture(root)
            value=json.loads(path.read_text())
            value['repositories'].append(dict(row,id='next',suite='testing',source_file='next.sources',
                                              keyring='/usr/share/keyrings/next.asc',packages=['next-tool']))
            path.write_text(json.dumps(value));catalog=Catalog.load(path)
            account=SimpleNamespace(pw_uid=os.getuid(),pw_gid=os.getgid())
            with (patch('subprocess.run',side_effect=native),patch('shutil.which',return_value='tool'),
                  patch('os.geteuid',return_value=0),patch('os.chown'),patch('pwd.getpwnam',return_value=account),
                  patch.dict(os.environ,{'LC_ALL':'fr_FR.UTF-8'})):
                report=capture(root/'capture',catalog)
            self.assertEqual(updates,[{'stable','testing'}])
            self.assertEqual([(item['repository'],item['package'],item['version']) for item in report['packages']],
                             [('tools','example-tool','1'),('next','next-tool','2')])

    def test_ambiguous_catalog_does_not_generate_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,row=self.fixture(root)
            value=json.loads(path.read_text());value['repositories'].append(dict(row,id='other'))
            path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):Catalog.load(path)

    def test_catalog_accepts_the_package_names_allowed_by_distributions(self):
        from karyo_builder.distribution_recipe import package_name
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,_=self.fixture(root);value=json.loads(path.read_text())
            def load(name):
                value['repositories'][0]['packages']=[name];path.write_text(json.dumps(value))
                return Catalog.load(path)
            catalog=load(package_name('libexample++1'))
            install(root/'payload',catalog)
            self.assertIn('Package: libexample++1\n',
                          (root/'payload/etc/apt/preferences.d/karyo-vendors.pref').read_text())
            for name in ('+example','Example','example tool','example=1','example:i386','example/1','example*'):
                with self.subTest(name=name),self.assertRaisesRegex(ValueError,'distinct identifiers'):load(name)
            value['repositories'][0]['components']=['main+extra']
            with self.assertRaisesRegex(ValueError,'distinct identifiers'):load('example-tool')

    def test_captured_cohort_rejects_repeated_missing_or_unbound_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path,_=self.fixture(root);catalog=Catalog.load(path)
            output=root/'capture';(output/'packages').mkdir(parents=True)
            package=output/'packages/example-tool_1_all.deb';package.write_bytes(b'package fixture')
            record={'package':'example-tool','file':'packages/'+package.name,'sha256':sha256(package),'bytes':package.stat().st_size}
            manifest=output/'capture.json'
            for packages,digest,message in (([record,record],catalog.digest,'package changed'),
                                            ([],catalog.digest,'complete declared cohort'),
                                            ([dict(record,package='other')],catalog.digest,'complete declared cohort'),
                                            ([dict(record,file='../'+package.name)],catalog.digest,'package changed'),
                                            ([record],'0'*64,'reviewed catalog')):
                manifest.write_text(json.dumps({'schema':1,'status':'captured','catalog_sha256':digest,'packages':packages}))
                with self.subTest(message=message,packages=packages),self.assertRaisesRegex(ValueError,message):
                    captured_packages(output,sha256(manifest),catalog)
            for expected in (None,'0'*64):
                with self.assertRaisesRegex(ValueError,'reviewed APT capture'):captured_packages(output,expected,catalog)
            self.assertEqual(package.read_bytes(),b'package fixture')


@unittest.skipIf(os.name == 'nt', 'native APT capture')
class AptCaptureTest(unittest.TestCase):
    """Synthetic native tool answers; nothing here contacts a repository."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        path, _ = AptSourcesTest.fixture(self, self.root)
        self.catalog = Catalog.load(path)
        self.cache = self.root / 'cache'
        self.data = b'authenticated package fixture'
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.entry = self.cache / (self.digest + '.deb')
        self.control = {'Package': 'example-tool', 'Version': '1:2.0', 'Architecture': 'amd64'}
        self.record = dict(self.control, Size=str(len(self.data)), SHA256=self.digest)
        self.index = [self.record]
        self.url = 'https://packages.example.invalid/tools/pool/example-tool.deb'
        self.served, self.status, self.downloads = self.data, 0, 0

    def native(self, args, **options):
        def stanza(row):
            return ''.join(f'{key}: {value}\n' for key, value in row.items())
        output, status = '', 0
        if args[0] == 'gpg':
            output = 'pub:\nfpr' + ':' * 9 + 'A' * 40 + ':\n'
        elif args[0] == 'dpkg-deb':
            output = stanza(self.control)
        elif 'policy' in args:
            output = 'example-tool:\n  Candidate: 1:2.0\n'
        elif '--print-uris' in args:
            output = f"'{self.url}' example-tool.deb\n"
        elif 'show' in args:
            output = '\n'.join(map(stanza, self.index))
        elif 'download' in args:
            self.downloads += 1
            status = self.status
            (Path(options['cwd']) / 'example-tool_1%3a2.0_amd64.deb').write_bytes(self.served)
        return subprocess.CompletedProcess(args, status, output)

    def capture(self, name, **options):
        account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
        with (patch('subprocess.run', side_effect=self.native), patch('shutil.which', return_value='tool'),
              patch('os.geteuid', return_value=0), patch('os.chown'), patch('pwd.getpwnam', return_value=account)):
            return capture(self.root / name, self.catalog, cache=self.cache, **options)

    def reject(self, name, message):
        with self.assertRaisesRegex(ValueError, message):
            self.capture(name)
        self.assertFalse((self.root / name / 'capture.json').exists())

    def test_verified_download_is_cached_once_and_reused_identically(self):
        first, second = self.capture('first'), self.capture('second')
        self.assertEqual(self.downloads, 1)
        self.assertEqual(first['packages'], second['packages'])
        self.assertEqual((self.root / 'second' / second['packages'][0]['file']).read_bytes(), self.data)
        self.assertEqual(list(self.cache.iterdir()), [self.entry])

    @unittest.skipUnless(sys.platform == 'linux', 'native recipe program')
    def test_confidential_capture_fills_only_its_original_empty_staging_directory(self):
        def staged():
            staging = Temporary(self.root, 'karyo-apt-')
            self.addCleanup(staging.close)
            staging.create()
            return staging

        staging = staged()
        before = staging.path.lstat()
        report = self.capture(staging.path.name, confidential=True, staging=staging)
        self.assertEqual(report['packages'][0]['sha256'], self.digest)
        self.assertTrue(os.path.samestat(staging.path.lstat(), before))
        self.assertEqual(staging.path.stat().st_mode & 0o777, 0o700)
        self.assertTrue((staging.path / 'capture.json').is_file())
        # A second capture would mix its results with the first one.
        with self.assertRaisesRegex(ValueError, 'original empty staging'):
            self.capture(staging.path.name, confidential=True, staging=staging)
        replaced = staged()
        replaced.path.rename(self.root / 'moved')
        for create in (Path.mkdir, lambda path: path.symlink_to(self.root / 'other')):
            create(replaced.path)
            with self.assertRaisesRegex(ValueError, 'original empty staging'):
                self.capture(replaced.path.name, confidential=True, staging=replaced)
            self.assertFalse((self.root / 'other').exists())
            if not replaced.path.is_symlink():
                self.assertEqual(list(replaced.path.iterdir()), [])
                replaced.path.rmdir()
        with self.assertRaisesRegex(ValueError, 'Only a confidential'):
            self.capture('public', staging=staged())
        self.assertFalse((self.root / 'public').exists())
        # Without a staging directory, the destination must still be new.
        self.capture('confidential', confidential=True)
        with self.assertRaises(FileExistsError):
            self.capture('confidential', confidential=True)

    def test_interrupted_cache_publication_can_be_retried(self):
        def interrupted(reader, writer):
            writer.write(reader.read(4))
            raise OSError('synthetic interruption')
        with patch('shutil.copyfileobj', side_effect=interrupted), self.assertRaisesRegex(OSError, 'synthetic'):
            self.capture('interrupted')
        self.assertEqual(list(self.cache.iterdir()), [])
        # A killed process with the same PID in another container cannot clean up.
        stale = self.entry.with_suffix('.partial-' + str(os.getpid()))
        stale.write_bytes(b'auth')
        self.capture('retry')
        self.assertEqual(self.entry.read_bytes(), self.data)
        self.assertEqual(stale.read_bytes(), b'auth')

    def test_failed_or_stale_download_is_not_cached_and_retry_uses_a_fresh_directory(self):
        cases = (('failed', self.data[:4], 1, 'command failed'),
                 ('truncated', self.data[:4], 0, 'authenticated index'),
                 ('stale', self.data[::-1], 0, 'authenticated index'))
        for name, self.served, self.status, message in cases:
            with self.subTest(name=name):
                self.reject(name, message)
                self.assertFalse(self.cache.exists())
        self.served, self.status = self.data, 0
        with self.assertRaises(FileExistsError):
            self.capture('failed')
        self.capture('retry')
        self.assertEqual(self.entry.read_bytes(), self.data)

    def test_changed_or_linked_cache_entry_is_rejected_without_replacing_it(self):
        self.cache.mkdir()
        self.entry.write_bytes(b'changed')
        self.reject('changed', 'cached package changed')
        self.assertEqual(self.entry.read_bytes(), b'changed')
        target = self.root / 'target.deb'
        target.write_bytes(self.data)
        self.entry.unlink()
        self.entry.symlink_to(target)
        self.reject('linked', 'cached package changed')
        self.assertTrue(self.entry.is_symlink())
        self.assertEqual(self.downloads, 0)

    def test_repeated_index_records_must_describe_the_same_package(self):
        self.cache.mkdir()
        self.entry.write_bytes(self.data)
        # A cache hit for the first record must not hide a contradictory second one.
        for field, value in (('Version', '1:3.0'), ('Architecture', 'all'), ('Size', '1'), ('SHA256', 'b' * 64)):
            with self.subTest(field=field):
                self.index = [self.record, dict(self.record, **{field: value})]
                self.reject('conflict-' + field.lower(), 'one consistent record')
        self.index = []
        self.reject('empty', 'one consistent record')
        self.index = [self.record, dict(self.record, Section='tools')]
        self.assertEqual(self.capture('repeated')['packages'][0]['sha256'], self.digest)

    def test_incomplete_index_metadata_is_a_validation_error(self):
        cases = [{key: value for key, value in self.record.items() if key != field} for field in ('Size', 'SHA256')]
        cases += [dict(self.record, Size='-1'), dict(self.record, SHA256=self.digest.upper())]
        for number, record in enumerate(cases):
            with self.subTest(record=record):
                self.index = [record]
                self.reject('index-' + str(number), 'valid SHA256 or size')
        self.assertEqual(self.downloads, 0)

    def test_control_identity_must_match_the_index_before_caching(self):
        control = self.control
        for field, value in (('Package', 'other'), ('Version', '1:3.0'), ('Architecture', 'all')):
            with self.subTest(field=field):
                self.control = dict(control, **{field: value})
                self.reject('control-' + field.lower(), 'control identity mismatch')
                self.assertFalse(self.cache.exists())

    def test_foreign_index_architecture_and_undeclared_origin_stop_before_download(self):
        self.index = [dict(self.record, Architecture='i386')]
        self.reject('foreign', 'index identity differs')
        self.index = [self.record]
        self.url = 'https://packages.example.invalid/tools-other/example-tool.deb'
        self.reject('origin', 'declared repository')
        self.assertEqual(self.downloads, 0)

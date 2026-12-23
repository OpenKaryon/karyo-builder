# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder.apt_sources import Catalog, capture, captured_packages, install, sha256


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

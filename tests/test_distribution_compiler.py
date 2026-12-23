# SPDX-License-Identifier: GPL-3.0-or-later
import json
import hashlib
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

from karyo_builder.distribution_inputs import encoded, fetch_distribution, sha256, verify_inputs
from karyo_builder.distribution_prepare import prepare_distribution, export_seeds
from karyo_builder.repository import file_inventory
from karyo_builder.repository_recipe import capture_recipe


def command(*args, **kwargs):
    return subprocess.check_output(args, stderr=subprocess.PIPE, **kwargs)


@unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'Native Linux root input tools')
class DistributionCompilerTest(unittest.TestCase):
    def fixture(self, root):
        source = root / 'base'
        source.mkdir()
        base = {'schema': 1, 'distribution': 'trixie', 'architecture': 'amd64', 'edition': 'standard',
                'version': '0.1.0', 'configuration_directory': 'live', 'archive_areas': ['main'],
                'packages': ['linux-image-amd64', 'example-tool=1.0'],
                'boot_arguments': 'boot=live quiet splash', 'mirror': 'https://deb.debian.org/debian/',
                'security_mirror': 'https://security.debian.org/debian-security/'}
        (source / 'image.json').write_bytes(encoded(base))
        (source / 'live/includes.chroot').mkdir(parents=True)
        (source / 'live/includes.chroot/fixture.txt').write_text('base configuration')
        command('git', 'init', '-b', 'main', str(source))
        command('git', '-C', str(source), 'add', '.')
        command('git', '-C', str(source), '-c', 'user.name=Example Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '-m', 'Create fixture\n\nCo-Authored-By: Codex <noreply@openai.com>')
        project = root / 'project'
        (project / 'packages').mkdir(parents=True)
        package = root / 'binary'
        (package / 'DEBIAN').mkdir(parents=True)
        (package / 'DEBIAN/control').write_text('Package: example-tool\nVersion: 1.0\nArchitecture: all\n'
            'Maintainer: Example Fixture <fixture@example.invalid>\nDescription: neutral input fixture\n')
        command('dpkg-deb', '--build', str(package), str(project / 'packages/example-tool_1.0_all.deb'))
        control = package / 'DEBIAN/control'
        control.write_text(control.read_text().replace('example-tool','karyo-linux-composition').replace('Version: 1.0','Version: 0.1.0-3'))
        command('dpkg-deb', '--build', str(package), str(project / 'packages/karyo-linux-composition_0.1.0-3_all.deb'))
        value = {'schema': 1, 'system': {'name': 'Example', 'version': '0.2.0',
                 'base': {'repository': str(source), 'ref': 'main', 'recipe': 'image.json'}},
                 'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [
                     {'id': 'primary', 'title': 'Primary', 'applications': ['example-tool']},
                     {'id': 'research', 'title': 'Research', 'password': 'separate', 'home_encryption': 'fscrypt',
                      'on_leave': 'close', 'desktops': ['Main', 'Notes']}]}],
                 'files': [{'user': 'owner', 'workspace': 'research', 'target': '.config/example/input',
                            'value': {'secret': 'service.bootstrap'}}]}
        configuration = project / 'distribution.yaml'
        configuration.write_bytes(encoded(value))
        secrets = project / 'secrets.yaml'
        secrets.write_text('service:\n  bootstrap: SYNTHETIC_SELECTED\n  ignored: SYNTHETIC_IGNORED\n')
        secrets.chmod(0o600)
        return configuration, secrets, source

    def test_chain_only_export_and_compatible_consumer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration, secrets, source = self.fixture(root)
            value = json.loads(configuration.read_bytes())
            value['files'] = []
            value['users'][0]['workspaces'][1]['vpn_chain'] = dict(
                outer='org.example.Outer', inner='org.example.Inner', exit_group='test')
            configuration.write_bytes(encoded(value))
            with self.assertRaises(ValueError):
                fetch_distribution(configuration, root/'incompatible')
            with self.assertRaises(ValueError):
                export_seeds(configuration, secrets, root/'missing')
            self.assertFalse((root/'missing').exists())
            control = root/'binary/DEBIAN/control'
            control.write_text(control.read_text().replace('0.1.0-3', '0.1.0-4'))
            old = configuration.parent/'packages/karyo-linux-composition_0.1.0-3_all.deb'
            old.unlink()
            command('dpkg-deb', '--build', str(root/'binary'), str(old.with_name(old.name.replace('-3_', '-4_'))))
            seed = dict(schema=1, inner_sha256='a'*64, outer_sha256='b'*64,
                        links=dict(physical='10.1.0.0/30', carrier='10.1.0.4/30',
                                   applications='10.1.0.8/30', direct='10.1.0.12/30'),
                        recovery=[['tcp', '192.0.2.1', 1234]],
                        dns=dict(zone='private.test', upstream='198.51.100.4', records=[]))
            secrets.write_bytes(encoded(dict(vpn_chains={'owner': {'research': seed}}, other='ignored-value')))
            record = fetch_distribution(configuration, root/'inputs')
            self.assertIn('karyo-linux-composition=0.1.0-4', record['selected_packages'])
            prepared = root/'prepared'
            prepare_distribution(configuration, root/'inputs', sha256(root/'inputs/capture.json'), prepared,
                                 secrets_path=secrets)
            self.assertEqual(json.loads((prepared/'build.json').read_bytes())['runtime']['schema'], 2)
            plan = prepared/'overlay/includes.chroot/etc/karyo-linux/composition/plan.json'
            self.assertEqual(json.loads(plan.read_bytes())['schema'], 2)
            for path in prepared.rglob('*'):
                if path.is_file():
                    self.assertNotIn(b'private.test', path.read_bytes())
            export = root/'external'
            self.assertEqual(export_seeds(configuration, secrets, export)['files'], 1)
            target = export/'chain-owner.research.json'
            self.assertEqual(json.loads(target.read_bytes()), seed)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads((export/'binding.json').read_bytes())['files'], [target.name])

    def test_seeds_are_exported_separately_and_never_placed_in_the_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration, secrets, source = self.fixture(root)
            fetched = root / 'inputs'
            record = fetch_distribution(configuration, fetched)
            self.assertIn('karyo-profile-encryption', record['deferred_packages'])
            self.assertNotIn('example-tool=1.0', record['deferred_packages'])
            original_revision = record['source']['revision']
            (source / 'live/includes.chroot/fixture.txt').write_text('later configuration')
            command('git', '-C', str(source), 'add', '.')
            command('git', '-C', str(source), '-c', 'user.name=Example Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-m', 'Advance fixture\n\nCo-Authored-By: Codex <noreply@openai.com>')
            output = root / 'prepared'
            previous_umask = os.umask(0o077)
            try:
                result = prepare_distribution(configuration, fetched, sha256(fetched / 'capture.json'), output, secrets_path=secrets)
            finally:
                os.umask(previous_umask)
            self.assertEqual(result['image_build'], 'not-run')
            self.assertEqual(json.loads((output / 'build.json').read_bytes())['revision'], original_revision)
            image = json.loads((output / 'image.json').read_bytes())
            self.assertEqual(image['packages'].count('example-tool=1.0'), 1)
            self.assertIn('karyo-linux-composition=0.1.0-3', image['packages'])
            plan = output / 'overlay/includes.chroot/etc/karyo-linux/composition'
            self.assertFalse((plan / 'payload/file-0').exists())
            self.assertTrue(json.loads((plan / 'plan.json').read_bytes())['files'][0]['external'])
            self.assertFalse(any(b'SYNTHETIC_SELECTED' in path.read_bytes()
                                 for folder in (fetched, output) for path in folder.rglob('*') if path.is_file()))
            self.assertNotIn('secret', (plan / 'plan.json').read_text())
            self.assertFalse(any(b'SYNTHETIC_IGNORED' in path.read_bytes() for path in output.rglob('*') if path.is_file()))
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            for path in ('overlay/includes.chroot', 'overlay/includes.chroot/etc', 'overlay/includes.chroot/etc/karyo-linux'):
                self.assertEqual((output / path).stat().st_mode & 0o777, 0o755)
            self.assertEqual(plan.stat().st_mode & 0o777, 0o700)
            external = root / 'separate'
            self.assertEqual(export_seeds(configuration, secrets, external)['files'], 1)
            self.assertEqual((external/'file-0').read_text(), 'SYNTHETIC_SELECTED')
            self.assertEqual(external.stat().st_mode & 0o777, 0o700)
            self.assertEqual((external/'file-0').stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(p.name for p in external.iterdir()), {'file-0','binding.json'})
            self.assertNotIn('SYNTHETIC', (external/'binding.json').read_text())

    def test_changed_configuration_or_package_requires_fresh_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration, _, _ = self.fixture(root)
            fetched = root / 'inputs'
            fetch_distribution(configuration, fetched)
            expected = sha256(fetched / 'capture.json')
            configuration.write_bytes(configuration.read_bytes() + b'\n')
            with self.assertRaisesRegex(ValueError, 'configuration differs'):
                verify_inputs(configuration, fetched, expected)
            configuration.write_bytes(configuration.read_bytes()[:-1])
            package = next((fetched / 'local-packages').glob('*.deb'))
            package.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'changed after capture'):
                verify_inputs(configuration, fetched, expected)

    def test_conflicting_local_version_does_not_override_base_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration, _, _ = self.fixture(root)
            value = json.loads(configuration.read_bytes())
            value['packages'] = {'install': ['example-tool=2.0']}
            configuration.write_bytes(encoded(value))
            with self.assertRaisesRegex(ValueError, 'conflicts with the selected base'):
                fetch_distribution(configuration, root / 'inputs')

    def test_missing_required_input_stops_before_repository_fetch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration, _, _ = self.fixture(root)
            value = json.loads(configuration.read_bytes())
            value['packages'] = {'require_local':['missing-example']}
            configuration.write_bytes(encoded(value))
            with self.assertRaisesRegex(ValueError, 'Required local package inputs'):
                fetch_distribution(configuration,root/'inputs')
            self.assertEqual(json.loads((root/'inputs/missing-inputs.json').read_bytes())['required_local'],['missing-example'])
            self.assertFalse((root/'inputs/apt').exists())

    def test_signed_base_snapshot_preserves_source_closure_without_installing_every_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration, secrets, _ = self.fixture(root)
            packages = configuration.parent / 'packages'
            snapshot = packages / 'base'
            pool = snapshot / 'repository/pool/main/e/example'
            pool.mkdir(parents=True)
            shutil.move(packages/'example-tool_1.0_all.deb',pool/'example-tool_1.0_all.deb')
            binary = root / 'binary'
            control = binary/'DEBIAN/control'
            control.write_text(control.read_text().replace('karyo-linux-composition','example-extra').replace('Version: 0.1.0-3','Version: 1.0'))
            command('dpkg-deb','--build',str(binary),str(pool/'example-extra_1.0_all.deb'))
            source = pool/'example-source_1.0.tar.xz';source.write_bytes(b'checksummed source fixture')
            (pool/'example-source_1.0.dsc').write_text('Format: 3.0 (native)\nSource: example-source\nVersion: 1.0\nChecksums-Sha256:\n '+
                hashlib.sha256(source.read_bytes()).hexdigest()+' '+str(source.stat().st_size)+' '+source.name+'\n')
            release = snapshot/'repository/dists/trixie/Release'
            release.parent.mkdir(parents=True);release.write_text('Codename: trixie\nDescription: signature fixture, not an installable archive\n')
            home=root/'keys';home.mkdir(mode=0o700)
            gpg=['gpg','--homedir',str(home),'--batch','--pinentry-mode','loopback','--passphrase','']
            try:
                command(*gpg,'--quick-generate-key','Example fixture archive','ed25519','sign','0')
                command(*gpg,'--output',str(release.with_name('InRelease')),'--clearsign',str(release))
                command(*gpg,'--output',str(release.with_name('Release.gpg')),'--detach-sign',str(release))
                (snapshot/'repository/archive-keyring.gpg').write_bytes(command(*gpg,'--export'))
                manifest={'kind':'signed-apt-repository','status':'success','signatures':'verified',
                    'configuration':{'codename':'trixie','architecture':'amd64','component':'main','validity':{'kind':'installation-media'}},
                    'files':file_inventory(snapshot/'repository')}
                (snapshot/'manifest.json').write_bytes(encoded(manifest))
                value=json.loads(configuration.read_bytes())
                value['packages']={'snapshots':[{'directory':'base','manifest_sha256':sha256(snapshot/'manifest.json')}]}
                configuration.write_bytes(encoded(value))
                fetched=root/'inputs';record=fetch_distribution(configuration,fetched)
                self.assertNotIn('example-extra=1.0',record['selected_packages'])
                output=root/'prepared'
                prepare_distribution(configuration,fetched,sha256(fetched/'capture.json'),output,secrets_path=secrets)
                repository,_=capture_recipe(output/'repository.json',root/'archive-inputs')
                self.assertTrue(any(item['file'].endswith('.dsc') for item in repository['inputs']))
                self.assertTrue(any(item['file'].endswith('.tar.xz') for item in repository['inputs']))
            finally:
                command('gpgconf','--homedir',str(home),'--kill','gpg-agent')

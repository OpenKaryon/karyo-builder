# SPDX-License-Identifier: GPL-3.0-or-later
"""Sign synthetic repositories with the packaged program and a script instead of GnuPG.

There are no keys and no real signatures here. Install Builder first or build it in place:
python3 setup.py build_ext --inplace
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from karyo_builder import __version__, native_recipe, repository_sign
from karyo_builder.cli import sha256
from karyo_builder.native_sign import REFUSALS, STAGES, coordinate
from karyo_builder.repository import file_inventory
from karyo_builder.repository_sign import sign_repository

ROOT = Path(__file__).resolve().parents[1]
PRIMARY, SUBKEY, OTHER = 'A' * 40, 'B' * 40, 'C' * 40
RELEASE = 'dists/trixie/Release'
UNSIGNED = 'Signing requires a successful unsigned repository snapshot'
MISMATCH = 'Repository snapshot no longer matches its manifest'
BINDING = 'Signature does not bind the selected signing key'
EXPORT = 'Signing changed the Release input or did not export its public key'
PAYLOAD = 'Signing changed an unsigned repository payload'
SECRET = 'The exported keyring contains secret key material'
IDENTITY = 'The exported keyring does not belong to the selected signing key'
# The packet headers of a public key, an identity, a signature, a public subkey and its signature.
KEYRING = '98016b' 'b40175' '880173' 'b8016b' '880173'

# It records its arguments and behaves as the file "behavior" beside it demands.
GPG = f'''#!{sys.executable} -IS
import json, os, sys
folder = os.path.dirname(os.path.abspath(__file__))
arguments = sys.argv[1:]
with open(folder + '/calls', 'a') as log:
    log.write(json.dumps(arguments) + '\\n')
with open(folder + '/behavior') as file:
    behavior = json.load(file)
operation, = {{'--list-keys', '--clearsign', '--detach-sign', '--verify', '--export', '--show-keys',
              '--version'}} & set(arguments)
if behavior.get('fail') == operation:
    sys.exit('gpg: synthetic failure')
if '--output' in arguments and behavior.get('omit') != operation:
    output = arguments[arguments.index('--output') + 1]
    with open(output, 'xb') as file:
        file.write(bytes.fromhex(behavior['keyring']) if operation == '--export' else operation.encode())
    if operation == '--export' and 'damage' in behavior:
        name, text = behavior['damage']
        with open(os.path.join(os.path.dirname(output), name), 'w') as file:
            file.write(text)
print(behavior['output'].get(operation, ''))
'''


def validsig(signer, primary):
    return f'[GNUPG:] NEWSIG\n[GNUPG:] VALIDSIG {signer} 2026-01-01 1767225600 0 4 0 22 10 00 {primary}'


def listing(primary, *subkeys):
    rows = [f'pub:-:255:22:\nfpr:::::::::{primary}:\nuid:-::::1::0::Example:']
    return '\n'.join(rows + [f'sub:-:255:22:\nfpr:::::::::{subkey}:' for subkey in subkeys])


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class SigningTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.snapshot, self.output, self.home = (self.root / name for name in ('snapshot', 'signed', 'keys'))
        self.repository = self.snapshot / 'repository'
        for name in (RELEASE, 'dists/trixie/main/binary-amd64/Packages', 'pool/main/é/example_1.0_all.deb'):
            path = self.repository / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name, encoding='utf-8')
        self.home.mkdir()
        tools = self.root / 'tools'
        tools.mkdir()
        self.gpg, self.calls, self.behavior = tools / 'gpg', tools / 'calls', tools / 'behavior'
        self.gpg.write_text(GPG, encoding='utf-8')
        self.gpg.chmod(0o755)
        self.manifest = {
            'schema': 1, 'kind': 'apt-repository', 'status': 'success', 'signatures': 'absent',
            'configuration': {'origin': 'Näh \x7f"{[,', 'codename': 'trixie', 'architecture': 'amd64', 'foreign': []},
            'inputs': [{'file': 'example_1.0_all.deb', 'bytes': 2**70, 'extra': {}}, {'z': None, 'a': [1.5, True]}],
            'files': file_inventory(self.repository)}
        self.save(self.manifest)
        self.behave()

    def save(self, manifest):
        # Another layout than that of Builder shows that the result does not depend on it.
        (self.snapshot / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')

    def behave(self, *, output=(), **changes):
        """Let the script succeed, except for these changes."""
        self.calls.write_text('')
        self.behavior.write_text(json.dumps({
            'keyring': KEYRING, **changes,
            'output': {'--list-keys': listing(PRIMARY, SUBKEY), '--show-keys': listing(PRIMARY, SUBKEY),
                       '--verify': validsig(SUBKEY, PRIMARY), '--version': 'gpg (GnuPG) 2.4\nlibgcrypt 1.11',
                       **dict(output)}}))

    def sign(self, **changes):
        arguments = {'snapshot': self.snapshot, 'output': self.output, 'gnupg_home': self.home,
                     'key': PRIMARY, 'gpg': str(self.gpg), **changes}
        self.stdout = io.StringIO()
        with contextlib.redirect_stdout(self.stdout):
            self.assertEqual(sign_repository(SimpleNamespace(**arguments)), 0)
        result, = self.output.iterdir()
        return result

    def commands(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def assert_refused(self, message, **changes):
        """Expect a refusal before anything is created."""
        with self.assertRaises(ValueError) as caught:
            self.sign(**changes)
        self.assertEqual(str(caught.exception), message)
        self.assertFalse(self.output.exists())

    def assert_retained(self, message, error=ValueError):
        """Expect one failed attempt that nobody can take for a result."""
        before = file_inventory(self.snapshot)
        with self.assertRaises(error) as caught:
            self.sign()
        if message is not None:
            self.assertEqual(str(caught.exception), message)
        failed, = self.output.iterdir()
        self.assertTrue(failed.name.startswith('.failed-signing-'))
        self.assertLessEqual({path.name for path in failed.iterdir()}, {'repository', 'unsigned-manifest.json'})
        self.assertEqual(file_inventory(self.snapshot), before)
        shutil.rmtree(self.output)
        return caught.exception

    def test_the_records_have_the_bytes_of_python(self):
        before = file_inventory(self.snapshot)
        for key, signer in ((PRIMARY, SUBKEY), (SUBKEY.lower(), SUBKEY), (PRIMARY, PRIMARY)):
            with self.subTest(key=key, signer=signer):
                self.behave(output={'--verify': validsig(signer, PRIMARY)})
                result = self.sign(key=key)
                files = file_inventory(result / 'repository')
                expected = {
                    'schema': 1, 'kind': 'signed-apt-repository', 'status': 'success', 'signatures': 'verified',
                    'builder_version': __version__, 'signer_sha256': sha256(repository_sign.__file__),
                    'native_signer_sha256': sha256(native_recipe.PROGRAM),
                    'unsigned_manifest_sha256': sha256(self.snapshot / 'manifest.json'),
                    'configuration': self.manifest['configuration'], 'inputs': self.manifest['inputs'],
                    'signing': {'requested_fingerprint': key.upper(), 'signatures': [
                        {'file': 'dists/trixie/InRelease', 'signing_fingerprint': signer},
                        {'file': 'dists/trixie/Release.gpg', 'signing_fingerprint': signer}],
                        'gpg_version': 'gpg (GnuPG) 2.4', 'private_keys_in_output': False},
                    'validation': {'release_signatures': 'passed', 'apt_install': 'not-run'}, 'files': files}
                self.assertEqual((result / 'manifest.json').read_text(encoding='utf-8'),
                                 json.dumps(expected, indent=2) + '\n')
                sums = [f'{item["sha256"]}  repository/{item["file"]}' for item in files]
                sums += [sha256(result / name) + '  ' + name for name in ('unsigned-manifest.json', 'manifest.json')]
                self.assertEqual((result / 'SHA256SUMS').read_text(encoding='utf-8'), '\n'.join(sums) + '\n')
                added = {item['file'] for item in files} - {item['file'] for item in self.manifest['files']}
                self.assertEqual(added, {'dists/trixie/InRelease', 'dists/trixie/Release.gpg', 'archive-keyring.gpg'})
                self.assertEqual((result / 'unsigned-manifest.json').read_bytes(),
                                 (self.snapshot / 'manifest.json').read_bytes())
                self.assertEqual(self.stdout.getvalue(), f'Signed repository and verification record: {result}\n')
                self.assertEqual(file_inventory(self.snapshot), before)
                shutil.rmtree(self.output)

    def test_gnupg_runs_unattended_with_fixed_commands(self):
        result = self.sign()
        staged = self.output / result.name.replace('karyo-signed-repository-', '.partial-signing-')
        release = str(staged / 'repository' / RELEASE)
        inline, detached = release.replace('Release', 'InRelease'), release + '.gpg'
        keyring = str(staged / 'repository/archive-keyring.gpg')
        prefix = ['--homedir', str(self.home), '--batch', '--no-tty', '--pinentry-mode', 'error']
        self.assertEqual(self.commands(), [
            [*prefix, '--with-colons', '--fingerprint', '--with-subkey-fingerprint', '--list-keys', PRIMARY],
            [*prefix, '--local-user', PRIMARY, '--output', inline, '--clearsign', release],
            [*prefix, '--status-fd=1', '--verify', inline],
            [*prefix, '--local-user', PRIMARY, '--output', detached, '--detach-sign', release],
            [*prefix, '--status-fd=1', '--verify', detached, release],
            [*prefix, '--output', keyring, '--export', PRIMARY],
            [*prefix, '--with-colons', '--with-subkey-fingerprint', '--show-keys', keyring],
            ['--version']])

    def test_the_program_receives_no_fingerprint_as_an_argument(self):
        started, start = [], subprocess.Popen

        def record(arguments, **options):
            started.append((arguments, options))
            return start(arguments, **options)

        with mock.patch.object(subprocess, 'Popen', record):
            self.sign()
        (arguments, options), = [item for item in started if item[0][0] == native_recipe.PROGRAM]
        self.assertEqual(arguments[1:], ['sign-apt', self.snapshot, self.output, self.home])
        self.assertEqual(options['env'], {})

    def test_an_unsuitable_snapshot_never_reaches_gnupg(self):
        for change in ({'schema': 2}, {'kind': 'signed-apt-repository'}, {'status': 'failed'},
                       {'signatures': 'verified'}, {'signatures': None}):
            with self.subTest(change=change):
                self.save({**self.manifest, **change})
                self.assert_refused(UNSIGNED)
        (self.snapshot / 'manifest.json').write_text('[]')
        self.assert_refused(UNSIGNED)
        files = self.manifest['files']
        for changed in (files[1:], [*files, files[0]], [], [{**files[0], 'bytes': 1}, *files[1:]],
                        [{**files[0], 'sha256': '0' * 64}, *files[1:]], None):
            with self.subTest(files=changed):
                self.save({**self.manifest, 'files': changed})
                self.assert_refused(MISMATCH)
        self.save(self.manifest)
        (self.repository / 'extra').write_text('')
        self.assert_refused(MISMATCH)
        (self.repository / 'extra').unlink()
        (self.repository / 'extra').symlink_to(self.repository / RELEASE)
        self.assert_refused('Repository artifacts must not contain symlinks')
        (self.repository / 'extra').unlink()
        os.mkfifo(self.repository / 'extra')
        self.assert_refused('Repository artifacts must be regular files and directories')
        (self.snapshot / 'manifest.json').unlink()
        with self.assertRaises(OSError) as caught:
            self.sign()
        self.assertEqual(str(caught.exception), native_recipe.UNAVAILABLE)
        self.assertEqual(self.commands(), [])

    def test_an_unsuitable_selection_creates_nothing(self):
        for key in ('', 'A' * 16, 'A' * 39, 'G' * 40, 'A' * 41, 'A' * 40 + '\n', '--' + 'A' * 38):
            with self.subTest(key=key):
                self.assert_refused('Select a complete signing-key fingerprint', key=key)
        self.assert_refused('An explicit existing GnuPG home is required', gnupg_home=self.gpg)
        self.assert_refused('The selected GnuPG executable is unavailable', gpg=str(self.root / 'absent'))
        with self.assertRaises(OSError):
            self.sign(gnupg_home=self.root / 'absent')
        self.assertEqual(self.commands(), [])
        self.assert_refused('The requested public signing key is unavailable', key=OTHER)
        before = set(self.root.rglob('*'))
        for output, message in (
                (self.snapshot / 'signed', 'Signed output must be outside the unsigned snapshot'),
                (self.root, 'Signed output must be outside the unsigned snapshot'),
                (self.home / 'signed', 'Signing key storage and output must remain separate')):
            with self.subTest(output=output):
                self.assert_refused(message, output=output)
        self.assertEqual(set(self.root.rglob('*')), before)

    def test_a_failed_command_keeps_its_own_diagnostic(self):
        self.behave(fail='--list-keys')
        with self.assertRaises(subprocess.CalledProcessError):
            self.sign()
        self.assertFalse(self.output.exists())
        for operation in ('--clearsign', '--detach-sign', '--verify', '--export', '--show-keys', '--version'):
            with self.subTest(operation=operation):
                self.behave(fail=operation)
                error = self.assert_retained(None, subprocess.CalledProcessError)
                self.assertEqual(error.stderr, 'gpg: synthetic failure\n')
                # Nothing runs after the failure.
                self.assertIn(operation, self.commands()[-1])

    def test_an_unproven_result_is_retained_as_a_failure(self):
        cases = [(BINDING, {'output': {'--verify': status}}) for status in (
            '', '[GNUPG:] GOODSIG AAAA Example', validsig(OTHER, OTHER),
            validsig(SUBKEY, PRIMARY) + '\n' + validsig(SUBKEY, PRIMARY),
            validsig(SUBKEY, PRIMARY) + '\n[GNUPG:] REVKEYSIG AAAA Example')]
        cases += [
            (BINDING, {'omit': '--clearsign'}), (BINDING, {'omit': '--detach-sign'}),
            (EXPORT, {'omit': '--export'}),
            # Nothing, a damaged packet, a lone signature, two keys, an unknown packet and text.
            *((EXPORT, {'keyring': keyring}) for keyring in (
                '', '9802', '880173', KEYRING * 2, KEYRING + 'fc0178', KEYRING + '00', b'synthetic'.hex(),
                b'-----BEGIN PGP PUBLIC KEY BLOCK-----'.hex())),
            # Another key, several keys, a missing subkey that has signed, a secret key and no key.
            *((IDENTITY, {'output': {'--show-keys': text}}) for text in (
                listing(OTHER), listing(PRIMARY, SUBKEY) + '\n' + listing(OTHER), listing(PRIMARY),
                listing(PRIMARY, SUBKEY).replace('pub:', 'sec:'), '')),
            (EXPORT, {'damage': [RELEASE, 'changed']}), (PAYLOAD, {'damage': ['extra', 'changed']}),
            (PAYLOAD, {'damage': ['dists/trixie/main/binary-amd64/Packages', 'changed']}),
            ('The selected GnuPG executable did not report its version', {'output': {'--version': ''}}),
            *((SECRET, {'keyring': keyring}) for keyring in (
                '94016b', '98016b9c016b', KEYRING + '9c016b', b'-----BEGIN PGP PRIVATE KEY BLOCK-----'.hex()))]
        for message, changes in cases:
            with self.subTest(changes=changes):
                self.behave(**changes)
                self.assert_retained(message)

    def test_an_unsupported_repository_is_retained_without_a_signature(self):
        for configuration in ({'codename': 'bookworm'}, {}, 'trixie'):
            with self.subTest(configuration=configuration):
                self.save({**self.manifest, 'configuration': configuration})
                self.assert_retained('Unknown repository distribution')
        occupied = self.repository / 'dists/trixie/InRelease'
        occupied.write_text('earlier')
        self.save({**self.manifest, 'files': file_inventory(self.repository)})
        self.assert_retained('The unsigned repository already contains signing output')
        occupied.unlink()
        (self.repository / RELEASE).unlink()
        self.save({**self.manifest, 'files': file_inventory(self.repository)})
        self.assert_retained('The repository has no Release index')
        self.assertTrue(all('--list-keys' in command for command in self.commands()))

    def test_an_interrupt_during_a_stage_retains_the_attempt(self):
        run = repository_sign.command
        for operation in ('--clearsign', '--verify', '--export', '--show-keys', '--version'):
            def interrupt(arguments):
                if operation in arguments:
                    raise KeyboardInterrupt
                return run(arguments)

            with (self.subTest(operation=operation),
                  mock.patch.object(repository_sign, 'command', interrupt)):
                self.assert_retained(None, KeyboardInterrupt)

    def test_a_changed_copy_is_never_signed(self):
        copy = shutil.copytree

        def change(source, target, *arguments, **options):
            # The original calls this replacement for every directory below the first one.
            result = copy(source, target, *arguments, **options)
            if Path(source) == self.repository:
                (Path(target) / RELEASE).write_text('changed')
            return result

        with mock.patch.object(shutil, 'copytree', change):
            self.assert_retained('Repository changed during signing capture')
        self.assertEqual(len(self.commands()), 1)


@unittest.skipIf(os.name == 'nt', 'executable scripts')
class BridgeTest(unittest.TestCase):
    """test_native_build.py covers the rules that all conversations have in common."""

    HEADER = f'''#!{sys.executable} -IS
import json, os, sys, time
REQUESTS = [{{'stage': name, **dict.fromkeys(fields, 'text')}} for name, fields in {
    [(name, list(fields)) for name, fields in STAGES.items()]!r}] + [{{'stage': 'done'}}]

def read(size):
    data = b''
    while len(data) < size:
        chunk = os.read(1, size - len(data))
        if not chunk:
            sys.exit(9)
        data += chunk
    return data

def receive():
    return json.loads(read(int.from_bytes(read(4), 'big')))

def send(value):
    data = json.dumps(value, separators=(',', ':')).encode()
    os.write(1, len(data).to_bytes(4, 'big') + data)

def through(count):
    receive()
    for request in REQUESTS[:count]:
        send(request)
        receive()

'''

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.calls = []

    def coordinate(self, body):
        program = self.root / 'program'
        program.write_text(self.HEADER + body + '\n', encoding='utf-8')
        program.chmod(0o755)

        def recorder(name):
            return lambda **fields: self.calls.append((name, fields))

        self.calls.clear()
        with mock.patch.object(native_recipe, 'PROGRAM', str(program)):
            coordinate('snapshot', 'output', 'keys', {}, {name: recorder(name) for name in STAGES})

    def test_stages_run_once_in_their_order(self):
        self.coordinate(f'through({len(STAGES)})\nsend({{"stage": "done"}})')
        self.assertEqual([name for name, _ in self.calls], list(STAGES))
        self.assertEqual(self.calls[-1][1], {'manifest': 'text', 'checksums': 'text'})

    def test_other_requests_run_nothing(self):
        for position in range(len(STAGES)):
            for request in ('REQUESTS[%d]' % (position + 1), '{"stage": "unknown"}',
                            '{**REQUESTS[%d], "command": ["true"]}' % position):
                with (self.subTest(position=position, request=request),
                      self.assertRaisesRegex(RuntimeError, native_recipe.BROKEN)):
                    self.coordinate(f'through({position})\nsend({request})\nreceive()')
                self.assertEqual(len(self.calls), position)

    def test_a_missing_confirmation_is_no_success(self):
        for ending in ('', 'sys.exit(1)', 'send({"stage": "done"})\nsys.exit(3)',
                       'send({"stage": "done"})\nos.write(2, b"warning\\n")'):
            with self.subTest(ending=ending), self.assertRaisesRegex(RuntimeError, native_recipe.BROKEN):
                self.coordinate(f'through({len(STAGES)})\n{ending}')

    def test_only_known_refusals_are_shown(self):
        for text, error in ((BINDING, ValueError), (native_recipe.UNAVAILABLE, OSError),
                            ('synthetic-canary', RuntimeError)):
            with self.subTest(text=text), self.assertRaises(error) as caught:
                self.coordinate(f'through(2)\nos.write(2, {f"karyo-builder: {text}".encode() + bytes([10])!r})\nsys.exit(1)')
            self.assertEqual(str(caught.exception), native_recipe.BROKEN if error is RuntimeError else text)

    def test_reading_a_large_repository_has_no_time_limit(self):
        with mock.patch.object(native_recipe, 'TIMEOUT', 1):
            self.coordinate(f'through(2)\ntime.sleep(1.5)\nREQUESTS = REQUESTS[2:]\n'
                            'for request in REQUESTS[:-1]:\n    send(request)\n    receive()\nsend(REQUESTS[-1])')
            self.assertEqual(len(self.calls), len(STAGES))
            # An incomplete request still has one.
            with self.assertRaisesRegex(RuntimeError, native_recipe.BROKEN):
                self.coordinate('through(2)\nos.write(1, b"\\0")\ntime.sleep(600)')

    def test_shown_refusals_are_those_of_the_program(self):
        source = (ROOT / 'rust/recipe-model/src/bin/karyo-recipe/sign.rs').read_text(encoding='utf-8')
        # The other text constants are names of files and distributions, or the message for a defect.
        messages = {text for text in re.findall(r'^const [A-Z_]+: &str = "([^"]+)";$', source, re.MULTILINE)
                    if ' ' in text}
        self.assertEqual(messages, REFUSALS)


if __name__ == '__main__':
    unittest.main()

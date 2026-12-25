# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the native record of an unsigned repository with the earlier Python code.

Everything is synthetic: no container runs, and nothing is signed.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from karyo_builder import native_inputs, native_recipe, native_repository
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE
from karyo_builder.native_repository import UNSIGNED, record_repository
from karyo_builder.repository import file_inventory
from test_recipe import mode

PROGRAM_SOURCE = Path(__file__).resolve().parents[1] / 'rust/recipe-model/src/bin/karyo-recipe.rs'
CANARY = 'private-canary'
RUNNER = 'b' * 64
LINK = 'Repository artifacts must not contain symlinks'
RECORDS = 'Repository generation left an incomplete or invalid build record'
IDENTITY = 'Repository runner identity is missing or invalid; rebuild the SDK image'
ENVIRONMENT = {'distribution': {'ID': 'debian', 'VERSION_ID': '13', 'VERSION_CODENAME': 'trixie'},
               'reprepro': 'reprepro: synthetic', 'packages': ['a=1', 'b=2'], 'runner_sha256': RUNNER}
RESULTS = {'build.log', 'repository', 'environment.json', 'binary-inputs.json'}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reference_record(staged, request):
    """The manifest and checksums as Python wrote them before the program did.

    The runner was a script of Builder at that time. Its identity comes from the SDK now.
    """
    artifacts = file_inventory(staged / 'repository')
    environment = json.loads((staged / 'environment.json').read_text())
    runner_hash = environment.pop('runner_sha256')
    manifest = {'schema': 1, 'kind': 'apt-repository', 'status': 'success', 'signatures': 'absent',
                'builder_version': request['builder_version'], 'recipe_sha256': request['recipe_sha256'],
                'configuration': request['configuration'],
                'inputs': request['inputs'],
                'binary_inputs': json.loads((staged / 'binary-inputs.json').read_text()),
                'environment': {'image_id': request['image_id'], **environment},
                'runner_sha256': runner_hash, 'build_log_sha256': sha256(staged / 'build.log'),
                'validation': {'native_repository_check': 'passed', 'source_pgp_authentication': 'not-evaluated',
                               'apt_install': 'not-run', 'signing': 'separate-stage'}, 'files': artifacts}
    text = json.dumps(manifest, indent=2) + '\n'
    checksums = [f'{item["sha256"]}  repository/{item["file"]}' for item in artifacts]
    checksums.append(hashlib.sha256(text.encode()).hexdigest() + '  manifest.json')
    return text, '\n'.join(checksums) + '\n'


class RecordTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.stage = self.root / 'stage'
        self.write('repository/dists/trixie/Release', b'release')
        self.write('build.log', b'log\n')
        self.save('environment.json', ENVIRONMENT)
        self.save('binary-inputs.json', [])
        self.request = {
            'builder_version': '0.1', 'image_id': 'sha256:' + 'a' * 64, 'recipe_sha256': 'c' * 64,
            'configuration': {'schema': 1, 'codename': 'trixie', 'component': 'main', 'architecture': 'amd64',
                              'origin': 'Karyo QA', 'label': 'Karyo QA', 'validity': {'kind': 'rolling', 'days': 7}},
            'inputs': [{'file': 'fixture_1.0_all.deb', 'sha256': 'd' * 64, 'bytes': 7}]}

    def write(self, name, data):
        path = self.stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def save(self, name, value):
        self.write(name, (json.dumps(value, indent=2) + '\n').encode())

    def names(self):
        return {path.name for path in self.stage.iterdir()}


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class ParityTest(RecordTest):
    def assert_parity(self):
        for name in ('manifest.json', 'SHA256SUMS'):
            (self.stage / name).unlink(missing_ok=True)
        manifest, checksums = reference_record(self.stage, self.request)
        record_repository(self.stage, self.request)
        self.assertEqual((self.stage / 'manifest.json').read_bytes(), manifest.encode())
        self.assertEqual((self.stage / 'SHA256SUMS').read_bytes(), checksums.encode())

    def assert_refused(self, kind, message):
        """Expect this error and no claim of success."""
        with self.assertRaises(kind) as caught:
            record_repository(self.stage, self.request)
        self.assertEqual(str(caught.exception), message)
        self.assertFalse({'manifest.json', 'SHA256SUMS'} & self.names())

    def test_records_have_the_bytes_of_python(self):
        self.assert_parity()
        for name in ('dists/trixie/main/binary-amd64/Packages', 'dists/trixie/main/binary-amd64/Packages.gz',
                     'dists/trixie/main-x', 'dists/trixie/main.y', 'pool/main/f/fixture/fixture_1.0_all.deb',
                     'pool/\u00e4', 'pool/\uff5e', 'pool/\U0001f4dd', 'pool/with space'):
            self.write('repository/' + name, name.encode() * 1000)
        self.write('repository/empty', b'')
        (self.stage / 'repository/lists').mkdir()
        self.save('binary-inputs.json', [{'file': 'fixture_1.0_all.deb', 'sha256': 'd' * 64, 'bytes': 7,
                                          'package': 'fixture', 'version': '1:1.0~rc1', 'architecture': 'all'}])
        self.assert_parity()

    def test_a_recipe_keeps_its_values_and_the_order_of_its_fields(self):
        configuration = self.request['configuration']
        self.request['configuration'] = {
            'label': '\u00c4 "quoted" \\ \x7f \u2028 \U0001f4dd', 'origin': 'tab\there', 'foreign_architectures': ['i386'],
            'validity': {'kind': 'installation-media'}, **dict(reversed(list(configuration.items())[:4]))}
        self.assert_parity()
        self.assertEqual(list(json.loads((self.stage / 'manifest.json').read_text())['configuration']),
                         list(self.request['configuration']))

    def test_the_environment_may_name_the_runner_at_any_position(self):
        for environment in ({'runner_sha256': RUNNER, 'packages': [], 'reprepro': 'x'}, {'runner_sha256': RUNNER}):
            with self.subTest(environment=environment):
                self.save('environment.json', environment)
                self.assert_parity()

    def test_the_umask_decides_about_the_records(self):
        for umask, expected in ((0o022, 0o644), (0o077, 0o600)):
            with self.subTest(umask=oct(umask)):
                previous = os.umask(umask)
                try:
                    self.assert_parity()
                finally:
                    os.umask(previous)
                self.assertEqual({mode(self.stage / name) for name in ('manifest.json', 'SHA256SUMS')}, {expected})

    def test_only_unsigned_indexes_are_recorded(self):
        for name in ('InRelease', 'Release.gpg'):
            path = self.stage / 'repository/dists/trixie' / name
            path.write_bytes(b'synthetic')
            self.assert_refused(RuntimeError, UNSIGNED)
            path.unlink()
        self.assert_parity()

    def test_a_missing_or_empty_repository_is_refused(self):
        folder = self.stage / 'repository'
        (folder / 'dists/trixie/Release').unlink()
        self.assert_refused(RuntimeError, UNSIGNED)
        for path in (folder / 'dists/trixie', folder / 'dists', folder):
            path.rmdir()
        self.assert_refused(RuntimeError, UNSIGNED)
        folder.write_bytes(b'a file')
        self.assert_refused(RuntimeError, UNSIGNED)

    def test_links_are_refused_at_every_level(self):
        for name in ('link', 'dists/link', 'dists/trixie/link'):
            for target in ('missing', '.', str(self.stage / 'build.log')):
                with self.subTest(name=name, target=target):
                    path = self.stage / 'repository' / name
                    path.symlink_to(target)
                    self.assert_refused(ValueError, LINK)
                    path.unlink()
        (self.stage / 'repository').rename(self.stage / 'other')
        (self.stage / 'repository').symlink_to('other')
        self.assert_refused(ValueError, LINK)

    def test_names_without_text_are_refused(self):
        Path(os.fsdecode(os.fsencode(self.stage / 'repository') + b'/\xff')).write_bytes(b'data')
        self.assert_refused(ValueError, 'Repository artifact names must be UTF-8 text')

    def test_the_runner_must_have_an_identity(self):
        for value in ('', RUNNER.upper(), RUNNER[1:], RUNNER + 'b', 'sha256:' + RUNNER, 'g' * 64, None, 1, [RUNNER]):
            with self.subTest(value=value):
                self.save('environment.json', dict(ENVIRONMENT, runner_sha256=value))
                self.assert_refused(ValueError, IDENTITY)
        self.save('environment.json', {})
        self.assert_refused(ValueError, IDENTITY)

    def test_the_sdk_cannot_state_the_image(self):
        self.save('environment.json', dict(ENVIRONMENT, image_id='sha256:' + 'e' * 64))
        self.assert_refused(ValueError, RECORDS)

    def test_incomplete_or_malformed_records_are_refused(self):
        repeated = json.dumps(ENVIRONMENT)[:-1] + f', "runner_sha256": "{RUNNER}"}}'
        for name, values in (
                ('environment.json', (b'', b'{', b'[]', b'null', b'\xff', repeated.encode(), CANARY.encode())),
                ('binary-inputs.json', (b'', b'[', b'{}', b'null', b'[1]', b'[[]]', b'[{"bytes": 0.5}]')),
                ('build.log', ())):
            valid = (self.stage / name).read_bytes()
            for data in values:
                with self.subTest(name=name, data=data):
                    self.write(name, data)
                    self.assert_refused(ValueError, RECORDS)
            path = self.stage / name
            path.unlink()
            with self.subTest(name=name, state='missing'):
                self.assert_refused(ValueError, RECORDS)
            path.symlink_to('repository/dists/trixie/Release')
            with self.subTest(name=name, state='link'):
                self.assert_refused(ValueError, RECORDS)
            path.unlink()
            path.write_bytes(valid)
        self.assert_parity()

    def test_existing_files_are_never_replaced(self):
        for name in ('manifest.json', 'SHA256SUMS'):
            with self.subTest(name=name):
                self.write(name, b'kept')
                with self.assertRaises(OSError) as caught:
                    record_repository(self.stage, self.request)
                self.assertEqual(str(caught.exception), UNAVAILABLE)
                self.assertEqual((self.stage / name).read_bytes(), b'kept')
                for record in ('manifest.json', 'SHA256SUMS'):
                    (self.stage / record).unlink(missing_ok=True)

    def test_a_missing_stage_is_an_ordinary_failure(self):
        self.stage.rename(self.root / 'elsewhere')
        with self.assertRaises(OSError) as caught:
            record_repository(self.stage, self.request)
        self.assertEqual(str(caught.exception), UNAVAILABLE)

    def test_invalid_requests_are_defects(self):
        for change in ({'image_id': 'karyo:latest'}, {'recipe_sha256': 'C' * 64}, {'configuration': []},
                       {'inputs': {}}, {'extra': 1}, {'builder_version': None}):
            with self.subTest(change=change):
                valid = self.request
                self.request = dict(valid, **change)
                self.assert_refused(RuntimeError, BROKEN)
                self.request = valid


@unittest.skipIf(os.name == 'nt', 'executable scripts')
class BridgeTest(RecordTest):
    """Every defect of the program must end with the same error, without a fallback."""

    READ = ('import json, os, signal, sys, time\n'
            'data = b""\nwhile chunk := os.read(1, 65536): data += chunk\n')

    def program(self, body):
        """Replace the program with a Python script that has read its request."""
        path = self.root / 'program'
        path.write_text(f'#!{sys.executable} -IS\n{self.READ}{body}\n')
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    def assert_broken(self):
        with self.assertRaises(RuntimeError) as caught:
            record_repository(self.stage, self.request)
        self.assertEqual(str(caught.exception), BROKEN)
        self.assertEqual(self.names(), RESULTS)

    def test_only_the_stage_is_an_argument(self):
        seen = self.root / 'seen'
        with self.program(f'open({str(seen)!r}, "w").write(json.dumps([sys.argv[1:], dict(os.environ), '
                          'int.from_bytes(data[:4], "big") == len(data) - 4, json.loads(data[4:])]))\n'
                          'os.write(1, b"OK\\n")'):
            record_repository(self.stage, self.request)
        arguments, environment, complete, request = json.loads(seen.read_text())
        self.assertEqual((arguments, complete, request),
                         (['record-repository', str(self.stage)], True, self.request))
        # The interpreter of the script can add its own locale, but nothing of Builder.
        self.assertLessEqual(set(environment), {'LC_CTYPE'})

    def test_only_the_exact_answer_is_a_success(self):
        for body in ('', 'os.write(1, b"OK")', 'os.write(1, b"OK\\nOK\\n")', 'os.write(1, b"ok\\n")',
                     'os.write(1, b"OK\\n"); sys.exit(1)', 'os.write(1, b"OK\\n"); sys.exit(3)',
                     f'os.write(1, b"OK\\n"); os.write(2, b"{CANARY}")',
                     'os.write(1, b"OK\\n"); os.kill(os.getpid(), signal.SIGKILL)',
                     'while True: os.write(2, bytes(65536))'):
            with self.subTest(body=body), self.program(body):
                self.assert_broken()

    def test_known_refusals_keep_their_kind(self):
        for message, kind in ((UNSIGNED, RuntimeError), (LINK, ValueError), (IDENTITY, ValueError),
                              (UNAVAILABLE, OSError)):
            body = f'os.write(2, b"karyo-builder: {message}\\n"); sys.exit(1)'
            with self.subTest(message=message), self.program(body), self.assertRaises(kind) as caught:
                record_repository(self.stage, self.request)
            self.assertEqual(str(caught.exception), message)

    def test_unknown_diagnostics_are_not_repeated(self):
        for text, status in ((CANARY, 1), (f'karyo-builder: {CANARY}\n', 1), (f'karyo-builder: {LINK} {CANARY}\n', 1),
                             (f'karyo-builder: {LINK}\n', 2), (f'karyo-builder: {LINK}\n', 0)):
            with self.subTest(text=text, status=status):
                with self.program(f'os.write(2, {text.encode()!r}); sys.exit({status})'):
                    self.assert_broken()

    @unittest.skipUnless(PROGRAM_SOURCE.is_file(), 'needs the source of the program')
    def test_all_diagnostics_of_the_program_are_known(self):
        module = (PROGRAM_SOURCE.with_suffix('') / 'repository.rs').read_text()
        texts = re.findall(r'^const [A-Z_]+: &str =\s+"([^"]+)";', module, re.M)
        self.assertEqual(native_repository.REFUSALS, set(texts))

    def test_a_missing_program_has_no_fallback(self):
        for program in (self.root / 'absent', self.stage):
            with self.subTest(program=program.name), mock.patch.object(native_recipe, 'PROGRAM', str(program)):
                self.assert_broken()

    def test_a_program_that_does_not_end_is_stopped(self):
        body = 'os.write(1, b"OK\\n"); os.close(1); time.sleep(600)'
        with mock.patch.object(native_inputs, 'TIMEOUT', 1), self.program(body):
            self.assert_broken()

    def test_an_interrupt_stops_the_program(self):
        started = self.root / 'started'
        body = (f'open({str(started)!r} + ".new", "w").write(str(os.getpid()))\n'
                f'os.rename({str(started)!r} + ".new", {str(started)!r})\ntime.sleep(600)')

        def interrupt():
            deadline = time.monotonic() + 60
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGINT)

        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        with self.program(body), self.assertRaises(KeyboardInterrupt):
            threading.Thread(target=interrupt).start()
            record_repository(self.stage, self.request)
        # The process was also waited for, so its number is free again.
        with self.assertRaises(ProcessLookupError):
            os.kill(int(started.read_text()), 0)


if __name__ == '__main__':
    unittest.main()

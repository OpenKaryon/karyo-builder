# SPDX-License-Identifier: GPL-3.0-or-later
"""Check how Builder resolves secret references with the packaged recipe program.

ProgramTest compares the real program with the Python reference. Run it with an
installed Builder, or build the program in place first:
python3 setup.py build_ext --inplace

ExchangeTest replaces the program with scripts that fail. All values are synthetic.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from karyo_builder import distribution_prepare, native_recipe, native_secrets
from karyo_builder.cli import main
from karyo_builder.configuration_yaml import read_yaml
from karyo_builder.distribution_inputs import encoded, write
from karyo_builder.distribution_prepare import checked_data, export_seeds, prepare_distribution
from karyo_builder.distribution_recipe import validate_distribution
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE
from karyo_builder.native_secrets import check, export, request

ROOT = Path(__file__).resolve().parents[1]
CANARY = 'synthetic-canary'
INVENTORY = {'schema': 1, 'inner_sha256': '0' * 64, 'outer_sha256': '1' * 64, 'recovery': [],
             'links': {'physical': 'a', 'carrier': 'b', 'applications': 'c', 'direct': 'd'},
             'dns': {'zone': 'example.invalid', 'upstream': '192.0.2.1', 'records': []}}
PLAN = {'users': [{'id': 'owner', 'workspaces': [{'id': 'primary'}, {'id': 'work', 'vpn_chain': {}}]}]}
CHAINS = list(distribution_prepare._chains(PLAN))
VALUES = {
    'text': 'Ключ \U0001F4DD\r\n\t', 'empty': '', 'control': '\0\x1f\x7f\x85\u2028\ufeff"\\/',
    'integers': [0, -1, 2**64, -2**64 - 1, 10**4299],
    'floats': [1.0, -0.0, 0.1, 1e-05, 0.0001, 1e-07, 1e+16, 1e22, 123456789.125, 5e-324, 1.7976931348623157e+308],
    # Code points, not UTF-16 units, determine the order.
    'order': {'\U0001F4DD': 1, '\uff5e': 2, 'b': 3, 'B': 4, 'a': 5, '': 6, 'я': 7},
    'nested': {'list': [], 'map': {}, 'more': [[], {}, [None, True, False, {'z': [1], 'a': 'x'}]], 'name': 'inner'},
    'nothing': None, 'vpn_chains': {'owner': {'work': INVENTORY}}}


def numbered(*requests):
    return [(f'file-{index}', item) for index, item in enumerate(requests)]


def reference(path, files, chains=False):
    """Return the payloads as Python resolved them before the program did."""
    secrets = read_yaml(path, private=True)[0]
    result = [(name, checked_data({'value': {'secret': item['field'], 'encoding': item['encoding']}}, secrets))
              for name, item in files]
    return result + (list(distribution_prepare._chain_seeds(PLAN, secrets)) if chains else [])


def received(path, files):
    with export(path, files) as payloads:
        return [(name, bytes(data)) for name, data in payloads]


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class SecretsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def save(self, raw, name='secrets.yaml', mode=0o600):
        path = self.root / name
        path.write_bytes(raw if isinstance(raw, bytes) else json.dumps(raw).encode())
        path.chmod(mode)
        return path


class ProgramTest(SecretsTest):
    def assert_same(self, path, files, chains=False):
        """Expect the payloads of the reference, or its error from both operations."""
        try:
            expected = reference(path, files, chains)
        except OSError:
            kind, message = OSError, UNAVAILABLE
        except ValueError as error:
            kind, message = ValueError, str(error)
        else:
            self.assertEqual(received(path, files + (CHAINS if chains else [])), expected)
            check(path, [item for _, item in files])
            return
        self.assertNotIn(CANARY, message)
        operations = [lambda: received(path, files + (CHAINS if chains else []))]
        if not chains:
            operations.append(lambda: check(path, [item for _, item in files]))
        for operation in operations:
            with self.assertRaises(kind) as caught:
                operation()
            self.assertEqual(str(caught.exception), message)

    def converse(self, operation, path, requests):
        """Speak to the program without the code under test. Return its status and both streams."""
        document = json.dumps(requests, separators=(',', ':')).encode()
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                process = subprocess.Popen([native_recipe.PROGRAM, operation, path], stdin=subprocess.DEVNULL,
                                           stdout=theirs, stderr=subprocess.PIPE, env={})
            ours.settimeout(60)
            output = b''
            try:
                ours.sendall(len(document).to_bytes(4, 'big') + document)
                ours.shutdown(socket.SHUT_WR)
                while chunk := ours.recv(65536):
                    output += chunk
            except ConnectionError:
                pass
            _, errors = process.communicate(timeout=60)
        return process.returncode, output, errors

    def test_payloads_have_the_same_bytes(self):
        path = self.save(VALUES)
        files = numbered(*(request(name, 'json') for name in VALUES), *(request(name) for name in (
            'text', 'empty', 'control', 'nested.name', 'text')), request('nested.more', 'json'))
        self.assert_same(path, files)
        self.assert_same(path, files, chains=True)
        # A block document gives the same data as JSON.
        self.assert_same(self.save('service:\n  token: да\n  port: 0755\n  ratio: 1e-07\n'.encode()),
                         numbered(request('service.token'), request('service.port'), request('service', 'json')))

    def test_refused_fields_have_the_same_message(self):
        path = self.save({**VALUES, CANARY: CANARY})
        for refused in (request('absent'), request('absent', 'json'), request('text.child'), request('order.absent'),
                        request('integers.first'),request('nothing.child'), request('integers'), request('nothing'),
                        request('nested')):
            with self.subTest(request=refused):
                self.assert_same(path, numbered(refused))
                # The first of two errors counts, and a valid field before it changes nothing.
                self.assert_same(path, numbered(request('text'), refused, request('absent'), request('nested')))
        for document in (b'', b'null', b'[]', b'text'):
            with self.subTest(document=document):
                self.assert_same(self.save(document), numbered(request('text', 'json')))

    def test_size_limit_applies_to_the_payload(self):
        # Two bytes here become six in JSON, so the file itself stays small enough.
        for extra in (1, 2):
            path = self.save(b'{"value": "' + b'\\a' * 174762 + b'x' * extra + b'"}')
            self.assertEqual(len(encoded(read_yaml(path)[0]['value'])), 1024 * 1024 - 1 + extra)
            with self.subTest(extra=extra):
                self.assert_same(path, numbered(request('value', 'json')))

    def test_inventories_follow_the_same_rules(self):
        room = 65536 - len(encoded({**INVENTORY, 'recovery': ''}))
        incomplete = {key: value for key, value in INVENTORY.items() if key != 'recovery'}
        for inventory in (INVENTORY, {**INVENTORY, 'recovery': 'x' * room}, {**INVENTORY, 'recovery': 'x' * (room + 1)},
                          incomplete, {**INVENTORY, CANARY: CANARY}, {**INVENTORY, 'schema': 2},
                          {**INVENTORY, 'schema': True}, {**INVENTORY, 'schema': 1.0}, {**INVENTORY, 'schema': '1'},
                          {**INVENTORY, 'links': []}, {**INVENTORY, 'links': {}}, {**INVENTORY, 'dns': None},
                          {**INVENTORY, 'dns': {**INVENTORY['dns'], CANARY: 1}}, {}, None, [], CANARY):
            with self.subTest(inventory=str(inventory)[:80]):
                path = self.save({'text': 'x', 'vpn_chains': {'owner': {'work': inventory}}})
                self.assert_same(path, numbered(request('text')), chains=True)
        self.assert_same(self.save({'text': 'x'}), numbered(request('text')), chains=True)

    def test_refused_files_have_the_same_message(self):
        path = self.save({'text': 'x'})
        link = self.root / 'link'
        link.symlink_to(path)
        paths = [link, self.root, self.root / 'absent', self.save({'text': 'x'}, 'shared.yaml', 0o640)]
        paths += [self.save(raw, f'invalid-{index}.yaml') for index, raw in enumerate((
            b'text: [', b'text: \xff', b'text: \0', b'text: x\ntext: synthetic-canary', b'text: &synthetic-canary x',
            b'1: synthetic-canary', b'text: .inf', b'[' * 60 + b']' * 60, b'#' * (1024 * 1024 + 1)))]
        for refused in paths:
            with self.subTest(path=refused.name):
                self.assert_same(refused, numbered(request('text')))
                # Without a selected field, the file must still be valid.
                self.assert_same(refused, [])
        self.assert_same(path, [])

    def test_only_selected_values_leave_the_program(self):
        path = self.save({'text': 'x', 'other': CANARY, 'list': [1]})
        self.assertEqual(self.converse('export-secrets', path, [request('list', 'json'), request('text')]),
                         (0, b'OK\n\0\0\0\x08[\n  1\n]\n\0\0\0\x01x', b''))
        self.assertEqual(self.converse('check-secrets', path, [request('text')]), (0, b'OK\n', b''))
        # A late error must not leave the earlier payloads on the stream.
        for operation in ('check-secrets', 'export-secrets'):
            for refused in (request('list'), request(CANARY)):
                with self.subTest(operation=operation, request=refused):
                    status, output, errors = self.converse(operation, path, [request('other'), refused])
                    self.assertEqual((status, output), (1, b''))
                    self.assertRegex(errors, rb'\Akaryo-builder: [ -~]+\n\Z')
                    self.assertNotIn(CANARY.encode(), errors)

    def test_other_destinations_are_refused_before_reading(self):
        path, copied = self.save({'text': CANARY}), self.root / 'copied'
        for operation in ('check-secrets', 'export-secrets'):
            messages = set()
            for selected in (path, self.root / 'absent'):
                command = [native_recipe.PROGRAM, operation, selected]
                process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                self.assertEqual((process.returncode, process.stdout), (1, b''))
                messages.add(process.stderr)
                with copied.open('wb') as stream:
                    process = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=stream,
                                             stderr=subprocess.PIPE, timeout=60)
                self.assertEqual((process.returncode, copied.read_bytes()), (1, b''))
                messages.add(process.stderr)
            # An absent file would have another message if the program had looked for it.
            self.assertEqual(len(messages), 1)
            self.assertNotIn(CANARY.encode(), messages.pop())


class ExchangeTest(SecretsTest):
    """No defect of the program may publish a directory, reveal a value or leave a process."""

    HEADER = f'''#!{sys.executable} -IS
import json, os, signal, socket, sys, time
stream = socket.socket(fileno=os.dup(1))

def read(size):
    data = b''
    while len(data) < size:
        chunk = stream.recv(size - len(data))
        if not chunk:
            sys.exit('incomplete request')
        data += chunk
    return data

def accept():
    return read(int.from_bytes(read(4), 'big'))

'''
    PAYLOADS = (b'first', b'{}\n', b'{"chain": 1}\n')
    FRAMES = b''.join(len(data).to_bytes(4, 'big') + data for data in PAYLOADS)
    ANSWER = b'OK\n' + FRAMES
    NAMES = ['file-0', 'file-2', 'chain-owner.work.json']

    def setUp(self):
        super().setUp()
        self.output = self.root / 'seeds'
        self.tools = Path(tempfile.mkdtemp(dir=self.root))
        self.value = validate_distribution({'schema': 1, 'system': {'name': 'Example', 'version': '0.1.0', 'base': {
                'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
            'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [
                {'id': 'primary', 'title': 'Primary'},
                {'id': 'work', 'title': 'Work', 'vpn_chain': {
                    'outer': 'org.example.outer', 'inner': 'org.example.inner', 'exit_group': 'example'}}]}],
            'files': [{'user': 'owner', 'workspace': 'primary', 'target': name, 'value': value} for name, value in (
                ('first', {'secret': 'example.' + CANARY}), ('inline', {'text': 'inline text'}),
                ('second', {'secret': 'example.settings', 'encoding': 'json'}))]})
        self.processes, self.commands = [], []
        start = subprocess.Popen

        def record(*arguments, **options):
            self.commands.append((arguments, options))
            self.processes.append(start(*arguments, **options))
            return self.processes[-1]

        # Reading the recipe is not under test, and its program is replaced as well.
        for patcher in (mock.patch.object(subprocess, 'Popen', record), mock.patch('os.geteuid', return_value=0),
                        mock.patch.object(distribution_prepare, 'load_distribution',
                                          side_effect=lambda _: (self.value, b''))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def program(self, body):
        path = self.tools / 'program'
        path.write_text(self.HEADER + body + '\n')
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    def answer(self, output=ANSWER, then=''):
        """Replace the program with one that reads the requests and writes this output."""
        return self.program(f'accept()\nstream.sendall({output!r})\n{then}')

    def export(self):
        return export_seeds('distribution.yaml', self.root / 'secrets.yaml', self.output)

    def assert_clean(self):
        self.assertEqual(list(self.root.iterdir()), [self.tools])
        for process in self.processes:
            self.assertIsNotNone(process.returncode)
            self.assertTrue(process.stderr.closed)

    def assert_broken(self, operation=None):
        with self.assertRaises(RuntimeError) as caught:
            (operation or self.export)()
        self.assertEqual(str(caught.exception), BROKEN)
        self.assert_clean()

    def test_complete_answers_are_published_in_any_pieces(self):
        pieces = f'accept()\nfor byte in {self.ANSWER!r}: os.write(1, bytes([byte]))'
        for index, program in enumerate((self.answer(), self.program(pieces))):
            self.output = self.root / f'seeds-{index}'
            with self.subTest(index=index), program:
                self.assertEqual(self.export(), {'status': 'exported', 'files': 3})
                self.assertEqual({path.name: path.read_bytes() for path in self.output.iterdir()
                                  if path.name != 'binding.json'}, dict(zip(self.NAMES, self.PAYLOADS)))
                binding = json.loads((self.output / 'binding.json').read_bytes())
                self.assertEqual((set(binding), binding['schema'], binding['files']),
                                 ({'schema', 'plan', 'files'}, 1, self.NAMES))
                self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)

    def test_requests_are_compact_ordered_and_private(self):
        secrets = self.root / 'secrets.yaml'
        with self.program('raw = accept()\nstream.sendall(b"OK\\n" + len(raw).to_bytes(4, "big") + raw)'):
            with export(secrets, numbered(request('example.' + CANARY))) as payloads:
                [(name, raw)] = payloads
        self.assertEqual(name, 'file-0')
        self.assertEqual(raw, b'[{"field":"example.synthetic-canary","encoding":"text","chain":false}]')
        with self.answer(), mock.patch.object(distribution_prepare, 'export', wraps=export) as called:
            self.export()
        self.assertEqual(called.call_args.args[1], list(zip(self.NAMES, (
            request('example.' + CANARY), request('example.settings', 'json'),
            request('vpn_chains.owner.work', 'json', chain=True)))))
        for (command,), options in self.commands:
            self.assertEqual(command, [str(self.tools / 'program'), 'export-secrets', secrets])
            self.assertEqual((options['env'], options['stdin']), ({}, subprocess.DEVNULL))

    def test_nothing_is_staged_before_the_program_accepts(self):
        with (mock.patch.object(distribution_prepare.tempfile, 'mkdtemp') as staging,
              mock.patch.object(native_recipe, 'TIMEOUT', 1)):
            for output in (b'', b'OK', b'NO\n' + self.FRAMES, b'OK\r\n' + self.FRAMES, self.FRAMES):
                with self.subTest(output=output[:10]), self.answer(output):
                    self.assert_broken()
            with self.answer(b'OK', 'time.sleep(600)'):
                self.assert_broken()
            staging.assert_not_called()

    def test_incomplete_or_failed_exports_are_never_bound(self):
        large = b'OK\n' + (1024 * 1024 + 1).to_bytes(4, 'big')
        chain = b'OK\n' + bytes(8) + (65537).to_bytes(4, 'big')
        bodies = [(self.ANSWER[:-1], ''), (b'OK\n', ''), (b'OK\n\0\0', ''), (self.ANSWER + b'x', ''),
                  (self.ANSWER + bytes(4), ''), (large, 'stream.sendall(bytes(1024 * 1024 + 1))'),
                  (chain, 'stream.sendall(bytes(65537))'), (self.ANSWER, 'sys.exit(3)'), (self.ANSWER, 'sys.exit(1)'),
                  (self.ANSWER, 'os.kill(os.getpid(), signal.SIGKILL)'), (self.ANSWER, 'os.write(2, b"warning\\n")'),
                  (b'OK\n', 'while True: stream.sendall(bytes(65536))'), (b'OK\n', 'while True: os.write(2, bytes(65536))')]
        for output, then in bodies:
            written = []

            def record(path, data):
                written.append(path.name)
                write(path, data)

            with (self.subTest(output=output[:20], then=then), self.answer(output, then),
                  mock.patch.object(distribution_prepare, 'write', side_effect=record)):
                self.assert_broken()
                self.assertNotIn('binding.json', written)

    def test_a_stalled_program_is_stopped(self):
        for body in ('time.sleep(600)', f'accept(); stream.sendall({self.ANSWER[:-1]!r}); time.sleep(600)',
                     f'accept(); stream.sendall({self.ANSWER!r}); time.sleep(600)',
                     f'accept(); stream.sendall({self.ANSWER!r}); stream.close(); os.close(1); os.close(2); time.sleep(600)'):
            with self.subTest(body=body[:60]), self.program(body), mock.patch.object(native_recipe, 'TIMEOUT', 1):
                self.assert_broken()

    def test_interrupts_remove_staged_data_and_the_program(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        # The delay lets Builder stage the first file and wait for the incomplete second one.
        with (self.answer(self.ANSWER[:15], 'time.sleep(1); os.kill(os.getppid(), signal.SIGINT); time.sleep(600)'),
              self.assertRaises(KeyboardInterrupt)):
            self.export()
        self.assert_clean()
        for name in ('file-2', 'binding.json'):
            for error in (KeyboardInterrupt(), OSError('synthetic full disk')):
                def fail(path, data):
                    self.assertFalse(self.output.exists())
                    if path.name == name:
                        raise error
                    write(path, data)

                # A failure of the disk is not one of the program.
                with (self.subTest(name=name, error=type(error).__name__), self.answer(),
                      mock.patch.object(distribution_prepare, 'write', side_effect=fail),
                      self.assertRaises(type(error)) as caught):
                    self.export()
                self.assertIs(caught.exception, error)
                self.assert_clean()

    def test_early_refusals_are_reported_despite_unread_requests(self):
        # More than the socket holds, so the refusal interrupts the transfer.
        requests = [request('example.' + 'x' * 30)] * 40000
        for message, kind in (('Duplicate YAML mapping key', ValueError), (UNAVAILABLE, OSError)):
            body = f'os.write(2, b"karyo-builder: {message}\\n"); sys.exit(1)'
            for selected in ([], requests):
                with (self.subTest(message=message, requests=len(selected)), self.program(body),
                      self.assertRaises(kind) as caught):
                    check('secrets.yaml', selected)
                self.assertEqual(str(caught.exception), message)
        self.assert_clean()

    def test_requests_are_limited(self):
        with self.answer(b'OK\n'), mock.patch.object(native_secrets, 'MAX_REQUEST', 1):
            self.assert_broken(lambda: check('secrets.yaml', []))

    def test_diagnostics_are_never_repeated(self):
        for output in (b'', self.ANSWER):
            for errors in (CANARY, f'karyo-builder: {CANARY}\n', f'karyo-builder: Duplicate YAML mapping key {CANARY}\n',
                           f'karyo-builder: Duplicate YAML mapping key\n{CANARY}\n'):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (self.subTest(output=output[:3], errors=errors),
                      self.answer(output, f'os.write(2, {errors.encode()!r}); sys.exit(1)'),
                      mock.patch('sys.argv', ['karyo-builder', 'export-seeds', 'distribution.yaml', '--secrets',
                                              'secrets.yaml', '--output', str(self.output)]),
                      redirect_stdout(stdout), redirect_stderr(stderr)):
                    self.assertEqual(main(), 1)
                    self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', f'karyo-builder: {UNAVAILABLE}\n'))
                    self.assert_clean()

    def test_every_message_of_the_yaml_reader_can_be_shown(self):
        source = (ROOT / 'rust/distribution-recipe/src/error.rs').read_text(encoding='utf-8')
        messages = set(re.findall(r'Self::\w+ => "([^"]+)"', source))
        self.assertGreater(len(messages), 10)
        self.assertLessEqual(messages, native_secrets.REFUSALS)

    def test_a_missing_program_has_no_fallback(self):
        (self.tools / 'plain').write_text('not executable')
        for name in ('absent', 'plain'):
            with (self.subTest(name=name),
                  mock.patch.object(native_recipe, 'PROGRAM', str(self.tools / name))):
                self.assert_broken()
                self.assert_broken(lambda: check('secrets.yaml', []))

    def test_public_recipes_never_start_the_program(self):
        # The recipe program refuses such a recipe already; this is the second barrier.
        self.value['confidential'] = False
        with self.answer(), self.assertRaisesRegex(ValueError, 'Public installations cannot export'):
            self.export()
        self.assertEqual(self.processes, [])

    def prepare(self, value):
        """Run the preparation until it needs the captured base image, which is absent."""
        inputs = self.tools / 'inputs'
        inputs.mkdir(exist_ok=True)
        record = {'packages': [{'package': 'karyo-linux-composition', 'version': '0.1.0-4', 'architecture': 'all'}],
                  'selected_packages': ['karyo-linux-composition=0.1.0-4']}
        with mock.patch.object(distribution_prepare, 'verify_inputs', return_value=(value, record)):
            prepare_distribution('distribution.yaml', inputs, 'a' * 64, self.output,
                                 secrets_path=self.root / 'secrets.yaml')

    def test_preparation_checks_files_but_not_inventories_first(self):
        captured = self.tools / 'requests'
        body = f'open({str(captured)!r}, "wb").write(accept()); stream.sendall(b"OK\\n")'
        expected = [request('example.' + CANARY), request('example.settings', 'json')]
        for value, requests in ((self.value, expected), ({**self.value, 'files': []}, [])):
            with self.subTest(requests=len(requests)), self.program(body), self.assertRaises(FileNotFoundError):
                self.prepare(value)
            self.assertEqual(json.loads(captured.read_bytes()), requests)
            self.assertEqual(self.commands[-1][0][0][1], 'check-secrets')
            self.assert_clean()

    def test_preparation_creates_nothing_after_a_failed_check(self):
        with self.answer(b'', 'os.write(2, b"karyo-builder: A declared secret field is unavailable\\n"); sys.exit(1)'):
            with self.assertRaisesRegex(ValueError, 'secret field is unavailable'):
                self.prepare(self.value)
        self.assert_clean()
        for output, then in ((b'OK\n', 'sys.exit(3)'), (b'OK\nx', ''), (b'', '')):
            with self.subTest(output=output, then=then), self.answer(output, then):
                self.assert_broken(lambda: self.prepare(self.value))
        started = len(self.processes)
        with self.answer(b'OK\n'), self.assertRaisesRegex(ValueError, 'cannot use a secrets file'):
            self.prepare({**self.value, 'confidential': False})
        self.assertEqual(len(self.processes), started)


if __name__ == '__main__':
    unittest.main()

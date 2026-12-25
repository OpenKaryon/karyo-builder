# SPDX-License-Identifier: GPL-3.0-or-later
"""Check the conversation with the program that controls a distribution build.

BridgeTest replaces the program with scripts, most of which break the protocol. ProgramTest
speaks to the packaged program directly, so install Builder first or build it in place:
python3 setup.py build_ext --inplace

test_distribution_build.py runs whole builds with the packaged program. All stages are
doubles here and there: nothing is fetched, signed or built.
"""
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from karyo_builder import native_recipe
from karyo_builder.native_build import CHANGED, REFUSALS, coordinate
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE

ROOT = Path(__file__).resolve().parents[1]
CANARY = 'synthetic-canary'
DIGEST, REVISION = 'a' * 64, 'b' * 40
REQUESTS = [{'stage': 'fetch'}, {'stage': 'prepare', 'sha256': 'c' * 64}, {'stage': 'repository'},
            {'stage': 'sign', 'snapshot': 'unsigned-1'},
            {'stage': 'image', 'snapshot': 'signed-1', 'sha256': 'd' * 64, 'revision': REVISION}]
ORDER = [request['stage'] for request in REQUESTS]


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def frame(data):
    return len(data).to_bytes(4, 'big') + data


class FlowTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.paths = [self.root / name for name in ('job', 'images', 'work', 'keys')]


@unittest.skipIf(os.name == 'nt', 'executable scripts')
class BridgeTest(FlowTest):
    """No defect of the program may start a wrong stage, reveal a value or leave a process."""

    HEADER = f'''#!{sys.executable} -IS
import json, os, signal, sys, time
REQUESTS = {REQUESTS!r}
received = []

def read(size):
    data = b''
    while len(data) < size:
        chunk = os.read(1, size - len(data))
        if not chunk:
            sys.exit(9)
        data += chunk
    return data

def receive():
    received.append(json.loads(read(int.from_bytes(read(4), 'big'))))

def frame(value):
    data = json.dumps(value, separators=(',', ':')).encode()
    return len(data).to_bytes(4, 'big') + data

def through(count):
    """Behave correctly until this many stages have succeeded."""
    receive()
    for request in REQUESTS[:count]:
        os.write(1, frame(request))
        receive()

def done():
    os.write(1, frame({{'stage': 'done'}}))

def refuse(message):
    os.write(2, f'karyo-builder: {{message}}\\n'.encode())
    sys.exit(1)

def wait_for(path):
    deadline = time.monotonic() + 10
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            sys.exit(8)
        time.sleep(0.01)

'''
    COMPLETE = 'through(5)\ndone()\n'
    KNOWN = f'karyo-builder: {CHANGED}\n'.encode()

    def setUp(self):
        super().setUp()
        # A defect that is found only by the time limit must not take minutes.
        limit = mock.patch.object(native_recipe, 'TIMEOUT', 20)
        limit.start()
        self.addCleanup(limit.stop)
        self.calls, self.processes, self.commands = [], [], []
        start = subprocess.Popen

        def record(command, **options):
            self.commands.append((command, options))
            self.processes.append(start(command, **options))
            return self.processes[-1]

        patcher = mock.patch.object(subprocess, 'Popen', record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def program(self, body):
        path = self.root / 'program'
        path.write_text(self.HEADER + body + '\n', encoding='utf-8')
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    def coordinate(self, **changes):
        """Run a build whose stages only record their requests."""
        self.calls.clear()

        def recorder(name):
            def stage(**fields):
                self.calls.append({'stage': name, **fields})
                return DIGEST if name == 'fetch' else CANARY
            return stage

        try:
            return coordinate(*self.paths, DIGEST, {**{name: recorder(name) for name in ORDER}, **changes})
        finally:
            for process in self.processes:
                self.assertIsNotNone(process.returncode)
                self.assertTrue(process.stderr.closed)

    def assert_broken(self, stages=None, **changes):
        """Expect the general error after this many stages."""
        with self.assertRaises(RuntimeError) as caught:
            self.coordinate(**changes)
        self.assertEqual(str(caught.exception), BROKEN)
        if stages is not None:
            self.assertEqual(self.calls, REQUESTS[:stages])

    def test_stages_run_once_in_their_order(self):
        output = self.root / 'received'
        with self.program(f'{self.COMPLETE}open({str(output)!r}, "w").write(json.dumps([received, sorted(os.environ)]))'):
            self.assertEqual(self.coordinate(), REVISION)
        self.assertEqual(self.calls, REQUESTS)
        received, variables = json.loads(output.read_text())
        # Neither results nor other data of the stages reach the program.
        self.assertEqual(received, [{'configuration_sha256': DIGEST}] * 2 + [{'ok': True}] * 4)
        # Python itself can add a variable for its locale.
        self.assertLessEqual(set(variables), {'LC_CTYPE'})
        [(command, options)] = self.commands
        self.assertEqual(command, [str(self.root / 'program'), 'build-flow', *self.paths])
        self.assertEqual((options['env'], options['stdin']), ({}, subprocess.DEVNULL))

    def test_messages_are_compact_and_accepted_in_any_pieces(self):
        output = self.root / 'received'
        body = f'''
size = read(4)
open({str(output)!r}, "wb").write(size + read(int.from_bytes(size, "big")))
for number, request in enumerate(REQUESTS + [{{"stage": "done"}}]):
    for byte in frame(request):
        os.write(1, bytes([byte]))
    if number < 5:
        receive()
'''
        with self.program(body):
            self.assertEqual(self.coordinate(), REVISION)
        self.assertEqual(output.read_bytes(), frame(b'{"configuration_sha256":"' + DIGEST.encode() + b'"}'))

    def test_requests_out_of_order_start_nothing(self):
        for position in range(6):
            for request in (*REQUESTS, {'stage': 'done'}, {'stage': 'unknown'}):
                if request == [*REQUESTS, {'stage': 'done'}][position]:
                    continue
                with (self.subTest(position=position, request=request['stage']),
                      self.program(f'through({position})\nos.write(1, frame({request!r}))\nreceive()')):
                    self.assert_broken(position)

    def test_malformed_requests_start_nothing(self):
        prepare, sign, image = REQUESTS[1], REQUESTS[3], REQUESTS[4]
        messages = [
            (0, b''), (0, b'{}'), (0, b'[]'), (0, b'null'), (0, b'"fetch"'), (0, b'{"stage":"fetch"'), (0, b'\xff'),
            (0, b'{"stage": "fetch"}'), (0, b'{"stage":"fetch"}\n'), (0, b'\xef\xbb\xbf{"stage":"fetch"}'),
            (0, b'{"stage":"\\u0066etch"}'), (0, b'{"stage":"done","stage":"fetch"}'), (0, b'{"stage":["fetch"]}'),
            (0, b'{"stage":"fetch","sha256":NaN}'), (0, '{"stage":"fetch"}'.encode('utf-16')),
            # Too deep for the JSON parser of Python.
            (0, b'[' * 60000),
            (0, compact({'stage': 'fetch', 'destination': CANARY})), (1, compact({'stage': 'prepare'})),
            (1, b'{"stage":"prepare","sha256":"' + b'0' * 64 + b'","sha256":"' + b'c' * 64 + b'"}'),
            (3, b'{"stage":"sign","snapshot":"\\ud800"}')]
        messages += [(1, compact({**prepare, 'sha256': value}))
                     for value in ('', 'c' * 63, 'c' * 65, 'C' * 64, 'c' * 64 + '\n', '\u0661' * 64, 1, None, ['c' * 64])]
        messages += [(position, compact({**request, 'snapshot': value})) for position, request in ((3, sign), (4, image))
                     for value in ('', '.', '..', '.hidden', '/', '/etc', 'a/b', '../unsigned', 'a/', 'a\0', 'a\nb', 'a\n',
                                   'a b', 'a,b', 'a:b', '-x', '_x', '+x', '~x', 'Пример', 'aж', 'a\u0661',
                                   'x' * 256, 1, None, {})]
        messages += [(4, compact({**image, **change})) for change in (
            {'sha256': 'D' * 64}, {'revision': 'b' * 39}, {'revision': 'B' * 40},
            {'revision': 'b' * 65}, {'revision': 'HEAD'}, {'revision': None}, {'key': CANARY})]
        for position, message in messages:
            with (self.subTest(position=position, message=message[:80]),
                  self.program(f'through({position})\nos.write(1, {frame(message)!r})\nreceive()')):
                self.assert_broken(position)

    def test_snapshot_names_and_long_revisions_are_accepted(self):
        for name in ('karyo-repository-20250101T000000Z-0a1b2c3d', 'karyo-signed-repository-20250101T000000Z-0a1b2c3d',
                     'x', '0', 'A.+~_-', 'x' * 255):
            with (self.subTest(name=name),
                  self.program(f'REQUESTS[3]["snapshot"] = REQUESTS[4]["snapshot"] = {name!r}\n'
                               f'REQUESTS[4]["revision"] = "e" * 64\n{self.COMPLETE}')):
                self.assertEqual(self.coordinate(), 'e' * 64)
                self.assertEqual([self.calls[3]['snapshot'], self.calls[4]['snapshot']], [name, name])

    def test_paths_are_not_limited_like_snapshot_names(self):
        self.paths[0] = self.root / 'Сборки и пакеты/-job'
        with self.program(self.COMPLETE):
            self.assertEqual(self.coordinate(), REVISION)
        [(command, _)] = self.commands
        self.assertEqual(command[2], self.paths[0])

    def test_the_size_of_a_message_is_limited(self):
        for size in (65537, 2**32 - 1):
            for body in ('receive()', 'while True: os.write(1, bytes(65536))'):
                with (self.subTest(size=size, body=body),
                      self.program(f'through(0)\nos.write(1, {size.to_bytes(4, "big")!r})\n{body}')):
                    self.assert_broken(0)

    def test_nothing_may_follow_a_request_before_its_answer(self):
        # Each program writes both parts at once, so the stage must not even start.
        for extra in ('frame(REQUESTS[1])', 'frame(REQUESTS[0])', 'b"\\0"'):
            with (self.subTest(extra=extra),
                  self.program(f'through(0)\nos.write(1, frame(REQUESTS[0]) + {extra})\nreceive()\nreceive()')):
                self.assert_broken(0)

    def test_a_program_that_does_not_wait_for_a_running_stage_gets_no_answer(self):
        started, ready, answered = (self.root / name for name in ('started', 'ready', 'answered'))

        def stage():
            """Let the program misbehave only now, and finish only after it has done so."""
            self.calls.append(REQUESTS[0])
            started.touch()
            deadline = time.monotonic() + 20
            while not ready.exists():
                self.assertLess(time.monotonic(), deadline, 'The program has not misbehaved')
                time.sleep(0.01)
            return DIGEST

        for body in ('os.write(1, frame(REQUESTS[1]))', 'os.write(2, b"warning\\n")', f'os.write(2, {self.KNOWN!r})',
                     'os.close(2)', 'os.close(1)', 'os.close(1)\nos.close(2)'):
            for path in (started, ready, answered):
                path.unlink(missing_ok=True)
            script = (f'through(0)\nos.write(1, frame(REQUESTS[0]))\nwait_for({str(started)!r})\n{body}\n'
                      f'open({str(ready)!r}, "w").close()\nreceive()\nopen({str(answered)!r}, "w").close()\n'
                      'time.sleep(600)')
            with self.subTest(body=body), self.program(script):
                self.assert_broken(1, fetch=stage)
                # The defect was found at once, and not by waiting for the next request.
                self.assertFalse(answered.exists())

    def test_diagnostics_before_a_request_start_nothing(self):
        # After a pause, Builder has already read the diagnostic or its end while it waited.
        for position in (0, 3, 4):
            for early in ('os.write(2, b"warning\\n")', f'os.write(2, {self.KNOWN!r})', 'os.close(2)',
                          'os.write(2, b"warning\\n")\nos.close(2)'):
                for pause in ('', 'time.sleep(0.2)\n'):
                    with (self.subTest(position=position, early=early, pause=pause),
                          self.program(f'through({position})\n{early}\n{pause}'
                                       f'os.write(1, frame(REQUESTS[{position}]))\nreceive()')):
                        # Even a known refusal is not one if the program goes on.
                        self.assert_broken(position)

    def test_success_needs_an_exact_end(self):
        defects = ('sys.exit(3)', 'sys.exit(1)', 'os.kill(os.getpid(), signal.SIGKILL)', 'os.write(2, b"warning\\n")',
                   'os.write(1, b"\\0")', 'done()', 'while True: os.write(1, bytes(65536))',
                   'while True: os.write(2, bytes(65536))', f'refuse({CHANGED!r})')
        # Without the last claim, done() would be the correct end.
        for body in ('through(5)', *(f'through(5)\n{defect}' for defect in defects if defect != 'done()'),
                     *(f'{self.COMPLETE}{defect}' for defect in defects)):
            with self.subTest(body=body), self.program(body):
                if body == f'through(5)\nrefuse({CHANGED!r})':
                    # Without the claim of success, this is an ordinary refusal.
                    with self.assertRaisesRegex(ValueError, CHANGED):
                        self.coordinate()
                else:
                    self.assert_broken()
                # Every stage has succeeded, but the build has not.
                self.assertEqual(self.calls, REQUESTS)

    def test_a_program_that_ends_early_starts_nothing_more(self):
        for position in range(5):
            for ending in ('sys.exit(0)', 'sys.exit(3)', 'os.kill(os.getpid(), signal.SIGKILL)',
                           'os.write(1, b"\\0\\0")', 'os.write(1, frame(REQUESTS[0])[:-1])'):
                with self.subTest(position=position, ending=ending), self.program(f'through({position})\n{ending}'):
                    self.assert_broken(position)

    def test_a_failed_stage_is_the_last_one(self):
        output = self.root / 'received'
        for position, name in enumerate(ORDER):
            for error in (ValueError(CANARY), OSError(CANARY), RuntimeError(CANARY), KeyError(CANARY),
                          subprocess.TimeoutExpired('tool', 1), KeyboardInterrupt()):
                output.unlink(missing_ok=True)
                body = f'through({position})\nos.write(1, frame(REQUESTS[{position}]))\nreceive()\n'
                body += f'open({str(output)!r}, "w").close()'
                with (self.subTest(stage=name, error=type(error).__name__), self.program(body),
                      self.assertRaises(type(error)) as caught):
                    self.coordinate(**{name: mock.Mock(side_effect=error)})
                self.assertIs(caught.exception, error)
                self.assertEqual(self.calls, REQUESTS[:position])
                # The program was not told about any success.
                self.assertFalse(output.exists())

    def test_only_a_digest_is_passed_on(self):
        output = self.root / 'received'
        for result in (CANARY, '', 'A' * 64, None, 7, {'configuration_sha256': DIGEST}):
            with (self.subTest(result=result),
                  self.program(f'receive()\nos.write(1, frame(REQUESTS[0]))\nreceive()\nopen({str(output)!r}, "w").close()'),
                  self.assertRaisesRegex(ValueError, CHANGED)):
                self.coordinate(fetch=lambda: result)
            self.assertFalse(output.exists())

    def test_refusals_keep_the_kind_of_error(self):
        for message, kind in (*((message, ValueError) for message in REFUSALS), (UNAVAILABLE, OSError)):
            # The first program refuses its arguments without reading anything.
            for position, body in ((0, ''), (0, 'through(0)\n'), (3, 'through(3)\n')):
                with (self.subTest(message=message, body=body), self.program(f'{body}refuse({message!r})'),
                      self.assertRaises(kind) as caught):
                    self.coordinate()
                self.assertEqual(str(caught.exception), message)
                self.assertEqual(self.calls, REQUESTS[:position])

    def test_diagnostics_are_never_repeated(self):
        for text, status in ((CANARY, 1), (f'karyo-builder: {CANARY}\n', 1), (f'karyo-builder: {CHANGED} {CANARY}\n', 1),
                             (f'karyo-builder: {CHANGED}\n{CANARY}\n', 1), (f'karyo-builder: {CHANGED}', 1),
                             (f'karyo-builder: {CHANGED}\n', 2), (f'karyo-builder: {CHANGED}\n', 0),
                             # An older program does not know the operation.
                             ('karyo-builder: the internal recipe helper received unsupported arguments\n', 1),
                             ('karyo-builder: ' + 'x' * 5000 + '\n', 1)):
            with (self.subTest(text=text[:80], status=status),
                  self.program(f'through(1)\nos.write(2, {text.encode()!r})\nsys.exit({status})')):
                self.assert_broken(1)

    def test_a_stalled_program_is_stopped(self):
        endings = ('', 'os.close(1)\n', 'os.close(1)\nos.close(2)\n')
        with mock.patch.object(native_recipe, 'TIMEOUT', 1):
            for position, body in ((0, 'time.sleep(600)'), (0, 'through(0)\nos.write(1, b"\\0")\ntime.sleep(600)'),
                                   *((2, f'through(2)\n{ending}time.sleep(600)') for ending in endings),
                                   *((5, f'{self.COMPLETE}{ending}time.sleep(600)') for ending in endings)):
                with self.subTest(body=body), self.program(body):
                    self.assert_broken(position)

    def test_stages_have_no_time_limit(self):
        def slow():
            time.sleep(1.5)
            return DIGEST

        with self.program(self.COMPLETE), mock.patch.object(native_recipe, 'TIMEOUT', 1):
            self.assertEqual(self.coordinate(fetch=slow), REVISION)

    def test_an_interrupt_stops_the_program(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        for position in (0, 3, 5):
            with (self.subTest(position=position),
                  self.program(f'through({position})\nos.kill(os.getppid(), signal.SIGINT)\ntime.sleep(600)'),
                  self.assertRaises(KeyboardInterrupt)):
                self.coordinate()
            self.assertEqual(self.calls, REQUESTS[:position])

    def test_a_missing_program_has_no_fallback(self):
        (self.root / 'plain').write_text('not executable')
        for name in ('absent', 'plain'):
            with self.subTest(name=name), mock.patch.object(native_recipe, 'PROGRAM', str(self.root / name)):
                self.assert_broken(0)
        self.assertEqual({path.name for path in self.root.iterdir()}, {'plain'})


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class ProgramTest(FlowTest):
    """Speak to the packaged program without the Python side of the protocol."""

    FETCH = frame(b'{"stage":"fetch"}')

    def flow(self, stdout, *paths):
        return subprocess.Popen([native_recipe.PROGRAM, 'build-flow', *(paths or self.paths)], env={},
                                stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE)

    def converse(self, message, reply=None):
        """Send the first message, and optionally a reply to the first request, and then disconnect.

        Return everything that the program has sent, its status and its diagnostic.
        """
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                process = self.flow(theirs)
            with process:
                try:
                    ours.settimeout(60)
                    ours.sendall(message)
                    data = b''
                    if reply is not None:
                        while len(data) < len(self.FETCH):
                            chunk = ours.recv(len(self.FETCH) - len(data))
                            self.assertTrue(chunk, 'The program has not asked for a stage')
                            data += chunk
                        ours.sendall(reply)
                    ours.shutdown(socket.SHUT_WR)
                    while chunk := ours.recv(65536):
                        data += chunk
                    return data, process.wait(60), process.stderr.read()
                finally:
                    process.kill()

    def test_the_answer_needs_an_unnamed_socket(self):
        with (self.root / 'answer').open('wb') as file:
            for stdout in (subprocess.PIPE, file):
                process = self.flow(stdout)
                output, errors = process.communicate(timeout=60)
                self.assertEqual((process.returncode, output or b''), (1, b''))
                self.assertRegex(errors, rb'\Akaryo-builder: [ -~]+\n\Z')
        self.assertEqual({path.name for path in self.root.iterdir()}, {'answer'})
        self.assertEqual((self.root / 'answer').read_bytes(), b'')

    def test_an_invalid_beginning_creates_nothing(self):
        for message in (b'', b'\0\0', frame(b''), frame(b'{}'), frame(b'[]'), frame(b'{"configuration_sha256":"A"}'),
                        frame(compact({'configuration_sha256': 'A' * 64})),
                        frame(compact({'configuration_sha256': DIGEST, 'key': CANARY})),
                        (65537).to_bytes(4, 'big'), b'\xff\xff\xff\xff'):
            with self.subTest(message=message[:60]):
                output, status, errors = self.converse(message)
                self.assertEqual((output, status), (b'', 1))
                self.assertRegex(errors, rb'\Akaryo-builder: [ -~]+\n\Z')
                self.assertNotIn(CANARY.encode(), errors)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_a_disconnect_or_failed_stage_is_never_a_success(self):
        begin = frame(compact({'configuration_sha256': DIGEST}))
        for reply in (b'', frame(b'{"ok":false}'), frame(b'{"ok":true}'), frame(b'{}')):
            with self.subTest(reply=reply):
                self.paths[0] = Path(tempfile.mkdtemp(dir=self.root)) / 'job'
                output, status, errors = self.converse(begin, reply)
                self.assertEqual((output, status), (self.FETCH, 1))
                self.assertRegex(errors, rb'\Akaryo-builder: [ -~]+\n\Z')
                # The private workspace is retained without any later stage.
                self.assertEqual(self.paths[0].stat().st_mode & 0o7777, 0o700)
                self.assertEqual(list(self.paths[0].iterdir()), [])

    def test_shown_refusals_are_those_of_the_program(self):
        folder = ROOT / 'rust/recipe-model/src/bin'
        source = '\n'.join(path.read_text(encoding='utf-8') for path in folder.rglob('*.rs'))
        # A Rust string can continue on the next line after a backslash.
        source = re.sub(r'\\\n\s*', '', source)
        for message in REFUSALS:
            with self.subTest(message=message):
                self.assertIn(message, source)


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the build input operations of the packaged program with the earlier Python code.

Run these tests with an installed Builder, or build the program in place first:
python3 setup.py build_ext --inplace

All files are synthetic. BridgeTest replaces the program with scripts that fail.
"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from karyo_builder import distribution_inputs, native_inputs, native_recipe
from karyo_builder.apt_sources import sha256
from karyo_builder.distribution_inputs import (capture_local, encoded, file_inventory_without_source, sha256_bytes,
                                               verify_inputs, write)
from karyo_builder.native_inputs import capture_files, copy_inputs, inventory, read_manifest
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE
from karyo_builder.repository import file_inventory
from karyo_builder.vendor_recipe import capture_file

CANARY = 'synthetic-canary'
PROGRAM_SOURCE = Path(__file__).resolve().parents[1] / 'rust/recipe-model/src/bin/karyo-recipe.rs'


def reference_capture(directory, target, skipped):
    """Copy the local packages like Builder did while Python opened them."""
    records = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith('.') or path.name in skipped:
            continue
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+~_%\-]*', path.name):
            raise ValueError('Local package input requires a canonical basename')
        digest = sha256(path) if path.is_file() and not path.is_symlink() else ''
        records.append(capture_file(path, target / path.name, digest, limit=8 * 1024**3))
    return records


def reference_inventory(root):
    rows = []
    for path in sorted(root.iterdir()):
        if path.name in ('source.git', 'capture.json'):
            continue
        if path.is_symlink():
            raise ValueError('Captured distribution files must not be links')
        if path.is_dir():
            rows.extend(dict(item, file=path.name + '/' + item['file']) for item in file_inventory(path))
        else:
            rows.append({'file': path.name, 'sha256': sha256(path), 'bytes': path.stat().st_size})
    return sorted(rows, key=lambda row: row['file'])


def reference_copy(source, target, records):
    target.mkdir()
    rows, copied = [], {}
    for item in records:
        path = source / item['file']
        destination = target / path.name
        if path.suffix != '.deb' and copied.get(path.name) == item['sha256']:
            continue
        copied[path.name] = item['sha256']
        if destination.exists():
            raise ValueError('Repository inputs require distinct basenames')
        shutil.copyfile(path, destination)
        if sha256(destination) != item['sha256']:
            raise ValueError('Package input changed during preparation')
        rows.append({'path': destination.relative_to(target.parent).as_posix(), 'sha256': item['sha256']})
    return rows


def outcome(operation, *arguments):
    """Return the JSON text of a result, which has an order of fields, or the kind of error."""
    try:
        return json.dumps(operation(*arguments))
    except ValueError as error:
        return ValueError, str(error)
    except OSError:
        return OSError


def contents(folder):
    return {path.name: (path.read_bytes(), path.stat().st_mode & 0o777) for path in folder.iterdir()}


class InputsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.source = self.root / 'inputs'
        self.source.mkdir()


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class NativeInputsTest(InputsTest):
    def compare_capture(self, name, directory, *skipped):
        """Require the same outcome and the same copies."""
        results = []
        for kind, operation in (('native', capture_files), ('reference', reference_capture)):
            target = self.root / f'{name}-{kind}'
            target.mkdir()
            result = outcome(operation, directory, target, skipped)
            results.append((result, contents(target)))
        self.assertEqual(*results)
        return results[0][0]

    def test_captured_files_have_the_same_records_and_permissions(self):
        for name in ('example_1%3a2.0~rc1-1_all.deb', 'Example.dsc', 'example+1.tar.xz', '.hidden', '9'):
            write(self.source / name, name.encode() * 100000)
        write(self.source / 'snapshot/manifest.json', b'{}')
        for umask in (0o077, 0o022):
            previous = os.umask(umask)
            try:
                result = self.compare_capture(f'umask-{umask}', self.source, 'snapshot', 'absent')
            finally:
                os.umask(previous)
            self.assertEqual([row['file'] for row in json.loads(result)],
                             ['9', 'Example.dsc', 'example+1.tar.xz', 'example_1%3a2.0~rc1-1_all.deb'])

    def test_refused_captures_have_the_same_message(self):
        write(self.root / 'outside', b'data')
        path = self.source / 'input'
        damages = {'link': lambda: path.symlink_to('../outside'), 'dangling': lambda: path.symlink_to('absent'),
                   'hardlink': lambda: path.hardlink_to(self.root / 'outside'), 'empty': path.touch,
                   'fifo': lambda: os.mkfifo(path), 'folder': path.mkdir}
        for name, damage in damages.items():
            with self.subTest(damage=name):
                damage()
                kind, message = self.compare_capture(name, self.source)
                self.assertIs(kind, ValueError)
                self.assertNotIn(str(self.root), message)
                path.rmdir() if name == 'folder' else path.unlink()
        for number, name in enumerate(('a b', '_a', 'a\n', 'ä', 'a\udcff', '--help')):
            with self.subTest(name=name):
                write(self.source / name, b'data')
                kind, message = self.compare_capture(f'name-{number}', self.source)
                self.assertRegex(message, 'canonical basename')
                (self.source / name).unlink()

    def test_linked_parents_are_refused_only_for_files(self):
        (self.root / 'link').symlink_to(self.root)
        linked = self.root / 'link/inputs'
        self.assertEqual(self.compare_capture('empty', linked), '[]')
        write(self.source / 'input', b'data')
        kind, message = self.compare_capture('file', linked)
        self.assertRegex(message, 'must not traverse symlinks')

    def test_a_file_that_is_written_during_its_capture_is_refused(self):
        """No outcome may mix two versions of a file, whoever wins the race."""
        path, versions = self.source / 'input', [bytes([value]) * (8 << 20) for value in b'ab']
        path.write_bytes(versions[0])
        finished = threading.Event()

        def rewrite():
            with path.open('r+b') as stream:
                while not finished.is_set():
                    for version in versions:
                        stream.seek(0)
                        stream.write(version)

        writer = threading.Thread(target=rewrite)
        writer.start()
        try:
            for number in range(10):
                target = self.root / f'target-{number}'
                target.mkdir()
                try:
                    row, = capture_files(self.source, target, ())
                except ValueError as error:
                    self.assertRegex(str(error), 'Vendor input (changed during capture|SHA256 mismatch)')
                    self.assertEqual(list(target.iterdir()), [])
                else:
                    self.assertEqual(row['sha256'], sha256(target / 'input'))
                    self.assertTrue((target / 'input').read_bytes() in versions)
        finally:
            finished.set()
            writer.join()

    def test_inventories_are_equal(self):
        for name in ('a/z', 'a/b/c', 'a.b', 'a-', 'ä', '\U0001F4DD', '\uff5e', 'a/capture.json', 'A/x y\n',
                     'capture.json', 'source.git/HEAD'):
            write(self.source / name, name.encode())
        write(self.source / 'large', b'0123456789abcdef' * 100000)
        write(self.source / 'empty', b'')
        (self.source / 'empty-folder').mkdir()
        os.mkfifo(self.source / 'a/fifo')
        rows = file_inventory_without_source(self.source)
        self.assertEqual(json.dumps(rows), json.dumps(reference_inventory(self.source)))
        self.assertEqual(len(rows), 11)
        for name in ('a/link', 'link'):
            for target in ('absent', 'a.b', '.'):
                with self.subTest(name=name, target=target):
                    (self.source / name).symlink_to(target)
                    expected = outcome(reference_inventory, self.source)
                    self.assertIs(expected[0], ValueError)
                    self.assertEqual(outcome(inventory, self.source), expected)
                    (self.source / name).unlink()

    def test_special_files_do_not_block_an_inventory(self):
        os.mkfifo(self.source / 'fifo')
        with self.assertRaisesRegex(ValueError, 'regular files and directories'):
            inventory(self.source)
        self.assertIs(outcome(inventory, self.root / 'absent'), OSError)

    def test_large_inventories_are_complete(self):
        for number in range(3000):
            write(self.source / f'folder-{number % 7}' / f'{number:0200}', b'')
        self.assertEqual(inventory(self.source), reference_inventory(self.source))

    def compare_copy(self, name, records):
        results = []
        for kind, operation in (('native', copy_inputs), ('reference', reference_copy)):
            target = self.root / f'{name}-{kind}' / 'packages'
            target.parent.mkdir()
            result = outcome(operation, self.source, target, records)
            results.append((result, contents(target) if type(result) is str else None))
        self.assertEqual(*results)
        return results[0][0]

    def add(self, name, data):
        write(self.source / name, data)
        return {'file': name, 'sha256': sha256_bytes(data), 'bytes': len(data)}

    def test_copies_are_equal(self):
        records = [self.add(name, data) for name, data in (
            ('b/example.dsc', b'source'), ('a/example.dsc', b'source'), ('local/example_1_all.deb', b'binary'),
            ('b/ä.tar.xz', b'large' * 500000), ('.deb', b'hidden'), ('b/.deb', b'hidden'))]
        rows = json.loads(self.compare_copy('complete', records))
        self.assertEqual([row['path'] for row in rows], ['packages/example.dsc', 'packages/example_1_all.deb',
                                                         'packages/ä.tar.xz', 'packages/.deb'])
        self.assertEqual(self.compare_copy('empty', []), '[]')

    def test_refused_copies_have_the_same_message(self):
        first, second = self.add('a/x.deb', b'same'), self.add('b/x.deb', b'same')
        source, other = self.add('a/x.dsc', b'one'), self.add('b/x.dsc', b'two')
        for name, records, message in (
                ('binary', [first, second], 'distinct basenames'), ('twice', [first, first], 'distinct basenames'),
                ('source', [source, other], 'distinct basenames'),
                ('changed', [first, dict(source, sha256='0' * 64)], 'changed during preparation')):
            with self.subTest(records=name):
                kind, text = self.compare_copy(name, records)
                self.assertRegex(text, message)
        self.assertIs(self.compare_copy('missing', [dict(first, file='a/absent')]), OSError)

    def test_copies_stay_inside_the_capture(self):
        """The earlier code followed these paths, so there is nothing to compare."""
        write(self.root / 'outside', b'data')
        (self.source / 'link').symlink_to('../outside')
        (self.source / 'folder').symlink_to('..')
        digest = sha256_bytes(b'data')
        for name in ('../outside', str(self.root / 'outside'), 'link/../../outside', 'a\udcff'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as caught:
                    copy_inputs(self.source, self.root / 'copied', [{'file': name, 'sha256': digest}])
                self.assertNotIn('outside', str(caught.exception))
                self.assertFalse((self.root / 'copied').exists())
        for number, name in enumerate(('link', 'folder/outside')):
            target = self.root / f'copied-{number}'
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'changed during preparation'):
                copy_inputs(self.source, target, [{'file': name, 'sha256': digest}])
            self.assertEqual(list(target.iterdir()), [])

    def test_an_existing_target_is_kept(self):
        record = self.add('example.dsc', b'source')
        target = self.root / 'packages'
        write(target / 'kept', b'kept')
        self.assertIs(outcome(copy_inputs, self.source, target, [record]), OSError)
        self.assertEqual([path.name for path in target.iterdir()], ['kept'])

    def test_a_manifest_needs_its_checksum(self):
        path, data = self.source / 'capture.json', encoded({'schema': 1, 'text': 'ä'})
        self.assertIs(outcome(read_manifest, self.source, sha256_bytes(data)), OSError)
        write(path, data)
        self.assertEqual(read_manifest(self.source, sha256_bytes(data)), data)
        path.write_bytes(data + b' ')
        with self.assertRaisesRegex(ValueError, 'differs from the selected digest'):
            read_manifest(self.source, sha256_bytes(data))


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class CallersTest(InputsTest):
    """Check the two stages around the native operations with synthetic Git and package answers."""

    def test_local_records_keep_their_order_of_fields(self):
        packages = self.root / 'packages'
        for name in ('b.dsc', 'a_1_all.deb'):
            write(packages / name, name.encode())
        value = {'packages': {'directory': 'packages', 'snapshots': []}}
        identity = {'package': 'a', 'version': '1', 'architecture': 'all'}
        with mock.patch.object(distribution_inputs, 'package_identity', return_value=identity) as inspected:
            records = capture_local(self.root / 'distribution.yaml', value, self.source)
        inspected.assert_called_once_with(self.source / 'local-packages/a_1_all.deb')
        self.assertEqual(json.dumps(records), json.dumps([
            {'file': 'local-packages/' + name, 'sha256': sha256_bytes(name.encode()), 'bytes': len(name), **fields}
            for name, fields in (('a_1_all.deb', identity), ('b.dsc', {}))]))

    def verify(self, expected):
        """Verify the capture with a synthetic recipe and the answer of Git."""
        with (mock.patch.object(distribution_inputs, 'load_distribution', return_value=({}, b'recipe')) as recipe,
              mock.patch.object(distribution_inputs, 'run', return_value=b'b' * 40 + b'\n')):
            try:
                return verify_inputs(self.root / 'distribution.yaml', self.source, expected)
            finally:
                self.loaded = recipe.called

    def save(self, archive):
        record = {'schema': 1, 'kind': 'distribution-inputs', 'status': 'captured',
                  'configuration_sha256': sha256_bytes(b'recipe'),
                  'source': {'revision': 'b' * 40, 'archive_sha256': archive},
                  'files': file_inventory_without_source(self.source)}
        (self.source / 'capture.json').write_bytes(encoded(record))
        return record, sha256(self.source / 'capture.json')

    def test_verification_accepts_only_the_captured_files(self):
        self.source.chmod(0o700)
        write(self.source / 'source.tar', b'archive')
        write(self.source / 'local-packages/a.deb', b'binary')
        record, digest = self.save(sha256_bytes(b'archive'))
        self.assertEqual(self.verify(digest), ({}, record))
        for expected in (None, '', digest.upper(), '0' * 64):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, 'differs from the selected digest'):
                self.verify(expected)
            self.assertFalse(self.loaded)
        added = self.source / 'added'
        write(added, b'')
        with self.assertRaisesRegex(ValueError, 'changed after capture'):
            self.verify(digest)
        added.unlink()
        _, digest = self.save(sha256_bytes(b'other archive'))
        with self.assertRaisesRegex(ValueError, 'source export changed'):
            self.verify(digest)

    def test_the_checked_manifest_is_the_one_that_is_parsed(self):
        self.source.chmod(0o700)
        write(self.source / 'source.tar', b'archive')
        record, digest = self.save(sha256_bytes(b'archive'))

        def replace(_):
            # The file changes right after its checksum was compared.
            (self.source / 'capture.json').write_bytes(b'{}')
            return {}, b'recipe'

        with (mock.patch.object(distribution_inputs, 'load_distribution', side_effect=replace),
              mock.patch.object(distribution_inputs, 'run', return_value=b'b' * 40)):
            self.assertEqual(verify_inputs(self.root / 'distribution.yaml', self.source, digest), ({}, record))


@unittest.skipIf(os.name == 'nt', 'executable scripts')
class BridgeTest(InputsTest):
    """Every defect of the program must end with the same error, without a fallback."""

    ROW = {'file': 'a', 'sha256': '0' * 64, 'bytes': 1}
    # Several times what the buffers of a socket pair hold.
    LARGE = ['name' * 1000] * 1000
    READ = 'data = b""\nwhile chunk := os.read(1, 65536): data += chunk\n'

    def program(self, body):
        """Replace the program with a Python script."""
        path = self.root / 'program'
        path.write_text(f'#!{sys.executable} -IS\nimport json, os, signal, sys, time\n{body}\n')
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    @staticmethod
    def answer(value):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        return f'os.write(1, {len(data).to_bytes(4, "big") + data!r})\n'

    def assert_broken(self, skipped=None):
        """Run the inventory, which has no request, or a capture that skips some names."""
        with self.assertRaises(RuntimeError) as caught:
            inventory(self.source) if skipped is None else capture_files(self.source, self.source, skipped)
        self.assertEqual(str(caught.exception), BROKEN)

    def test_paths_are_arguments_and_names_are_not(self):
        body = ('size = int.from_bytes(os.read(1, 4), "big"); request = json.loads(os.read(1, size))\n'
                'rest = os.read(1, 1)\n'
                'row = dict(file=json.dumps([sys.argv[1:], request, len(rest), dict(os.environ)]), sha256="0" * 64, bytes=0)\n'
                'data = json.dumps([row]).encode(); os.write(1, len(data).to_bytes(4, "big") + data)')
        with self.program(body):
            row, = capture_files('-source/', Path('target'), {CANARY: None})
        arguments, request, rest, environment = json.loads(row['file'])
        self.assertEqual((arguments, request, rest), (['inputs', 'capture', '-source', 'target'], [CANARY], 0))
        self.assertNotIn(CANARY, json.dumps(environment))

    def test_malformed_answers_are_refused(self):
        with self.program(self.answer([self.ROW])):
            self.assertEqual(inventory(self.source), [self.ROW])
        for value in (b'', b'{', b'\xff', {}, None, [1], [{}], [dict(self.ROW, extra=1)], [dict(self.ROW, file=1)],
                      [dict(self.ROW, sha256='0')], [dict(self.ROW, bytes=True)], [dict(self.ROW, bytes=-1)],
                      b'[' * 100000):
            with self.subTest(value=str(value)[:60]), self.program(self.answer(value)):
                self.assert_broken()
        for output in (b'', b'\0\0\0', b'\0\0\0\3[]', b'\0\0\0\1[]', b'\xff\xff\xff\xff[]'):
            with self.subTest(output=output), self.program(f'os.write(1, {output!r})'):
                self.assert_broken()

    def test_failures_after_a_complete_answer_are_refused(self):
        for body in ('sys.exit(3)', 'sys.exit(1)', 'os.kill(os.getpid(), signal.SIGKILL)',
                     f'os.write(2, b"{CANARY}\\n")', f'os.write(2, b"{CANARY}\\n"); sys.exit(1)',
                     f'os.write(2, b"karyo-builder: first\\n{CANARY}\\n"); sys.exit(1)',
                     'while True: os.write(2, bytes(65536))'):
            with self.subTest(body=body), self.program(self.answer([]) + body):
                self.assert_broken()

    def test_refusals_keep_the_kind_of_error(self):
        for message, kind in (('Vendor input SHA256 mismatch', ValueError), (UNAVAILABLE, OSError)):
            body = f'os.write(2, b"karyo-builder: {message}\\n"); sys.exit(1)'
            # The second request is larger than the socket, and nothing ever reads it.
            for skipped in ((), self.LARGE):
                with (self.subTest(message=message, names=len(skipped)), self.program(body),
                      self.assertRaises(kind) as caught):
                    capture_files(self.source, self.source, skipped)
                self.assertEqual(str(caught.exception), message)

    def test_unknown_diagnostics_are_not_repeated(self):
        known = 'Vendor input SHA256 mismatch'
        for text, status in ((f'karyo-builder: {CANARY}\n', 1), (f'karyo-builder: {known} {CANARY}\n', 1),
                             (f'karyo-builder: {known}\n{CANARY}\n', 1), (f'{CANARY}\nkaryo-builder: {known}\n', 1),
                             (f'karyo-builder: {known}', 1), (f'{known}\n', 1), (f'karyo-builder: {known}\n', 2),
                             (f'karyo-builder: {known}\n', 0)):
            with self.subTest(text=text, status=status):
                with self.program(f'os.write(2, {text.encode()!r}); sys.exit({status})'):
                    self.assert_broken()

    @unittest.skipUnless(PROGRAM_SOURCE.is_file(), 'needs the source of the program')
    def test_all_diagnostics_of_the_program_are_known(self):
        module = (PROGRAM_SOURCE.with_suffix('') / 'inputs.rs').read_text()
        texts = set(re.findall(r'^const [A-Z_]+: &str =\s+"([^"]+)";', module, re.M))
        # The module shares this one with the other operations.
        texts.update(re.findall(r'^const ARGUMENTS: &str =\s+"([^"]+)";', PROGRAM_SOURCE.read_text(), re.M))
        self.assertEqual(native_inputs.REFUSALS, texts)

    def test_a_large_request_arrives_complete_and_may_take_long(self):
        body = f'{self.READ}time.sleep(5)\nrow = dict(file="a", sha256="0" * 64, bytes=len(data))\n'
        body += 'data = json.dumps([row]).encode(); os.write(1, len(data).to_bytes(4, "big") + data)'
        # The limit is only for the request, not for the work that follows it.
        with mock.patch.object(native_inputs, 'TIMEOUT', 3), self.program(body):
            row, = capture_files(self.source, self.source, self.LARGE)
        self.assertEqual(row['bytes'], 4 + len(json.dumps(self.LARGE)))

    def test_output_before_the_whole_request_is_refused(self):
        # The second program would block forever if nothing read its diagnostics.
        for body in (self.answer([]) + self.READ, 'os.write(2, bytes(1 << 20))\n' + self.READ + self.answer([])):
            with self.subTest(body=body[:40]), self.program(body):
                self.assert_broken(self.LARGE)

    def test_a_program_that_does_not_read_or_end_is_stopped(self):
        for body, skipped in (('time.sleep(600)', self.LARGE),
                              ('os.read(1, 1000)\ntime.sleep(600)', self.LARGE),
                              (self.answer([]) + 'os.close(1); time.sleep(600)', None),
                              (self.answer([]) + 'os.close(1); os.close(2); time.sleep(600)', None)):
            with (self.subTest(body=body), self.program(body), mock.patch.object(native_inputs, 'TIMEOUT', 1)):
                self.assert_broken(skipped)

    def test_endless_answers_are_stopped(self):
        body = 'while True: os.write(1, bytes(65536))'
        with mock.patch.object(native_inputs, 'MAX_MESSAGE', 1 << 20), self.program(body):
            self.assert_broken()

    def test_a_missing_program_has_no_fallback(self):
        for program in (self.root / 'absent', self.source):
            with self.subTest(program=program.name), mock.patch.object(native_recipe, 'PROGRAM', str(program)):
                self.assert_broken()

    def test_an_interrupt_stops_the_program(self):
        started = self.root / 'started'
        body = f'open({str(started)!r} + ".new", "w").write(str(os.getpid()))\n'
        body += f'os.rename({str(started)!r} + ".new", {str(started)!r})\ntime.sleep(600)'

        def interrupt():
            deadline = time.monotonic() + 60
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGINT)

        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        with self.program(body), self.assertRaises(KeyboardInterrupt):
            threading.Thread(target=interrupt).start()
            inventory(self.source)
        # The process was also waited for, so its number is free again.
        with self.assertRaises(ProcessLookupError):
            os.kill(int(started.read_text()), 0)


if __name__ == '__main__':
    unittest.main()

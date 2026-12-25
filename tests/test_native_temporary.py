# SPDX-License-Identifier: GPL-3.0-or-later
"""Create temporary directories with the packaged program and with defective replacements.

Run these tests with an installed Builder, or build the program in place first:
python3 setup.py build_ext --inplace
"""
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from karyo_builder import distribution_inputs, native_recipe, native_temporary
from karyo_builder.distribution_inputs import encoded, fetch_distribution
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE
from karyo_builder.native_temporary import Temporary, _Exchange, directory
from test_distribution_recipe import configuration

PREFIXES = ('.karyo-seeds-', '.karyo-prepare-', '.configuration-git-', 'karyo-apt-', 'karyo-repository-')
PREFIX = 'karyo-apt-'
# What a replacement of the program announces, and the steps of a correct conversation.
NAME = PREFIX + 'a' * 32
STEPS = (f'say("NAME", {NAME!r}, *identity(parent))', 'wait()', 'os.mkdir(path, 0o700)',
         'say("CREATED", *identity(path))', 'wait()')
BEGINNINGS = tuple('\n'.join(STEPS[:count]) + '\n' for count in range(len(STEPS) + 1))
# What a program leaves that ends after these steps without cleaning up. Only between the
# creation and its confirmation, nothing proves whose directory it is.
CRASHES = tuple((beginning, (NAME,) if count == 3 else ()) for count, beginning in enumerate(BEGINNINGS))


@unittest.skipUnless(sys.platform == 'linux', 'native recipe program')
class TemporaryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.parent = self.root / 'parent'
        self.parent.mkdir()
        self.processes = []
        start = subprocess.Popen

        def record(*arguments, **options):
            self.processes.append(start(*arguments, **options))
            return self.processes[-1]

        patcher = mock.patch.object(subprocess, 'Popen', record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def names(self):
        return sorted(path.name for path in self.parent.iterdir())

    def assert_ended(self):
        for process in self.processes:
            self.assertIsNotNone(process.returncode)
            self.assertTrue(process.stderr.closed)


class DirectoryTest(TemporaryTest):
    def test_directories_are_private_distinct_and_removed(self):
        found = set()
        for umask in (0, 0o077):
            self.addCleanup(os.umask, os.umask(umask))
            for prefix in PREFIXES:
                with self.subTest(prefix=prefix, umask=umask), directory(prefix, self.parent) as path:
                    self.assertEqual(path.parent, self.parent)
                    self.assertRegex(path.name, r'\A' + prefix.replace('.', r'\.') + r'[0-9a-f]{32}\Z')
                    self.assertEqual(stat.S_IMODE(path.lstat().st_mode) & 0o777, 0o700)
                    self.assertEqual(list(path.iterdir()), [])
                    (path / 'nested').mkdir()
                    (path / 'nested/file').write_text('content')
                    found.add(path.name)
                self.assertEqual(self.names(), [])
        self.assertEqual(len(found), 2 * len(PREFIXES))
        self.assert_ended()

    def test_the_default_parent_is_the_one_of_python(self):
        with mock.patch('tempfile.tempdir', str(self.parent)), directory('karyo-repository-') as path:
            self.assertEqual(path.parent, self.parent)

    def test_a_failed_or_interrupted_block_leaves_nothing(self):
        for error in (ValueError('synthetic'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)) as caught:
                with directory(PREFIX, self.parent) as path:
                    (path / 'file').write_text('content')
                    raise error
            self.assertIs(caught.exception, error)
            self.assertEqual(self.names(), [])

    def test_only_the_original_directory_is_removed(self):
        moved = self.root / 'moved'
        for name, replace in (('directory', lambda path: (path / 'keep').mkdir(parents=True)),
                              ('link', lambda path: path.symlink_to(moved)), ('file', Path.touch)):
            with self.subTest(replacement=name):
                with directory(PREFIX, self.parent) as path:
                    (path / 'file').write_text('content')
                    path.rename(moved)
                    replace(path)
                    before = path.lstat()
                self.assertTrue(os.path.samestat(path.lstat(), before))
                self.assertEqual([item.name for item in moved.iterdir()], ['file'])
                shutil.rmtree(moved)
                shutil.rmtree(path) if name == 'directory' else path.unlink()

    def test_a_renamed_directory_belongs_to_the_caller(self):
        temporary = Temporary(self.parent, PREFIX)
        self.addCleanup(temporary.close)
        self.assertFalse(temporary.intact())
        path = temporary.create()
        self.assertTrue(temporary.intact())
        path.rename(self.parent / 'final')
        self.assertFalse(temporary.intact())
        self.assertTrue(temporary.at(self.parent / 'final'))
        temporary.remove()
        self.assertEqual(self.names(), ['final'])
        # Without its descriptors, the object must not touch any path.
        temporary.close()
        temporary.remove()
        temporary.close()
        self.assertEqual(self.names(), ['final'])

    def test_the_parent_is_opened_only_once_for_the_cleanup(self):
        moved = self.root / 'moved'
        with directory(PREFIX, self.parent) as path:
            self.parent.rename(moved)
            path.mkdir(parents=True)
        self.assertEqual(self.names(), [path.name])
        self.assertEqual(list(moved.iterdir()), [])

    def test_refused_requests_create_nothing(self):
        for prefix in ('', 'karyo-apt', 'other-', '../karyo-apt-', 'karyo-apt-/'):
            with self.subTest(prefix=prefix), self.assertRaises(RuntimeError) as caught:
                Temporary(self.parent, prefix).create()
            self.assertEqual(str(caught.exception), BROKEN)
        with self.assertRaises(FileNotFoundError):
            Temporary(self.root / 'absent', PREFIX).create()
        # Not even root can create a directory there.
        with self.assertRaises(OSError) as caught:
            Temporary('/proc', PREFIX).create()
        self.assertEqual(str(caught.exception), UNAVAILABLE)
        # Such a directory would not be usable by its owner.
        self.addCleanup(os.umask, os.umask(0o277))
        with self.assertRaises(OSError) as caught:
            Temporary(self.parent, PREFIX).create()
        self.assertEqual(str(caught.exception), UNAVAILABLE)
        self.assertEqual(self.names(), [])
        self.assert_ended()

    def test_a_competitor_is_preserved_even_if_it_is_empty(self):
        """Someone else takes the announced name before the program may create it."""
        send = _Exchange.send
        for name, create in (('empty', lambda path: path.mkdir(mode=0o700)),
                             ('full', lambda path: (path / 'keep').mkdir(parents=True)), ('file', Path.touch),
                             ('link', lambda path: path.symlink_to(self.root))):
            temporary, before = Temporary(self.parent, PREFIX), []

            def compete(exchange, message):
                if message == b'CREATE\n':
                    create(temporary.path)
                    before.append(temporary.path.lstat())
                send(exchange, message)

            with (self.subTest(name=name), mock.patch.object(_Exchange, 'send', compete),
                  self.assertRaises(OSError) as caught):
                temporary.create()
            self.assertEqual(str(caught.exception), UNAVAILABLE)
            temporary.remove()
            [found] = before
            self.assertTrue(os.path.samestat(temporary.path.lstat(), found))
            self.assertEqual(self.names(), [temporary.path.name])
            shutil.rmtree(temporary.path) if name in ('empty', 'full') else temporary.path.unlink()
        self.assert_ended()

    def test_the_program_cleans_up_if_builder_gives_up_before_the_confirmation(self):
        receive = _Exchange.receive
        for error in (KeyboardInterrupt(), OSError('synthetic')):
            def give_up(exchange, pattern):
                if pattern.startswith(b'CREATED'):
                    raise error
                return receive(exchange, pattern)

            with (self.subTest(error=type(error).__name__), mock.patch.object(_Exchange, 'receive', give_up),
                  self.assertRaises((KeyboardInterrupt, RuntimeError))):
                Temporary(self.parent, PREFIX).create()
            self.assertEqual(self.names(), [])
            # It has ended on its own and was not killed.
            self.assertEqual(self.processes[-1].returncode, 1)
        self.assert_ended()

    def test_a_missing_program_has_no_fallback(self):
        (self.root / 'plain').write_text('not executable')
        for name in ('absent', 'plain'):
            with (self.subTest(name=name), mock.patch.object(native_recipe, 'PROGRAM', str(self.root / name)),
                  self.assertRaisesRegex(RuntimeError, BROKEN)):
                with directory(PREFIX, self.parent):
                    self.fail('The block must not run')
            self.assertEqual(self.names(), [])

    def test_other_systems_do_not_need_the_program(self):
        with (mock.patch.object(sys, 'platform', 'freebsd14'),
              mock.patch.object(native_recipe, 'PROGRAM', str(self.root / 'absent'))):
            with directory(PREFIX, self.parent) as path:
                self.assertEqual((path.parent, stat.S_IMODE(path.stat().st_mode)), (self.parent, 0o700))
        self.assertEqual((self.names(), self.processes), ([], []))


class DefectTest(TemporaryTest):
    """No defect of the program may leave data, a process or an open descriptor.

    Unlike the real program, these replacements do not clean up unless they call leave().
    """

    HEADER = f'''#!{sys.executable} -IS
import os, signal, sys, time
_, parent, prefix = sys.argv[1:]
path = os.path.join(parent, {NAME!r})
message = b''

def say(*fields):
    os.write(1, ' '.join(map(str, fields)).encode() + b'\\n')

def identity(path):
    status = os.stat(path)
    return status.st_dev, status.st_ino

def wait():
    global message
    message = os.read(1, 100)
    if not message:
        sys.exit(1)

def leave():
    # Like the real program, wait for the end of the stream and then clean up.
    last = message
    while received := os.read(1, 100):
        last = received
    if last != b'KEEP\\n' and os.path.isdir(path):
        os.rmdir(path)

'''

    def program(self, body):
        path = self.root / 'program'
        path.write_text(self.HEADER + body)
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    def assert_broken(self, body, *left):
        descriptors = len(os.listdir('/proc/self/fd'))
        temporary = Temporary(self.parent, PREFIX)
        with self.program(body), self.assertRaises(RuntimeError) as caught:
            temporary.create()
        temporary.close()
        self.assertEqual(str(caught.exception), BROKEN)
        self.assertFalse(temporary.intact())
        self.assertEqual(self.names(), list(left))
        self.assertEqual(len(os.listdir('/proc/self/fd')), descriptors)
        self.assert_ended()

    def assert_crashed(self, body, left):
        """Expect only these directories, which must be empty and private."""
        self.assert_broken(body, *left)
        for name in left:
            self.assertEqual(stat.S_IMODE((self.parent / name).lstat().st_mode) & 0o777, 0o700)
            # This fails if there is any content.
            (self.parent / name).rmdir()

    def test_the_replacement_itself_is_correct(self):
        with self.program(BEGINNINGS[-1]), directory(PREFIX, self.parent) as path:
            self.assertEqual(path, self.parent / NAME)
        self.assertEqual(self.names(), [])
        [process] = self.processes
        self.assertEqual(process.args, [str(self.root / 'program'), 'temporary', self.parent, PREFIX])

    def test_an_early_end_leaves_at_most_an_unconfirmed_empty_directory(self):
        for beginning, left in CRASHES:
            for ending in ('sys.exit(3)', 'sys.exit(1)', 'os.kill(os.getpid(), signal.SIGKILL)',
                           'os.write(2, b"synthetic-canary\\n")', 'say("more")',
                           'while True: os.write(1, bytes(65536))', 'while True: os.write(2, bytes(65536))'):
                with self.subTest(beginning=beginning, ending=ending):
                    self.assert_crashed(beginning + ending, left)

    def test_a_stalled_program_is_stopped(self):
        with mock.patch.object(native_recipe, 'TIMEOUT', 1), mock.patch.object(native_temporary, 'GRACE', 0.1):
            for beginning, left in CRASHES:
                with self.subTest(beginning=beginning):
                    self.assert_crashed(beginning + 'time.sleep(600)', left)
            self.assert_broken(BEGINNINGS[-1] + 'os.close(1)\nos.close(2)\ntime.sleep(600)')

    def interrupted(self, body):
        """Interrupt Builder and return the names that are left."""
        with (self.program(body.replace('INTERRUPT', 'os.kill(os.getppid(), signal.SIGINT)')),
              self.assertRaises(KeyboardInterrupt)):
            with directory(PREFIX, self.parent):
                self.fail('The block must not run')
        self.assert_ended()
        return self.names()

    def test_an_interrupt_leaves_nothing(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        for beginning in BEGINNINGS:
            with self.subTest(beginning=beginning):
                self.assertEqual(self.interrupted(beginning + 'INTERRUPT\nleave()'), [])
        # A program that has to be killed cannot remove an unconfirmed directory.
        with mock.patch.object(native_temporary, 'GRACE', 0.1):
            self.assertEqual(self.interrupted(BEGINNINGS[3] + 'INTERRUPT\ntime.sleep(600)'), [NAME])
        self.assertEqual(list((self.parent / NAME).iterdir()), [])

    def test_only_an_exact_announcement_is_accepted(self):
        marker = self.root / 'received'
        for name in ('karyo-repository-' + 'a' * 32, PREFIX, PREFIX + 'a' * 31, PREFIX + 'a' * 33, PREFIX + 'A' * 32,
                     '../' + NAME, './' + NAME, '..', ''):
            with self.subTest(name=name):
                self.assert_broken(f'say("NAME", {name!r}, *identity(parent))\nwait()\n'
                                   f'open({str(marker)!r}, "w").close()')
        for body in ('say("NAME", os.path.basename(path), 1, 1)', 'say("NAME", os.path.basename(path))',
                     'say("NAME", os.path.basename(path), *identity(parent), 1)',
                     'say("name", os.path.basename(path), *identity(parent))'):
            with self.subTest(body=body):
                self.assert_broken(f'{body}\nwait()\nopen({str(marker)!r}, "w").close()')
        # The program never got the permission to create anything.
        self.assertFalse(marker.exists())

    def test_only_the_new_private_directory_is_accepted(self):
        for body in ('say("CREATED", 1, 1)', 'say("CREATED", *identity(parent))', 'say("CREATED")'):
            with self.subTest(body=body):
                # A wrong identity proves nothing, so the directory stays.
                self.assert_crashed(f'{BEGINNINGS[3]}{body}\nwait()', [NAME])
        self.assert_broken(BEGINNINGS[3] + 'os.rmdir(path)\nsay("CREATED", *identity(parent))\nwait()')
        self.assert_broken(BEGINNINGS[3] + 'os.chmod(path, 0o755)\nsay("CREATED", *identity(path))\nwait()', NAME)

    def test_existing_data_is_neither_accepted_nor_removed(self):
        existing = self.parent / NAME
        existing.mkdir()
        self.assert_broken(BEGINNINGS[1] + 'wait()', NAME)
        existing.rmdir()
        # These appear only after the name was found vacant.
        (self.root / 'outside').mkdir()
        for body in ('os.mkdir(path, 0o700)\nos.mkdir(os.path.join(path, "keep"))', 'open(path, "w").close()',
                     f'os.symlink({str(self.root / "outside")!r}, path)'):
            with self.subTest(body=body):
                self.assert_broken(f'{BEGINNINGS[2]}{body}\n{STEPS[3]}\nwait()', NAME)
                self.assertTrue((self.root / 'outside').is_dir())
                if existing.is_dir() and not existing.is_symlink():
                    self.assertEqual([path.name for path in existing.iterdir()], ['keep'])
                    shutil.rmtree(existing)
                else:
                    existing.unlink()

    def test_diagnostics_are_never_repeated(self):
        for beginning, left in CRASHES:
            with self.subTest(beginning=beginning):
                self.assert_crashed(beginning + 'os.write(2, b"karyo-builder: synthetic-canary\\n")\nsys.exit(1)', left)
                refusal = f'os.write(2, {f"karyo-builder: {UNAVAILABLE}".encode()!r} + b"\\n")\nsys.exit(1)'
                # A message to a program that has already ended cannot be sent.
                with (self.program(beginning + refusal), self.assertRaises((OSError, RuntimeError)) as caught):
                    with directory(PREFIX, self.parent):
                        self.fail('The block must not run')
                self.assertIn(str(caught.exception), (UNAVAILABLE, BROKEN))
                self.assertEqual(self.names(), list(left))
                for name in left:
                    (self.parent / name).rmdir()


class FetchStagingTest(TemporaryTest):
    """Only the directory of an APT capture is real. Its sources and packages are synthetic."""

    def setUp(self):
        super().setUp()
        self.recipe, self.output = self.root / 'distribution.yaml', self.root / 'inputs'
        self.recipe.write_bytes(encoded(configuration()))

    def fetch(self, capture):
        catalog = SimpleNamespace(value={'repositories': [{'packages': ['example-tool']}]})
        with (mock.patch('os.geteuid', return_value=0),
              mock.patch.multiple(distribution_inputs, DETACHED=str(self.parent), capture=capture,
                                  freeze_base=lambda *_: ({'packages': []}, {}), capture_local=lambda *_: [],
                                  catalog_for=lambda *_: catalog, freeze_packages=lambda *_: [])):
            return fetch_distribution(self.recipe, self.output)

    def assert_failed(self, kind, capture):
        shutil.rmtree(self.output, ignore_errors=True)
        with self.assertRaises(kind) as caught:
            self.fetch(capture)
        self.assertFalse((self.output / 'capture.json').exists())
        return caught.exception

    def test_a_capture_fills_the_directory_that_the_program_created(self):
        seen = []

        def capture(destination, _catalog, *, staging, confidential, **_):
            seen.append(destination.lstat())
            self.assertEqual((destination.parent, confidential), (self.parent, True))
            self.assertTrue(staging.at(destination))
            self.assertEqual(list(destination.iterdir()), [])
            (destination / 'capture.json').write_text('{}')

        record = self.fetch(capture)
        self.assertIn('apt/capture.json', [item['file'] for item in record['files']])
        self.assertEqual(self.names(), [])
        self.assertEqual(stat.S_IMODE((self.output / 'apt').stat().st_mode) & 0o777, 0o700)
        if self.parent.stat().st_dev == self.output.stat().st_dev:
            self.assertTrue(os.path.samestat((self.output / 'apt').stat(), seen[0]))

    def test_diagnostics_of_a_failed_capture_are_retained(self):
        for error in (ValueError('synthetic'), KeyboardInterrupt()):
            def capture(destination, *_, **__):
                (destination / 'apt.log').write_text('synthetic log')
                raise error

            with self.subTest(error=type(error).__name__):
                self.assertIs(self.assert_failed(type(error), capture), error)
                self.assertEqual((self.output / 'apt/apt.log').read_text(), 'synthetic log')
                self.assertEqual(self.names(), [])

    def test_an_unused_directory_is_not_retained(self):
        self.assert_failed(ValueError, mock.Mock(side_effect=ValueError('synthetic')))
        self.assertEqual(self.names(), [])
        self.assertFalse((self.output / 'apt').exists())

    def test_a_replacement_is_neither_captured_nor_removed(self):
        def capture(destination, *_, **__):
            destination.rename(self.root / 'moved')
            (destination / 'keep').mkdir(parents=True)

        self.assertEqual(str(self.assert_failed(RuntimeError, capture)), BROKEN)
        self.assertFalse((self.output / 'apt').exists())
        [name] = self.names()
        self.assertEqual([path.name for path in (self.parent / name).iterdir()], ['keep'])


if __name__ == '__main__':
    unittest.main()

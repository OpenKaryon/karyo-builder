# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the file checks of the Rust read_yaml with the Python ones.

The driver is a Cargo example of rust/distribution-recipe, compiled from a copy like
in test_rust_yaml.py. The crate's own tests cover changes between the checks.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from karyo_builder.configuration_yaml import MAX_BYTES, read_yaml

CRATE = Path(__file__).resolve().parents[1] / 'rust/distribution-recipe'
FILE = 'YAML input requires a bounded regular file with appropriate permissions'
UNREADABLE = 'YAML input cannot be read'


def python(path, private):
    """Return the captured bytes or the reason of the refusal."""
    try:
        return read_yaml(path, private=private)[1]
    except OSError:
        # Its message contains the path, so the Rust one differs.
        return UNREADABLE
    except ValueError as error:
        return str(error)


@unittest.skipUnless(os.name == 'posix', 'the file checks need POSIX')
@unittest.skipIf(shutil.which('cargo') is None, 'the comparison needs cargo')
class RustConfigReadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        shutil.copytree(CRATE, root / 'crate', ignore=shutil.ignore_patterns('target', 'Cargo.lock'))
        target = os.environ.get('CARGO_TARGET_DIR') or root / 'target'
        process = subprocess.run(
            ['cargo', 'build', '--offline', '--example', 'read_driver', '--manifest-path',
             root / 'crate/Cargo.toml', '--target-dir', target, '--message-format', 'json-render-diagnostics'],
            capture_output=True, text=True)
        if process.returncode:
            if re.search('no matching package named `(yaml-rust2|libc)` found', process.stderr):
                raise unittest.SkipTest('the comparison needs the packaged crates yaml-rust2 0.10 and libc 0.2')
            raise RuntimeError(f'The driver does not compile:\n{process.stderr}')
        messages = map(json.loads, process.stdout.splitlines())
        [cls.driver] = [message['executable'] for message in messages if message.get('executable')]

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def file(self, raw=b'a: 1\n', mode=0o600):
        path = self.folder / 'recipe.yaml'
        path.write_bytes(raw)
        path.chmod(mode)
        return path

    def rust(self, path, private):
        process = subprocess.run([self.driver, 'private' if private else 'public', path],
                                 capture_output=True, timeout=60)
        if process.returncode == 0:
            self.assertEqual(process.stderr, b'')
            return process.stdout
        self.assertEqual((process.returncode, process.stdout), (1, b''))
        self.assertNotIn(os.fsencode(self.folder), process.stderr)
        reason = process.stderr.decode().removesuffix('\n')
        return UNREADABLE if reason.startswith(UNREADABLE + ': ') else reason

    def compare(self, path, *, public, private):
        """Expect the same bytes or reason from both, for each kind of access."""
        for is_private, expected in ((False, public), (True, private)):
            with self.subTest(path=path, private=is_private):
                self.assertEqual(python(path, is_private), expected, 'Python')
                self.assertEqual(self.rust(path, is_private), expected, 'Rust')

    def test_content(self):
        for raw in (b'a: 1\n', b'', b'\xef\xbb\xbfa: 1\r\n# comment\r\n', 'a: \U0001F4DD'.encode()):
            self.compare(self.file(raw), public=raw, private=raw)
        for raw, reason in ((b'a: [', 'Invalid data-only UTF-8 YAML'),
                            (b'a: \0', 'YAML input exceeds its byte or encoding limits')):
            self.compare(self.file(raw), public=reason, private=reason)

    def test_permissions(self):
        raw = b'a: 1\n'
        for mode in (0o400, 0o600, 0o700):
            path = self.file()
            path.chmod(mode)
            self.compare(path, public=raw, private=raw)
            path.unlink()
        for mode in (0o640, 0o620, 0o610, 0o604, 0o602, 0o601, 0o666):
            self.compare(self.file(mode=mode), public=raw, private=FILE)

    def test_size_limit(self):
        raw = b'#' * MAX_BYTES
        self.compare(self.file(raw), public=raw, private=raw)
        self.compare(self.file(raw + b'#'), public=FILE, private=FILE)

    def test_links(self):
        path = self.file()
        link = self.folder / 'link'
        for target in (path, self.folder, self.folder / 'missing'):
            link.symlink_to(target)
            self.compare(link, public=FILE, private=FILE)
            self.compare(f'{link}/', public=FILE, private=FILE)
            link.unlink()
        link.symlink_to(self.folder)
        self.compare(link / path.name, public=b'a: 1\n', private=b'a: 1\n')
        link.unlink()
        link.hardlink_to(path)
        self.compare(path, public=FILE, private=FILE)
        self.compare(link, public=FILE, private=FILE)

    def test_other_file_types(self):
        fifo = self.folder / 'fifo'
        os.mkfifo(fifo, 0o600)
        for path in (fifo, self.folder, Path(os.devnull)):
            self.compare(path, public=FILE, private=FILE)

    def test_unreadable_paths(self):
        for path in (self.folder / 'missing', self.file() / 'child'):
            self.compare(path, public=UNREADABLE, private=UNREADABLE)

    def test_equivalent_paths(self):
        path = self.file()
        for text in (f'{path}/', f'{path}/.', f'{self.folder}//./{path.name}'):
            self.compare(text, public=b'a: 1\n', private=b'a: 1\n')


if __name__ == '__main__':
    unittest.main()

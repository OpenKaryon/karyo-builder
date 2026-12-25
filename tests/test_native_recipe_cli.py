# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the packaged recipe program, as Builder runs it, with the Python validation.

Run these tests with an installed Builder, or build the program in place first:
python3 setup.py build_ext --inplace

All recipes are synthetic. BridgeTest replaces the program with scripts that fail.
"""
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from karyo_builder import native_recipe
from karyo_builder.cli import main
from karyo_builder.configuration_yaml import MAX_BYTES, read_yaml
from karyo_builder.distribution_recipe import load_distribution, summary, validate_distribution
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE
# Import the module, not its test cases, so that its tests do not run twice.
import test_recipe_model as model

PACKAGE = Path(native_recipe.__file__).resolve().parent
CANARY = 'synthetic-canary'
NUMBERS = {'wide': 2**64, 'negative': -2**64 - 1, 'digits': 10**4299, 'whole': 1.0, 'zero': -0.0, 'small': 1e-07,
           'large': 1e+16, 'Ключ': ['\U0001F4DD', None, True, 0], 'a': {'z': 1, 'b': 2}}
BLOCK = '''\ufeff# A comment before the document
schema: 1
users:
- workspaces:
  - {title: Главное, id: main}
  account: {installer: true}
  id: owner
system:
  version: '1.0'
  base: {recipe: image.json, ref: main, repository: /srv/example}
  name: " Example "
'''.replace('\n', '\r\n').encode()


def complete():
    """A recipe with every field, private data and text beyond ASCII."""
    value = model.full()
    value['system']['name'] = 'Пример \U0001F4DD'
    value['users'][0]['workspaces'][0]['desktops'] = ['Заметки', '\U0001F4DD']
    value['repositories'][1]['key']['armored'] += CANARY
    value['files'] += [dict(user='second', workspace='main', target='заметка.txt', value=dict(text=CANARY)),
                       dict(user='second', workspace='main', target='numbers.json', value=dict(json=NUMBERS))]
    return value


def reordered(value):
    if isinstance(value, dict):
        return {key: reordered(item) for key, item in reversed(value.items())}
    return [reordered(item) for item in value] if isinstance(value, list) else value


def encoded(value, **options):
    return json.dumps(value, **options).encode()


DOCUMENTS = {'block': BLOCK, 'minimal': encoded(model.recipe()), 'complete': encoded(complete(), ensure_ascii=False),
             'escaped': encoded(complete()), 'reordered': encoded(reordered(complete()), indent=1)}


def reference(path):
    """Return the summary and the plan that Builder wrote while Python validated recipes."""
    value = validate_distribution(read_yaml(path)[0])
    line = json.dumps({'status': 'valid', **summary(value)}) + '\n'
    for item in value['files']:
        item['value'] = {'redacted': True}
    for row in value['repositories']:
        row['key'] = {'fingerprint': row['key']['fingerprint']}
    plan = json.dumps({'kind': 'distribution-plan', 'base_resolved': False, 'configuration': value}, indent=2) + '\n'
    return line.encode(), plan.encode()


def refusal(path):
    """Return the diagnostic of the same Builder for a recipe that it refused."""
    try:
        reference(path)
    except ValueError as error:
        return str(error)
    except OSError:
        return UNAVAILABLE
    raise AssertionError('Python accepts this recipe')


class RecipeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def save(self, raw, name='recipe.yaml'):
        path = self.root / name
        path.write_bytes(raw)
        return path


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class NativeRecipeTest(RecipeTest):
    def builder(self, *arguments, packages=PACKAGE.parent, umask=-1, **variables):
        """Run the command in a new process and return its status and both streams."""
        process = subprocess.run([sys.executable, '-m', 'karyo_builder', *arguments], cwd=self.root, umask=umask,
                                 env={**os.environ, 'PYTHONPATH': str(packages), **variables},
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        return process.returncode, process.stdout, process.stderr

    def assert_refused(self, message, *arguments, **options):
        self.assertEqual(self.builder(*arguments, **options), (1, b'', f'karyo-builder: {message}\n'.encode()))

    def test_summary_and_plan_have_the_same_bytes(self):
        for name, raw in DOCUMENTS.items():
            with self.subTest(document=name):
                path, plan = self.save(raw), self.root / f'{name}.json'
                line, expected = reference(path)
                self.assertEqual(self.builder('validate', path), (0, line, b''))
                self.assertEqual(self.builder('plan', path), (0, line, b''))
                # Even an open umask must not give other users access.
                self.assertEqual(self.builder('plan', path, '--output', plan, umask=0), (0, line, b''))
                self.assertEqual(plan.read_bytes(), expected)
                self.assertEqual(plan.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(CANARY.encode(), plan.read_bytes())

    def test_plan_never_replaces_anything(self):
        path = self.save(DOCUMENTS['complete'])
        existing, folder, link = (self.root / name for name in ('existing', 'folder', 'link'))
        existing.write_bytes(b'earlier plan')
        folder.mkdir()
        link.symlink_to(self.root / 'elsewhere')
        before = set(self.root.iterdir())
        for output in (existing, folder, link, self.root / 'absent/plan.json', existing / 'plan.json', ''):
            with self.subTest(output=str(output)):
                self.assert_refused(UNAVAILABLE, 'plan', path, '--output', output)
        self.assertEqual(existing.read_bytes(), b'earlier plan')
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(list(folder.iterdir()), [])

    def test_paths_are_passed_on_unchanged(self):
        for number, name in enumerate((b'-recipe.yaml', b'--output', b'-\xff.yaml', 'рецепт.yaml'.encode(), b'a b\n')):
            with self.subTest(name=name):
                path = os.path.join(os.fsencode(self.root), name)
                with open(path, 'wb') as stream:
                    stream.write(BLOCK)
                line, expected = reference(os.fsdecode(path))
                plan = b'-\xff' + str(number).encode()
                self.assertEqual(self.builder('validate', '--', name), (0, line, b''))
                self.assertEqual(self.builder('validate', path + b'/'), (0, line, b''))
                self.assertEqual(self.builder('plan', b'--output=' + plan, '--', name), (0, line, b''))
                with open(os.path.join(os.fsencode(self.root), plan), 'rb') as stream:
                    self.assertEqual(stream.read(), expected)
                self.assertEqual(load_distribution(os.fsdecode(path))[1], BLOCK)

    def test_broken_rules_have_the_same_message(self):
        document = model.full()
        documents = [b'a: [', b'a: \xff', b'a: \0', b'', b'- 1', b'a: 1\na: 2', b'a: &synthetic-canary 1',
                     b'[' * 60 + b']' * 60]
        documents += [encoded(model.changed(document, *changes)) for changes in (
            [(('schema',), 2)],
            [(('system', CANARY), CANARY)],
            [((*model.CHILD, 'account'), 'games')],
            [(('users', 1, 'account', 'name'), 'root')],
            [(('packages', 'install', 0), 'example-tool=2.0')],
            [(('repositories', 2, 'key', 'base64'), CANARY + '!')],
            [(('files', 1, 'workspace'), 'main'),
             (('files', 1, 'target'), '.config/example/settings.json/' + CANARY)])]
        output = self.root / 'plan.json'
        for raw in documents:
            with self.subTest(document=raw[:60]):
                path = self.save(raw)
                message = refusal(path)
                self.assertNotIn(CANARY, message)
                self.assert_refused(message, 'validate', path)
                self.assert_refused(message, 'plan', path, '--output', output)
                self.assertFalse(output.exists())
                with self.assertRaises(ValueError) as caught:
                    load_distribution(path)
                self.assertEqual(str(caught.exception), message)
        # The recipe is checked before the destination.
        output.write_bytes(b'earlier plan')
        self.assert_refused(message, 'plan', path, '--output', output)

    def test_refused_files_have_the_same_message(self):
        path = self.save(BLOCK)
        fifo, link, linked = (self.root / name for name in ('fifo', 'link', 'linked'))
        os.mkfifo(fifo)
        link.symlink_to(path)
        shared = self.save(BLOCK, 'shared.yaml')
        linked.hardlink_to(shared)
        paths = [fifo, link, f'{link}/', linked, self.root, '', os.devnull, self.root / 'absent', path / 'child',
                 self.save(b'#' * (MAX_BYTES + 1), 'large.yaml')]
        for refused in paths:
            with self.subTest(path=str(refused)):
                message = refusal(refused)
                self.assert_refused(message, 'validate', refused)
                with self.assertRaises(OSError if message == UNAVAILABLE else ValueError) as caught:
                    load_distribution(refused)
                self.assertEqual(str(caught.exception), message)

    def test_loading_returns_the_exact_file_and_the_same_recipe(self):
        for name, raw in DOCUMENTS.items():
            path = self.save(raw)
            expected = validate_distribution(read_yaml(path)[0])
            for argument in (path, str(path)):
                with self.subTest(document=name, type=type(argument).__name__):
                    value, captured = load_distribution(argument)
                    self.assertIs(type(captured), bytes)
                    self.assertEqual(captured, raw)
                    self.assertEqual(model.canonical(value), model.canonical(expected))
        # Embedded JSON keeps its digits, types, signs and order of keys.
        value, _ = load_distribution(self.save(DOCUMENTS['complete']))
        self.assertEqual(json.dumps(value['files'][-1]['value']['json']), json.dumps(NUMBERS))

    def test_large_recipes_fit_the_output_limit(self):
        # Each \a takes two bytes here, but six in the normalized recipe.
        text = '\a' * 120000
        value = model.recipe(files=[dict(user='owner', workspace='main', target=f'file-{number}',
                                         value=dict(text='TEXT')) for number in range(4)])
        raw = encoded(value).replace(b'TEXT', b'\\a' * len(text))
        self.assertGreater(len(raw), MAX_BYTES * 0.9)
        value, captured = load_distribution(self.save(raw))
        self.assertEqual(captured, raw)
        self.assertEqual([entry['value']['text'] == text for entry in value['files']], [True] * 4)

    def test_recipes_are_loaded_without_pyyaml(self):
        path, blocked = self.save(DOCUMENTS['complete']), self.root / 'blocked'
        blocked.mkdir()
        (blocked / 'yaml.py').write_text('raise SystemExit("PyYAML was imported")\n')
        packages = f'{blocked}{os.pathsep}{PACKAGE.parent}'
        line, expected = reference(path)
        self.assertEqual(self.builder('validate', path, packages=packages), (0, line, b''))
        self.assertEqual(self.builder('plan', path, '--output', 'plan.json', packages=packages), (0, line, b''))
        self.assertEqual((self.root / 'plan.json').read_bytes(), expected)
        script = ('import sys; from karyo_builder.distribution_recipe import load_distribution; '
                  'sys.stdout.buffer.write(load_distribution(sys.argv[1])[1])')
        process = subprocess.run([sys.executable, '-c', script, path], env={**os.environ, 'PYTHONPATH': packages},
                                 cwd=self.root, capture_output=True, timeout=300)
        self.assertEqual((process.returncode, process.stdout, process.stderr), (0, path.read_bytes(), b''))

    def test_only_the_program_beside_the_package_runs(self):
        path, tools, site = self.save(BLOCK), self.root / 'tools', self.root / 'site'
        tools.mkdir()
        name, marker = Path(native_recipe.PROGRAM).name, self.root / 'started'
        for folder in (tools, self.root):
            (folder / name).write_text(f'#!/bin/sh\n: > "{marker}"\n')
            (folder / name).chmod(0o755)
        search = {'PATH': f'{tools}{os.pathsep}{os.environ["PATH"]}'}
        self.assertEqual(self.builder('validate', path, **search), (0, reference(path)[0], b''))
        self.assertEqual(self.builder('validate', path, PATH=''), (0, reference(path)[0], b''))
        # An incomplete installation validates nothing, although PyYAML is available.
        shutil.copytree(PACKAGE, site / PACKAGE.name, ignore=shutil.ignore_patterns('__pycache__', name))
        self.assert_refused(UNAVAILABLE, 'validate', path, packages=site, **search)
        self.assert_refused(UNAVAILABLE, 'plan', path, '--output', 'plan.json', packages=site, **search)
        self.assertFalse((self.root / 'plan.json').exists())
        self.assertFalse(marker.exists())

    def test_captured_data_goes_only_to_the_calling_process(self):
        path = self.save(DOCUMENTS['complete'])
        status, output, errors = self.builder('capture', path)
        self.assertEqual((status, output), (2, b''))
        self.assertNotIn(CANARY.encode(), errors)
        command, copied = [native_recipe.PROGRAM, 'capture', path], self.root / 'copied'
        process = subprocess.run(command, capture_output=True, timeout=60)
        self.assertEqual((process.returncode, process.stdout), (1, b''))
        self.assertNotIn(CANARY.encode(), process.stderr)
        with copied.open('wb') as stream:
            process = subprocess.run(command, stdout=stream, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual((process.returncode, copied.read_bytes()), (1, b''))


@unittest.skipIf(os.name == 'nt', 'executable scripts')
class BridgeTest(RecipeTest):
    """Every defect of the program must end with the same error, without a wait or a fallback."""

    FRAME = b'\0\0\0\2{}{"a": 1}'
    WRITE = f'os.write(1, {FRAME!r})\n'

    def program(self, body):
        """Replace the program with a Python script."""
        path = self.save(f'#!{sys.executable} -IS\nimport json, os, signal, sys, time\n{body}\n'.encode(), 'program')
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    def assert_broken(self, operation, *arguments):
        with self.assertRaises(RuntimeError) as caught:
            operation(*arguments)
        self.assertEqual(str(caught.exception), BROKEN)

    def test_complete_output_is_accepted_in_any_pieces(self):
        for body in (self.WRITE, f'for byte in {self.FRAME!r}: os.write(1, bytes([byte]))'):
            with self.subTest(body=body), self.program(body):
                self.assertEqual(native_recipe.capture('recipe'), ({'a': 1}, b'{}'))
        body = 'os.write(1, bytes(4) + json.dumps({"arguments": sys.argv[1:]}).encode())'
        with self.program(body):
            self.assertEqual(native_recipe.capture('-x/'), ({'arguments': ['capture', '-x']}, b''))

    def test_success_with_a_diagnostic_is_refused(self):
        line, _ = reference(self.save(DOCUMENTS['complete']))
        finished = self.root / 'finished'
        # More than a pipe holds: the script finishes only if both streams are read at once.
        for errors in ('b"warning\\n"', 'bytes(1 << 20)'):
            for operation, output in ((native_recipe.capture, self.FRAME), (partial(native_recipe.report, 'plan'), line)):
                body = f'os.write(2, {errors}); os.write(1, {output!r}); open({str(finished)!r}, "w").close()'
                with self.subTest(errors=errors, output=output[:20]), self.program(body):
                    self.assert_broken(operation, 'recipe')
                    self.assertTrue(finished.exists())
                    finished.unlink()

    def test_only_the_exact_summary_is_printed(self):
        path = self.save(DOCUMENTS['complete'])
        line, _ = reference(path)
        members = json.loads(line)
        with self.program(f'os.write(1, {line!r})'):
            self.assertEqual(native_recipe.report('validate', path), line.decode())

        def changed(old, new):
            self.assertIn(old, line)
            return line.replace(old, new)

        private = CANARY.encode()
        outputs = [
            # One printable line each, like the summary, but with private data.
            encoded(validate_distribution(complete())) + b'\n',
            encoded({**members, CANARY: 1}) + b'\n',
            encoded({**members, 'configuration': complete()}) + b'\n',
            b'{' + private + b'}\n', private + b'\n', line + private + b'\n', private + b'\n' + line,
            changed(b'"valid"', b'"' + private + b'"'), changed(b'"users"', b'"' + private + b'"'),
            changed(b'"users": 2', b'"users": "' + private + b'"'), changed(b'"users": 2', b'"users": 1234567890'),
            # Other forms of the same data.
            encoded(members, separators=(',', ':')) + b'\n', encoded(reordered(members)) + b'\n',
            changed(b'"users": 2', b'"users": 2, "users": 2'), changed(b', "users": 2', b''),
            changed(b'"schema": 1', b'"schema": 2'), changed(b'"schema": 1', b'"schema": true'),
            changed(b'true', b'1'), changed(b'true', b'"true"'), changed(b'true', b'null'),
            *(changed(b'"users": 2', b'"users": ' + count) for count in (b'02', b'-2', b'2.0', b'2e0', b'', b'null')),
            line[:-1], line + b'\n', line * 2, b' ' + line, line[:-1] + b'\r\n']
        for output in outputs:
            with self.subTest(output=output[:120]), self.program(f'os.write(1, {output!r})'):
                for command in (['validate', path], ['plan', path, '--output', self.root / 'plan.json']):
                    self.assert_broken(native_recipe.report, command[0], path)
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with (mock.patch('sys.argv', ['karyo-builder', *map(str, command)]),
                          redirect_stdout(stdout), redirect_stderr(stderr)):
                        self.assertEqual(main(), 1)
                    self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', f'karyo-builder: {UNAVAILABLE}\n'))

    def test_malformed_output_is_refused(self):
        for output in (b'', b'\0\0\0', bytes(4), b'\0\0\0\2{}', b'\0\0\0\x09{}{}', b'\xff\xff\xff\xff{}{}',
                       (MAX_BYTES + 1).to_bytes(4, 'big') + b'#' * (MAX_BYTES + 1) + b'{}',
                       bytes(4) + b'[]', bytes(4) + b'{', bytes(4) + b'{} {}', bytes(4) + b'{"a": "\xff"}',
                       # Too deep for the JSON parser of Python.
                       bytes(4) + b'[' * 1000000):
            body = f'import pathlib; sys.stdout.buffer.write(pathlib.Path({str(self.root / "output")!r}).read_bytes())'
            self.save(output, 'output')
            with self.subTest(output=output[:20], size=len(output)), self.program(body):
                self.assert_broken(native_recipe.capture, 'recipe')
        for output in (b'', b'{}', b'{}\n{}\n', b'[]\n', b'{"a": "\xff"}\n'):
            with self.subTest(output=output), self.program(f'os.write(1, {output!r})'):
                self.assert_broken(native_recipe.report, 'validate', 'recipe')

    def test_failure_after_complete_output_is_refused(self):
        for body in ('sys.exit(3)', 'os.kill(os.getpid(), signal.SIGKILL)',
                     f'os.write(2, b"thread main panicked: {CANARY}\\n"); sys.exit(101)',
                     f'os.write(2, b"karyo-builder: first\\n{CANARY}\\n"); sys.exit(1)',
                     f'os.write(2, b"{CANARY}\\n"); sys.exit(1)', 'sys.exit(1)'):
            with self.subTest(body=body), self.program(self.WRITE + body):
                self.assert_broken(native_recipe.capture, 'recipe')

    def test_refusals_keep_the_kind_of_error(self):
        for message, kind in (('Duplicate YAML mapping key', ValueError), (UNAVAILABLE, OSError)):
            body = f'{self.WRITE}os.write(2, b"karyo-builder: {message}\\n"); sys.exit(1)'
            with self.subTest(message=message), self.program(body), self.assertRaises(kind) as caught:
                native_recipe.capture('recipe')
            self.assertEqual(str(caught.exception), message)

    def test_endless_output_is_stopped(self):
        for stream in (1, 2):
            with self.subTest(stream=stream), self.program(f'while True: os.write({stream}, bytes(65536))'):
                self.assert_broken(native_recipe.capture, 'recipe')

    def test_a_stalled_program_is_stopped(self):
        for body in ('time.sleep(600)', self.WRITE + 'time.sleep(600)',
                     self.WRITE + 'os.close(1); os.close(2); time.sleep(600)'):
            with (self.subTest(body=body), self.program(body), mock.patch.object(native_recipe, 'TIMEOUT', 1)):
                self.assert_broken(native_recipe.capture, 'recipe')

    def test_no_command_continues_without_the_program(self):
        # Python could validate these inputs, so a fallback would create the output.
        recipe, output = self.save(DOCUMENTS['complete']), self.root / 'output'
        secrets = self.save(b'example: {settings: 1, extension: text}', 'secrets.yaml')
        secrets.chmod(0o600)
        commands = (['validate', recipe], ['plan', recipe, '--output', output], ['fetch', recipe, '--output', output],
                    ['export-seeds', recipe, '--secrets', secrets, '--output', output])
        for program in (self.root / 'absent', recipe, self.root):
            for command in commands:
                stdout, stderr = io.StringIO(), io.StringIO()
                with (self.subTest(program=program.name, command=command[0]),
                      mock.patch.object(native_recipe, 'PROGRAM', str(program)),
                      mock.patch('os.geteuid', return_value=0),
                      mock.patch('sys.argv', ['karyo-builder', *map(str, command)]),
                      redirect_stdout(stdout), redirect_stderr(stderr)):
                    self.assertEqual(main(), 1)
                    self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', f'karyo-builder: {UNAVAILABLE}\n'))
                    self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()

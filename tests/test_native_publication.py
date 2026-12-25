# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the prepared directories and seeds of the packaged program with earlier Python code.

Run these tests with an installed Builder, or build the program in place first:
python3 setup.py build_ext --inplace

All recipes, packages and secrets are synthetic. BridgeTest replaces the program with
scripts that fail.
"""
from contextlib import redirect_stderr, redirect_stdout
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from karyo_builder import distribution_prepare, native_publication, native_recipe
from karyo_builder.apt_sources import Catalog, install
from karyo_builder.cli import main
from karyo_builder.configuration_yaml import read_yaml
from karyo_builder.distribution_inputs import catalog_for, encoded, sha256_bytes, write
from karyo_builder.distribution_prepare import checked_data, export_seeds, prepare_distribution, runtime_plan
from karyo_builder.distribution_recipe import validate_distribution
from karyo_builder.image_recipe import parse_image_recipe
from karyo_builder.native_inputs import copy_inputs
from karyo_builder.native_publication import EXISTS, compile_tree, export_tree, publish_tree
from karyo_builder.native_recipe import BROKEN, UNAVAILABLE
# Import the modules, not their test cases, so that their tests do not run twice.
import test_native_recipe_cli as cli
import test_native_secrets as native
import test_recipe_model as model

ROOT = Path(__file__).resolve().parents[1]
CANARY = 'synthetic-canary'
# The program can refuse a directory for a reason that Builder does not show.
FAILURES = (OSError, ValueError, RuntimeError)
BASE = {'schema': 1, 'distribution': 'trixie', 'architecture': 'amd64', 'edition': 'standard', 'version': '0.1.0',
        'configuration_directory': 'live', 'archive_areas': ['main'], 'packages': ['linux-image-amd64'],
        'boot_arguments': 'boot=live quiet', 'mirror': 'https://deb.example.invalid/debian/',
        'security_mirror': 'https://deb.example.invalid/security/'}


def reference_prepare(value, record, source, expected, root):
    """Write the prepared directory like Builder did while Python formed its plans."""
    base = parse_image_recipe((source / 'base-image.json').read_bytes())
    base['packages'] = record['selected_packages']
    base['version'] = value['system']['version']
    base['archive_areas'] = list(dict.fromkeys([*base['archive_areas'], *value['system']['archive_areas']]))
    normalized = json.loads((source / 'configuration.json').read_bytes())
    base['foreign_architectures'] = normalized['system']['foreign_architectures']
    root.mkdir(mode=0o700)
    write(root / 'image.json', encoded(base))
    inputs = copy_inputs(source, root / 'packages', record['archive_inputs'])
    write(root / 'repository.json', encoded({
        'schema': 1, 'codename': base['distribution'], 'architecture': base['architecture'],
        'foreign_architectures': base['foreign_architectures'], 'component': 'main',
        'origin': value['system']['name'], 'label': value['system']['name'],
        'validity': {'kind': 'installation-media'}, 'inputs': inputs}))
    overlay = root / 'overlay'
    overlay.mkdir(mode=0o700)
    chroot = overlay / 'includes.chroot'
    private = chroot / 'etc/karyo-linux/composition'
    plan = runtime_plan(value, private)
    if value['repositories']:
        managed = [row['id'] for row in value['repositories'] if row['runtime_source'] == 'managed']
        install(chroot, Catalog.load(source / 'catalog.json'), prefix='karyo-composition', source_ids=managed)
    modules = value['system']['modules']
    if modules:
        write(chroot / 'etc/modules-load.d/karyo-composition.conf', ('\n'.join(modules) + '\n').encode(), 0o644)
    write(private / 'system.json', encoded({'schema': 1, 'masked_services': value['system']['masked_services']}))
    chroot.chmod(0o755)
    for path in chroot.rglob('*'):
        if path.is_dir():
            path.chmod(0o700 if path == private or path.is_relative_to(private) else 0o755)
    write(overlay / 'hooks/live/0930-karyo-composition.hook.chroot',
          b'#!/bin/sh\nset -eu\n/usr/sbin/karyo-linux-composition apply-system\n', 0o755)
    shutil.copytree(source / 'source.git', root / 'source.git')
    write(root / 'build.json', encoded({
        'schema': 1, 'kind': 'prepared-distribution', 'confidential': value['confidential'],
        'configuration': 'source.git', 'revision': record['source']['revision'], 'input_manifest_sha256': expected,
        'signing_key': value['output'].get('signing_key'),
        'runtime': {'package': 'karyo-linux-composition', 'schema': plan['schema']}}))


def reference_seeds(value, secrets):
    """Return the exported files like Builder did while Python bound them to the plan."""
    plan = runtime_plan(value)
    files = [(binding['payload'], checked_data(entry, secrets))
             for binding, entry in zip(plan['files'], value['files']) if binding.get('external')]
    files += native.chain_seeds(plan, secrets)
    canonical = (json.dumps(plan, sort_keys=True, ensure_ascii=False) + '\n').encode()
    binding = {'schema': 1, 'plan': hashlib.sha256(canonical).hexdigest(), 'files': [name for name, _ in files]}
    return {**dict(files), 'binding.json': encoded(binding)}


def state(path):
    """Describe one path without following a link."""
    data = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
    return path.lstat().st_mode, data


def tree(root):
    """Describe a directory and everything in it."""
    paths = [root, *(root.rglob('*') if root.is_dir() and not root.is_symlink() else ())]
    return {path.relative_to(root).as_posix(): state(path) for path in paths}


@unittest.skipIf(os.name == 'nt', 'native recipe program')
class PublicationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.output = self.root / 'output'
        patcher = mock.patch('os.geteuid', return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def umask(self, value):
        previous = os.umask(value)
        self.addCleanup(os.umask, previous)

    def save(self, value, name, mode=0o600):
        path = self.root / name
        # YAML does not allow every character without an escape.
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        path.chmod(mode)
        return path


class PrepareTest(PublicationTest):
    DIGEST = 'a' * 64

    def setUp(self):
        super().setUp()
        self.source = self.root / 'inputs'
        self.value = self.record = None

    def fixture(self, document):
        """Create captured inputs for a recipe. Their verification needs native Git and is replaced."""
        shutil.rmtree(self.source, ignore_errors=True)
        self.value = validate_distribution(document)
        write(self.source / 'configuration.json', encoded(self.value))
        write(self.source / 'base-image.json', encoded(BASE))
        write(self.source / 'source.git/HEAD', b'ref: refs/heads/captured\n')
        catalog_for(self.value, self.source)
        name, data = 'local-packages/karyo-linux-composition_0.1.0-4_all.deb', b'synthetic runtime'
        write(self.source / name, data)
        self.record = {
            'packages': [{'package': 'karyo-linux-composition', 'version': '0.1.0-4', 'architecture': 'all'}],
            'selected_packages': ['karyo-linux-composition=0.1.0-4', 'linux-image-amd64'],
            'archive_inputs': [{'file': name, 'sha256': sha256_bytes(data), 'bytes': len(data)}],
            'source': {'revision': 'b' * 40}}

    def prepare(self, **options):
        with mock.patch.object(distribution_prepare, 'verify_inputs', return_value=(self.value, self.record)):
            return prepare_distribution(self.root / 'recipe.yaml', self.source, self.DIGEST, self.output, **options)

    @staticmethod
    def complete():
        document = cli.complete()
        # The key of the first repository would come from the network.
        document['repositories'] = document['repositories'][1:]
        document['repositories'][1]['runtime_source'] = 'package'
        return document

    def test_prepared_directories_are_the_same(self):
        public = model.recipe(confidential=False, output={'signing_key': 'A' * 40}, files=[
            dict(user='owner', workspace='main', target='text', value=dict(text='')),
            dict(user='owner', workspace='main', target='data', value=dict(json=native.VALUES))])
        for umask in (0o022, 0o077):
            for name, document in (('complete', self.complete()), ('minimal', model.recipe()), ('public', public)):
                with self.subTest(document=name, umask=umask):
                    self.umask(umask)
                    self.fixture(document)
                    self.output = self.root / f'{name}-{umask}'
                    expected = self.root / f'{name}-{umask}-reference'
                    self.assertEqual(self.prepare(), {
                        'status': 'prepared', 'packages': 1, 'files': len(self.value['files']),
                        'confidential': name != 'public', 'image_build': 'not-run', 'signing': 'not-run'})
                    reference_prepare(self.value, self.record, self.source, self.DIGEST, expected)
                    self.assertEqual(tree(self.output), tree(expected))
                    self.assertEqual(list(self.root.glob('.karyo-*')), [])

    def test_media_contain_neither_secrets_nor_their_references(self):
        self.fixture(self.complete())
        secrets = self.save({'example': {'settings': CANARY + '-value', 'extension': CANARY + '-value'}}, 'secrets.yaml')
        self.prepare(secrets_path=secrets)
        for name, (_, data) in tree(self.output).items():
            with self.subTest(path=name):
                for private in (CANARY + '-value', 'example.extension', str(secrets)):
                    self.assertNotIn(private.encode(), data or b'')

    def test_missing_parents_are_created(self):
        self.fixture(model.recipe())
        self.output = self.root / 'jobs/first/prepared'
        self.prepare()
        self.assertEqual([path.name for path in self.output.parent.iterdir()], ['prepared'])

    def test_a_large_inline_file_is_refused_without_a_destination(self):
        # The recipe itself cannot be that large, but its JSON form can.
        document = model.recipe(files=[dict(user='owner', workspace='main', target='data',
                                            value=dict(json='\a' * 200000))])
        self.fixture(document)
        before = tree(self.root)
        with self.assertRaisesRegex(ValueError, 'Provisioned file exceeds its limit'):
            self.prepare()
        self.assertEqual(tree(self.root), before)

    def test_no_package_or_an_invalid_image_creates_no_destination(self):
        self.fixture(model.recipe())
        self.record['selected_packages'].append('example-tool:i386')
        before = tree(self.root)
        with self.assertRaisesRegex(ValueError, 'explicitly enabled'):
            self.prepare()
        self.assertEqual(tree(self.root), before)
        self.record['archive_inputs'] = []
        with self.assertRaisesRegex(ValueError, 'at least one captured archive package'):
            self.prepare()
        self.assertEqual(tree(self.root), before)

    def test_late_failures_leave_nothing_and_allow_a_retry(self):
        self.fixture(model.recipe())
        before = tree(self.root)
        for error in (OSError('synthetic full disk'), KeyboardInterrupt()):
            with (self.subTest(error=type(error).__name__),
                  mock.patch.object(shutil, 'copytree', side_effect=error),
                  self.assertRaises(type(error)) as caught):
                self.prepare()
            self.assertIs(caught.exception, error)
            self.assertEqual(tree(self.root), before)
        self.prepare()

    def test_a_competing_destination_is_preserved(self):
        self.fixture(model.recipe())

        def compete(stage, request):
            compile_tree(stage, request)
            write(self.output / 'keep', b'existing')

        with (mock.patch.object(distribution_prepare, 'compile_tree', compete),
              self.assertRaises(FileExistsError)):
            self.prepare()
        self.assertEqual({path.name for path in self.output.iterdir()}, {'keep'})
        # An existing destination is found before any work.
        with (mock.patch.object(distribution_prepare, 'copy_inputs') as copied, self.assertRaises(FileExistsError)):
            self.prepare()
        copied.assert_not_called()
        self.assertEqual({path.name for path in self.root.iterdir()}, {'inputs', 'output'})

    def test_an_occupied_name_is_neither_followed_nor_replaced(self):
        self.fixture(model.recipe())
        for name, create in (('empty', Path.mkdir), ('file', lambda path: write(path, b'existing')),
                             ('link', lambda path: path.symlink_to(self.root / 'empty')),
                             ('dangling', lambda path: path.symlink_to(self.root / 'absent'))):
            self.output = self.root / name
            create(self.output)
            before = tree(self.root)
            with self.subTest(name=name), self.assertRaises(FileExistsError):
                self.prepare()
            self.assertEqual(tree(self.root), before)
        # The last one is the dangling link, which the command must not follow either.
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(distribution_prepare, 'verify_inputs', return_value=(self.value, self.record)),
              mock.patch('sys.argv', ['karyo-builder', 'prepare', 'recipe.yaml', '--inputs', str(self.source),
                                      '--inputs-sha256', self.DIGEST, '--output', str(self.output)]),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            self.assertEqual(main(), 1)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', f'karyo-builder: {UNAVAILABLE}\n'))
        self.assertEqual(tree(self.root), before)

    def test_the_parent_is_resolved_before_its_restrictions_apply(self):
        self.fixture(model.recipe())
        (self.root / 'project/.git').mkdir(parents=True)
        (self.root / 'real').mkdir()
        for name, target in (('git', 'project'), ('captured', 'inputs'), ('alias', 'real')):
            (self.root / name).symlink_to(self.root / target)
        before = tree(self.root)
        for output, message in ((self.root / '..', 'Select a new directory'), ('/', 'Select a new directory'),
                                ('', 'Select a new directory'), (self.root / 'project/output', 'outside Git'),
                                (self.root / 'git/output', 'outside Git'), (self.source / 'output', 'separate directories'),
                                (self.root / 'captured/output', 'separate directories'),
                                (self.root, 'separate directories')):
            self.output = output
            with self.subTest(output=str(output)), self.assertRaisesRegex(ValueError, message):
                self.prepare()
            self.assertEqual(tree(self.root), before)
        self.output = self.root / 'alias/output'
        self.prepare()
        self.assertEqual([path.name for path in (self.root / 'real').iterdir()], ['output'])


class ExportTest(PublicationTest):
    SECRETS = {'example': {'settings': native.VALUES, 'extension': 'Ключ \U0001F4DD\r\n', 'other': CANARY},
               'vpn_chains': {'owner': {'research': native.INVENTORY}}}

    def export(self, recipe, secrets):
        return export_seeds(recipe, secrets, self.output)

    def assert_refused(self, kind, message, recipe, secrets):
        before = tree(self.root)
        with self.assertRaises(kind) as caught:
            self.export(recipe, secrets)
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(tree(self.root), before)

    def test_seeds_and_binding_have_the_same_bytes(self):
        self.umask(0)
        files_only, chain_only = cli.complete(), cli.complete()
        del files_only['users'][0]['workspaces'][1]['vpn_chain']
        chain_only.update(files=[], extensions=[])
        secrets = self.save(self.SECRETS, 'secrets.yaml')
        for name, document, count in (('complete', cli.complete(), 3), ('files', files_only, 2), ('chain', chain_only, 1)):
            with self.subTest(document=name):
                recipe = self.save(document, 'recipe.yaml')
                self.output = self.root / name
                self.assertEqual(self.export(recipe, secrets), {'status': 'exported', 'files': count})
                expected = reference_seeds(validate_distribution(read_yaml(recipe)[0]), read_yaml(secrets)[0])
                self.assertEqual({path.name: path.read_bytes() for path in self.output.iterdir()}, expected)
                self.assertEqual(self.output.stat().st_mode & 0o7777, 0o700)
                self.assertEqual({path.stat().st_mode & 0o7777 for path in self.output.iterdir()}, {0o600})
                self.assertEqual(list(self.root.glob('.karyo-*')), [])

    def test_a_block_recipe_is_bound_to_the_same_plan(self):
        recipe = self.save(cli.BLOCK + b'files:\r\n- {user: owner, workspace: main, target: token, '
                           b'value: {secret: example.extension}}\r\n', 'recipe.yaml')
        secrets = self.save(self.SECRETS, 'secrets.yaml')
        self.export(recipe, secrets)
        expected = reference_seeds(validate_distribution(read_yaml(recipe)[0]), read_yaml(secrets)[0])
        self.assertEqual({path.name: path.read_bytes() for path in self.output.iterdir()}, expected)

    def test_the_command_prints_only_its_summary(self):
        recipe, secrets = self.save(cli.complete(), 'recipe.yaml'), self.save(self.SECRETS, 'secrets.yaml')
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch('sys.argv', ['karyo-builder', 'export-seeds', str(recipe), '--secrets', str(secrets),
                                      '--output', str(self.output)]),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            self.assertEqual(main(), 0)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('{"status": "exported", "files": 3}\n', ''))

    def test_recipes_are_refused_before_the_secrets_are_read(self):
        absent = self.root / 'absent.yaml'
        for document, message in ((model.recipe(confidential=False), 'Public installations cannot export seeds'),
                                  (model.recipe(), 'No external files are declared')):
            with self.subTest(message=message):
                self.assert_refused(ValueError, message, self.save(document, 'recipe.yaml'), absent)
        for changes in ([(('schema',), 2)], [(('system', CANARY), CANARY)], [((*model.CHILD, 'account'), 'games')],
                        [(('users', 1, 'account', 'name'), 'root')],
                        [(('files', 1, 'workspace'), 'main'),
                         (('files', 1, 'target'), '.config/example/settings.json/' + CANARY)]):
            with self.subTest(changes=str(changes)):
                recipe = self.save(model.changed(model.full(), *changes), 'recipe.yaml')
                self.assert_refused(ValueError, cli.refusal(recipe), recipe, absent)
        self.assert_refused(OSError, UNAVAILABLE, absent, absent)

    def test_invalid_secrets_create_nothing(self):
        recipe = self.save(cli.complete(), 'recipe.yaml')
        for path, value, message in (
                (('example', 'extension'), model.DELETED, 'A declared secret field is unavailable'),
                (('example', 'extension'), 7, 'Text file input must resolve to a string'),
                (('example', 'settings'), 'BELLS', 'Provisioned file exceeds its limit'),
                (('vpn_chains', 'owner', 'research', 'recovery'), model.DELETED,
                 'Expected a bounded external launch inventory')):
            with self.subTest(message=message):
                raw = json.dumps(model.changed(self.SECRETS, (path, value))).encode()
                # Two bytes here become six in JSON, so the file itself stays small enough.
                secrets = self.save(raw.replace(b'BELLS', b'\\a' * 174763), 'secrets.yaml')
                self.assert_refused(ValueError, message, recipe, secrets)
        secrets = self.save(self.SECRETS, 'secrets.yaml', 0o640)
        self.assert_refused(ValueError, 'YAML input requires a bounded regular file with appropriate permissions',
                            recipe, secrets)
        self.assert_refused(OSError, UNAVAILABLE, recipe, self.root / 'absent.yaml')

    def test_only_a_new_name_is_accepted(self):
        recipe, secrets = self.save(cli.complete(), 'recipe.yaml'), self.save(self.SECRETS, 'secrets.yaml')
        for output in (self.root / '..', '/', ''):
            with self.subTest(output=str(output)), self.assertRaisesRegex(ValueError, 'Select a new seed directory'):
                export_seeds(recipe, secrets, output)
        (self.root / 'project/.git').mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'outside Git'):
            export_seeds(recipe, secrets, self.root / 'project/seeds')
        self.assertEqual({path.name for path in self.root.iterdir()}, {'recipe.yaml', 'secrets.yaml', 'project'})

    def test_the_program_never_replaces_a_file_of_the_stage(self):
        recipe, secrets = self.save(cli.complete(), 'recipe.yaml'), self.save(self.SECRETS, 'secrets.yaml')
        for name in ('file-0', 'chain-owner.research.json', 'binding.json'):
            stage = Path(tempfile.mkdtemp(prefix='.karyo-seeds-', dir=self.root))
            write(stage / name, b'existing')
            with self.subTest(name=name), self.assertRaises(FAILURES):
                export_tree(recipe, secrets, stage)
            self.assertEqual((stage / name).read_bytes(), b'existing')

    def test_other_destinations_of_the_answer_are_refused_first(self):
        recipe, secrets = self.save(cli.complete(), 'recipe.yaml'), self.save(self.SECRETS, 'secrets.yaml')
        stage = Path(tempfile.mkdtemp(prefix='.karyo-seeds-', dir=self.root))
        before = tree(self.root)
        for arguments in (('compile-tree', stage), ('export-tree', recipe, secrets, stage),
                          ('publish-tree', stage, self.output)):
            with self.subTest(operation=arguments[0]):
                process = subprocess.run([native_recipe.PROGRAM, *arguments], stdin=subprocess.DEVNULL,
                                         capture_output=True, timeout=60)
                self.assertEqual((process.returncode, process.stdout), (1, b''))
                self.assertRegex(process.stderr, rb'\Akaryo-builder: [ -~]+\n\Z')
                self.assertNotIn(CANARY.encode(), process.stderr)
                self.assertEqual(tree(self.root), before)


class PublishTest(PublicationTest):
    def stage(self):
        stage = Path(tempfile.mkdtemp(prefix='.karyo-seeds-', dir=self.root))
        write(stage / 'nested/file', CANARY.encode())
        return stage

    def test_a_complete_stage_takes_the_vacant_name(self):
        for name in ('output', '-output', 'Пример', 'a b'):
            stage = self.stage()
            before = tree(stage)
            with self.subTest(name=name):
                publish_tree(stage, self.root / name)
                self.assertFalse(stage.exists())
                self.assertEqual(tree(self.root / name), before)

    def test_nothing_with_the_same_name_is_replaced(self):
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        for name, create in (('empty', Path.mkdir), ('full', lambda path: write(path / 'keep', b'existing')),
                             ('file', lambda path: write(path, b'existing')),
                             ('link', lambda path: path.symlink_to(elsewhere)),
                             ('dangling', lambda path: path.symlink_to(self.root / 'absent'))):
            stage, output = self.stage(), self.root / name
            create(output)
            before = tree(stage), tree(output)
            with self.subTest(name=name):
                with self.assertRaises(FileExistsError) as caught:
                    publish_tree(stage, output)
                self.assertEqual((caught.exception.errno, caught.exception.strerror), (errno.EEXIST, EXISTS))
                self.assertEqual((tree(stage), tree(output)), before)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertFalse((self.root / 'absent').exists())

    def test_only_a_private_sibling_is_published(self):
        shared, linked, file = self.stage(), self.root / '.karyo-seeds-link', self.root / '.karyo-seeds-file'
        shared.chmod(0o755)
        linked.symlink_to(self.stage())
        write(file, b'data')
        (self.root / 'other').mkdir()
        for stage, output in ((shared, self.output), (linked, self.output), (file, self.output),
                              (self.root / 'absent', self.output), (self.stage(), self.root / 'other/output'),
                              (self.stage(), self.root / '..'), (self.stage(), self.root / 'other/..')):
            before = tree(self.root)
            with self.subTest(stage=stage.name, output=str(output)), self.assertRaises(FAILURES):
                publish_tree(stage, output)
            self.assertEqual(tree(self.root), before)


class BridgeTest(PublicationTest):
    """No defect of the program may publish a directory, reveal a value or leave files or a process."""

    HEADER = f'''#!{sys.executable} -IS
import json, os, signal, sys, time
operation, *paths = sys.argv[1:]
if operation == 'temporary':
    # Only the operations under test are replaced, not the creation of the stage.
    os.execv({native_recipe.PROGRAM!r}, [{native_recipe.PROGRAM!r}, *sys.argv[1:]])

def receive():
    data = b''
    while chunk := os.read(1, 65536):
        data += chunk
    return data

def answer(data):
    os.write(1, data)

def refuse(message):
    os.write(2, f'karyo-builder: {{message}}\\n'.encode())
    sys.exit(1)

def seed():
    with open(os.path.join(paths[2], 'file-0'), 'w') as stream:
        stream.write({CANARY!r})

'''
    EXPORT = 'seed()\nanswer(b"OK 1\\n")'
    PUBLISH = 'os.rename(*paths)\nanswer(b"OK\\n")'
    INTERRUPT = 'os.kill(os.getppid(), signal.SIGINT)\ntime.sleep(600)'
    # Several times what the buffers of a socket pair hold.
    LARGE = {'inputs': ['name' * 1000] * 1000}
    DEFECTS = ('sys.exit(3)', 'sys.exit(1)', 'os.kill(os.getpid(), signal.SIGKILL)', 'os.write(2, b"warning\\n")',
               'while True: os.write(1, bytes(65536))', 'while True: os.write(2, bytes(65536))')

    def setUp(self):
        super().setUp()
        self.tools = Path(tempfile.mkdtemp(dir=self.root))
        self.processes, self.commands = [], []
        start = subprocess.Popen

        def record(*arguments, **options):
            # test_native_temporary.py covers this operation, but its process must end too.
            if arguments[0][1] != 'temporary':
                self.commands.append((arguments, options))
            self.processes.append(start(*arguments, **options))
            return self.processes[-1]

        patcher = mock.patch.object(subprocess, 'Popen', record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def program(self, *, export=EXPORT, publish=PUBLISH, compiled='receive()\nanswer(b"OK\\n")'):
        """Replace the program with a Python script that has one body for each operation."""
        path = self.tools / 'program'
        bodies = {'export-tree': export, 'publish-tree': publish, 'compile-tree': compiled}
        path.write_text(self.HEADER + ''.join(f'if operation == {operation!r}:\n{textwrap.indent(body, "    ")}\n'
                                              for operation, body in bodies.items()))
        path.chmod(0o755)
        return mock.patch.object(native_recipe, 'PROGRAM', str(path))

    def export(self):
        return export_seeds('recipe.yaml', self.root / 'secrets.yaml', self.output)

    def compile(self, request=LARGE):
        compile_tree(self.root / 'stage', request)

    def started(self):
        """Return and forget the operations that have run."""
        operations = [command[1] for (command,), _ in self.commands]
        self.commands.clear()
        return operations

    def assert_clean(self, *published):
        self.assertEqual(set(self.root.iterdir()), {self.tools, *published})
        for process in self.processes:
            self.assertIsNotNone(process.returncode)
            self.assertTrue(process.stderr.closed)

    def assert_broken(self, operation=None):
        with self.assertRaises(RuntimeError) as caught:
            (operation or self.export)()
        self.assertEqual(str(caught.exception), BROKEN)

    def test_arguments_are_paths_and_an_export_has_no_request(self):
        received = self.tools / 'received'
        body = f'open({str(received)!r}, "w").write(repr([receive(), sorted(os.environ)]))\n{self.EXPORT}'
        with self.program(export=body):
            self.assertEqual(self.export(), {'status': 'exported', 'files': 1})
        # Python itself can add a variable for its locale.
        self.assertIn(received.read_text(), ("[b'', []]", "[b'', ['LC_CTYPE']]"))
        ((exported,), first), ((published,), second) = self.commands
        stage = exported[-1]
        self.assertEqual(exported, [str(self.tools / 'program'), 'export-tree', Path('recipe.yaml'),
                                    self.root / 'secrets.yaml', stage])
        self.assertEqual(published, [str(self.tools / 'program'), 'publish-tree', stage, self.output])
        self.assertEqual(stage.parent, self.root)
        self.assertTrue(stage.name.startswith('.karyo-seeds-'))
        for options in (first, second):
            self.assertEqual((options['env'], options['stdin']), ({}, subprocess.DEVNULL))
        self.assertEqual((self.output / 'file-0').read_text(), CANARY)
        self.assert_clean(self.output)

    def test_answers_are_accepted_in_any_pieces(self):
        with self.program(export='seed()\nfor byte in b"OK 544\\n": os.write(1, bytes([byte]))'):
            self.assertEqual(self.export()['files'], 544)

    def test_an_export_needs_an_exact_and_successful_answer(self):
        for output in (b'', b'OK\n', b'OK \n', b'OK 0\n', b'OK 01\n', b'OK -1\n', b'OK +1\n', b'OK 1', b'OK 1\r\n',
                       b'OK 1 \n', b'OK 1\nx', b'OK 1\nOK 1\n', b'ok 1\n', b'OK 12345\n', 'OK \u0661\n'.encode()):
            with self.subTest(output=output), self.program(export=f'seed()\nanswer({output!r})'):
                self.assert_broken()
                self.assertEqual(self.started(), ['export-tree'])
                self.assert_clean()
        for defect in self.DEFECTS:
            with self.subTest(defect=defect), self.program(export=f'{self.EXPORT}\n{defect}'):
                self.assert_broken()
                self.assertEqual(self.started(), ['export-tree'])
                self.assert_clean()

    def test_a_failed_publication_leaves_nothing(self):
        # The third one claims a success without any effect.
        for body in ('answer(b"")', 'answer(b"OK")', 'answer(b"OK\\n")', 'answer(b"OK 1\\n")', 'answer(b"OK\\n\\n")',
                     *(f'answer(b"OK\\n")\n{defect}' for defect in self.DEFECTS)):
            with self.subTest(body=body), self.program(publish=body):
                self.assert_broken()
                self.assert_clean()

    def test_a_published_directory_is_never_removed(self):
        for defect in self.DEFECTS:
            with self.subTest(defect=defect), self.program(publish=f'{self.PUBLISH}\n{defect}'):
                self.assert_broken()
                self.assertEqual([path.name for path in self.output.iterdir()], ['file-0'])
                self.assert_clean(self.output)
            shutil.rmtree(self.output)

    def test_a_competitor_is_preserved(self):
        with (self.program(publish=f'os.mkdir(paths[1])\nrefuse({EXISTS!r})'),
              self.assertRaises(FileExistsError) as caught):
            self.export()
        self.assertEqual((caught.exception.errno, caught.exception.strerror), (errno.EEXIST, EXISTS))
        self.assertEqual(list(self.output.iterdir()), [])
        self.assert_clean(self.output)
        self.started()
        # An existing name is found before the program could read any secret.
        with self.program(), self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(self.started(), [])
        self.assert_clean(self.output)

    def exchanged(self, **bodies):
        """Export while a program changes names, and return the stage and all resulting files."""
        for path in set(self.root.iterdir()) - {self.tools}:
            path.unlink() if path.is_symlink() else shutil.rmtree(path)
        self.started()
        with self.program(**bodies):
            try:
                self.export()
            except RuntimeError as error:
                self.assertEqual(str(error), BROKEN)
                succeeded = False
            else:
                succeeded = True
        stage = self.commands[0][0][0][-1]
        names = {stage.name: 'stage', stage.name + '-moved': 'moved', self.output.name: 'output', self.tools.name: 'tools'}
        # Links are listed without their contents.
        files = {names[path.name]: 'link' if path.is_symlink() else [item.name for item in path.iterdir()]
                 for path in self.root.iterdir()}
        del files['tools']
        return succeeded, files

    def test_a_directory_that_took_the_name_of_the_stage_is_neither_published_nor_removed(self):
        replace = 'os.mkdir(stage)\nopen(os.path.join(stage, "keep"), "w").close()\n'
        move = 'os.rename(stage, stage + "-moved")\n'
        moved = {'moved': ['file-0']}
        for ending in ('', 'sys.exit(3)\n'):
            for swap, found in ((move + replace, ['keep']), (move + 'os.symlink(stage + "-moved", stage)\n', 'link')):
                with self.subTest(during='export', found=found, ending=ending):
                    result = self.exchanged(export=f'stage = paths[2]\nseed()\n{swap}answer(b"OK 1\\n")\n{ending}')
                    self.assertEqual(result, (False, {**moved, 'stage': found}))
                    self.assertEqual(self.started(), ['export-tree'])
                with self.subTest(during='publication', found=found, ending=ending):
                    result = self.exchanged(publish=f'stage = paths[0]\n{swap}answer(b"OK\\n")\n{ending}')
                    self.assertEqual(result, (False, {**moved, 'stage': found}))
            with self.subTest(during='rename', ending=ending):
                # The wrong directory was published, but it belongs to someone else.
                result = self.exchanged(publish=f'stage = paths[0]\n{move}{replace}{self.PUBLISH}\n{ending}')
                self.assertEqual(result, (False, {**moved, 'output': ['keep']}))
            with self.subTest(after='rename', ending=ending):
                result = self.exchanged(publish=f'stage = paths[0]\n{self.PUBLISH}\n{replace}{ending}')
                self.assertEqual(result, (not ending, {'output': ['file-0'], 'stage': ['keep']}))

    def test_a_stalled_program_is_stopped(self):
        endings = ('time.sleep(600)', 'os.close(1)\ntime.sleep(600)', 'os.close(1)\nos.close(2)\ntime.sleep(600)')
        with mock.patch.object(native_recipe, 'TIMEOUT', 1):
            for bodies in (*(dict(export=f'{self.EXPORT}\n{ending}') for ending in endings),
                           *(dict(publish=f'answer(b"OK\\n")\n{ending}') for ending in endings)):
                with self.subTest(bodies=bodies), self.program(**bodies):
                    self.assert_broken()
                    self.assert_clean()

    def test_interrupts_remove_staged_data_and_the_program(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        for bodies in (dict(export=f'seed()\n{self.INTERRUPT}'), dict(publish=self.INTERRUPT)):
            with self.subTest(bodies=bodies), self.program(**bodies), self.assertRaises(KeyboardInterrupt):
                self.export()
            self.assert_clean()
        with self.program(publish=f'os.rename(*paths)\n{self.INTERRUPT}'), self.assertRaises(KeyboardInterrupt):
            self.export()
        self.assertEqual([path.name for path in self.output.iterdir()], ['file-0'])
        self.assert_clean(self.output)

    def test_refusals_keep_the_kind_of_error(self):
        for message, kind in (('No external files are declared', ValueError), ('Duplicate YAML mapping key', ValueError),
                              ('A declared secret field is unavailable', ValueError),
                              ('users[0].workspaces[31].account requires an ordinary account name', ValueError),
                              ('Conflicting file destinations: files[511].target and files[0].target', ValueError),
                              (UNAVAILABLE, OSError)):
            with (self.subTest(message=message), self.program(export=f'seed()\nrefuse({message!r})'),
                  self.assertRaises(kind) as caught):
                self.export()
            self.assertEqual(str(caught.exception), message)
            self.assert_clean()

    def test_diagnostics_are_never_repeated(self):
        known = 'Duplicate YAML mapping key'
        for text, status in ((CANARY, 1), (f'karyo-builder: {CANARY}\n', 1), (f'karyo-builder: {known} {CANARY}\n', 1),
                             (f'karyo-builder: {known}\n{CANARY}\n', 1), (f'karyo-builder: {known}', 1),
                             (f'karyo-builder: users[0].account.name {CANARY}\n', 1),
                             (f'karyo-builder: {known}\n', 2), (f'karyo-builder: {known}\n', 0),
                             # This is no refusal of an export.
                             (f'karyo-builder: {EXISTS}\n', 1)):
            for answer in ('', 'answer(b"OK 1\\n")\n'):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (self.subTest(text=text, status=status, answer=answer),
                      self.program(export=f'seed()\n{answer}os.write(2, {text.encode()!r})\nsys.exit({status})'),
                      mock.patch('sys.argv', ['karyo-builder', 'export-seeds', 'recipe.yaml', '--secrets',
                                              'secrets.yaml', '--output', str(self.output)]),
                      redirect_stdout(stdout), redirect_stderr(stderr)):
                    self.assertEqual(main(), 1)
                    self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', f'karyo-builder: {UNAVAILABLE}\n'))
                    self.assert_clean()

    def test_every_rule_of_the_recipe_can_be_shown(self):
        crate = ROOT / 'rust/recipe-model/src'
        source = '\n'.join(path.read_text(encoding='utf-8') for path in crate.rglob('*.rs')
                           if 'bin' not in path.relative_to(crate).parts)
        self.assertEqual(set(re.findall(r'Error::rule\(\s*"([^"]+)"', source)), native_publication.RECIPE)
        accounts = re.findall(r'Error::account\(\s*field,\s*"([^"]+)"', source)
        self.assertEqual(len(accounts), 2)
        for rule in accounts:
            for field in ('users[15].account.name', 'users[0].workspaces[31].account'):
                self.assertTrue(native_publication.POSITIONED.fullmatch(f'{field} {rule}'))

    def test_a_missing_program_has_no_fallback(self):
        (self.tools / 'plain').write_text('not executable')
        for name in ('absent', 'plain'):
            with self.subTest(name=name), mock.patch.object(native_recipe, 'PROGRAM', str(self.tools / name)):
                self.assert_broken()
                self.assert_broken(self.compile)
                self.assert_clean()

    def test_compile_requests_are_compact_exact_and_not_arguments(self):
        received = self.tools / 'received'
        with self.program(compiled=f'open({str(received)!r}, "wb").write(receive())\nanswer(b"OK\\n")'):
            self.compile({'recipe': {'b': 'é\n', 'a': [1.0, 1e-07, 10**30, True, None]}, 'digest': CANARY})
            expected = ('{"digest":"synthetic-canary","recipe":{"a":[1.0,1e-07,1' + '0' * 30
                        + ',true,null],"b":"é\\n"}}').encode()
            self.assertEqual(received.read_bytes(), len(expected).to_bytes(4, 'big') + expected)
            self.compile()
            self.assertEqual(received.stat().st_size, 4 + len(json.dumps(self.LARGE, separators=(',', ':'))))
        for (command,), options in self.commands:
            self.assertEqual(command, [str(self.tools / 'program'), 'compile-tree', self.root / 'stage'])
            self.assertEqual((options['env'], options['stdin']), ({}, subprocess.DEVNULL))
        self.started()
        with self.program():
            with self.assertRaises(ValueError):
                self.compile({'digest': float('nan')})
            with (mock.patch.object(native_publication, 'MAX_MESSAGE', 1),
                  self.assertRaisesRegex(ValueError, 'exceed their limit')):
                self.compile()
        self.assertEqual(self.started(), [])

    def test_a_compilation_needs_an_exact_and_successful_answer(self):
        for body in ('receive()', 'receive()\nanswer(b"OK")', 'receive()\nanswer(b"OK 1\\n")',
                     'receive()\nanswer(b"OK\\nOK\\n")', *(f'receive()\nanswer(b"OK\\n")\n{defect}' for defect in self.DEFECTS),
                     # Without the whole request, even a complete answer is wrong.
                     'answer(b"OK\\n")', 'answer(b"OK\\n")\nreceive()', 'os.write(2, bytes(1 << 20))\nreceive()'):
            with self.subTest(body=body), self.program(compiled=body):
                self.assert_broken(self.compile)
                self.assert_clean()

    def test_an_unread_compile_request_blocks_nothing(self):
        for message, kind in (('Provisioned file exceeds its limit', ValueError), (UNAVAILABLE, OSError)):
            with (self.subTest(message=message), self.program(compiled=f'refuse({message!r})'),
                  self.assertRaises(kind) as caught):
                self.compile()
            self.assertEqual(str(caught.exception), message)
        for body in ('time.sleep(600)', 'os.read(1, 1000)\ntime.sleep(600)', 'receive()\ntime.sleep(600)'):
            with (self.subTest(body=body), self.program(compiled=body),
                  mock.patch.object(native_recipe, 'TIMEOUT', 1)):
                self.assert_broken(self.compile)
        self.assert_clean()


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the Rust recipe model with Builder's Python validation.

All recipes here are synthetic. The Rust driver is built offline in a copy of the
crates and receives documents only through standard input.
"""
import copy
import itertools
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unicodedata
import unittest
from unittest import mock
from urllib.parse import urlsplit

from karyo_builder.distribution_recipe import BASE_ACCOUNTS, validate_distribution

CRATE = Path(__file__).resolve().parents[1] / 'rust/recipe-model'
# The model depends on this crate through a relative path.
PARSER = CRATE.with_name('distribution-recipe')
DELETED = object()
# Replacements for any value. Some fit some fields; Python decides which.
VALUES = (DELETED, None, True, False, 0, 1, 1.0, -1, 10**30, '', ' ', 'x', 'xy', 'user', 'root', 'none', 'i386',
          'a.b.c', 'x.service', 'x.desktop', 'Two words', 'a:b', 'a\n', '\u00e9', [], {}, [None], ['x'], ['xy', 'xy'],
          [[]], {'none': None}, {'installer': True}, {'installer': False}, {'name': 'other'})

SYSTEM = ('system',)
BASE = (*SYSTEM, 'base')
MAIN = ('users', 0, 'workspaces', 0)
CHILD = ('users', 0, 'workspaces', 1)
CHAIN = (*CHILD, 'vpn_chain')
REPOSITORY = ('repositories', 0)
KEY = (*REPOSITORY, 'key')
URLS = ((*BASE, 'repository'), (*REPOSITORY, 'uri'), (*KEY, 'url'))

ARMOR = '-----BEGIN PGP PUBLIC KEY BLOCK-----'
KEYRINGS = '/usr/share/keyrings/'
# The Rust model reports this where Python's urlsplit fails. Python's messages can
# quote the URL, and their wording belongs to its standard library.
MALFORMED = 'Distribution URL is malformed'


def workspace(name, **fields):
    return dict(id=name, title='Title', **fields)


def person(name, /, *workspaces, **account):
    """A user, bound to the installer account unless given another."""
    return dict(id=name, account=account or {'installer': True}, workspaces=list(workspaces) or [workspace('main')])


def repository(name, /, **fields):
    """A repository with required fields only, unless given others. Its key is not a real one."""
    return dict(dict(id=name, uri='https://packages.example.invalid/debian', suite='stable', components=['main'],
                     packages=[f'{name}-tool'],
                     key=dict(fingerprint='A' * 40, url='https://packages.example.invalid/key.asc')), **fields)


def recipe(*users, **fields):
    """A recipe with required fields only, unless given others."""
    return dict(schema=1, system=dict(name='Example', version='1.0', base=dict(
        repository='https://code.example.invalid/base.git', ref='main', recipe='images/standard.json')),
        users=list(users) or [person('owner')], **fields)


def extension(**fields):
    """An extension of the first workspace in `extended`, unless given others."""
    return dict(dict(user='owner', workspace='main', package='example-tool', handler='org.example.Handler',
                     input='settings.json'), **fields)


def extended(*extensions, **fields):
    """A recipe that provisions settings.json in three workspaces, and one more file in the first."""
    scopes = (('owner', 'main'), ('owner', 'research'), ('second', 'main'))
    files = [dict(user=user, workspace=name, target='settings.json', value=dict(text='Example'))
             for user, name in scopes]
    files.append(dict(files[0], target='folder/main.json'))
    return recipe(person('owner', workspace('main'), workspace('research')), person('second', name='colleague'),
                  **{'files': files, 'extensions': list(extensions), **fields})


def full():
    """A recipe with every field."""
    value = recipe(
        person('owner',
               workspace('main', password='none', home_encryption='none', on_leave='keep', workstation=False,
                         applications=['example-editor=1.0', 'example-player:i386'], catalog='selected',
                         desktops=['One', 'Two']),
               workspace('research', account='researcher', password='separate', home_encryption='fscrypt',
                         on_leave='close', workstation=True, applications=['example-viewer'], catalog='inherit',
                         desktops=['Notes'], vpn_chain=dict(
                             outer='org.example.Outer', inner='org.example.Inner', exit_group='egress-1',
                             outer_loss='direct-inner-only'))),
        person('second', workspace('main'), name='colleague', administrator=True),
        confidential=True,
        packages=dict(install=['example-tool=1.0', 'example-viewer:i386'], directory='local/packages',
                      require_local=['example-tool'], snapshots=[
                          dict(directory='first', manifest_sha256='0' * 64),
                          dict(directory='second', manifest_sha256='f' * 64)]),
        repositories=[
            repository('remote', uri='https://packages.example.invalid/debian/', components=['main', 'extra'],
                       packages=['example-editor', 'example-player'], source_file='remote-main.sources',
                       keyring=f'{KEYRINGS}remote-main.asc', runtime_source='package',
                       key=dict(fingerprint='A' * 40, url='https://packages.example.invalid/key/', sha256='0' * 64)),
            repository('armored', key=dict(fingerprint='B' * 40, armored=f'{ARMOR}\nExample')),
            repository('binary', key=dict(fingerprint='C' * 64, base64='xg=='))],
        files=[dict(user='owner', workspace='main', target='.config/example/settings.json',
                    value=dict(secret='example.settings', encoding='json')),
               dict(user='owner', workspace='research', target='extension.json', value=dict(secret='example.extension'))],
        extensions=[extension(package='example-tool:amd64=1.0', input='.config/example/settings.json'),
                    extension(workspace='research', input='extension.json')],
        output=dict(signing_key='0123456789ABCDEF' * 2 + 'A' * 8))
    value['users'][0]['label'] = 'Owner'
    value['system'].update(
        architecture='amd64', distribution='trixie', modules=['media', 'printing'],
        masked_services=['example.service', 'example.socket'], foreign_architectures=['i386'],
        hidden_launchers=['example.desktop', 'other.desktop'], hidden_autostart=['example.desktop'],
        hidden_application_packages=['example-tool'], archive_areas=['main', 'contrib'])
    value['system']['base']['repository'] = '/srv/example'
    return value


def positions(value, prefix=()):
    """Yield the path of every value below the root."""
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in items:
        yield (*prefix, key)
        yield from positions(item, (*prefix, key))


def changed(document, *changes):
    document = copy.deepcopy(document)
    for (*parents, last), item in changes:
        target = document
        for key in parents:
            target = target[key]
        if item is DELETED:
            del target[last]
        else:
            target[last] = copy.deepcopy(item)
    return document


def bounded_urlsplit(url):
    try:
        return urlsplit(url)
    except ValueError:
        raise ValueError(MALFORMED) from None


def expected(document):
    """Return the complete outcome of Python in the form of the Rust driver."""
    try:
        with mock.patch('karyo_builder.distribution_recipe.urlsplit', bounded_urlsplit):
            value = validate_distribution(document)
    except ValueError as error:
        return {'error': str(error)}
    return {'checked': value, 'unchecked': []}


def canonical(value):
    """Unlike ==, distinguish true from 1."""
    return json.dumps(value, sort_keys=True)


def rows(output):
    """Split the output of the driver at line feeds only.

    str.splitlines also splits at characters such as U+0085, which JSON does not escape.
    """
    *answers, rest = output.split(b'\n')
    if rest:
        raise AssertionError('The Rust driver did not finish its last line')
    return [answer.decode() for answer in answers]


class RowsTest(unittest.TestCase):
    def test_only_line_feeds_end_a_row(self):
        text = 'a\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029b'
        self.assertEqual(rows(f'{text}\n\n{text}\n\n'.encode()), [text, '', text, ''])
        self.assertEqual(rows(b''), [])

    def test_an_unfinished_row_is_an_error(self):
        for output in (b'a', b'a\nb'):
            with self.subTest(output=output), self.assertRaises(AssertionError):
                rows(output)


@unittest.skipIf(shutil.which('cargo') is None, 'the Rust model needs cargo')
class RecipeModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        # Cargo writes a lock file beside the manifest, so keep it out of the checkout.
        # The copies stay siblings with the same names, as the path dependency requires.
        crates = Path(folder.name).resolve()
        for source in (CRATE, PARSER):
            shutil.copytree(source, crates / source.name, ignore=shutil.ignore_patterns('target', 'Cargo.lock'))
        crate = crates / CRATE.name
        target = Path(os.environ.get('CARGO_TARGET_DIR') or crate / 'target').resolve()
        build = subprocess.run(['cargo', 'build', '--offline', '--example', 'validate', '--target-dir', str(target),
                                '--manifest-path', str(crate / 'Cargo.toml')],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace')
        if build.returncode:
            raise RuntimeError(f'The Rust driver did not build:\n{build.stdout}')
        cls.driver = target / 'debug/examples/validate'

    def native(self, lines):
        """Return the raw answers of the Rust driver, one per line."""
        process = subprocess.run([str(self.driver)], input='\n'.join(lines).encode(), capture_output=True)
        self.assertEqual((process.returncode, process.stderr), (0, b''))
        answers = rows(process.stdout)
        self.assertEqual(len(answers), len(lines))
        return answers

    def compare(self, documents):
        """Require the outcome of Python for each document. Return the numbers accepted and rejected."""
        lines = [json.dumps(document) for document in documents]
        accepted = 0
        for line, answer in zip(lines, map(json.loads, self.native(lines))):
            with self.subTest(document=line):
                self.assertEqual(canonical(answer), canonical(expected(json.loads(line))))
            accepted += 'checked' in answer
        return accepted, len(lines) - accepted

    def test_valid_recipes_have_equal_defaults_and_values(self):
        self.assertEqual(self.compare([recipe(), full()]), (2, 0))

    def test_normalized_output_validates_again_without_a_change(self):
        first = self.native([json.dumps(document) for document in (recipe(), full(), extended(extension()))])
        normalized = [json.loads(answer)['checked'] for answer in first]
        self.assertEqual(self.compare(normalized), (len(normalized), 0))
        for value, answer in zip(normalized, self.native([*map(json.dumps, normalized)])):
            self.assertEqual(value['schema'], 1)
            self.assertEqual(canonical(json.loads(answer)['checked']), canonical(value))

    def test_every_field_rejects_the_same_replacements(self):
        document = full()
        documents = [*VALUES[1:]]
        for path in positions(document):
            documents.extend(changed(document, (path, item)) for item in VALUES)
        for path in [(), *positions(document)]:
            target = document
            for key in path:
                target = target[key]
            if isinstance(target, dict):
                documents.append(changed(document, ((*path, 'unknown'), None)))
            elif isinstance(target, list):
                documents.append(changed(document, (path, target + target[:1])))
        accepted, rejected = self.compare(documents)
        self.assertGreater(accepted, 50)
        self.assertGreater(rejected, 1000)

    def test_the_first_of_two_errors_is_the_same(self):
        choose, document = random.Random(1), full()
        paths, documents = list(positions(document)), []
        while len(documents) < 3000:
            changes = [(path, choose.choice(VALUES)) for path in choose.sample(paths, 2)]
            try:
                documents.append(changed(document, *changes))
            except (IndexError, KeyError, TypeError):
                pass  # The first change removed the position of the second.
        self.compare(documents)

    def test_text_boundaries(self):
        cases = {
            (*SYSTEM, 'name'): ['x' * 80, 'x' * 81, '\U0001F4DD' * 80, '\U0001F4DD' * 81, ' x ', '\u00a0x\u3000',
                                ' ' * 80 + 'x', '\u2003', 'a:b,c', 'e\u0301', '\u0301', '"\'\\'],
            (*SYSTEM, 'version'): ['1' * 40, '1' * 41, '0a.+-', 'a1', '1A', '1_', '1 ', '1\n', '\u0661'],
            (*BASE, 'repository'): ['/', '//x', 'x/y', './x', '/a b', '/a\r', '/a\0', ':/'],
            (*BASE, 'ref'): ['x' * 200, 'x' * 201, '\u00e9' * 200, '-x', 'x-', 'refs/tags/v1', 'a..b'],
            (*BASE, 'recipe'): ['x' * 512, 'x' * 513, '\u00e9' * 512, '/a', 'a/', 'a//b', './a', 'a/../b', '...', 'a\\b',
                                'a:b', 'a\x1f', 'a\x7f', 'a b'],
            (*SYSTEM, 'modules', 0): ['x' * 31, 'x' * 32, 'a_-9', '9a', '_a', '-a', 'aB', 'a.b'],
            (*SYSTEM, 'masked_services', 0): ['a' * 101 + '.service', 'a' * 102 + '.service', '.service', 'service',
                                              'a.service.socket', 'A@b_c-d.socket', '@a.service', 'a.timer',
                                              'a.service\n', 'a/b.service'],
            (*SYSTEM, 'hidden_launchers', 0): ['a' * 240 + '.desktop', 'a' * 241 + '.desktop', '_a.desktop',
                                               '-a.desktop', '.desktop', 'org.Example-1.desktop', 'a/b.desktop'],
            (*SYSTEM, 'hidden_application_packages', 0): ['ab=1', 'ab:i386', 'ab', 'a', 'AB'],
            (*SYSTEM, 'archive_areas', 0): ['non-free', 'non-free-firmware', 'universe', 'contrib'],
            (*MAIN, 'applications', 0): ['a', 'ab', 'a:amd64', 'ab:amd64', 'ab:arm64', 'ab:', 'ab=', 'ab=1:2.0~x+y_z-1',
                                         'ab:i386=1', 'ab=1=2', 'ab=1 ', '+ab', '1.+-', 'ab:i386:amd64', '=1'],
            (*CHAIN, 'outer'): ['a.b', 'a.b.c', 'a.b.c.d.e.f.g.h', 'a.b.c.d.e.f.g.h.i', 'a.B_-1.c', 'A.b.c', 'a.1b.c',
                                'a..c', 'a1.b.c.', 'a_.b.c', 'a.b.' + 'c' * 156, 'a.b.' + 'c' * 157,
                                'org.example.Inner'],
            (*CHAIN, 'exit_group'): ['x' * 128, 'x' * 129, 'A._:-', '.a', 'a/b'],
            ('packages', 'directory'): ['x' * 512, 'x' * 513, '/a', 'a/../b', 'a b'],
            ('packages', 'install', 0): ['ab', 'a', 'ab:arm64', 'ab=1:2~x', 'ab=', 'ab:i386=1'],
            ('packages', 'require_local', 0): ['ab', 'a', 'ab:arm64', 'ab=1:2~x', 'ab=', 'ab:i386=1'],
            ('packages', 'snapshots', 0, 'directory'): ['x' * 31, 'x' * 32, 'a/b', 'second'],
            ('packages', 'snapshots', 0, 'manifest_sha256'): ['a' * 63, 'a' * 65, 'A' * 64, 'g' * 64, 'a' * 64 + '\n',
                                                              '\u0661' * 32],
            (*REPOSITORY, 'id'): ['x' * 31, 'x' * 32, 'a.b', 'armored'],
            (*REPOSITORY, 'suite'): ['x' * 31, 'x' * 32, 'stable-updates', 'stable/updates', 'Stable'],
            (*REPOSITORY, 'components', 0): ['x' * 31, 'x' * 32, 'non-free', 'a b', 'extra'],
            (*REPOSITORY, 'packages', 0): ['ab', 'ab=1', 'ab:i386', 'a', 'armored-tool', 'example-player'],
            (*REPOSITORY, 'source_file'): ['a.sources', '9_.-.sources', '.sources', '_a.sources', 'A.sources',
                                           'a/b.sources', 'a.sources.sources', 'a.sources\n', 'a.list',
                                           'x' * 300 + '.sources'],
            (*REPOSITORY, 'keyring'): [KEYRINGS + name for name in (
                'a.gpg', 'a.asc', '9_.-.gpg', '.gpg', '_a.gpg', 'A.gpg', 'a/b.gpg', '../a.gpg', 'a.gpg.asc', 'a.gpg\n',
                'a.pgp', 'x' * 300 + '.gpg')] + ['a.gpg', '/etc/apt/keyrings/a.gpg'],
            (*KEY, 'fingerprint'): ['A' * size for size in (39, 40, 41, 63, 64, 65)] + [
                'a' * 40, 'G' * 40, '0123456789' * 4, 'A' * 39 + '\n', '\u0661' * 20],
            (*KEY, 'sha256'): ['a' * 63, 'a' * 65, 'A' * 64, 'g' * 64, 'a' * 64 + '\n'],
            ('repositories', 1, 'key', 'armored'): [
                ARMOR, ' ' + ARMOR, ARMOR[1:], ARMOR.lower(), ARMOR.replace('PUBLIC', 'PRIVATE'),
                *(ARMOR + letter * (65536 - len(ARMOR) + more) for letter in 'x\u00e9' for more in (0, 1))],
            ('repositories', 2, 'key', 'base64'): [
                # Padding, unused bits and foreign characters.
                'xg', 'xg=', 'xg===', 'xh==', 'x', 'x===', 'x=g=', 'xgA=', 'xgA', 'xgA==', 'xgB=', 'xgAA', 'xgAA=',
                'xgAA====', '=', '====', '=xg=', 'xg==xg==', 'xg=A', 'xg==\n', 'xg\n==', ' xg==', 'xg+/', 'xg-_',
                '\u00e9g==', '\u00e9\u00e9', 'x\0==',
                # The first byte, in both formats of OpenPGP packets.
                'xQ==', 'xw==', 'hg==', 'mA==', 'mQ==', 'mw==', 'lA==', 'nA==', 'GA==', 'Rg==', '/w==', 'AA==',
                'xgAA' * 16384, 'xgAA' * 16384 + 'x', 'xgAA' * 16385],
        }
        document = full()
        self.compare(changed(document, (path, item)) for path, items in cases.items() for item in items)

    def test_characters_follow_the_unicode_categories_of_python(self):
        # Assigned since Unicode 3.2, so every supported Python and rustc knows them.
        def sampled(point):
            return point % 101 == 0 and unicodedata.ucd_3_2_0.category(chr(point)) not in ('Cn', 'Co', 'Cs')

        # Private characters, and noncharacters that will never be assigned.
        points = {0xE000, 0xF8FF, 0xF0000, 0x100000, 0xFDD0, 0xFFFE, 0xFFFF, 0x1FFFE, 0x10FFFF, *range(0x250)}
        points.update(point for point in range(0x110000) if sampled(point)
                      or unicodedata.category(chr(point)) in ('Cc', 'Cf', 'Zl', 'Zp', 'Zs'))
        document = recipe()
        self.compare(changed(document, (path, f'a{chr(point)}b'))
                     for point in sorted(points) for path in ((*MAIN, 'title'), (*BASE, 'ref')))

    def test_list_limits(self):
        cases = {
            (*SYSTEM, 'modules'): (32, 'm{}'), (*SYSTEM, 'masked_services'): (64, 'm{}.service'),
            (*SYSTEM, 'hidden_launchers'): (256, 'm{}.desktop'), (*SYSTEM, 'hidden_autostart'): (256, 'm{}.desktop'),
            (*SYSTEM, 'hidden_application_packages'): (64, 'm{}'), (*MAIN, 'applications'): (2048, 'm{}'),
            (*MAIN, 'desktops'): (32, 'Desktop {}'),
            ('packages', 'install'): (2048, 'm{}'), ('packages', 'require_local'): (2048, 'm{}'),
            (*REPOSITORY, 'components'): (16, 'm{}'), (*REPOSITORY, 'packages'): (2048, 'm{}'),
        }
        document = recipe(packages={}, repositories=[repository('example')])
        self.assertEqual(self.compare(
            changed(document, (path, [name.format(number) for number in range(size)]))
            for path, (limit, name) in cases.items() for size in (limit, limit + 1)), (len(cases), len(cases)))

        def rows(snapshots, repositories):
            return recipe(repositories=[repository(f'r{number}') for number in range(repositories)], packages=dict(
                snapshots=[dict(directory=f's{number}', manifest_sha256='0' * 64) for number in range(snapshots)]))
        self.assertEqual(self.compare([rows(0, 0), rows(8, 32), rows(9, 32), rows(8, 33)]), (2, 2))

        def group(users, workspaces):
            rows = [workspace(f'w{number}') for number in range(workspaces)]
            return recipe(person('owner', *rows), *(person(f'p{number}', *rows, name=f'n{number}')
                                                    for number in range(1, users)))
        self.assertEqual(self.compare([group(16, 1), group(1, 32), group(2, 16)]), (3, 0))
        self.assertEqual(self.compare([group(17, 1), group(1, 33), group(3, 11)]), (0, 3))

    def test_identities_and_accounts_are_related_equally(self):
        main, child = workspace('main'), workspace('research')
        accepted = [
            recipe(person('owner', main, child), person('second', main, name='other')),
            recipe(person('games', main, child), person('mail', name='postgres')),
            recipe(person('o' * 31, main), person('p' * 20, main, workspace('w' * 31), name='other')),
            recipe(person('owner', main, workspace('a', workstation=True)),
                   person('second', main, workspace('a', workstation=True), name='other')),
        ]
        long = [workspace('w' * 15 + end) for end in 'ab']
        rejected = [
            recipe(person('owner'), person('owner', name='other')),
            recipe(person('owner'), person('second')),
            recipe(person('owner', name='other')),
            recipe(person('owner', main, main)),
            recipe(person('owner'), person('second', name='a'), person('third', name='a')),
            recipe(person('owner', main, child), person('second', name='owner-research')),
            recipe(person('second', name='owner-research'), person('owner', main, child)),
            recipe(person('owner', main, child, workspace('b', account='owner-research'))),
            # Derived names are cut to the same 31 characters.
            recipe(person('o' * 20, main, *long)),
            recipe(person('www', main, workspace('data'))),
            recipe(person('owner', installer=True, name='other')),
            recipe(person('owner'), person('second', administrator=True)),
            recipe(person('owner', main, *(workspace(name, workstation=True) for name in 'ab'))),
            changed(full(), (('confidential',), False)),
            changed(full(), ((*MAIN, 'vpn_chain'), full()['users'][0]['workspaces'][1]['vpn_chain'])),
        ]
        for name in ('user', *sorted(BASE_ACCOUNTS['trixie'])):
            rejected.append(recipe(person('owner'), person('second', name=name)))
            rejected.append(recipe(person('owner', main, workspace('research', account=name))))
        self.assertEqual(self.compare(accepted), (len(accepted), 0))
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_protection_policies_combine_equally(self):
        document = recipe(person('owner', workspace('main'), workspace('research')))
        self.compare(changed(document, *(((*place, name), item) for name, item in (
                ('password', password), ('home_encryption', encryption), ('on_leave', leave), ('workstation', station))))
            for place in (MAIN, CHILD) for password in ('none', 'home', 'separate') for encryption in ('none', 'fscrypt')
            for leave in ('keep', 'close') for station in (False, True))

    def test_urls_are_split_equally(self):
        hosts = [
            'example.invalid', 'EXAMPLE.invalid', '\u00e9.invalid', '%', 'a%b', 'a\\b', '',
            # Ports are not checked.
            'example.invalid:443', 'example.invalid:', 'example.invalid:port', ':443', 'a:b:c',
            # User names and passwords can be empty.
            '@', '@example.invalid', ':@example.invalid', 'git@example.invalid', 'git:@example.invalid',
            'git:x@example.invalid', 'GIT@example.invalid', 'other@example.invalid', ':x@example.invalid',
            'a@b@example.invalid', '@@example.invalid', 'git@', 'git@:22',
            # Brackets
            '[::1]', '[::1]:443', '[::1]:', '[::1]443', '[::1', '::1]', 'x[::1]', '[x]', '[]', '][', '[::1]]', '[[::1]]',
            '[::1]:[', '[::1][::1]', 'git@[::1]', '[::1]@example.invalid', '[]@example.invalid', '[]@::1',
            '[]@127.0.0.1', '[]@v1.x', ']@[::1', '[@::1]', '[@::1]:]',
            # Addresses
            '[127.0.0.1]', '[::]', '[:::]', '[:]', '[:1::2]', '[1::2:]', '[1::2::3]', '[12345::]', '[0000::]', '[::g]',
            '[::\u0661]', '[1:2:3:4:5:6:7:8]', '[1:2:3:4:5:6:7]', '[1:2:3:4:5:6:7:8:9]', '[1:2:3:4:5:6:7::]',
            '[::1:2:3:4:5:6:7]', '[1:2:3:4:5:6:7::8]', '[::1:2:3:4:5:6:7:8]', '[1:2:3:4:5:6:7:8::]',
            '[::ffff:127.0.0.1]', '[::ffff:127.0.0.01]', '[::127.0.0.256]', '[::127.0.0]', '[::127.0.0.1:1]',
            '[127.0.0.1::]', '[1:2:3:4:5:6:127.0.0.1]', '[1:2:3:4:5:6:7:127.0.0.1]', '[1:2:3:4:5::127.0.0.1]',
            '[1:2:3:4:5:6::127.0.0.1]', '[::+1]', '[::1 ]',
            '[fe80::1%eth0]', '[fe80::1%]', '[fe80::1%a%b]', '[%eth0]', '[fe80::1%\u00e9]', '[127.0.0.1%eth0]',
            '[v1.x]', '[V1.x]', '[v.x]', '[v1.]', '[v1]', '[vg.x]', '[v1F.a:b]', '[v1..]',
        ]
        urls = [scheme + '://' + host + end for scheme in ('https', 'ssh') for host in hosts for end in ('', '/a')]
        urls.extend(scheme + '://example.invalid' for scheme in (
            'http', 'git', 'file', 'HTTPS', 'Ssh', 'sshx', 'git+ssh', '1https', '-https', 'https ', '\u00e9', '', '/', '//',
            'https:', '\u017fsh'))
        urls.extend('https://example.invalid' + end for end in (
            '/', '///', '/a//', '?', '#', '/?', '/?/', '/?#', '/#?', '?a', '#a', '/a?b#c', '/#', '/##', '/a@b:c', '/[', '\\a',
            '/%zz', '/a b', '/\u00e9', '/\uff0f', '/\x7f', '/\x1f', '/\x85', '/\u2003', '/\u200b', '/\t', '\t', '?\t', '#\t'))
        urls.extend([
            'https:example.invalid', 'https:/example.invalid', 'https:///example.invalid', '//example.invalid', ':',
            '/srv/a://b', '//[://', '//a]b://', 'a://b://c', 'https://\\://example.invalid',
            # Python removes some characters before it splits.
            ' https://example.invalid', '\x01\x1f https://example.invalid', '\x7fhttps://example.invalid',
            '\u00a0https://example.invalid', 'ht\ttps://example.invalid', 'https://\texample.invalid',
            'https://gi\tt@example.invalid', 'ssh://gi\tt@example.invalid', 'https:/\t/example.invalid',
            'https://[::\t1]', '\thttps://example.invalid', 'https://\t', 'https://\x01',
        ])
        document = full()
        accepted, rejected = self.compare(changed(document, (path, url)) for url in urls for path in URLS)
        self.assertGreater(accepted, 100)
        self.assertGreater(rejected, 500)

    def test_accepted_line_separators_stay_within_one_answer(self):
        separators = '\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029'
        documents = [changed(recipe(), ((*BASE, 'repository'), f'{start}/a{separator}b'))
                     for start in ('/srv', 'https://example.invalid') for separator in separators]
        self.assertEqual(self.compare(documents), (len(documents), 0))

    def test_hosts_follow_the_compatibility_characters_of_python(self):
        documents, document = [], recipe()
        for point in range(0x80, 0x110000):
            character = chr(point)
            if unicodedata.normalize('NFKC', character) != character:
                documents.append(changed(document, ((*BASE, 'repository'), f'https://a{character}b')))
        accepted, rejected = self.compare(documents)
        self.assertGreater(accepted, 1000)
        self.assertGreater(rejected, 10)
        # The user name counts too, but not the path.
        self.compare(changed(full(), (path, url.format(character))) for character in '\uff0f\uff1f\uff03\uff20\uff1a\u2a74'
                     for url in ('ssh://{}@example.invalid', 'https://example.invalid:{}', 'https://example.invalid/{}')
                     for path in URLS)

    def test_malformed_urls_share_one_message_without_input(self):
        document = full()
        documents = [changed(document, (path, url)) for path in URLS for url in (
            'https://user:canary@[', 'https://canary]', 'https://[canary]', 'https://canary[::1]', 'https://[::1]canary',
            'https://[::1%canary%]', 'https://[vcanary]', 'https://user:canary\uff0f@example.invalid',
            'https://canary\u2100.invalid')]
        self.assertEqual(self.compare(documents), (0, len(documents)))
        self.assertEqual({*self.native([*map(json.dumps, documents)])}, {json.dumps({'error': MALFORMED},
                                                                                    separators=(',', ':'))})

    def test_repositories_own_distinct_names_equally(self):
        def named(name, **fields):
            return repository(name, packages=[f'{name}-package'], **fields)

        accepted = [
            [named('first'), named('second')],
            [named('first', source_file='second.sources'), named('third')],
            [named('first', keyring=f'{KEYRINGS}first.gpg'), named('second', keyring=f'{KEYRINGS}first.asc')],
            # An explicit name frees the default one.
            [named('karyo', source_file='other.sources')],
            [named('karyo-archive', keyring=f'{KEYRINGS}other.gpg')],
            [named('first', source_file='other.sources', keyring=f'{KEYRINGS}other.gpg'),
             named('second', source_file='first.sources', keyring=f'{KEYRINGS}first.asc')],
        ]
        rejected = [
            [named('first'), named('first')],
            [repository('first'), repository('second', packages=['other', 'first-tool'])],
            [named('first', source_file='second.sources'), named('second')],
            [named('second'), named('first', source_file='second.sources')],
            [named('first', source_file='a.sources'), named('second', source_file='a.sources')],
            [named('first', keyring=f'{KEYRINGS}a.gpg'), named('second', keyring=f'{KEYRINGS}a.gpg')],
            *([named('first', keyring=f'{KEYRINGS}second{end}'), named('second')] for end in ('.gpg', '.asc')),
            *([named('second'), named('first', keyring=f'{KEYRINGS}second{end}')] for end in ('.gpg', '.asc')),
            *([named(name)] for name in ('karyo', 'karyo-media', 'debian', 'karyo-archive', 'karyo-archive-keyring',
                                         'debian-archive-keyring')),
            *([named('first', source_file=f'{name}.sources')] for name in ('karyo', 'karyo-media', 'debian')),
            *([named('first', keyring=KEYRINGS + name)] for name in (
                'karyo-archive.gpg', 'karyo-archive-keyring.gpg', 'karyo-archive-keyring.asc',
                'debian-archive-keyring.gpg')),
        ]
        self.assertEqual(self.compare(recipe(repositories=rows) for rows in accepted), (len(accepted), 0))
        self.assertEqual(self.compare(recipe(repositories=rows) for rows in rejected), (0, len(rejected)))

    def test_repositories_choose_one_key_source_equally(self):
        sources = dict(url='https://packages.example.invalid/key.asc', armored=ARMOR, base64='xg==')
        documents = [recipe(repositories=[repository('example', key={'fingerprint': fingerprint, **{
                         name: sources[name] for name in names}})])
                     for fingerprint in ('A' * 40, 'canary') for size in range(4)
                     for names in itertools.combinations(sources, size)]
        self.assertEqual(self.compare(documents), (3, 13))

    def test_versions_conflict_equally_across_all_sections(self):
        document = recipe(
            person('owner', workspace('main'), workspace('research')), person('second', name='colleague'),
            packages={}, files=[dict(user='owner', workspace='main', target='settings.json', value=dict(text='Example'))],
            extensions=[dict(user='owner', workspace='main', package='other-tool', handler='org.example.Handler',
                             input='settings.json')])
        lists = [('packages', 'install'), ('packages', 'require_local'), (*MAIN, 'applications'),
                 (*CHILD, 'applications'), ('users', 1, 'workspaces', 0, 'applications')]
        extension = ('extensions', 0, 'package')

        def select(path, selector):
            return path, selector if path == extension else [selector]

        others = ['example-tool', 'example-tool=1', 'example-tool:i386=1', 'example-tool=2', 'example-tool:i386=2']
        pairs = list(itertools.combinations([*lists, extension], 2))
        self.assertEqual(self.compare(
            changed(document, select(first, 'example-tool=1'), select(second, other))
            for first, second in pairs for other in others), (3 * len(pairs), 2 * len(pairs)))
        self.assertEqual(self.compare(
            changed(document, (path, ['example-tool', 'example-tool:amd64=1:2.0', f'example-tool:i386={version}']))
            for path in lists for version in ('1:2.0', '1:2.1')), (len(lists), len(lists)))

    def test_versions_of_two_extensions_conflict_equally(self):
        other = dict(workspace='research', package='example-tool:i386=2')
        accepted = [extended(extension(package='example-tool=2'), extension(**other)),
                    extended(extension(), extension(**other))]
        rejected = [extended(extension(package='example-tool=1'), extension(**other))]
        self.assertEqual(self.compare(accepted), (len(accepted), 0))
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_absent_and_empty_extensions_and_output_are_equal(self):
        documents = [recipe(), recipe(extensions=[]), recipe(output={}), recipe(extensions=[], output={})]
        self.assertEqual(self.compare(documents), (len(documents), 0))
        for answer in self.native([*map(json.dumps, documents)]):
            checked = json.loads(answer)['checked']
            self.assertEqual((checked['extensions'], checked['output']), ([], {}))

    def test_extensions_have_exactly_the_known_fields(self):
        rejected = [extended(extensions=item) for item in (
            None, True, 'x', {}, {'0': extension()}, [None], ['x'], [[]], [{}])]
        rejected += [extended({key: item for key, item in extension().items() if key != name}) for name in extension()]
        rejected += [extended(extension(**{name: None})) for name in extension()]
        rejected += [extended(extension(command='x')), extended(extension(), None)]
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_extension_handlers(self):
        accepted = ['a.b.c', 'a.b.c.d.e.f', 'A1_.b_.C9', 'org.example.Handler', 'a.b.' + 'c' * 5000]
        rejected = ['', '.', 'a', 'a.b', 'a.b.c.d.e.f.g', '1a.b.c', 'a.1b.c', '_a.b.c', 'a._b.c', 'a..c', '.a.b.c', 'a.b.c.',
                    'a-b.c.d', 'a.b.c-d', 'a.b.c\n', ' a.b.c', 'a.b c.d', '\u00e9.b.c', 'a.b.\u0661', 'a:b.c.d', 'a.b.c()',
                    'a.b.c;d', 'a/b.c.d', '/usr/bin/example', 'python3 -m a.b.c', 1, ['a.b.c'], {'a': 'b'}]
        self.assertEqual(self.compare(extended(extension(handler=name)) for name in accepted), (len(accepted), 0))
        self.assertEqual(self.compare(extended(extension(handler=name)) for name in rejected), (0, len(rejected)))

    def test_extension_packages(self):
        accepted = ['ab', 'ab:amd64', 'ab:i386=1', 'ab=1:2~x+y_z-1']
        rejected = ['', 'a', 'AB', 'ab:', 'ab:arm64', 'ab=', 'ab=1 ', 'ab=1=2', '--install', 'ab cd', 'ab\n', '/a/b.deb', 1]
        self.assertEqual(self.compare(extended(extension(package=name)) for name in accepted), (len(accepted), 0))
        self.assertEqual(self.compare(extended(extension(package=name)) for name in rejected), (0, len(rejected)))

    def test_extension_inputs_are_files_of_the_same_workspace(self):
        accepted = [extended(extension()), extended(extension(input='folder/main.json')),
                    extended(extension(workspace='research')), extended(extension(user='second'))]
        rejected = [extended(extension(input=name)) for name in (
            'missing.json', 'settings', 'settings.json5', 'Settings.json', 'settings.json ', 'settings.json/a', 'folder',
            'main.json', 'folder/main', 'x' * 512, 'x' * 513, '', '/', '/settings.json', './settings.json', 'folder/',
            'folder//main.json', 'folder/../settings.json', 'folder\\main.json', 'a:b', 'settings.json\n', 1,
            # Builder writes this file, but the recipe does not provision it.
            '.config/karyo/desktops.json')]
        # Another workspace has this file.
        rejected += [extended(extension(input='folder/main.json', **scope))
                     for scope in (dict(workspace='research'), dict(user='second'))]
        rejected += [extended(extension(), files=[]), changed(extended(extension()), (('files',), DELETED))]
        self.assertEqual(self.compare(accepted), (len(accepted), 0))
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_extensions_require_a_workspace_of_the_same_user(self):
        rejected = [extended(extension(user=user, workspace=name)) for user, name in (
            ('second', 'research'), ('main', 'owner'), ('colleague', 'main'), ('stranger', 'main'), ('owner', 'missing'),
            ('Owner', 'main'), ('owner', 'main '), ('owner\n', 'main'), ('', 'main'), ('owner', ''), ('owner', 1))]
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_a_handler_occurs_once_per_workspace(self):
        accepted = [
            extended(extension(), extension(workspace='research'), extension(user='second')),
            extended(extension(), extension(handler='org.example.Other'), extension(handler='org.example.handler')),
        ]
        rejected = [
            extended(extension(), extension()),
            extended(extension(), extension(package='other-tool', input='folder/main.json')),
            extended(extension(), extension(workspace='research'), extension()),
        ]
        self.assertEqual(self.compare(accepted), (len(accepted), 0))
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_extension_limit(self):
        rows = [extension(handler=f'org.example.Handler{number}') for number in range(129)]
        self.assertEqual(self.compare([extended(*rows[:128]), extended(*rows), extended(*rows[:128], None)]), (1, 2))

    def test_the_first_error_of_an_extension_is_the_same(self):
        choices = dict(user=('owner', 'Owner', 'stranger'), workspace=('main', 'Main', 'missing'),
                       package=('example-tool', 'a'), input=('settings.json', '/a', 'missing.json'),
                       # The first repeats the handler of an earlier entry.
                       handler=('org.example.Handler', 'command', 'org.example.Other'))
        documents = [extended(extension(), dict(zip(choices, items))) for items in itertools.product(*choices.values())]
        self.assertEqual(self.compare(documents), (1, len(documents) - 1))

    def test_errors_of_the_last_sections_have_an_equal_order(self):
        faults = [(('users', 0, 'id'), 'Owner'), (('files',), None), (('extensions', 1), None),
                  (('output', 'signing_key'), 'A'), (('packages', 'install'), ['example-tool=1'])]
        document = extended(extension(package='example-tool=2'), extension(handler='org.example.Other'),
                            packages={}, output={})
        documents = [changed(document, *chosen) for size in range(len(faults) + 1)
                     for chosen in itertools.combinations(faults, size)]
        self.assertEqual(self.compare(documents), (1, len(documents) - 1))

    def test_output_names_one_complete_fingerprint(self):
        accepted = ['A' * 40, '0' * 40, '0123456789' * 4, 'ABCDEF0123' * 4]
        rejected = ['', *('A' * size for size in (8, 16, 39, 41, 64)), 'a' * 40, 'G' * 40, 'A' * 39 + 'a', 'A' * 40 + '\n',
                    'A' * 39 + '\n', ' ' + 'A' * 39, '0x' + 'A' * 38, 'AAAA ' * 8, '\u0661' * 20, '\u0661' * 40,
                    None, True, 1, [], ['A' * 40], {}]
        self.assertEqual(self.compare(recipe(output=dict(signing_key=key)) for key in accepted), (len(accepted), 0))
        self.assertEqual(self.compare(recipe(output=dict(signing_key=key)) for key in rejected), (0, len(rejected)))
        rejected = [None, True, 1, 'A' * 40, [], ['signing_key'], {'signing-key': 'A' * 40}, {'unknown': None},
                    {'signing_key': 'A' * 40, 'unknown': None}]
        self.assertEqual(self.compare(recipe(output=item) for item in rejected), (0, len(rejected)))

    def test_errors_of_related_values_never_repeat_them(self):
        documents = [
            extended(extension(user='canary')), extended(extension(workspace='canary')),
            extended(extension(input='canary')), extended(extension(handler='canary')),
            extended(extension(package='canary=')), extended(extension(canary='canary')),
            extended(*[extension(handler='org.example.canary')] * 2),
            extended(extension(package='canary=1'), extension(workspace='research', package='canary=2')),
            extended(extension(package='canary=1'), packages=dict(install=['canary=2'])),
            recipe(output=dict(signing_key='canary')), recipe(output=dict(canary='canary')),
        ]
        self.assertEqual(self.compare(documents), (0, len(documents)))
        for answer in self.native([*map(json.dumps, documents)]):
            self.assertNotIn('canary', answer)

    def test_errors_never_repeat_values_or_keys(self):
        document = full()
        documents = [changed(document, (path, item)) for path in positions(document)
                     for item in ('canary\0', {'canary': 'canary'}, ['canary\0'])]
        for answer in self.native([*map(json.dumps, documents), '{"canary": ', '"canary']):
            self.assertIn('error', json.loads(answer))
            self.assertNotIn('canary', answer)


if __name__ == '__main__':
    unittest.main()

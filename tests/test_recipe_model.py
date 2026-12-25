# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the partial Rust recipe model with Builder's Python validation.

All recipes here are synthetic. The Rust driver is built offline in a copy of the
crate and receives documents only through standard input.
"""
import copy
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unicodedata
import unittest

from karyo_builder.distribution_recipe import BASE_ACCOUNTS, validate_distribution

CRATE = Path(__file__).resolve().parents[1] / 'rust/recipe-model'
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

# One change per entry of UNCHECKED in the crate that Python rejects.
UNCHECKED = {
    'system.base.repository': ((*BASE, 'repository'), 'ftp://user:canary@example.invalid/source'),
    'packages': (('packages',), {'install': 'canary'}),
    'repositories': (('repositories',), 'canary'),
    'files': (('files',), ['canary']),
    'extensions': (('extensions',), ['canary']),
    'output': (('output',), {'canary': True}),
    'package version conflicts': (('users', 1, 'workspaces', 0, 'applications'), ['example-editor=2.0']),
}


def workspace(name, **fields):
    return dict(id=name, title='Title', **fields)


def person(name, /, *workspaces, **account):
    """A user, bound to the installer account unless given another."""
    return dict(id=name, account=account or {'installer': True}, workspaces=list(workspaces) or [workspace('main')])


def recipe(*users, **fields):
    """A recipe with required fields only, unless given others."""
    return dict(schema=1, system=dict(name='Example', version='1.0', base=dict(
        repository='https://code.example.invalid/base.git', ref='main', recipe='images/standard.json')),
        users=list(users) or [person('owner')], **fields)


def full():
    """A recipe with every checked field."""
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
        confidential=True)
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


def expected(document):
    """Reduce the outcome of Python to what the Rust model claims to check."""
    try:
        value = validate_distribution(document)
    except ValueError as error:
        return {'error': str(error)}
    base = value['system']['base']
    if '://' in base['repository']:
        base['repository'] = None
    return {'checked': {key: value[key] for key in ('confidential', 'system', 'users')}, 'unchecked': list(UNCHECKED)}


def canonical(value):
    """Unlike ==, distinguish true from 1."""
    return json.dumps(value, sort_keys=True)


@unittest.skipIf(shutil.which('cargo') is None, 'the Rust model needs cargo')
class RecipeModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        # Cargo writes a lock file beside the manifest, so keep it out of the checkout.
        crate = Path(folder.name).resolve() / 'crate'
        shutil.copytree(CRATE, crate, ignore=shutil.ignore_patterns('target', 'Cargo.lock'))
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
        answers = process.stdout.decode().splitlines()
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
        }
        document = recipe()
        self.assertEqual(self.compare(
            changed(document, (path, [name.format(number) for number in range(size)]))
            for path, (limit, name) in cases.items() for size in (limit, limit + 1)), (len(cases), len(cases)))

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

    def test_unchecked_rules_are_reported_and_never_returned(self):
        documents = [changed(full(), change) for change in UNCHECKED.values()]
        answers = self.native([json.dumps(document) for document in documents])
        for name, document, answer in zip(UNCHECKED, documents, answers):
            with self.subTest(rule=name):
                self.assertIn('error', expected(document))
                self.assertNotIn('canary', answer)
                self.assertEqual(json.loads(answer)['unchecked'], list(UNCHECKED))

    def test_errors_never_repeat_values_or_keys(self):
        document = full()
        documents = [changed(document, (path, item)) for path in positions(document)
                     for item in ('canary\0', {'canary': 'canary'}, ['canary\0'])]
        for answer in self.native([*map(json.dumps, documents), '{"canary": ', '"canary']):
            self.assertIn('error', json.loads(answer))
            self.assertNotIn('canary', answer)


if __name__ == '__main__':
    unittest.main()

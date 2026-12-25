# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the `files` section of the Rust recipe model with Builder's Python validation.

All recipes here are synthetic. Secrets are only references; none is resolved.
"""
import itertools
import json
import math
import random
import shutil
import struct
import unittest

from karyo_builder.distribution_recipe import validate_distribution
# Import the module, not its test case, so that its tests do not run twice.
import test_recipe_model as model

SCOPES = (('owner', 'main'), ('owner', 'research'), ('second', 'main'))
# Python's default limit for converting between text and integers.
DIGITS = 4300
# Keys that serde_json itself uses for numbers and raw values.
SENTINELS = ('$serde_json::private::Number', '$serde_json::private::RawValue')


def file(target, scope=SCOPES[0], /, **value):
    return dict(user=scope[0], workspace=scope[1], target=target, value=value or {'text': 'Example'})


def recipe(*files, **fields):
    main, research = model.workspace('main'), model.workspace('research')
    return model.recipe(model.person('owner', main, research), model.person('second', main, name='colleague'),
                        files=list(files), **fields)


def full():
    """A recipe with every source of files."""
    return recipe(
        file('.config/example/settings.json', json={'items': [1, None], 'enabled': True}),
        file('notes.txt', text='Example'),
        file('.config/example/settings.json', SCOPES[1], secret='service.settings', encoding='json'),
        file('token', SCOPES[2], secret='service.token'),
        confidential=True)


def outcome(document):
    try:
        return {'files': validate_distribution(document)['files']}
    except ValueError as error:
        return {'error': str(error)}


@unittest.skipIf(shutil.which('cargo') is None, 'the Rust model needs cargo')
class RecipeFilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(model.RecipeModelTest.doClassCleanups)
        model.RecipeModelTest.setUpClass()
        cls.model = model.RecipeModelTest()

    def compare(self, documents):
        """Require the outcome of Python for each document. Return the numbers accepted and rejected."""
        lines = [json.dumps(document) for document in documents]
        accepted = 0
        for line, answer in zip(lines, map(json.loads, self.model.native(lines))):
            valid = 'checked' in answer
            actual = {'files': answer['checked']['files']} if valid else answer
            with self.subTest(document=line):
                self.assertEqual(model.canonical(actual), model.canonical(outcome(json.loads(line))))
            accepted += valid
        return accepted, len(lines) - accepted

    def test_valid_files_have_equal_values_and_an_empty_default(self):
        self.assertEqual(self.compare([full(), recipe(), model.recipe()]), (3, 0))

    def test_every_field_rejects_the_same_replacements(self):
        document = full()
        paths = [path for path in model.positions(document) if path[0] == 'files']
        documents = [model.changed(document, (path, item)) for path in paths for item in model.VALUES]
        for path in paths:
            target = document
            for key in path:
                target = target[key]
            if isinstance(target, dict):
                documents.append(model.changed(document, ((*path, 'unknown'), None)))
        accepted, rejected = self.compare(documents)
        self.assertGreater(accepted, 50)
        self.assertGreater(rejected, 500)

    def test_the_first_of_two_errors_is_the_same(self):
        choose, document = random.Random(1), full()
        paths = [path for path in model.positions(document) if path[0] in ('files', 'confidential')]
        documents = []
        while len(documents) < 3000:
            changes = [(path, choose.choice(model.VALUES)) for path in choose.sample(paths, 2)]
            try:
                documents.append(model.changed(document, *changes))
            except (IndexError, KeyError, TypeError):
                pass  # The first change removed the position of the second.
        self.compare(documents)

    def test_sources_combine_equally(self):
        choices = {'text': ('', None), 'json': ('', None), 'secret': ('service.token', 'vpn_chains.a', None),
                   'encoding': ('text', 'json', 'yaml', None)}
        documents = []
        for size in range(len(choices) + 1):
            for names in itertools.combinations(choices, size):
                for items in itertools.product(*(choices[name] for name in names)):
                    for confidential in (True, False):
                        entry = file('a')
                        entry['value'] = dict(zip(names, items))
                        documents.append(recipe(entry, confidential=confidential))
        accepted, rejected = self.compare(documents)
        # Text and two JSON values in both modes; a secret with three encodings in one.
        self.assertEqual(accepted, 9)
        self.assertGreater(rejected, 100)

    def test_destination_boundaries(self):
        targets = ['x' * 512, 'x' * 513, '\u00e9' * 512, '\U0001F4DD' * 513, '', '/', '/a', 'a/', 'a//b', '.', './a',
                   '..', '../a', 'a/../b', 'a/..', '...', '..a', '~', '~/a', '$HOME/a', 'a\\b', 'a:b', 'a\0', 'a\n',
                   'a\x1f', 'a\x7f', 'a\u00a0', 'a b', ' ', '-a', '\u2215a',
                   # Only the exact path of the desktop list is reserved, not its siblings.
                   '.config/karyo/desktops.json', '.config/karyo/desktops.json/a', '.config/karyo', '.config',
                   '.config/karyo/desktops.jso', '.config/karyo/desktops.json5', '.config/karyo/other',
                   '.config/karyo2', '.confi', '.Config/karyo', 'a/.config/karyo/desktops.json']
        accepted, rejected = self.compare(recipe(file(target)) for target in targets)
        self.assertGreater(accepted, 10)
        self.assertGreater(rejected, 15)

    def test_overlaps_are_found_in_every_order(self):
        targets = ('a', 'a/b', 'a/b/c', 'a/bc', 'a/b.c', 'ab', 'A', 'b/a', '.config', '.config/karyo/a',
                   '.config/karyo/desktops.json', '.config/karyo/desktops.jsonl')
        accepted, rejected = self.compare(recipe(file(one), file(other))
                                          for one, other in itertools.product(targets, repeat=2))
        self.assertGreater(accepted, 50)
        self.assertGreater(rejected, 50)
        self.assertEqual(self.compare(recipe(file('a', one), file(target, other))
                                      for one, other in itertools.permutations(SCOPES, 2)
                                      for target in ('a', 'a/b')), (12, 0))

        # Several conflicts at once: the message depends on the order of the entries.
        choose = random.Random(2)
        self.compare(recipe(*(file(choose.choice(targets), choose.choice(SCOPES)) for _ in range(choose.randint(3, 8))))
                     for _ in range(2000))

    def test_conflicts_name_positions(self):
        cases = {
            ('b', '.config/karyo'): 'files[1].target and workspace.desktops',
            ('b', 'a/b', 'a/c', 'a'): 'files[3].target and files[1].target',
        }
        for targets, places in cases.items():
            answer, = self.model.native([json.dumps(recipe(*map(file, targets)))])
            self.assertEqual(json.loads(answer), {'error': f'Conflicting file destinations: {places}'})

    def test_destinations_require_a_workspace_of_the_same_user(self):
        accepted = [recipe(file('a', scope)) for scope in SCOPES]
        rejected = [recipe(file('a', scope)) for scope in (
            ('second', 'research'), ('main', 'owner'), ('colleague', 'main'), ('owner', 'owner-research'),
            ('Owner', 'main'), ('owner', 'main '), ('owner', ''), ('', 'main'), ('owner\n', 'main'))]
        # The scope is checked before the destination and the value.
        rejected.append(recipe(file('/a', ('second', 'research'), secret='')))
        self.assertEqual(self.compare(accepted), (len(accepted), 0))
        self.assertEqual(self.compare(rejected), (0, len(rejected)))

    def test_secret_references(self):
        accepted = ['a', 'a.b', 'a_-9.b', 'x' * 31, 'a.' * 300 + 'a', 'a.vpn_chains', 'vpn_chains_a', 'vpn-chains.a']
        rejected = ['', '.', '.a', 'a.', 'a..b', 'A', 'a.B', '1a', 'a.1', '_a', 'x' * 32, 'a.' + 'x' * 32, 'a b', 'a/b',
                    'a\n', 'a\n.b', '\u00e9', 'vpn_chains', 'vpn_chains.owner.research', 'vpn_chains.', ['a'],
                    {'a': 'b'}]
        self.assertEqual(self.compare(recipe(file('a', secret=name)) for name in accepted), (len(accepted), 0))
        self.assertEqual(self.compare(recipe(file('a', secret=name)) for name in rejected), (0, len(rejected)))
        self.assertEqual(self.compare(recipe(file('a', secret=name), confidential=False)
                                      for name in accepted + rejected), (0, len(accepted + rejected)))

    def test_literal_values_are_kept(self):
        nested = 'end'
        for number in range(40):
            nested = [nested] if number % 2 else {'next': nested}
        texts = ['', ' ', 'a\0b', 'a\r\nb\n', '\ufeffa', '\U0001F4DD', '{"json": null}', 'x' * 70000]
        values = [*texts, None, True, False, 0, -1, 2**53 + 1, 2**64 - 1, -2**63, 1.0, 0.5, 1e-07, 1e+16, [], {},
                  [None], nested, {'text': 'a', 'secret': 'vpn_chains.a', 'encoding': 'x'}, {'': None, 'z': 1, 'a': 2}]
        documents = [recipe(file('a', text=text)) for text in texts] + [recipe(file('a', json=item)) for item in values]
        self.assertEqual(self.compare(documents), (len(documents), 0))

    def exact(self, values):
        """Require each embedded value back with the same types, digits, signs and order of keys."""
        documents = [recipe(file('a', json=value)) for value in values]
        self.assertEqual(self.compare(documents), (len(values), 0))
        for value, answer in zip(values, self.model.native([*map(json.dumps, documents)])):
            line = json.dumps(value)
            with self.subTest(value=line[:80]):
                # Unlike the canonical form, this text depends on the order of keys.
                self.assertEqual(json.dumps(json.loads(answer)['checked']['files'][0]['value']['json']), line)

    def test_integers_in_embedded_json_are_exact(self):
        choose, widest = random.Random(3), 10**DIGITS - 1
        numbers = [0, 2**53 + 1, 2**63, 2**64 - 1, 2**64, 2**64 + 1, 10**30, 2**128, widest, 10**(DIGITS - 1)]
        numbers += [choose.getrandbits(choose.randint(1, 14000)) for _ in range(100)]
        numbers += [-number for number in numbers]
        self.exact([*numbers, [2**64, {'a': [-2**64, {'b': widest}]}, None]])

    def test_floats_in_embedded_json_are_exact(self):
        choose = random.Random(4)
        numbers = [0.0, 1.0, 0.1, 1e16, 1e22, 1e23, 1e-07, 5e-324, 2.225073858507201e-308, 2.2250738585072014e-308,
                   1.7976931348623157e308, float(2**53), float(2**64), 1e300]
        while len(numbers) < 2000:
            number, = struct.unpack('<d', choose.randbytes(8))
            if math.isfinite(number):
                numbers.append(number)
        numbers += [-number for number in numbers]
        self.exact([*numbers[:20], -0.0, numbers, {'zero': [-0.0, 0.0, 0]}])

    def test_keys_in_embedded_json_are_arbitrary_and_ordered(self):
        values = [{'z': 1, 'a': 2, '': 3, 'm': {'b': None, 'a': None}}, {'json': 2**64, 'text': 'a', 'value': {}},
                  {'files': [{'value': {'json': 2**64}}]}, {'<<': {'a': 1}, '~': 1, 'null': 2, '1': 3, '\u00e9\n': 4}]
        for key in SENTINELS:
            for item in ('1', '[1]', '[', 'x', '', 1, 2**64, -0.0, None, [], {}, {key: '1'}):
                values += [{key: item}, {key: item, 'a': 1}, {'a': 1, key: item}, [{'a': {key: item}}]]
        values += [dict.fromkeys(SENTINELS, '1'), dict.fromkeys(reversed(SENTINELS), '1'), [*SENTINELS]]
        self.exact(values)

    def test_numbers_without_an_exact_form_are_refused(self):
        template = json.dumps(recipe(file('a', json='NUMBER')))
        for number, message in (('7' * (DIGITS + 1), 'YAML integer exceeds its limit'),
                                ('-' + '7' * (DIGITS + 1), 'YAML integer exceeds its limit'),
                                ('7e999', 'YAML values must be finite JSON-compatible data')):
            answer, = self.model.native([template.replace('"NUMBER"', number)])
            self.assertEqual(json.loads(answer), {'error': message})

    def test_file_limit(self):
        files = [file(f'f{number}', SCOPES[number % 3]) for number in range(513)]
        self.assertEqual(self.compare([recipe(*files[:512]), recipe(*files), recipe(*files[:512], None)]), (1, 2))

    def test_errors_never_repeat_values_or_keys(self):
        document = full()
        documents = [model.changed(document, (path, item)) for path in model.positions(document) if path[0] == 'files'
                     for item in ('canary', 'canary\0', {'canary': 'canary'}, ['canary\0'])]
        documents += [
            recipe(file('canary'), file('canary/canary')),
            recipe(file('.config/karyo/desktops.json/canary')),
            recipe(file('a', secret='vpn_chains.canary')),
            recipe(file('a', secret='canary'), confidential=False),
            recipe(file('a', secret='canary', encoding='canary')),
            recipe(file('a', text='canary', json='canary')),
            recipe(file('a', text='canary', encoding='text')),
        ]
        errors = [answer for answer in self.model.native([*map(json.dumps, documents)])
                  if 'error' in json.loads(answer)]
        self.assertGreater(len(errors), 60)
        for answer in errors:
            self.assertNotIn('canary', answer)


if __name__ == '__main__':
    unittest.main()

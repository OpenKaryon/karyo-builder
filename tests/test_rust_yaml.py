# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the Rust YAML loader with the Python one that Builder uses.

The driver is a Cargo example of rust/distribution-recipe. It is compiled from a
copy, so that Cargo leaves no lock file in the checkout.
"""
import json
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import tempfile
import unittest

from karyo_builder.configuration_yaml import MAX_BYTES, MAX_DEPTH, MAX_SCALAR, load_yaml

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / 'rust/distribution-recipe'
CORPUS = json.loads((ROOT / 'tests/fixtures/configuration/yaml_corpus.json').read_text(encoding='utf-8'))
# Documents that earlier versions of the Rust loader refused.
CLOSED_GAPS = [text for texts in CORPUS['closed_gaps'].values() for text in texts]
FOCUSED = CORPUS['focused']
PARTS = ('\t', ' ', '\n', '\r', '\n ', ':', ': ', '?', '? ', '-', '- ', ',', '[', ']', '{', '}', '#', ' #', '"',
         "'", '\\', '|', '>', '%', '=', '~', '<<', '0', '.', 'e', '---', '...', '\u0085', '\ufeff', '\\ud83d')
REJECTED = object()


def variants(source, texts, parts, count):
    """Return documents that differ from the texts in up to three places."""
    documents = []
    for _ in range(count):
        text = source.choice(texts)
        for _ in range(source.randint(1, 3)):
            start = source.randint(0, len(text))
            end = min(len(text), start + source.choice((0, 0, 1, 3)))
            text = text[:start] + source.choice(parts + ('',)) + text[end:]
        documents.append(text)
    return documents


def tagged(value):
    """Mark numbers and mappings like the driver does."""
    if isinstance(value, dict):
        return {'map': [[key, tagged(child)] for key, child in value.items()]}
    if isinstance(value, list):
        return [tagged(child) for child in value]
    if type(value) is int:
        return {'int': str(value)}
    if type(value) is float:
        return {'float': struct.pack('>d', value).hex()}
    return value


def python(raw):
    try:
        return tagged(load_yaml(raw))
    except (ValueError, OverflowError):
        # Python versions differ in the exception for escapes such as \UFFFFFFFF.
        return REJECTED


@unittest.skipIf(shutil.which('cargo') is None, 'the comparison needs cargo')
class RustYamlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        shutil.copytree(CRATE, root / 'crate', ignore=shutil.ignore_patterns('target', 'Cargo.lock'))
        target = os.environ.get('CARGO_TARGET_DIR') or root / 'target'
        process = subprocess.run(
            ['cargo', 'build', '--offline', '--example', 'yaml_driver', '--manifest-path',
             root / 'crate/Cargo.toml', '--target-dir', target, '--message-format', 'json-render-diagnostics'],
            capture_output=True, text=True)
        if process.returncode:
            if 'no matching package named `yaml-rust2` found' in process.stderr:
                raise unittest.SkipTest('the comparison needs the packaged crate yaml-rust2 0.10')
            raise RuntimeError(f'The driver does not compile:\n{process.stderr}')
        messages = map(json.loads, process.stdout.splitlines())
        [cls.driver] = [message['executable'] for message in messages if message.get('executable')]

    def rust(self, documents):
        """Return the value or REJECTED for each document."""
        process = subprocess.run([self.driver], capture_output=True, timeout=600,
                                 input=b''.join(b'%d\n%s' % (len(raw), raw) for raw in documents))
        # A contained panic would still leave a message here.
        self.assertEqual((process.returncode, process.stderr), (0, b''))
        results = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(len(results), len(documents))
        return [result['value'] if 'value' in result else REJECTED for result in results]

    def compare(self, documents, *, accepted=None):
        """Expect equal results, and all of one kind if the caller knows it."""
        documents = [raw.encode() if isinstance(raw, str) else raw for raw in documents]
        for raw, result in zip(documents, self.rust(documents)):
            with self.subTest(raw=raw[:200], size=len(raw)):
                expected = python(raw)
                if accepted is not None:
                    self.assertEqual(expected is not REJECTED, accepted, 'Python')
                self.assert_same(result, expected)

    def assert_same(self, result, expected):
        if REJECTED in (result, expected):
            self.assertEqual(result is REJECTED, expected is REJECTED,
                             'only Python accepts this' if result is REJECTED else 'only Rust accepts this')
        else:
            self.assertEqual(result, expected)

    def test_accepted_documents_have_equal_values(self):
        self.compare(CORPUS['accepted'], accepted=True)

    def test_rejected_documents(self):
        self.compare(CORPUS['rejected'], accepted=False)

    def test_closed_gaps_have_equal_values(self):
        self.compare(CLOSED_GAPS, accepted=True)

    def test_focused_documents(self):
        # These are not in the lists above, because that would change all variants of them.
        self.compare(FOCUSED['accepted'], accepted=True)
        self.compare(FOCUSED['rejected'], accepted=False)

    def test_directives(self):
        end = b'\n---\na: 1\n'
        self.compare([b'%YAML 1.1' + end, b'%YAML 1.2 # comment' + end, b'%FOO bar' + end,
                      b'%TAG !e! tag:example.invalid,2000:' + end, b'%YAML 1.' + b'1' * 4300 + end], accepted=True)
        invalid = [b'%TAG !e! ta#xample.invalid,2000:' + end, b'%YAML 1' + end, b'%YAML 1.x' + end,
                   b'%YAML 1.1 x' + end, b'%YAML 1.1#x' + end, b'%YAML 1.' + b'1' * 4301 + end]
        self.compare(invalid, accepted=False)

    def test_all_line_breaks_in_each_context(self):
        texts = CORPUS['accepted'] + CORPUS['rejected'] + CLOSED_GAPS + FOCUSED['accepted'] + FOCUSED['rejected']
        self.compare([text.replace('\n', line_break) for text in texts if '\n' in text
                      for line_break in ('\r', '\r\n', '\u0085', '\u2028', '\u2029', '\n\u2028', '\u2029\n')])

    def test_many_directives_and_reserved_characters(self):
        # Two tokens for the stream, one for the start marker and one for the scalar.
        self.assert_limit(['%A\n' * 49996 + '--- a'], ['%A\n' * 49997 + '--- a'])
        private = ''.join(map(chr, range(0xe000, 0xf900)))
        self.compare([f'"\t{private}\\ud83d\\ude00"', f"'{private}\t\n\tx'", f'|\n  {private}\t\n'], accepted=True)

    def test_json_documents(self):
        value = {'\U0001F4DD': ['Notes \U0001F4DD', '\U0001F600\U0001F680', '\u041f\u00e9', '\ufeffx', '\x00\x1f\x7f'],
                 'text': ['', ' ', 'a: b', '# c', '\\ud83d', "it's", '"', '\\', 'a\nb\r\n', '\t', '\u2028\u2029\x85'],
                 'numbers': [0, -1, 10 ** 30, 0.1, -0.0, 1e-07, 1e22, 1.7976931348623157e308, 5e-324],
                 'other': [None, True, False, {}, [], [[]], [{}], {'': {'a': []}}]}
        documents = [json.dumps(value, **options) for options in (
            {}, {'indent': 2}, {'separators': (',', ':')}, {'sort_keys': True, 'indent': 1})]
        self.compare(documents, accepted=True)
        value = {'\U0001F4DD': 'Notes \U0001F4DD \u041f\u00e9 \ud55c\uae00', 'x': ['\ue83d', '\uffee']}
        self.compare([json.dumps(value, ensure_ascii=False, indent=2)], accepted=True)

    def test_number_like_scalars_in_each_context(self):
        texts = ('0', '-0', '1e5', '1.0E-3', '1e', '1.e1', '--1', '+1', '01', '1_0', '1:2', '0o7',
                 '.5', '.inf', '-.INF', '+.nan', '.nan', '1e400', '-1e400', '1e-400', '~', '=', '<<', 'null', 'true')
        self.compare([form % text for text in texts for form in ('%s', 'a: %s', '- %s\n', '{"a": %s}', '"%s"')])

    def test_encodings(self):
        self.compare([b'a: \xff', b'a: \xc0\xaf', b'a: \xed\xa0\xbd\xed\xb2\x9d', b'a: \xf4\x90\x80\x80', b'a: \xe2\x82',
                      b'a: \x00', b'\x00', 'a: 1'.encode('utf-16'), 'a: 1'.encode('utf-32'), b'\xff\xfe'],
                     accepted=False)

    def assert_limit(self, accepted, rejected):
        self.compare(accepted, accepted=True)
        self.compare(rejected, accepted=False)

    def test_byte_limit(self):
        self.assert_limit([b'#' + b'x' * (MAX_BYTES - 1)], [b'#' + b'x' * MAX_BYTES])

    def test_token_limit(self):
        # Each count is the largest one within the limit for this kind of document.
        kinds = ((24998, lambda count: '[' + '1,' * count + ']'),
                 (24998, lambda count: '- 1\n' * count),
                 (24996, lambda count: 'a:\n' + '- 1\n' * count),
                 (12499, lambda count: ''.join(f'k{index}: 1\n' for index in range(count))),
                 (9999, lambda count: '[' + 'a: 1,' * count + ']'))
        self.assert_limit([kind(count) for count, kind in kinds],
                          [kind(count + 1) for count, kind in kinds] + ['---\n[' + '1,' * 24998 + ']'])

    def test_depth_limit(self):
        kinds = (lambda depth: '[' * depth + ']' * depth,
                 lambda depth: '{"a":' * depth + '1' + '}' * depth,
                 lambda depth: '[a: ' * depth + '1' + ']' * depth,
                 lambda depth: '- ' * depth + 'a',
                 lambda depth: ''.join(' ' * level + 'a:\n' for level in range(depth)) + ' ' * depth + 'b')
        self.assert_limit([kind(MAX_DEPTH) for kind in kinds], [kind(MAX_DEPTH + 1) for kind in kinds])

    def test_scalar_limit(self):
        pair = r'\ud83d\ude00'
        kinds = (lambda length: 'a' * length,
                 lambda length: 'a: ' + '\u00e9' * length,
                 lambda length: '"' + 'a' * length + '"',
                 lambda length: '"' + 'a' * (length - 2) + pair + '"',
                 lambda length: 'a: |\n  ' + 'a' * (length - 1) + '\n')
        self.assert_limit([kind(MAX_SCALAR) for kind in kinds], [kind(MAX_SCALAR + 1) for kind in kinds])

    def test_key_length_limit(self):
        kinds = ('%s: 1', '{%s: 1}', '[%s: 1]')
        for size, key in ((1024, 'a'), (1022, '"a"')):
            self.assert_limit([kind % key.replace('a', 'a' * size) for kind in kinds],
                              [kind % key.replace('a', 'a' * (size + 1)) for kind in kinds])

    def test_integer_limit(self):
        self.assert_limit(['9' * 4300, '-' + '9' * 4300], ['9' * 4301, '-' + '9' * 4301])

    def test_small_changes_have_equal_results(self):
        """Search for unknown differences in reproducible variants of the corpus."""
        texts = CORPUS['accepted'] + CORPUS['rejected'] + CLOSED_GAPS
        self.compare(variants(random.Random(20261225), texts, PARTS, 6000))

    def test_small_changes_of_focused_documents_have_equal_results(self):
        texts = FOCUSED['accepted'] + FOCUSED['rejected'] + CLOSED_GAPS
        parts = PARTS + ('\u2028', '\u2029', '\\\n', '\\\t', '&', '*', '!', '!!str ', '%FOO\n', '%TAG ! x\n', '\n---\n',
                         '\n...\n', '|+\n', '>-\n', '\n  ', '\n\n', "''", '""', 'a', 'a: ', '\\U0000', '\\x4', '@', '`')
        self.compare(variants(random.Random(20261226), texts, parts, 6000))

    def test_diagnostics_omit_the_input(self):
        marker = b'SYNTHETIC_CONFIGURATION_VALUE'
        documents = [form % marker for form in (
            b'key: [%s', b'*%s', b'"\\ud83d%s"', b'{%s: .nan}', b'@%s', b'&%s a', b'!%s a', b'%%%s\n', b'%%%s bar\na',
            b'%%TAG !%s x\n---\n', b'%%TAG !e! %%%s\n---\n', b'|%s\n', b'"\\%s"', b'? [%s]', b"'%s\n--- '")]
        documents.append(marker + b': 1\n' + marker + b': 2')
        process = subprocess.run([self.driver], capture_output=True, timeout=60,
                                 input=b''.join(b'%d\n%s' % (len(raw), raw) for raw in documents))
        self.assertEqual(process.stdout.count(b'"error"'), len(documents))
        self.assertNotIn(marker, process.stdout + process.stderr)


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: GPL-3.0-or-later
import json
import unittest
import yaml
from karyo_builder.configuration_yaml import load_yaml


class ConfigurationYamlTest(unittest.TestCase):
    def test_labels_dates_unicode_and_json_are_data(self):
        value = load_yaml('schema: 1\nlabel: on\ndate: 2026-01-01\nname: Пример\nenabled: true\n'.encode())
        self.assertEqual(value, {'schema':1,'label':'on','date':'2026-01-01','name':'Пример','enabled':True})
        self.assertEqual(load_yaml(b'{"schema":1,"values":["a",false,null]}'), {'schema':1,'values':['a',False,None]})

    def test_ambiguous_or_executable_documents_are_not_accepted(self):
        for raw in (b'a: 1\na: 2', b'key: &x [1]\nother: *x', b'key: !!python/object:example {}',
                    b'key: .nan', b'---\na: 1\n---\nb: 2', b'? [a,b]\n: value'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                load_yaml(raw)

    def test_numbers_match_the_json_grammar(self):
        for text in ('0', '-0', '42', '-7', '0.5', '-0.0', '1e-07', '1E5', '1e+3', '-2.50e10', '0e0'):
            for raw in (text, '{"value":' + text + '}', 'value: ' + text):
                with self.subTest(raw=raw):
                    value = load_yaml(raw.encode())
                    # repr distinguishes integers, floats and negative zero.
                    self.assertEqual(repr(value['value'] if isinstance(value, dict) else value),
                                     repr(json.loads(text)))

    def test_other_number_like_scalars_stay_text(self):
        for text in ('22:30', '22:30:15', '1:30.5', '0755', '-0755', '007', '00.5', '0x1F', '0b11',
                     '1_000', '+1', '.5', '1.', '1e', '2026-01-01', '1.2.3'):
            with self.subTest(text=text):
                self.assertEqual(load_yaml(('value: ' + text).encode()), {'value': text})

    def test_json_escaped_characters_match_their_literal_form(self):
        expected = {'\U0001F4DD': ['Notes \U0001F4DD', '\U0001F600\U0001F680', '\u041f\u00e9', '\ufeffx']}
        escaped = json.dumps(expected)
        self.assertIn('\\ud83d\\udcdd', escaped)
        self.assertEqual(load_yaml(escaped.encode()), expected)
        self.assertEqual(load_yaml('value: "Notes \U0001F4DD"'.encode()), {'value': 'Notes \U0001F4DD'})

    def test_unpaired_surrogate_escapes_are_rejected(self):
        for text in (r'"\ud83d"', r'"\udcdd"', r'"\udcdd\ud83d"', r'"\ud83d text"', r'{"\ud83d": 1}'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'Invalid data-only'):
                load_yaml(text.encode())

    def test_plain_equals_sign_is_text(self):
        self.assertEqual(load_yaml(b'operator: =\nvalues: [=, "=", ==]'), {'operator': '=', 'values': ['=', '=', '==']})

    def test_nonfinite_numbers_are_rejected(self):
        for text in ('.nan', '.NaN', '.inf', '-.inf', '+.INF', '1e999', '-1.0e+999'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                load_yaml(('value: ' + text).encode())

    def test_global_loader_is_unchanged(self):
        self.assertEqual(yaml.safe_load('[22:30, 0755, on]'), [1350, 493, True])
        self.assertEqual(yaml.safe_load('1e-07'), '1e-07')

    def test_parser_error_omits_input_values(self):
        marker='SYNTHETIC_CONFIGURATION_VALUE'
        with self.assertRaises(ValueError) as caught:
            load_yaml(('key: ['+marker).encode())
        self.assertNotIn(marker,str(caught.exception))

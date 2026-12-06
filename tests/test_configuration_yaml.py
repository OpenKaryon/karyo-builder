# SPDX-License-Identifier: GPL-3.0-or-later
import unittest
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

    def test_parser_error_omits_input_values(self):
        marker='SYNTHETIC_CONFIGURATION_VALUE'
        with self.assertRaises(ValueError) as caught:
            load_yaml(('key: ['+marker).encode())
        self.assertNotIn(marker,str(caught.exception))

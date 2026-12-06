# SPDX-License-Identifier: GPL-3.0-or-later
import json
import unittest
from karyo_builder.distribution_recipe import parse_distribution, summary


def configuration():
    return {'schema':1,'system':{'name':'Example','version':'0.1.0',
            'base':{'repository':'https://code.example.invalid/distribution.git','ref':'main','recipe':'images/standard.json'}},
            'users':[{'id':'owner','account':{'installer':True},'workspaces':[
                {'id':'primary','title':'Primary','applications':['chromium'],'desktops':['Main','Notes']},
                {'id':'research','title':'Research','password':'separate','home_encryption':'fscrypt','on_leave':'close'}]}]}


class DistributionRecipeTest(unittest.TestCase):
    def test_repository_runtime_source_owner_is_explicit(self):
        value=configuration()
        value['repositories']=[{'id':'tools','uri':'https://packages.example.invalid/tools',
            'suite':'stable','components':['main'],'packages':['example-tool'],
            'key':{'url':'https://packages.example.invalid/key.asc','fingerprint':'A'*40}}]
        row=value['repositories'][0]
        parsed=parse_distribution(json.dumps(value).encode())
        self.assertEqual(parsed['repositories'][0]['runtime_source'],'managed')
        row['runtime_source']='package'
        parsed=parse_distribution(json.dumps(value).encode())
        self.assertEqual(parsed['repositories'][0]['runtime_source'],'package')
        row['runtime_source']='unknown'
        with self.assertRaises(ValueError):parse_distribution(json.dumps(value).encode())

    def test_workspace_hierarchy_and_protection_are_explicit(self):
        value=parse_distribution(json.dumps(configuration()).encode())
        self.assertEqual(value['users'][0]['workspaces'][1]['account'],'owner-research')
        self.assertEqual(summary(value)['desktops'],3)
        self.assertTrue(value['confidential'])

    def test_unsupported_policy_is_rejected_before_fetch(self):
        for field,item in [('password','unknown'),('on_leave','unknown'),('home_encryption','unknown')]:
            value=configuration();value['users'][0]['workspaces'][1][field]=item
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_distribution(json.dumps(value).encode())
        value=configuration();value['system']['command']='unsupported'
        with self.assertRaises(ValueError):parse_distribution(json.dumps(value).encode())

    def test_secrets_and_handlers_require_declared_destinations(self):
        value=configuration();value['files']=[{'user':'owner','workspace':'research','target':'.config/example/settings.json',
            'value':{'secret':'service.settings','encoding':'json'}}]
        value['extensions']=[{'user':'owner','workspace':'research','package':'example-client','handler':'org.example.Input',
                              'input':'.config/example/settings.json'}]
        parsed=parse_distribution(json.dumps(value).encode())
        self.assertEqual(summary(parsed)['extensions'],1)
        value['confidential']=False
        with self.assertRaises(ValueError):parse_distribution(json.dumps(value).encode())

    def test_independent_users_and_accounts_cannot_collide(self):
        value=configuration();value['users'].append({'id':'second','account':{'name':'researcher'},
            'workspaces':[{'id':'primary','title':'Primary'}]})
        self.assertEqual(summary(parse_distribution(json.dumps(value).encode()))['users'],2)
        value['users'][1]['account']['name']='owner-research'
        with self.assertRaises(ValueError):parse_distribution(json.dumps(value).encode())

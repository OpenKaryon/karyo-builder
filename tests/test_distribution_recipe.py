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
    def test_chain_is_opt_in_and_requires_an_aware_consumer(self):
        from karyo_builder.distribution_prepare import runtime_plan

        value = configuration()
        def compile_plan():
            return runtime_plan(parse_distribution(json.dumps(value).encode()))

        self.assertEqual(compile_plan()['schema'], 1)
        chain = dict(outer='org.example.Outer', inner='org.example.Inner', exit_group='egress-1')
        value['users'][0]['workspaces'][1]['vpn_chain'] = chain
        plan = compile_plan()
        self.assertEqual(plan['schema'], 2)
        primary, child = plan['users'][0]['workspaces']
        self.assertNotIn('vpn_chain', primary)
        self.assertEqual(child['vpn_chain'], dict(chain, outer_loss='block'))
        chain['outer_loss'] = 'direct-inner-only'
        self.assertEqual(compile_plan()['users'][0]['workspaces'][1]['vpn_chain'], chain)

    def test_only_a_protected_child_can_request_host_inputs(self):
        for index, confidential, leak in [(0, True, False), (1, False, False), (1, True, True)]:
            value = configuration()
            value['confidential'] = confidential
            value['users'][0]['workspaces'][index]['vpn_chain'] = dict(
                outer='org.example.Outer', inner='org.example.Inner', exit_group='egress-1')
            if leak:
                value['files'] = [dict(user='owner', workspace='research', target='input',
                                       value=dict(secret='vpn_chains.owner.research', encoding='json'))]
            with self.subTest(index=index, confidential=confidential, leak=leak), self.assertRaises(ValueError):
                parse_distribution(json.dumps(value).encode())

    def test_invalid_chain_cannot_be_ignored(self):
        valid = dict(outer='org.example.Outer', inner='org.example.Inner', exit_group='group')
        changes = [dict(inner=valid['outer']), dict(exit_group='*'), dict(exit_group='x' * 129),
                   dict(inner='/usr/bin/tool'), dict(inner=None), dict(outer='x.y'),
                   dict(outer_loss='direct'), dict(outer_loss=None), dict(outer_loss=True),
                   dict(arguments=['--option']), dict(exit_group='group/../other')]
        for chain in [None, False, [], {}, *[dict(valid, **change) for change in changes]]:
            value = configuration()
            value['users'][0]['workspaces'][1]['vpn_chain'] = chain
            with self.subTest(chain=chain), self.assertRaises(ValueError):
                parse_distribution(json.dumps(value).encode())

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

    def test_conflicting_file_trees_are_rejected_per_workspace(self):
        def file(path, workspace='primary'):
            return dict(user='owner',workspace=workspace,target=path,value={'text':'Example'})
        value = configuration()
        for name in ('.config', '.config/karyo', '.config/karyo/desktops.json',
                     '.config/karyo/desktops.json/nested'):
            value['files'] = [file(name)]
            with self.assertRaisesRegex(ValueError, r'files\[0\].target and workspace.desktops'):
                parse_distribution(json.dumps(value).encode())
        for paths in (('a','a/b'), ('a/b','a'), ('a','a')):
            value['files'] = [file(path) for path in paths]
            with self.assertRaisesRegex(ValueError, r'files\[1\].target and files\[0\].target'):
                parse_distribution(json.dumps(value).encode())
        value['files'] = [file('a'), file('ab/c'), file('a/b','research')]
        self.assertEqual(len(parse_distribution(json.dumps(value).encode())['files']),3)

    def test_reserved_and_duplicate_repository_paths_are_rejected_before_fetch(self):
        def repo(name):
            return {'id':name, 'uri':'https://example.invalid/tools', 'suite':'stable',
                    'components':['main'], 'packages':[name],
                    'key':{'url':'https://example.invalid/key.asc', 'fingerprint':'A'*40}}
        for field in (dict(source_file='karyo-media.sources'), dict(id='karyo-media'),
                      dict(keyring='/usr/share/keyrings/karyo-archive.gpg'), dict(id='karyo-archive'),
                      dict(source_file='karyo.sources'), dict(source_file='first.sources'),
                      dict(keyring='/usr/share/keyrings/first.asc')):
            value = configuration()
            value['repositories'] = [repo('first'), dict(repo('second'), **field)]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'Reserved or duplicate'):
                parse_distribution(json.dumps(value).encode())

    def test_desktop_titles_match_the_runtime_label_policy(self):
        for name in ('Planning: Q1', 'Planning, Q1'):
            value = configuration()
            value['users'][0]['workspaces'][0]['desktops'] = [name]
            with self.assertRaisesRegex(ValueError, 'labels'):
                parse_distribution(json.dumps(value).encode())

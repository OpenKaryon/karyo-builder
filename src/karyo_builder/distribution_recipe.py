# SPDX-License-Identifier: GPL-3.0-or-later
"""Versioned declarative distribution input, independent of private presets.

Commands get every recipe from load_distribution, which runs the packaged Rust
program. parse_distribution, validate_distribution and summary are the reference
that tests compare it with. No command may use them, not even if the program fails.
"""
import copy
import base64
import binascii
import hashlib
from pathlib import PurePosixPath
import re
import unicodedata
from urllib.parse import urlsplit

from .native_recipe import capture

PACKAGE = re.compile(r'[a-z0-9][a-z0-9+.-]+(?::(?:amd64|i386))?(?:=[A-Za-z0-9.+:~_-]+)?')
ID = re.compile(r'[a-z][a-z0-9_-]{0,30}')
# Static base-passwd accounts of each supported target, never the build host's.
# Accounts created by selected packages are only known during installation.
BASE_ACCOUNTS = {'trixie': frozenset((
    'root', 'daemon', 'bin', 'sys', 'sync', 'games', 'man', 'lp', 'mail', 'news', 'uucp',
    'proxy', 'www-data', 'backup', 'list', 'irc', '_apt', 'nobody'))}


def mapping(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= set(value) or set(value) - set(required) - set(optional):
        raise ValueError('Distribution mapping has missing or unsupported fields')
    return value


def label(value, *, caption=False):
    if (not isinstance(value, str) or not value.strip() or len(value) > 80
            or any(unicodedata.category(c).startswith('C') or unicodedata.category(c) in ('Zl','Zp') for c in value)
            or caption and any(c in value for c in ':,')):
        raise ValueError('Distribution labels require bounded printable text')
    return value.strip()


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError('Distribution identifiers require bounded lowercase names')
    return value


def vpn_chain(value):
    """Match the desktop owner's policy before producing an installation plan."""
    mapping(value, ('outer', 'inner', 'exit_group'), ('outer_loss',))
    for key in ('outer', 'inner'):
        name = value[key]
        if (not isinstance(name, str) or len(name) > 160
                or not re.fullmatch(r'[a-z][a-z0-9]*(?:\.[A-Za-z][A-Za-z0-9_-]*){2,7}', name)):
            raise ValueError('Invalid installed VPN service identifier')
    if value['outer'] == value['inner']:
        raise ValueError('VPN chain services must be distinct')
    group = value['exit_group']
    if not isinstance(group, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', group):
        raise ValueError('Invalid routing group identifier')
    if value.setdefault('outer_loss', 'block') not in ('block', 'direct-inner-only'):
        raise ValueError('Invalid VPN loss policy')


def account_name(value, field, distribution):
    identifier(value)
    if value == 'user':
        raise ValueError(f'{field} requires an ordinary account name')
    if value in BASE_ACCOUNTS[distribution]:
        raise ValueError(f'{field} collides with a system account of the {distribution} target')
    return value


def relative(value):
    if (not isinstance(value, str) or not value or value.startswith('/') or '\\' in value or ':' in value
            or any(part in ('','.','..') for part in value.split('/')) or len(value) > 512
            or any(ord(c) < 32 for c in value)):
        raise ValueError('Distribution path must be a bounded relative path')
    return value


def strings(value, validator, *, maximum=2048, empty=True):
    if not isinstance(value, list) or len(value) > maximum or not empty and not value:
        raise ValueError('Distribution list has an invalid size')
    result = [validator(item) for item in value]
    if len(set(result)) != len(result):
        raise ValueError('Distribution list contains duplicate entries')
    return result


def package(value):
    if not isinstance(value, str) or not PACKAGE.fullmatch(value):
        raise ValueError('Distribution package selector is invalid')
    return value


def package_name(value):
    package(value)
    if ':' in value or '=' in value:
        raise ValueError('Repository scope must name packages without versions')
    return value


def foreign_architecture(value):
    if value != 'i386':
        raise ValueError('Unsupported foreign architecture')
    return value


def endpoint(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c)<32 for c in value):
        raise ValueError('Repository endpoint must be text')
    url = urlsplit(value)
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError('Repository endpoint must use HTTPS without embedded credentials')
    return value.rstrip('/')


def application_role(user, workspace):
    # Cosmetic catalog identity, never an authorization or network identity.
    return 'w_' + hashlib.sha256((user+'\x00'+workspace).encode()).hexdigest()[:24]


def parse_distribution(raw):
    # Only this reference needs PyYAML, so loading a recipe must not import it.
    from .configuration_yaml import load_yaml
    return validate_distribution(load_yaml(raw))


def load_distribution(path):
    """Return the normalized recipe and the exact bytes of its file."""
    return capture(path)


def validate_distribution(data):
    value = copy.deepcopy(data)
    mapping(value, ('schema','system','users'), ('confidential','packages','repositories','files','extensions','output'))
    if type(value['schema']) is not int or value['schema'] != 1:
        raise ValueError('Only distribution schema 1 is supported')
    value.setdefault('confidential',True)
    if type(value['confidential']) is not bool:
        raise ValueError('Confidential output classification must be explicit boolean data')
    system = mapping(value['system'], ('name','version','base'), ('architecture','distribution','modules','masked_services','foreign_architectures','hidden_launchers','hidden_autostart','hidden_application_packages','archive_areas'))
    system['name']=label(system['name'])
    if not isinstance(system['version'],str) or not re.fullmatch(r'[0-9][a-z0-9.+-]{0,39}',system['version']):
        raise ValueError('Distribution version must be a bounded quoted string')
    system.setdefault('architecture','amd64');system.setdefault('distribution','trixie')
    if (system['distribution'],system['architecture']) != ('trixie','amd64'):
        raise ValueError('Distribution schema 1 currently targets Debian 13 amd64')
    base = mapping(system['base'], ('repository','ref','recipe'))
    repository = base['repository']
    if not isinstance(repository,str) or not repository or any(c in repository for c in '\r\n\x00'):
        raise ValueError('Base source must select a Git repository')
    if '://' in repository:
        url=urlsplit(repository)
        if (url.scheme not in ('https','ssh') or not url.hostname or url.password or url.query or url.fragment
                or url.username and not (url.scheme=='ssh' and url.username=='git')):
            raise ValueError('Base Git source requires a supported authenticated transport')
    elif not PurePosixPath(repository).is_absolute():
        raise ValueError('A local base repository must be an explicit absolute path')
    if (not isinstance(base['ref'],str) or not base['ref'] or base['ref'].startswith('-')
            or len(base['ref'])>200 or any(c.isspace() or c=='\x00' for c in base['ref'])):
        raise ValueError('Base Git reference must be explicit bounded text')
    relative(base['recipe'])
    system['modules']=strings(system.get('modules',[]),identifier,maximum=32)
    def service(item):
        if not isinstance(item,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,100}\.(?:service|socket)',item):
            raise ValueError('Invalid masked unit name')
        return item
    system['masked_services']=strings(system.get('masked_services',[]),service,maximum=64)
    system['foreign_architectures']=strings(system.get('foreign_architectures',[]),foreign_architecture,maximum=1)
    def desktop_id(item):
        if not isinstance(item,str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,239}\.desktop',item):
            raise ValueError('Application visibility requires desktop-file basenames')
        return item
    for field in ('hidden_launchers','hidden_autostart'):
        system[field]=strings(system.get(field,[]),desktop_id,maximum=256)
    system['hidden_application_packages']=strings(system.get('hidden_application_packages',[]),package_name,maximum=64)
    def area(item):
        if item not in ('main','contrib','non-free','non-free-firmware'):
            raise ValueError('Unsupported Debian archive area')
        return item
    system['archive_areas']=strings(system.get('archive_areas',[]),area,maximum=4)
    packages=mapping(value.setdefault('packages',{}),(),('install','directory','require_local','snapshots'))
    packages['install']=strings(packages.get('install',[]),package)
    packages['directory']=relative(packages.get('directory','packages'))
    packages['require_local']=strings(packages.get('require_local',[]),package)
    packages.setdefault('snapshots',[])
    if not isinstance(packages['snapshots'],list) or len(packages['snapshots'])>8:
        raise ValueError('Package snapshot list exceeds its limit')
    snapshot_paths=set()
    for snapshot in packages['snapshots']:
        mapping(snapshot,('directory','manifest_sha256'))
        identifier(snapshot['directory'])
        if snapshot['directory'] in snapshot_paths or not isinstance(snapshot['manifest_sha256'],str) or not re.fullmatch('[a-f0-9]{64}',snapshot['manifest_sha256']):
            raise ValueError('Package snapshots require distinct directories and exact manifest hashes')
        snapshot_paths.add(snapshot['directory'])
    repositories=value.setdefault('repositories',[])
    if not isinstance(repositories,list) or len(repositories)>32:
        raise ValueError('Too many distribution repositories')
    repository_ids=set();owned_packages=set()
    sources = {'karyo-media.sources', 'karyo.sources', 'debian.sources'}
    keyrings = {'/usr/share/keyrings/' + name for name in (
        'karyo-archive.gpg', 'karyo-archive-keyring.gpg', 'karyo-archive-keyring.asc',
        'debian-archive-keyring.gpg')}
    for row in repositories:
        mapping(row,('id','uri','suite','components','packages','key'),('source_file','keyring','runtime_source'))
        if row.setdefault('runtime_source','managed') not in ('managed','package'):
            raise ValueError('Repository runtime source ownership is unsupported')
        identifier(row['id']);identifier(row['suite']);row['uri']=endpoint(row['uri'])
        if row['id'] in repository_ids:
            raise ValueError('Duplicate repository identifier')
        repository_ids.add(row['id'])
        row['components']=strings(row['components'],identifier,maximum=16,empty=False)
        row['packages']=strings(row['packages'],package_name,empty=False)
        if owned_packages.intersection(row['packages']):
            raise ValueError('A package requires one distribution repository owner')
        owned_packages.update(row['packages'])
        key=mapping(row['key'],('fingerprint',),('url','armored','base64','sha256'))
        if len(set(key)&{'url','armored','base64'})!=1:
            raise ValueError('Choose one repository public-key source')
        if not isinstance(key['fingerprint'],str) or not re.fullmatch(r'(?:[A-F0-9]{40}|[A-F0-9]{64})',key['fingerprint']):
            raise ValueError('Repository key requires its complete fingerprint')
        if 'url' in key: endpoint(key['url'])
        for field in ('armored','base64'):
            if field in key and (not isinstance(key[field],str) or not 1<=len(key[field])<=65536):
                raise ValueError('Repository public key exceeds its limit')
        if 'armored' in key and not key['armored'].startswith('-----BEGIN PGP PUBLIC KEY BLOCK-----'):
            raise ValueError('Only public repository key material is allowed')
        if 'base64' in key:
            try:
                encoded = base64.b64decode(key['base64'], validate=True)
            except (ValueError, binascii.Error):
                raise ValueError('Repository binary key requires valid base64') from None
            if (not encoded or not encoded[0] & 128
                    or (encoded[0] & 63 if encoded[0] & 64 else (encoded[0] >> 2) & 15) != 6):
                raise ValueError('Repository binary key must start with public key material')
        if 'sha256' in key and (not isinstance(key['sha256'],str) or not re.fullmatch('[a-f0-9]{64}',key['sha256'])):
            raise ValueError('Repository key hash is invalid')
        if 'source_file' in row and (not isinstance(row['source_file'],str) or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]*\.sources',row['source_file'])):
            raise ValueError('Repository source filename is invalid')
        if 'keyring' in row and (not isinstance(row['keyring'],str) or not re.fullmatch(r'/usr/share/keyrings/[a-z0-9][a-z0-9_.-]*\.(?:gpg|asc)',row['keyring'])):
            raise ValueError('Repository keyring path is invalid')
        source = row.get('source_file', row['id'] + '.sources')
        if source in sources:
            raise ValueError('Reserved or duplicate repository source_file')
        sources.add(source)
        # Remote key encoding is unknown until fetch. Reserve both possible
        # default filenames so validation cannot depend on the response.
        possible = {row['keyring']} if 'keyring' in row else {
            '/usr/share/keyrings/' + row['id'] + suffix for suffix in ('.gpg', '.asc')}
        if keyrings.intersection(possible):
            raise ValueError('Reserved or duplicate repository keyring')
        keyrings.update(possible)
    users=value['users']
    if not isinstance(users,list) or not 1<=len(users)<=16:
        raise ValueError('Distribution requires a bounded user list')
    user_ids=set();accounts=set();scopes={};installer_count=0
    for position, user in enumerate(users):
        mapping(user,('id','account','workspaces'),('label',))
        identifier(user['id']);user['label']=label(user.get('label',user['id']),caption=True)
        if user['id'] in user_ids: raise ValueError('Duplicate distribution user identifier')
        user_ids.add(user['id'])
        account=mapping(user['account'],(),('installer','name','administrator'))
        if account.get('installer') is True:
            if set(account)!={'installer'}:raise ValueError('Installer account has unsupported overrides')
            installer_count+=1
        else:
            if set(account)-{'name','administrator'} or 'name' not in account:
                raise ValueError('Additional user requires an explicit new account name')
            account_name(account['name'],f'users[{position}].account.name',system['distribution'])
            account.setdefault('administrator',False)
            if type(account['administrator']) is not bool:raise ValueError('Invalid independent user role')
            if account['name'] in accounts:raise ValueError('Duplicate account destination')
            accounts.add(account['name'])
        workspaces=user['workspaces']
        if not isinstance(workspaces,list) or not 1<=len(workspaces)<=32:raise ValueError('Invalid workspace list')
        workspace_ids=set();work_count=0
        for index, workspace in enumerate(workspaces):
            mapping(workspace,('id','title'),('account','password','home_encryption','on_leave','workstation','applications','desktops','catalog','vpn_chain'))
            if 'vpn_chain' in workspace:
                vpn_chain(workspace['vpn_chain'])
                if index == 0:
                    raise ValueError('A protected chain requires a child workspace')
                if not value['confidential']:
                    raise ValueError('A protected workspace requires external launch inputs')
            identifier(workspace['id']);workspace['title']=label(workspace['title'],caption=True)
            if workspace['id'] in workspace_ids:raise ValueError('Duplicate workspace identifier')
            workspace_ids.add(workspace['id'])
            workspace.setdefault('password','none');workspace.setdefault('home_encryption','none')
            workspace.setdefault('on_leave','keep');workspace.setdefault('workstation',False)
            if (workspace['password'] not in ('none','home','separate') or workspace['home_encryption'] not in ('none','fscrypt')
                    or workspace['on_leave'] not in ('keep','close') or type(workspace['workstation']) is not bool
                    or workspace['home_encryption']=='fscrypt' and workspace['password']!='separate'):
                raise ValueError('Unsupported workspace protection or storage policy')
            if index==0:
                if ('account' in workspace or workspace['password']!='none' or workspace['home_encryption']!='none'
                        or workspace['on_leave']!='keep' or workspace['workstation']):
                    raise ValueError('Main workspace uses its login account and login-manager lifecycle')
            else:
                name=workspace.setdefault('account',(user['id']+'-'+workspace['id'])[:31])
                account_name(name,f'users[{position}].workspaces[{index}].account',system['distribution'])
                if name in accounts:raise ValueError('Duplicate account destination')
                accounts.add(name)
            work_count+=workspace['workstation']
            if work_count>1:raise ValueError('One native workstation role is supported per user family')
            workspace['applications']=strings(workspace.get('applications',[]),package)
            workspace.setdefault('catalog','inherit')
            if workspace['catalog'] not in ('inherit','selected'):
                raise ValueError('Workspace catalog must inherit or select explicit application packages')
            workspace['desktops']=strings(workspace.get('desktops',['Desktop 1']),
                lambda name: label(name, caption=True), maximum=32, empty=False)
            scopes[(user['id'],workspace['id'])]=workspace
    if installer_count!=1:raise ValueError('Exactly one person must bind to the installer account')
    if len(scopes)>32:raise ValueError('Distribution supports at most 32 workspace menu roles')
    files=value.setdefault('files',[]);targets=set()
    if not isinstance(files,list) or len(files)>512:raise ValueError('Invalid distribution file list')
    reserved = '.config/karyo/desktops.json'
    destinations = {scope: {reserved: 'workspace.desktops'} for scope in scopes}
    for index, entry in enumerate(files):
        mapping(entry,('user','workspace','target','value'))
        identifier(entry['user']);identifier(entry['workspace'])
        scope=(entry['user'],entry['workspace'])
        if scope not in scopes:raise ValueError('File destination requires a declared workspace')
        target = relative(entry['target'])
        field = f'files[{index}].target'
        for other, source in destinations[scope].items():
            if target == other or target.startswith(other + '/') or other.startswith(target + '/'):
                raise ValueError(f'Conflicting file destinations: {field} and {source}')
        destinations[scope][target] = field
        targets.add((*scope, target))
        data=mapping(entry['value'],(),('text','json','secret','encoding'))
        if len(set(data)&{'text','json','secret'})!=1:raise ValueError('Choose one provisioned file data source')
        if 'text' in data and not isinstance(data['text'],str):raise ValueError('Literal file content must be text')
        if 'secret' in data:
            ref=data['secret']
            if not isinstance(ref,str) or not all(ID.fullmatch(part) for part in ref.split('.')):
                raise ValueError('Secret references require explicit bounded field names')
            if ref.split('.')[0] == 'vpn_chains':
                raise ValueError('Reserved network inputs cannot be installed into a user home')
            if not value['confidential']:raise ValueError('Secret file payload requires confidential output')
        elif 'encoding' in data:raise ValueError('Encoding applies only to explicit secret references')
        if data.get('encoding','text') not in ('text','json'):raise ValueError('Unsupported secret file encoding')
    extensions=value.setdefault('extensions',[])
    if not isinstance(extensions,list) or len(extensions)>128:raise ValueError('Invalid extension list')
    extension_ids=set()
    for entry in extensions:
        mapping(entry,('user','workspace','package','handler','input'))
        identifier(entry['user']);identifier(entry['workspace'])
        scope=(entry['user'],entry['workspace'])
        if scope not in scopes:raise ValueError('Extension requires a declared workspace')
        package(entry['package']);relative(entry['input'])
        if not isinstance(entry['handler'],str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){2,5}',entry['handler']):
            raise ValueError('Extension must name a packaged handler, not a command')
        if (*scope,entry['input']) not in targets:raise ValueError('Extension input must be an explicitly provisioned file')
        identity=(*scope,entry['handler'])
        if identity in extension_ids:raise ValueError('Duplicate workspace handler')
        extension_ids.add(identity)
    output=mapping(value.setdefault('output',{}),(),('signing_key',))
    if 'signing_key' in output and (not isinstance(output['signing_key'],str) or not re.fullmatch('[A-F0-9]{40}',output['signing_key'])):
        raise ValueError('Signing identity must be a complete public fingerprint')
    selections = {}
    requested = [*packages['install'], *packages['require_local'], *(item['package'] for item in extensions)]
    requested.extend(item for user in users for workspace in user['workspaces'] for item in workspace['applications'])
    for selector in requested:
        name, separator, version = selector.partition('=')
        # Architectures of one package can only coexist at the same version.
        name = name.partition(':')[0]
        previous = selections.get(name)
        if separator and previous and previous != version:
            raise ValueError('Workspaces share one package database and cannot select conflicting versions')
        if separator:
            selections[name] = version
    return value


def summary(value):
    """The CLI prints counts, never private composition or file data."""
    return {'schema':1,'confidential':value['confidential'],'users':len(value['users']),
            'workspaces':sum(len(user['workspaces']) for user in value['users']),
            'desktops':sum(len(workspace['desktops']) for user in value['users'] for workspace in user['workspaces']),
            'repositories':len(value['repositories']),'files':len(value['files']),'extensions':len(value['extensions'])}

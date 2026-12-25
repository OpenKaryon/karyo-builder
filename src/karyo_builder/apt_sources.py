# SPDX-License-Identifier: GPL-3.0-or-later
"""Capture authenticated APT inputs and generate scoped installed-system sources."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import uuid
from urllib.parse import urlsplit

from .vendor_recipe import unique


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,79}', value)


def package_name(value):
    """Debian names may contain a plus sign, unlike filenames and suites here."""
    return isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9+_.-]{0,79}', value)


@dataclass(frozen=True)
class Catalog:
    value: dict
    keys: dict
    digest: str

    @classmethod
    def load(cls, path, key_directory=None):
        path = Path(path)
        raw = path.read_bytes()
        if len(raw) > 1024 * 1024:
            raise ValueError('APT catalog exceeds its size limit')
        value = json.loads(raw, object_pairs_hook=unique)
        if (not isinstance(value, dict) or set(value) != {'schema', 'architecture', 'repositories'}
                or type(value['schema']) is not int or value['schema'] != 1
                or value['architecture'] not in ('amd64', 'arm64', 'i386')
                or not isinstance(value['repositories'], list) or not 1 <= len(value['repositories']) <= 32):
            raise ValueError('Unsupported APT catalog')
        directory = Path(key_directory) if key_directory else path.parent / 'keys'
        seen, packages, files, keyrings, keys = set(), set(), set(), set(), {}
        expected = {'id', 'uri', 'suite', 'components', 'source_file', 'key_file',
                    'keyring', 'key_sha256', 'fingerprint', 'packages'}
        for row in value['repositories']:
            if not isinstance(row, dict) or set(row) != expected:
                raise ValueError('Unsupported APT repository declaration')
            if not isinstance(row['uri'], str) or any(c.isspace() or ord(c)<32 for c in row['uri']):
                raise ValueError('APT repository URI must be text')
            endpoint = urlsplit(row['uri'])
            if (endpoint.scheme != 'https' or not endpoint.hostname or endpoint.username
                    or endpoint.password or endpoint.query or endpoint.fragment or row['uri'].endswith('/')):
                raise ValueError('APT repository URI requires HTTPS without credentials or trailing slash')
            if any(not identifier(row[field]) for field in ('id', 'suite', 'source_file', 'key_file')):
                raise ValueError('Invalid APT repository identifier')
            keyring = row['keyring']
            if (not isinstance(keyring, str) or not keyring.startswith('/usr/share/keyrings/')
                    or not identifier(keyring.removeprefix('/usr/share/keyrings/'))
                    or not keyring.endswith(('.asc', '.gpg'))
                    or not row['source_file'].endswith('.sources')
                    or row['id'] in seen or row['source_file'] in files or keyring in keyrings):
                raise ValueError('APT repository paths must be distinct bounded keyring/source names')
            for field, valid in (('components', identifier), ('packages', package_name)):
                items = row[field]
                if (not isinstance(items, list) or not items or len(items) > 2048
                        or any(not valid(item) for item in items) or len(set(items)) != len(items)):
                    raise ValueError('APT components and package scopes require distinct identifiers')
            if packages.intersection(row['packages']):
                raise ValueError('A package requires one declared APT repository owner')
            if (not isinstance(row['key_sha256'], str) or not re.fullmatch(r'[a-f0-9]{64}', row['key_sha256'])
                    or not isinstance(row['fingerprint'], str) or not re.fullmatch(r'[A-F0-9]{40,64}', row['fingerprint'])):
                raise ValueError('APT keys require exact public-key hash and fingerprint')
            path = directory / row['key_file']
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                raise ValueError('APT public key must be one bounded regular file')
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != row['key_sha256']:
                raise ValueError('Reviewed APT public key changed')
            if (data.startswith(b'-----BEGIN PGP PUBLIC KEY BLOCK-----')) != keyring.endswith('.asc'):
                raise ValueError('APT key encoding must match its installed extension')
            if b'PRIVATE KEY BLOCK' in data:
                raise ValueError('APT repository input must contain public key material only')
            if keyring.endswith('.gpg') and (not data or not data[0] & 128
                    or (data[0] & 63 if data[0] & 64 else (data[0] >> 2) & 15) != 6):
                raise ValueError('APT binary key must start with a public-key packet')
            keys[row['id']] = data
            seen.add(row['id']); files.add(row['source_file']); keyrings.add(keyring)
            packages.update(row['packages'])
        return cls(value, keys, hashlib.sha256(raw).hexdigest())


def source(row, architecture, keyring=None):
    return ('Types: deb\nURIs: ' + row['uri'] + '\nSuites: ' + row['suite']
            + '\nComponents: ' + ' '.join(row['components']) + '\nArchitectures: ' + architecture
            + '\nSigned-By: ' + (keyring or row['keyring']) + '\n')


def preferences(value):
    lines = []
    for row in value['repositories']:
        origin = urlsplit(row['uri']).hostname
        lines.extend(['Package: ' + ' '.join(row['packages']), 'Pin: origin "' + origin + '"',
                      'Pin-Priority: 500', '', 'Package: *', 'Pin: origin "' + origin + '"',
                      'Pin-Priority: -1', ''])
    return '\n'.join(lines) + '\n'


def install(root, catalog, *, prefix='karyo-vendors', source_ids=None):
    """Generate installed payload data only, leaving build-host APT unchanged."""
    if not identifier(prefix):
        raise ValueError('Invalid APT configuration prefix')
    root = Path(root)
    value = catalog.value
    available = {row['id'] for row in value['repositories']}
    selected = available if source_ids is None else set(source_ids)
    if not selected <= available:
        raise ValueError('Installed APT sources must belong to the captured catalog')
    files = {'etc/apt/preferences.d/' + prefix + '.pref': preferences(value).encode()}
    for row in value['repositories']:
        if row['id'] not in selected:
            continue
        files['etc/apt/sources.list.d/' + row['source_file']] = source(row, value['architecture']).encode()
        files[row['keyring'].lstrip('/')] = catalog.keys[row['id']]
    for name, data in files.items():
        path = root / name
        if path.is_symlink() or (path.exists() and path.read_bytes() != data):
            raise ValueError('APT source configuration conflicts with existing files')
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(data)
        path.chmod(0o644)
    return value


def apt_options(root, architecture, source_file=None):
    """Use every captured source, or only the named one for package selection."""
    root = Path(root)
    sourcelist, sourceparts = (('-', root / 'sources') if source_file is None
                               else (root / 'sources' / source_file, '-'))
    return ['-o', 'Dir::Etc::sourcelist=' + str(sourcelist), '-o', 'Dir::Etc::sourceparts=' + str(sourceparts),
            '-o', 'Dir::Etc::preferences=-', '-o', 'Dir::Etc::preferencesparts=' + str(root / 'preferences'),
            '-o', 'Dir::State::lists=' + str(root / 'lists'), '-o', 'Dir::State::status=' + str(root / 'status'),
            '-o', 'Dir::Cache=' + str(root / 'cache'), '-o', 'Acquire::Languages=none',
            '-o', 'Dir::Cache::pkgcache=', '-o', 'Dir::Cache::srcpkgcache=',
            '-o', 'APT::Architecture=' + architecture, '-o', 'APT::Update::Error-Mode=any']


def run(args, *, log=None, **kwargs):
    # Callers parse this output, so translated field names must not appear.
    result = subprocess.run(list(map(str, args)), text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env=dict(os.environ, LC_ALL='C'), **kwargs)
    if log is not None:
        with Path(log).open('a') as stream:
            stream.write(result.stdout)
    if result.returncode:
        raise ValueError('APT capture command failed; inspect the retained apt.log')
    return result.stdout


def index_record(text):
    """Accept repeated index records only when they describe the same bytes."""
    rows = [dict(line.split(': ', 1) for line in stanza.splitlines() if ': ' in line and not line.startswith(' '))
            for stanza in text.split('\n\n')]
    rows = [row for row in rows if 'Package' in row]
    if not rows or any(row.get(field) != rows[0].get(field) for row in rows
                       for field in ('Package', 'Version', 'Architecture', 'Size', 'SHA256')):
        raise ValueError('APT index lacks one consistent record for a selected package')
    return rows[0]


def capture(destination, catalog, *, versions=None, cache=None, confidential=False, staging=None):
    """Keep private source metadata closed without disabling APT's _apt sandbox.

    The destination must be new. A confidential capture can instead fill the empty
    directory of a native_temporary.Temporary, which then is never removed and recreated.
    """
    if type(confidential) is not bool:
        raise ValueError('APT capture classification must be explicit boolean data')
    if staging is not None and not confidential:
        raise ValueError('Only a confidential APT capture can use a staging directory')
    if not confidential:
        return _capture(destination, catalog, versions=versions, cache=cache)
    if os.name != 'posix' or os.geteuid() != 0 or shutil.which('setfacl') is None:
        raise ValueError('Confidential APT capture requires native root and the acl tools')
    import pwd
    root = Path(destination).resolve()
    if any((parent / '.git').exists() for parent in (root, *root.parents)):
        raise ValueError('APT captures must remain outside Git')
    if staging is None:
        root.mkdir(mode=0o700)
    elif not staging.at(root) or os.listdir(staging.descriptor):
        raise ValueError('Confidential APT capture requires its original empty staging directory')
    apt_uid = pwd.getpwnam('_apt').pw_uid
    granted = False
    try:
        subprocess.run(['setfacl', '-m', 'u:' + str(apt_uid) + ':--x', str(root)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        granted = True
        return _capture(root, catalog, versions=versions, cache=cache, root_ready=True)
    finally:
        if granted:
            subprocess.run(['setfacl', '-x', 'u:' + str(apt_uid), str(root)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if stat.S_IMODE(root.stat().st_mode) != 0o700:
            raise ValueError('Confidential APT capture permissions changed; retain for review')


def _capture(destination, catalog, *, versions=None, cache=None, root_ready=False):
    """Freeze declared packages using signed indexes; do not install on the host."""
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('APT capture requires the separate Linux build environment and root')
    import pwd
    if any(shutil.which(name) is None for name in ('gpg', 'apt-get', 'apt-cache', 'dpkg-deb')):
        raise ValueError('APT capture requires gnupg, apt and dpkg tools')
    root = Path(destination).resolve()
    if any((parent / '.git').exists() for parent in (root, *root.parents)):
        raise ValueError('APT captures must remain outside Git')
    if not root_ready:
        root.mkdir(mode=0o755)
    public_home = root / 'public-key-inspection'; public_home.mkdir(mode=0o700)
    value = catalog.value
    architecture = value['architecture']
    managed = {name for row in value['repositories'] for name in row['packages']}
    versions = versions or {}
    if set(versions) - managed:
        raise ValueError('Version selection contains unmanaged APT packages')
    for name in ('sources', 'keys', 'preferences', 'lists/partial', 'cache/archives/partial', 'packages'):
        (root / name).mkdir(parents=True, mode=0o755, exist_ok=True)
    # A caller may use umask 077 for private inputs. Named traversal on the
    # detached root is still required, but the sandbox also needs these owned
    # immutable public inputs and its ordinary APT state directories.
    for path in root.rglob('*'):
        if path.is_dir() and path != public_home:
            path.chmod(0o755)
    apt_user = pwd.getpwnam('_apt')
    os.chown(root / 'packages', apt_user.pw_uid, apt_user.pw_gid)
    (root / 'status').write_bytes(b'')
    (root / 'preferences/vendors.pref').write_text(preferences(value))
    (root / 'preferences/vendors.pref').chmod(0o644)
    (root / 'status').chmod(0o644)
    for row in value['repositories']:
        probe = public_home / row['key_file']; probe.write_bytes(catalog.keys[row['id']])
        result = subprocess.run(['gpg', '--no-options', '--homedir', str(public_home), '--batch',
                                 '--with-colons', '--show-keys', str(probe)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        fingerprints = [line.split(':')[9] for line in result.stdout.splitlines() if line.startswith('fpr:')]
        if (result.returncode or not fingerprints or fingerprints[0] != row['fingerprint']
                or any(line.startswith(('sec:', 'ssb:')) for line in result.stdout.splitlines())
                or sum(line.startswith('pub:') for line in result.stdout.splitlines()) != 1):
            raise ValueError('APT public-key fingerprint mismatch')
        key = root / 'keys' / row['key_file']; key.write_bytes(catalog.keys[row['id']])
        key.chmod(0o644)
        source_file = root / 'sources' / row['source_file']
        source_file.write_text(source(row, architecture, str(key)))
        source_file.chmod(0o644)
    options = apt_options(root, architecture); log = root / 'apt.log'
    (root / 'update.log').write_text(run(['apt-get', *options, 'update'], log=log))
    records = []
    for row in value['repositories']:
        # Origin pins and URI prefixes cannot tell apart suites on one server.
        # Expose only the declaring source so another release is never a candidate.
        options = apt_options(root, architecture, row['source_file'])
        for name in row['packages']:
            policy = run(['apt-cache', *options, 'policy', name], log=log)
            candidate = re.search(r'^\s*Candidate: (\S+)', policy, re.M)
            version = versions.get(name, candidate[1] if candidate else '')
            if not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9.+:~_-]+', version):
                raise ValueError('No authenticated APT candidate for a selected package')
            selector = name + '=' + version
            match = re.search(r"^'([^']+)'", run(['apt-get', *options, '--print-uris', 'download', selector], log=log), re.M)
            if not match or not match[1].startswith(row['uri'] + '/'):
                raise ValueError('APT candidate does not belong to its declared repository')
            fields = index_record(run(['apt-cache', *options, 'show', selector]))
            if (fields.get('Package') != name or fields.get('Version') != version
                    or fields.get('Architecture') not in (architecture, 'all')):
                raise ValueError('APT index identity differs from its selected package')
            digest, size = fields.get('SHA256', ''), fields.get('Size', '')
            if not re.fullmatch(r'[a-f0-9]{64}', digest) or not re.fullmatch(r'[0-9]+', size):
                raise ValueError('APT package index lacks a valid SHA256 or size')
            cached = None if cache is None else Path(cache) / (digest + '.deb')
            if cached is not None and cached.exists():
                if cached.is_symlink() or sha256(cached) != digest:
                    raise ValueError('APT cached package changed')
                package = root / 'packages' / (name + '_' + version.replace(':', '%3a') + '_' + fields['Architecture'] + '.deb')
                shutil.copyfile(cached, package)
            else:
                before = set((root / 'packages').glob('*.deb'))
                run(['apt-get', *options, 'download', selector], cwd=root / 'packages', log=log)
                added = set((root / 'packages').glob('*.deb')) - before
                if len(added) != 1:
                    raise ValueError('Expected one downloaded APT package')
                package = added.pop()
            if sha256(package) != digest or package.stat().st_size != int(size):
                raise ValueError('APT package differs from its authenticated index')
            actual = dict(line.split(': ', 1) for line in run(
                ['dpkg-deb', '-f', package, 'Package', 'Version', 'Architecture']).splitlines())
            if (actual.get('Package') != name or actual.get('Version') != version
                    or actual.get('Architecture') != fields['Architecture']):
                raise ValueError('APT package control identity mismatch')
            if cached is not None and not cached.exists():
                cached.parent.mkdir(parents=True, exist_ok=True)
                # Atomic immutable cache publication; later readers rehash it.
                # PIDs repeat across containers sharing a cache, so an interrupted
                # writer must neither block a retry nor leave its partial copy.
                temporary = cached.with_suffix('.partial-' + uuid.uuid4().hex)
                try:
                    with temporary.open('xb') as writer, package.open('rb') as reader:
                        shutil.copyfileobj(reader, writer)
                    os.replace(temporary, cached)
                finally:
                    temporary.unlink(missing_ok=True)
            records.append({'package': name, 'version': version, 'architecture': actual['Architecture'],
                            'repository': row['id'], 'url': match[1], 'file': 'packages/' + package.name,
                            'sha256': digest, 'bytes': package.stat().st_size})
    report = {'schema': 1, 'status': 'captured', 'catalog_sha256': catalog.digest,
              'packages': records, 'runtime_version_holds': False,
              'scope': 'Declared APT packages; native image resolution owns the full dependency closure',
              'utc': datetime.now(timezone.utc).isoformat()}
    (root / 'capture.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def captured_packages(directory, expected, catalog):
    root = Path(directory).resolve(strict=True)
    if not re.fullmatch('[a-f0-9]{64}', expected or '') or sha256(root / 'capture.json') != expected:
        raise ValueError('Select the reviewed APT capture SHA256')
    report = json.loads((root / 'capture.json').read_text(), object_pairs_hook=unique)
    if (report['schema'] != 1 or report['status'] != 'captured' or report['catalog_sha256'] != catalog.digest):
        raise ValueError('APT capture does not match the reviewed catalog')
    expected_names = {name for row in catalog.value['repositories'] for name in row['packages']}
    files, names = [], set()
    for row in report['packages']:
        relative = row['file']; path = root / relative
        if (not isinstance(relative, str) or '\\' in relative or ':' in relative
                or relative != 'packages/' + path.name or not path.name.endswith('.deb')
                or path.is_symlink() or sha256(path) != row['sha256'] or path.stat().st_size != row['bytes']
                or row['package'] in names):
            raise ValueError('APT capture package changed')
        names.add(row['package']); files.append(path)
    if names != expected_names:
        raise ValueError('APT capture does not contain its complete declared cohort')
    return files

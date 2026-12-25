# SPDX-License-Identifier: GPL-3.0-or-later
"""Freeze the source and package inputs named by one distribution YAML."""
import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.request import urlopen

from . import __version__
from .apt_sources import Catalog, capture, sha256
from .distribution_recipe import load_distribution, package
from .image_recipe import parse_image_recipe
from .native_inputs import capture_files, inventory, read_manifest
from .native_recipe import BROKEN
from .native_temporary import Temporary

# All parents of an APT capture must be accessible to the _apt account.
DETACHED = '/var/tmp'


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + '\n').encode()


def write(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(data)


def outside_git(path):
    path = Path(path).resolve()
    if any((parent / '.git').exists() for parent in (path, *path.parents)):
        raise ValueError('Generated distribution inputs must remain outside Git')
    return path


def new_directory(destination, refusal):
    """Resolve only the parent, because even a dangling link occupies the final name."""
    target = Path(destination)
    if not target.name or target.name == '..':
        raise ValueError(refusal)
    return outside_git(target.parent) / target.name


def run(argv):
    result = subprocess.run(list(map(str, argv)), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError('Distribution input command failed; check the selected tools and source access')
    return result.stdout


def protected_plan(value):
    return any('vpn_chain' in workspace for user in value['users'] for workspace in user['workspaces'])


def selections(value, base):
    """One system package database, with a single exact version across architectures."""
    chosen, pinned = {}, {}
    runtime = 'karyo-linux-composition'
    if protected_plan(value):
        runtime += '=0.1.0-4'
    requested = [*base['packages'], *value['packages']['install'], *value['packages']['require_local'], runtime]
    requested.extend(item for user in value['users'] for workspace in user['workspaces']
                     for item in workspace['applications'])
    requested.extend(item['package'] for item in value['extensions'])
    if any(workspace['home_encryption']=='fscrypt' for user in value['users'] for workspace in user['workspaces']):
        requested.extend(['karyo-profile-encryption','fscrypt','libpam-fscrypt','e2fsprogs'])
    for selector in requested:
        package(selector)
        name, _, version = selector.partition('=')
        name = name.removesuffix(':amd64')
        previous = chosen.get(name)
        if version and pinned.setdefault(name.partition(':')[0], version) != version:
            raise ValueError('Distribution package version conflicts with the selected base')
        chosen[name] = version or previous or ''
    return chosen


def freeze_base(value, root, checkout=None):
    base = value['system']['base']
    source = str(Path(checkout).resolve(strict=True)) if checkout else base['repository']
    target = root / 'source.git'
    run(['git', 'init', '--bare', target])
    # Fetch only the requested history. The captured commit, not a moving ref,
    # becomes the source of every later image-configuration export.
    run(['git', '-c', 'core.hooksPath=/dev/null', '-C', target, 'fetch', '--no-tags',
         '--depth=1', '--', source, base['ref']])
    revision = run(['git', '-C', target, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}']).decode().strip()
    if not re.fullmatch('[a-f0-9]{40,64}', revision):
        raise ValueError('Source did not resolve to a Git commit')
    run(['git', '-C', target, 'update-ref', 'refs/heads/captured', revision])
    raw = run(['git', '-C', target, 'show', revision + ':' + base['recipe']])
    recipe = parse_image_recipe(raw)
    write(root / 'base-image.json', raw)
    archive = root / 'source.tar'
    run(['git', '-C', target, 'archive', '--format=tar', '--output=' + str(archive), revision])
    return recipe, {'revision': revision, 'reference': base['ref'],
                    'recipe_sha256': hashlib.sha256(raw).hexdigest(),
                    'archive_sha256': sha256(archive), 'checkout_override': bool(checkout)}


def public_key(specification):
    if 'url' in specification:
        with urlopen(specification['url'], timeout=60) as response:
            # A redirect may not downgrade the public-key transport.
            if not response.url.startswith('https://'):
                raise ValueError('Repository key redirect must preserve HTTPS')
            data = response.read(65537)
    elif 'armored' in specification:
        data = specification['armored'].encode()
    else:
        data = base64.b64decode(specification['base64'], validate=True)
    if not 0 < len(data) <= 65536:
        raise ValueError('Repository public key exceeds its limit')
    if specification.get('sha256', sha256_bytes(data)) != sha256_bytes(data):
        raise ValueError('Repository public-key hash differs from the selected input')
    return data


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def catalog_for(value, root):
    rows = []
    for item in value['repositories']:
        data = public_key(item['key'])
        suffix = '.asc' if data.startswith(b'-----BEGIN PGP PUBLIC KEY BLOCK-----') else '.gpg'
        filename = item['id'] + suffix
        write(root / 'keys' / filename, data)
        rows.append({**{field: item[field] for field in ('id', 'uri', 'suite', 'components', 'packages')},
                     'source_file': item.get('source_file', item['id'] + '.sources'),
                     'key_file': filename, 'key_sha256': sha256_bytes(data),
                     'keyring': item.get('keyring', '/usr/share/keyrings/' + filename),
                     'fingerprint': item['key']['fingerprint']})
    if not rows:
        return None
    path = root / 'catalog.json'
    write(path, encoded({'schema': 1, 'architecture': value['system']['architecture'], 'repositories': rows}))
    return Catalog.load(path)


def local_directory(configuration, value):
    """Check the optional package directory and every snapshot declared below it."""
    directory = Path(configuration).absolute().parent / value['packages']['directory']
    # Only an absent directory means no local packages, not a dangling link.
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError('Local packages require an ordinary directory')
    if any(not (directory / item['directory'] / 'manifest.json').is_file()
           for item in value['packages']['snapshots']):
        raise ValueError('Declared package snapshots are unavailable')
    return directory


def capture_root(configuration, value, destination):
    """Check local inputs and placement before any network or destination change."""
    root = new_directory(destination, 'Select a new distribution output directory')
    # A link with this name is refused in any case, but its target can give a better reason.
    target = outside_git(root)
    packages = local_directory(configuration, value).resolve()
    # Otherwise the capture would find its own output among the package inputs.
    if root.is_relative_to(packages) or target.is_relative_to(packages):
        raise ValueError('Generated distribution inputs must remain outside the local package directory')
    if os.path.lexists(root):
        raise FileExistsError(errno.EEXIST, 'Distribution output already exists')
    return root


def capture_local(configuration, value, root):
    directory = local_directory(configuration, value)
    if not directory.exists():
        return []
    target = root / 'local-packages'
    target.mkdir()
    records = []
    snapshots = {item['directory']:item for item in value['packages']['snapshots']}
    for name,snapshot in snapshots.items():
        from .image import capture_repository
        archive = root / 'local-archives' / name
        archive.parent.mkdir(exist_ok=True)
        _,raw = capture_repository(directory / name,snapshot['manifest_sha256'],archive)
        write(archive.parent / (name+'-manifest.json'),raw)
        for path in sorted((archive/'pool').rglob('*')):
            if not path.is_file():
                continue
            item = {'file':path.relative_to(root).as_posix(),'sha256':sha256(path),'bytes':path.stat().st_size}
            if path.name.endswith('.deb'):
                item.update(package_identity(path))
            records.append(item)
    # Include explicitly supplied Debian source closures as well as binaries.
    # The repository stage validates DSC checksums and rejects unrelated files.
    for record in capture_files(directory, target, snapshots):
        name = record['file']
        if name.endswith('.deb'):
            record.update(package_identity(target / name))
        records.append(dict(record, file='local-packages/' + name))
    return records


def package_identity(path):
    fields = run(['dpkg-deb', '-f', path, 'Package', 'Version', 'Architecture']).decode().splitlines()
    value = dict(line.split(': ', 1) for line in fields)
    name, version, architecture = (value.get(field) for field in ('Package', 'Version', 'Architecture'))
    if not isinstance(name, str) or not isinstance(version, str):
        raise ValueError('Local package control identity is incomplete')
    package(name + '=' + version)
    if architecture not in ('all', 'amd64', 'i386'):
        raise ValueError('Local package has an unsupported architecture')
    return {'package': name, 'version': version, 'architecture': architecture}


def package_key(item):
    return item['package'] + (':i386' if item['architecture'] == 'i386' else '')


def deferred_packages(selected, packages):
    """Keep exact pins visible even when the image resolver must supply them."""
    captured = {package_key(item) for item in packages}
    return [name + ('=' + version if version else '') for name, version in sorted(selected.items())
            if name not in captured]


def reject_disabled(value, architectures):
    if 'i386' in architectures and 'i386' not in value['system']['foreign_architectures']:
        raise ValueError('Packages for i386 require i386 in system.foreign_architectures or the base recipe')


def check_pins(selected, items):
    """The repository will include all captured binaries, even those not installed."""
    pins = {name.partition(':')[0]: version for name, version in selected.items() if version}
    for item in items:
        version = pins.get(item['package'])
        if version and version != item['version']:
            raise ValueError('Captured package does not match the selected exact version')


def reject_ambiguous(root, items):
    """Report duplicates and mixed architecture versions before a name-keyed mapping can hide one."""
    grouped, versions = {}, {}
    for item in items:
        grouped.setdefault(package_key(item), []).append({'file': item['file'], 'version': item['version']})
        versions.setdefault(item['package'], set()).add(item['version'])
    # The repository stage accepts only one version for all architectures of a package.
    conflicts = [{'package': key, 'inputs': sorted(rows, key=lambda row: (row['version'], row['file']))}
                 for key, rows in sorted(grouped.items())
                 if len(rows) > 1 or len(versions[key.removesuffix(':i386')]) > 1]
    if conflicts:
        write(root / 'conflicting-inputs.json', encoded({'schema': 1, 'conflicts': conflicts}))
        raise ValueError('Select one version of each package across enabled architectures; '
                         'inspect the retained conflicting-inputs.json')


def freeze_packages(root, value, selected):
    result = []
    paths = sorted((root / 'local-packages').glob('*.deb'))
    paths.extend(sorted((root / 'local-archives').glob('*/pool/**/*.deb')))
    paths.extend(sorted((root / 'apt/packages').glob('*.deb')))
    enabled = {'all', 'amd64', *value['system']['foreign_architectures']}
    items = [dict(package_identity(path), file=path.relative_to(root).as_posix()) for path in paths]
    reject_ambiguous(root, items)
    check_pins(selected, items)
    for path, item in zip(paths, items):
        key = package_key(item)
        if item['architecture'] not in enabled:
            raise ValueError('Select one version of each enabled package architecture')
        if key in selected or not path.is_relative_to(root / 'local-archives'):
            selected[key] = item['version']
        result.append(dict(item, sha256=sha256(path), bytes=path.stat().st_size))
    return result


def retain(staging, target):
    """Keep all results of an APT capture, also of a failed one, but no unused directory."""
    if not staging.intact():
        return
    if os.listdir(staging.descriptor):
        shutil.move(str(staging.path), target)
    else:
        staging.remove()


def fetch_distribution(configuration, destination, *, cache=None, checkout=None):
    """Network/package capture only: no installation, signing or image build."""
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('Distribution fetch requires root in the separate Linux build environment')
    value, raw = load_distribution(configuration)
    root = capture_root(configuration, value, destination)
    root.mkdir(mode=0o700, parents=True)
    base, source = freeze_base(value, root, checkout)
    selected = selections(value, base)
    # Base architecture declarations remain mandatory for its own packages.
    value['system']['foreign_architectures'] = list(dict.fromkeys(
        [*base.get('foreign_architectures', []), *value['system']['foreign_architectures']]))
    # Validation cannot reject these selections because the base may enable i386.
    reject_disabled(value, [name.partition(':')[2] for name in selected])
    local = capture_local(configuration, value, root)
    binaries = [item for item in local if 'package' in item]
    reject_disabled(value, [item['architecture'] for item in binaries])
    reject_ambiguous(root, binaries)
    available = {package_key(item): item['version'] for item in binaries}
    missing = []
    for selector in value['packages']['require_local']:
        declared = selector.partition('=')[0]
        name = declared.removesuffix(':amd64')
        # The exact pin may come from the base or another selection.
        version = selected[name]
        if name not in available or version and available[name] != version:
            missing.append(declared + ('=' + version if version else ''))
    if missing:
        write(root / 'missing-inputs.json', encoded({'schema': 1, 'required_local': missing}))
        raise ValueError('Required local package inputs are missing; inspect the retained missing-inputs.json')
    check_pins(selected, binaries)
    catalog = catalog_for(value, root)
    if catalog:
        managed = {name for row in catalog.value['repositories'] for name in row['packages']}
        versions = {name: version for name, version in selected.items() if name in managed and version}
        # A detached root allows only _apt to traverse it, without exposing the
        # configuration directory or selected secret inputs to that account.
        staging = Temporary(DETACHED, 'karyo-apt-')
        try:
            staging.create()
            capture(staging.path, catalog, versions=versions, cache=cache, confidential=True, staging=staging)
            if not staging.intact():
                raise RuntimeError(BROKEN)
        finally:
            try:
                retain(staging, root / 'apt')
            finally:
                staging.close()
    packages = freeze_packages(root, value, selected)
    archive_inputs = [{field:item[field] for field in ('file','sha256','bytes')} for item in local]
    archive_inputs.extend({field:item[field] for field in ('file','sha256','bytes')}
                          for item in packages if item['file'].startswith('apt/packages/'))
    write(root / 'configuration.json', encoded(value))
    record = {'schema': 1, 'kind': 'distribution-inputs', 'status': 'captured', 'builder_version': __version__,
              'configuration_sha256': sha256_bytes(raw), 'source': source, 'packages': packages,'archive_inputs':archive_inputs,
              'selected_packages': [name + ('=' + version if version else '') for name, version in sorted(selected.items())],
              'deferred_packages': deferred_packages(selected, packages),
              'dependency_scope': 'Selected local and declared repository inputs; image resolution records Debian dependencies'}
    # The bare source contains links/metadata owned by Git. Its commit and archive
    # are verified separately; all package/configuration data has an exact inventory.
    record['files'] = file_inventory_without_source(root)
    write(root / 'capture.json', encoded(record))
    return record


def file_inventory_without_source(root):
    return inventory(root)


def verify_inputs(configuration, root, expected):
    root = Path(root).resolve(strict=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError('Select a closed distribution input directory')
    if not re.fullmatch('[a-f0-9]{64}', expected or ''):
        raise ValueError('Distribution input manifest differs from the selected digest')
    # Parse the bytes that were checked, not a second read of the file.
    manifest = read_manifest(root, expected)
    value, raw = load_distribution(configuration)
    record = json.loads(manifest)
    if (record.get('schema'), record.get('kind'), record.get('status'), record.get('configuration_sha256')) != (
            1, 'distribution-inputs', 'captured', sha256_bytes(raw)):
        raise ValueError('Distribution configuration differs from the captured input')
    files = file_inventory_without_source(root)
    if files != record['files']:
        raise ValueError('Distribution input data changed after capture')
    revision = record['source']['revision']
    actual = run(['git', '-C', root / 'source.git', 'rev-parse', 'refs/heads/captured^{commit}']).decode().strip()
    if actual != revision:
        raise ValueError('Captured source reference changed')
    # The inventory has just read the archive, so do not read it again.
    if [item['sha256'] for item in files if item['file'] == 'source.tar'] != [record['source']['archive_sha256']]:
        raise ValueError('Captured source export changed')
    return value, record

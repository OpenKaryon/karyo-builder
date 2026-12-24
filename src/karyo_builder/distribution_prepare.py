# SPDX-License-Identifier: GPL-3.0-or-later
"""Compile frozen YAML inputs into internal image, archive and runtime plans."""
import copy
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from .apt_sources import Catalog, install
from .configuration_yaml import read_yaml
from .distribution_inputs import encoded, outside_git, protected_plan, sha256, verify_inputs, write
from .distribution_recipe import application_role, load_distribution
from .image_recipe import parse_image_recipe


def file_data(entry, secrets):
    value = entry['value']
    if 'secret' in value:
        data = secrets
        for field in value['secret'].split('.'):
            if not isinstance(data, dict) or field not in data:
                raise ValueError('A declared secret field is unavailable')
            data = data[field]
        if value.get('encoding', 'text') == 'json':
            return encoded(data)
    elif 'json' in value:
        return encoded(value['json'])
    else:
        data = value['text']
    if not isinstance(data, str):
        raise ValueError('Text file input must resolve to a string')
    result = data.encode()
    if len(result) > 1024 * 1024:
        raise ValueError('Provisioned file exceeds its limit')
    return result


def runtime_plan(value, root=None, secrets=None):
    """Passwords are chosen on the installed system, never rendered into media."""
    plan = {'schema': 1, 'users': copy.deepcopy(value['users']), 'files': [],
            'application_visibility': {'hidden_launchers': value['system']['hidden_launchers'],
                                       'hidden_autostart': value['system']['hidden_autostart'],
                                       'hidden_packages': value['system']['hidden_application_packages']},
            'extensions': copy.deepcopy(value['extensions'])}
    for user in plan['users']:
        for workspace in user['workspaces']:
            # Older installers must reject a protected plan in its entirety.
            if 'vpn_chain' in workspace:
                plan['schema'] = 2
            workspace['application_role'] = application_role(user['id'], workspace['id'])
    for index, entry in enumerate(value['files']):
        filename = 'file-' + str(index)
        binding = {key: entry[key] for key in ('user', 'workspace', 'target')}
        binding['payload'] = filename
        if 'secret' in entry['value']:
            if not value['confidential']:
                raise ValueError('Public images cannot request external credentials')
            binding['external'] = True
            if secrets is not None:
                # The compatibility option verifies availability only.
                checked_data(entry, secrets)
        elif root is not None:
            write(root / 'payload' / filename, checked_data(entry, {}))
        plan['files'].append(binding)
    if root is not None:
        write(root / 'plan.json', encoded(plan))
    return plan


def checked_data(entry, secrets):
    data = file_data(entry, secrets)
    if len(data) > 1024 * 1024:
        raise ValueError('Provisioned file exceeds its limit')
    return data


def _chain_seeds(plan, secrets):
    # These are host inputs, never file targets in a workspace home.
    for user in plan['users']:
        for workspace in user['workspaces']:
            if 'vpn_chain' not in workspace:
                continue
            key = user['id'] + '.' + workspace['id']
            entry = {'value': {'secret': 'vpn_chains.' + key, 'encoding': 'json'}}
            data = checked_data(entry, secrets)
            row = json.loads(data)
            if (len(data) > 65536 or type(row) is not dict
                    or set(row) != {'schema', 'links', 'dns', 'inner_sha256', 'outer_sha256', 'recovery'}
                    or type(row['schema']) is not int or row['schema'] != 1
                    or type(row['links']) is not dict or set(row['links']) != {'physical', 'carrier', 'applications', 'direct'}
                    or type(row['dns']) is not dict or set(row['dns']) != {'zone', 'upstream', 'records'}):
                raise ValueError('Expected a bounded external launch inventory')
            yield 'chain-' + key + '.json', data


def export_seeds(configuration, secrets_path, destination):
    """Separate operator action. No image, capture or archive path is used."""
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('Export requires a private root filesystem')
    value, _ = load_distribution(configuration)
    if not value['confidential']:
        raise ValueError('Public installations cannot export seeds')
    plan = runtime_plan(value)
    selected = [(binding['payload'], entry) for binding, entry in zip(plan['files'], value['files'])
                if binding.get('external')]
    if not selected and not protected_plan(value):
        raise ValueError('No external files are declared')
    secrets = read_yaml(secrets_path, private=True)[0]

    def payloads():
        for name, entry in selected:
            yield name, checked_data(entry, secrets)
        yield from _chain_seeds(plan, secrets)

    # Validate in memory first. Generate the same bytes from the same parsed
    # data during staging to avoid retaining hundreds of copies of one field.
    names = [name for name, _ in payloads()]
    canonical = (json.dumps(plan, sort_keys=True, ensure_ascii=False) + '\n').encode()
    binding = encoded({'schema': 1, 'plan': hashlib.sha256(canonical).hexdigest(), 'files': names})
    target = Path(destination)
    if not target.name or target.name == '..':
        raise ValueError('Select a new seed directory')
    # Resolve only the parent. Even a dangling link occupies the final name.
    _publish_private(outside_git(target.parent) / target.name, payloads(), binding)
    return {'status': 'exported', 'files': len(names)}


def _rename_new(staged, destination):
    """Linux renameat2 publishes a complete directory only at a vacant name."""
    at_fdcwd, noreplace = -100, 1
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise ValueError('Seed publication requires Linux renameat2') from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(at_fdcwd, os.fsencode(staged), at_fdcwd, os.fsencode(destination), noreplace):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _publish_private(directory, payloads, binding):
    # A private sibling keeps publication on the same filesystem.
    staged = Path(tempfile.mkdtemp(prefix='.karyo-seeds-', dir=directory.parent))
    try:
        for name, data in payloads:
            write(staged / name, data)
        write(staged / 'binding.json', binding)
        _rename_new(staged, directory)
    except BaseException:
        # Surface cleanup failures because the temporary files contain secrets.
        shutil.rmtree(staged)
        raise


def copy_inputs(source, target, records):
    target.mkdir()
    rows = []
    copied = {}
    for item in records:
        path = source / item['file']
        destination = target / path.name
        # Snapshots of different binaries may each carry their common source
        # closure. Capture already requires one input per binary package.
        if path.suffix != '.deb' and copied.get(path.name) == item['sha256']:
            continue
        copied[path.name] = item['sha256']
        if destination.exists():
            raise ValueError('Repository inputs require distinct basenames')
        shutil.copyfile(path, destination)
        if sha256(destination) != item['sha256']:
            raise ValueError('Package input changed during preparation')
        rows.append({'path': destination.relative_to(target.parent).as_posix(), 'sha256': item['sha256']})
    return rows


def prepare_distribution(configuration, inputs, expected, destination, *, secrets_path=None):
    """Preparation never runs package lifecycle scripts or image construction."""
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('Distribution preparation requires the separate root Linux build environment')
    source = Path(inputs).resolve(strict=True)
    value, record = verify_inputs(configuration, source, expected)
    supported = {'0.1.0-4'} if protected_plan(value) else {'0.1.0-3', '0.1.0-4'}
    if not any(item['package'] == 'karyo-linux-composition' and item['version'] in supported
               and item['architecture'] in ('amd64', 'all')
               and 'karyo-linux-composition=' + item['version'] in record['selected_packages']
               for item in record['packages']):
        raise ValueError('Capture the compatible composition runtime package before preparing media')
    if secrets_path and not value['confidential']:
        raise ValueError('Public installations cannot use a secrets file')
    secrets = read_yaml(secrets_path, private=True)[0] if secrets_path else None
    root = outside_git(destination)
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError('Prepared and fetched inputs need separate directories')
    base = parse_image_recipe((source / 'base-image.json').read_bytes())
    base['packages'] = record['selected_packages']
    base['version'] = value['system']['version']
    base['archive_areas'] = list(dict.fromkeys([*base['archive_areas'],*value['system']['archive_areas']]))
    normalized = json.loads((source / 'configuration.json').read_bytes())
    base['foreign_architectures'] = normalized['system']['foreign_architectures']
    # An invalid image plan, such as a disabled architecture, creates no destination.
    parse_image_recipe(encoded(base))
    root.mkdir(mode=0o700, parents=True)
    write(root / 'image.json', encoded(base))
    # Keep DSC closures explicitly supplied beside local binaries. Validation by
    # the repository stage rejects missing or unrelated source archive members.
    selected_files = record['archive_inputs']
    repository_inputs = copy_inputs(source, root / 'packages', selected_files)
    if not repository_inputs:
        raise ValueError('Installation media requires at least one captured archive package')
    repository = {'schema': 1, 'codename': base['distribution'], 'architecture': base['architecture'],
                  'foreign_architectures': base['foreign_architectures'], 'component': 'main',
                  'origin': value['system']['name'], 'label': value['system']['name'],
                  'validity': {'kind': 'installation-media'}, 'inputs': repository_inputs}
    write(root / 'repository.json', encoded(repository))
    overlay = root / 'overlay'
    overlay.mkdir(mode=0o700)
    chroot = overlay / 'includes.chroot'
    plan = runtime_plan(value, chroot / 'etc/karyo-linux/composition', secrets)
    if value['repositories']:
        managed = [row['id'] for row in value['repositories'] if row['runtime_source'] == 'managed']
        install(chroot, Catalog.load(source / 'catalog.json'), prefix='karyo-composition', source_ids=managed)
    modules = value['system']['modules']
    if modules:
        write(chroot / 'etc/modules-load.d/karyo-composition.conf', ('\n'.join(modules) + '\n').encode(), 0o644)
    # Typed unit names are data passed to the generic runtime. No shell is
    # generated from configuration or secret values.
    write(chroot / 'etc/karyo-linux/composition/system.json', encoded({
        'schema': 1, 'masked_services': value['system']['masked_services']}))
    # A closed build workspace must not make ordinary image directories private.
    # live-build preserves directory modes when merging includes.chroot.
    private = chroot / 'etc/karyo-linux/composition'
    chroot.chmod(0o755)
    for path in chroot.rglob('*'):
        if path.is_dir():
            path.chmod(0o700 if path == private or path.is_relative_to(private) else 0o755)
    write(overlay / 'hooks/live/0930-karyo-composition.hook.chroot',
          b'#!/bin/sh\nset -eu\n/usr/sbin/karyo-linux-composition apply-system\n', 0o755)
    # Source refs must remain usable by the existing image exporter even after
    # the authoring checkout advances or disappears.
    shutil.copytree(source / 'source.git', root / 'source.git')
    write(root / 'build.json', encoded({'schema': 1, 'kind': 'prepared-distribution',
        'confidential': value['confidential'], 'configuration': 'source.git',
        'revision': record['source']['revision'], 'input_manifest_sha256': expected,
        'signing_key': value['output'].get('signing_key'),
        'runtime': {'package': 'karyo-linux-composition', 'schema': plan['schema']}}))
    return {'status': 'prepared', 'packages': len(record['packages']), 'files': len(value['files']),
            'confidential': value['confidential'], 'image_build': 'not-run', 'signing': 'not-run'}

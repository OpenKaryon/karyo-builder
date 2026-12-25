# SPDX-License-Identifier: GPL-3.0-or-later
"""Compile frozen YAML inputs into internal image, archive and runtime plans.

The packaged recipe program forms all plans and exports all seeds. runtime_plan,
file_data and checked_data are the reference that tests compare it with. No command
may use them, not even if the program fails.
"""
import copy
import json
import os
from pathlib import Path
import shutil

from .apt_sources import Catalog, install
from .distribution_inputs import encoded, new_directory, protected_plan, verify_inputs, write
from .distribution_recipe import application_role
from .image_recipe import parse_image_recipe
from .native_inputs import copy_inputs
from .native_publication import compile_tree, export_tree, published
from .native_secrets import check, request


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


def runtime_plan(value, root=None):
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


def export_seeds(configuration, secrets_path, destination):
    """Separate operator action. No image, capture or archive path is used."""
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('Export requires a private root filesystem')
    directory = new_directory(destination, 'Select a new seed directory')
    with published(directory, '.karyo-seeds-') as stage:
        files = export_tree(configuration, secrets_path, stage)
    return {'status': 'exported', 'files': files}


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
    if secrets_path:
        # The compatibility option verifies availability only, and only of files.
        references = [entry['value'] for entry in value['files'] if 'secret' in entry['value']]
        check(secrets_path, [request(item['secret'], item.get('encoding', 'text')) for item in references])
    root = new_directory(destination, 'Select a new directory for the prepared build')
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError('Prepared and fetched inputs need separate directories')
    base = parse_image_recipe((source / 'base-image.json').read_bytes())
    normalized = json.loads((source / 'configuration.json').read_bytes())
    root.parent.mkdir(parents=True, exist_ok=True)
    with published(root, '.karyo-prepare-') as stage:
        # Keep DSC closures explicitly supplied beside local binaries. Validation by
        # the repository stage rejects missing or unrelated source archive members.
        repository_inputs = copy_inputs(source, stage / 'packages', record['archive_inputs'])
        if not repository_inputs:
            raise ValueError('Installation media requires at least one captured archive package')
        compile_tree(stage, {
            'recipe': value, 'base': base, 'selected': record['selected_packages'],
            'foreign': normalized['system']['foreign_architectures'], 'inputs': repository_inputs,
            'revision': record['source']['revision'], 'digest': expected})
        # An invalid image plan, such as a disabled architecture, creates no destination.
        parse_image_recipe((stage / 'image.json').read_bytes())
        chroot = stage / 'overlay/includes.chroot'
        if value['repositories']:
            managed = [row['id'] for row in value['repositories'] if row['runtime_source'] == 'managed']
            install(chroot, Catalog.load(source / 'catalog.json'), prefix='karyo-composition', source_ids=managed)
        # A closed build workspace must not make ordinary image directories private.
        # live-build preserves directory modes when merging includes.chroot.
        private = chroot / 'etc/karyo-linux/composition'
        chroot.chmod(0o755)
        for path in chroot.rglob('*'):
            if path.is_dir():
                path.chmod(0o700 if path == private or path.is_relative_to(private) else 0o755)
        # Source refs must remain usable by the existing image exporter even after
        # the authoring checkout advances or disappears.
        shutil.copytree(source / 'source.git', stage / 'source.git')
    return {'status': 'prepared', 'packages': len(record['packages']), 'files': len(value['files']),
            'confidential': value['confidential'], 'image_build': 'not-run', 'signing': 'not-run'}

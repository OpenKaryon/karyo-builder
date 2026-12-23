# SPDX-License-Identifier: GPL-3.0-or-later
"""Small explicit live-image contract; no derivative defaults are guessed."""
import json
from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit

from .recipe import fields, text
from .architectures import foreign_architectures
from .vendor_recipe import unique


def parse_image_recipe(raw):
    value = json.loads(raw, object_pairs_hook=unique)
    expected = ['schema', 'distribution', 'architecture', 'edition', 'version',
                'configuration_directory', 'archive_areas', 'packages', 'boot_arguments',
                'mirror', 'security_mirror']
    if isinstance(value, dict) and 'foreign_architectures' in value:
        expected.append('foreign_architectures')
    fields(value, expected, 'image recipe')
    foreign = foreign_architectures(value)
    if type(value['schema']) is not int or value['schema'] != 1:
        raise ValueError('Only image recipe schema 1 is supported')
    if (value['distribution'], value['architecture']) != ('trixie', 'amd64'):
        raise ValueError('The first image stage targets Debian trixie amd64')
    if value['edition'] not in ('standard-preview', 'standard', 'workstation'):
        raise ValueError('Unknown image edition')
    if not isinstance(value['version'], str) or not re.fullmatch(r'[0-9][a-z0-9.+-]{0,39}', value['version']):
        raise ValueError('Image version must be a short filename component')
    path = PurePosixPath(value['configuration_directory'])
    if path.is_absolute() or any(p in ('..', '.') for p in path.parts) or not path.parts:
        raise ValueError('Image configuration must select a relative Git directory')
    for field, pattern in (('packages', r'[a-z0-9][a-z0-9+.-]+(?::(?:amd64|i386))?(?:=[A-Za-z0-9.+:~_-]+)?'),
                           ('archive_areas', r'main|contrib|non-free|non-free-firmware')):
        items = value[field]
        if not isinstance(items, list) or not items or len(set(items)) != len(items):
            raise ValueError(field + ' must be a non-empty distinct list')
        if any(not isinstance(item, str) or not re.fullmatch(pattern, item) for item in items):
            raise ValueError('Invalid image ' + field)
    for package in value['packages']:
        name = package.partition('=')[0]
        if ':' in name and name.rsplit(':', 1)[1] not in ['amd64', *foreign]:
            raise ValueError('An image package architecture must be explicitly enabled')
    # The native qualifier names the same package as the unqualified selector.
    kernel = ('linux-image-amd64', 'linux-image-amd64:amd64')
    if 'main' not in value['archive_areas'] or not any(item.partition('=')[0] in kernel for item in value['packages']):
        raise ValueError('A Debian image requires main and the stock amd64 kernel metapackage')
    text(value['boot_arguments'], 'boot arguments')
    for field in ('mirror', 'security_mirror'):
        address = urlsplit(value[field])
        if (address.scheme not in ('http', 'https') or not address.hostname or address.username
                or address.password or address.query or address.fragment):
            raise ValueError('Image mirrors must be explicit HTTP(S) archive URLs without credentials')
    return value


def image_filename(recipe):
    edition = '' if recipe['edition'] == 'standard' else '-' + recipe['edition']
    return f"karyo-linux{edition}-{recipe['version']}-amd64.iso"

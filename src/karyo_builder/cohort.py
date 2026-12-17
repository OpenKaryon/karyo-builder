# SPDX-License-Identifier: GPL-3.0-or-later
"""Check release inputs and optional already authenticated binary indexes."""
from email.parser import Parser
from pathlib import Path
import re
import subprocess

from .image_recipe import parse_image_recipe
from .recipe import load_recipe


def check_cohort(recipes, images, indexes=()):
    packages = {}
    for recipe in recipes:
        row = recipe['package']
        name = row['name']
        if name in packages:
            raise ValueError('Duplicate package recipe: ' + name)
        packages[name] = row
    if not packages or not images:
        raise ValueError('Select package recipes and release images')
    versions = {name: row['version'] for name, row in packages.items()}
    for name, row in packages.items():
        for relation in row['depends']:
            match = re.fullmatch(r'(karyo-[a-z0-9+.-]+)(?: \((=|>=|<=|<<|>>) ([^\s)]+)\))?', relation)
            if not match:
                if relation.startswith('karyo-'):
                    raise ValueError('Unsupported local dependency expression in ' + name)
                continue
            other, operator, requested = match.groups()
            if other not in versions:
                raise ValueError(f'{name} requires an absent recipe: {other}')
            if operator and subprocess.run(['dpkg', '--compare-versions', versions[other], operator,
                                            requested], check=False).returncode:
                raise ValueError(f'{name} needs {relation}, selected {versions[other]}')
    report = {}
    needed = set()
    for image in images:
        edition = image['edition']
        if edition in report:
            raise ValueError('Duplicate release edition')
        selected = set()
        for selector in image['packages']:
            if not selector.startswith('karyo-'):
                continue
            qualified, _, pin = selector.partition('=')
            name, _, arch = qualified.partition(':')
            if not pin or versions.get(name) != pin:
                raise ValueError(f'{edition} selector differs from package recipe: {selector}')
            if packages[name]['architecture'] not in (arch or image['architecture'], 'all'):
                raise ValueError(f'{edition} selector architecture differs: {selector}')
            selected.add(name)
        if not selected:
            raise ValueError('No distribution packages selected by ' + edition)
        report[edition] = len(selected)
        needed.update(selected)
    # Include the dependency closure, even for packages absent from the top-level list.
    queue = list(needed)
    while queue:
        for relation in packages[queue.pop()]['depends']:
            name = relation.split(' ', 1)[0]
            if name in packages and name not in needed:
                queue.append(name)
                needed.add(name)
    if indexes:
        found = set()
        for text in indexes:
            for stanza in text.split('\n\n'):
                row = Parser().parsestr(stanza)
                found.add((row.get('Package'), row.get('Version'), row.get('Architecture')))
        missing = [name for name in sorted(needed)
                   if (name, versions[name], packages[name]['architecture']) not in found]
        if missing:
            raise ValueError('Missing release binaries in supplied indexes: ' + ', '.join(missing))
    return {'editions': report, 'recipes': len(packages), 'required_binaries': len(needed),
            'index_comparison': 'matched' if indexes else 'not-run'}


def check_release(args):
    paths = [path for folder in args.recipes for path in sorted(Path(folder).glob('*.json'))]
    return check_cohort([load_recipe(p) for p in paths],
                        [parse_image_recipe(Path(p).read_bytes()) for p in args.images],
                        [Path(p).read_text(encoding='utf-8') for p in args.indexes])

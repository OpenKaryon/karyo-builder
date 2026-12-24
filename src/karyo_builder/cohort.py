# SPDX-License-Identifier: GPL-3.0-or-later
"""Check release inputs and optional already authenticated binary indexes."""
from email.parser import Parser
from pathlib import Path
import re
import subprocess

from .image_recipe import parse_image_recipe
from .recipe import load_recipe


ALTERNATIVE = re.compile(r'([a-z0-9][a-z0-9+.-]+)(?::([a-z0-9-]+))?\s*'
                         r'(?:\(\s*(<<|<=|=|>=|>>)\s*([^\s()]+)\s*\))?')


def viable_alternatives(name, clause, packages):
    """Return local names and external expressions, in preference order, that may satisfy a clause."""
    viable, problems = [], []
    for alternative in (part.strip() for part in clause.split('|')):
        match = ALTERNATIVE.fullmatch(alternative)
        other = match[1] if match else alternative
        if not other or (not match and other.startswith('karyo-')):
            raise ValueError('Unsupported local dependency expression in ' + name)
        if not other.startswith('karyo-') and other not in packages:
            # External packages are resolved later against the Debian snapshot.
            viable.append(alternative)
        elif other not in packages:
            problems.append(f'{name} requires an absent recipe: {other}')
        elif match[2] not in (None, 'amd64'):
            # Recipes are native amd64 and cannot declare "Multi-Arch: allowed" for :any.
            problems.append(f'{name} needs {alternative}, unavailable from a native recipe')
        elif match[3] and subprocess.run(['dpkg', '--compare-versions', packages[other]['version'], match[3],
                                          match[4]], check=False).returncode:
            problems.append(f'{name} needs {alternative}, selected {packages[other]["version"]}')
        else:
            viable.append(other)
    if not viable:
        raise ValueError('; '.join(problems))
    return viable


def dependency_closure(selected, requirements):
    """Add preferred alternatives, settling single-choice dependencies first."""
    needed = set(selected)
    while True:
        unmet = [choices for name in sorted(needed) for choices in requirements.get(name, ())
                 if needed.isdisjoint(choices)]
        if not unmet:
            return needed & requirements.keys()
        needed.add(min(unmet, key=len)[0])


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
    # Recipe entries are copied verbatim into Depends, so one entry may hold several clauses.
    requirements = {name: [viable_alternatives(name, clause, packages)
                           for relation in row['depends'] for clause in relation.split(',')]
                    for name, row in packages.items()}
    report = {}
    needed = set()
    for image in images:
        edition = image['edition']
        if edition in report:
            raise ValueError('Duplicate release edition')
        selected, external = set(), set()
        for selector in image['packages']:
            qualified, _, pin = selector.partition('=')
            name, _, arch = qualified.partition(':')
            if not selector.startswith('karyo-'):
                if name not in packages and arch in ('', image['architecture']):
                    external.add(name)
                continue
            if not pin or versions.get(name) != pin:
                raise ValueError(f'{edition} selector differs from package recipe: {selector}')
            if packages[name]['architecture'] not in (arch or image['architecture'], 'all'):
                raise ValueError(f'{edition} selector architecture differs: {selector}')
            selected.add(name)
        if not selected:
            raise ValueError('No distribution packages selected by ' + edition)
        report[edition] = len(selected)
        # Each edition is installed separately, so another edition cannot satisfy its dependencies.
        needed.update(dependency_closure(selected | external, requirements))
    if indexes:
        found = {}
        for text in indexes:
            for stanza in re.split(r'\n(?:[ \t]*\n)+', text.strip()):
                row = Parser().parsestr(stanza)
                identity = (row.get('Package'), row.get('Version'), row.get('Architecture'))
                found.setdefault(identity, set()).update(
                    value.strip().lower() for value in row.get_all('SHA256', []))
        identities = {name: (name, versions[name], packages[name]['architecture']) for name in sorted(needed)}
        missing = [name for name, identity in identities.items() if identity not in found]
        if missing:
            raise ValueError('Missing release binaries in supplied indexes: ' + ', '.join(missing))
        conflicts = [name for name, identity in identities.items() if len(found[identity]) > 1]
        if conflicts:
            raise ValueError('Conflicting release binaries in supplied indexes: ' + ', '.join(conflicts))
    return {'editions': report, 'recipes': len(packages), 'required_binaries': len(needed),
            'index_comparison': 'matched' if indexes else 'not-run'}


def recipe_files(folders):
    """List every selected directory; Path.glob would silently skip an absent one."""
    paths = []
    for position, folder in enumerate(folders, 1):
        try:
            entries = sorted(Path(folder).iterdir())
        except OSError:
            # Report the option's position because its path may be private.
            raise ValueError(f'Package recipe directory {position} is missing or unreadable') from None
        paths.extend(path for path in entries if path.match('*.json'))
    return paths


def check_release(args):
    return check_cohort([load_recipe(p) for p in recipe_files(args.recipes)],
                        [parse_image_recipe(Path(p).read_bytes()) for p in args.images],
                        [Path(p).read_text(encoding='utf-8') for p in args.indexes])

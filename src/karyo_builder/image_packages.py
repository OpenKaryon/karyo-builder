# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate exact APT selectors into native live-build lists and scoped pins."""
import re


def package_plan(recipe):
    packages = []
    pins = {}
    versions = {}
    native = recipe.get('architecture', 'amd64')
    for selector in recipe['packages']:
        name, separator, version = selector.partition('=')
        if name not in packages:
            packages.append(name)
        if separator:
            # An unqualified selector targets the native architecture, as in reconcile.
            package, _, architecture = name.partition(':')
            target = package + ':' + (architecture or native)
            if versions.setdefault(target, version) != version:
                raise ValueError('Conflicting exact image versions for ' + target)
            pins[name] = version
    preferences = []
    for name, version in pins.items():
        # The first specific match selects the exact version; the following
        # record rejects other versions, including a missing requested input.
        preferences.append('Package: ' + name + '\nPin: version ' + version +
                           '\nPin-Priority: 1001\n\nPackage: ' + name +
                           '\nPin: version *\nPin-Priority: -1\n')
    return {'schema': 1, 'selectors': list(recipe['packages']), 'packages': packages,
            'build_apt_preferences': '\n'.join(preferences),
            'scope': 'Chroot-only exact version selection; removed by native live-build before shipping'}


def reconcile(selectors, installed, native):
    """Match requested identities against installed packages, never cache hits."""
    direct, virtual = {}, {}
    for row in installed:
        name, arch = row['package'], row['architecture']
        direct.setdefault(name, []).append((arch, row['version'], row))
        for field in row.get('provides', '').split(','):
            match = re.fullmatch(r'([a-z0-9][a-z0-9.+-]*)(?:\s*\(=\s*([^\s()]+)\))?', field.strip())
            if match:
                virtual.setdefault(match[1], []).append((arch, match[2], row))

    matches, failures = [], []
    for selector in selectors:
        qualified, _, pin = selector.partition('=')
        name, _, requested = qualified.partition(':')
        arch = requested or native
        candidates = direct.get(name, [])
        # A conflicting installed real package cannot be excused by an
        # unrelated provider. Replaces alone never supplies a dependency.
        kind = 'package' if candidates else 'provides'
        candidates = candidates or virtual.get(name, [])
        suitable = [(version, row) for actual, version, row in candidates
                    if actual in (arch, 'all') and (not pin or version == pin)]
        if not suitable:
            found = ', '.join(f"{r['package']}:{a}={v or 'unversioned'}" for a, v, r in candidates)
            failures.append(selector + ' (found ' + (found or 'none') + ')')
            continue
        version, row = suitable[0]
        matches.append({'selector': selector, 'match': kind, 'matched_version': version,
                        **{key: row[key] for key in ('package', 'architecture', 'version')}})
    if failures:
        raise ValueError('Unsatisfied image package selectors: ' + '; '.join(failures))
    return matches

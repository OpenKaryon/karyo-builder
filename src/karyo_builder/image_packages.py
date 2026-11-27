# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate exact APT selectors into native live-build lists and scoped pins."""


def package_plan(recipe):
    packages = []
    pins = {}
    for selector in recipe['packages']:
        name, separator, version = selector.partition('=')
        if name not in packages:
            packages.append(name)
        if separator:
            if name in pins and pins[name] != version:
                raise ValueError('Conflicting exact image versions for ' + name)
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

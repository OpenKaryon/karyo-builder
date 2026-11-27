# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicit secondary Debian package architectures; the boot target stays amd64."""


def foreign_architectures(recipe):
    values = recipe.get('foreign_architectures', [])
    if not isinstance(values, list) or any(value != 'i386' for value in values) or len(values) > 1:
        raise ValueError('foreign_architectures must be an empty list or ["i386"] for amd64')
    return values

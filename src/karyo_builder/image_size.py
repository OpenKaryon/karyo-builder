# SPDX-License-Identifier: GPL-3.0-or-later
"""Measured image contributions; logical path bytes are not allocated disk use."""
from email.parser import Parser
import hashlib
from pathlib import Path
import subprocess

from .image_inputs import is_installed


def sha256(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream, 'sha256').hexdigest()


def regular_files(listing):
    files = []
    for line in listing.splitlines():
        if not line.startswith('-'):continue
        fields = line.split(None, 5)
        if len(fields) != 6 or not fields[2].isdigit() or not fields[5].startswith('squashfs-root/'):
            raise ValueError('Unsupported native SquashFS regular-file listing')
        files.append({'file':fields[5][len('squashfs-root/'):], 'bytes':int(fields[2])})
    if not files:raise ValueError('No regular files found in the image rootfs')
    return files


def package_sizes(status):
    records = []
    missing = []
    for paragraph in status.split('\n\n'):
        row = Parser().parsestr(paragraph)
        if not is_installed(row):continue
        identity = {key.lower():row.get(key, '') for key in ('Package', 'Version', 'Architecture')}
        if not all(identity.values()):raise ValueError('Incomplete installed package identity')
        size = row.get('Installed-Size')
        if size is None:
            missing.append(identity)
        elif not size.isdigit():
            raise ValueError('Invalid native package Installed-Size')
        else:
            records.append(dict(identity, installed_size_kib=int(size)))
    if not records and not missing:raise ValueError('Image rootfs has no installed packages')
    return records, missing


def image_size_report(build, iso):
    build, iso = Path(build), Path(iso)
    squashfs = build / 'binary/live/filesystem.squashfs'
    listing = subprocess.check_output(['unsquashfs', '-lln', str(squashfs)], text=True)
    files = regular_files(listing)
    status = subprocess.check_output(['unsquashfs', '-cat', str(squashfs), 'var/lib/dpkg/status'], text=True)
    packages, missing = package_sizes(status)
    categories = {'firmware':('usr/lib/firmware/', 'lib/firmware/'),
                  'kernel_modules':('usr/lib/modules/', 'lib/modules/'),
                  'documentation':('usr/share/doc/',),
                  'offline_archive':('opt/karyo/archive/',)}
    assets = [{'file':p.relative_to(build / 'binary').as_posix(), 'bytes':p.stat().st_size,
               'sha256':sha256(p)} for p in sorted((build / 'binary/live').iterdir())
              if p.is_file() and p != squashfs and not p.is_symlink()]
    return {'schema':1, 'generator_sha256':sha256(Path(__file__)),
        'scope':'Measured compressed artifacts, native package estimates and regular pathname sizes; not installed disk allocation',
        'limitations':['Regular pathname totals may count hard-linked content more than once',
                       'Directory metadata, sparse allocation and filesystem overhead are not regular pathname bytes',
                       'Installed-Size is package metadata, not a sum of measured files or compressed contributions'],
        'iso':{'bytes':iso.stat().st_size, 'sha256':sha256(iso)},
        'rootfs':{'compressed_bytes':squashfs.stat().st_size, 'sha256':sha256(squashfs),
                  'regular_path_bytes':sum(v['bytes'] for v in files), 'regular_paths':len(files)},
        'boot_assets':assets,
        'category_regular_path_bytes':{key:sum(v['bytes'] for v in files if v['file'].startswith(prefixes))
                                       for key,prefixes in categories.items()},
        'largest_regular_paths':sorted(files, key=lambda v:(-v['bytes'],v['file']))[:30],
        'installed_package_size_kib':sum(v['installed_size_kib'] for v in packages),
        'installed_packages':len(packages)+len(missing),
        'packages_without_installed_size':missing,
        'packages_by_installed_size':sorted(packages, key=lambda v:(-v['installed_size_kib'],v['package']))}

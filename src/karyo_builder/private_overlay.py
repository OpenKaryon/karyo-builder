# SPDX-License-Identifier: GPL-3.0-or-later
"""Capture explicit confidential image inputs outside the configuration Git tree."""
import os
from pathlib import Path
import shutil
import stat

MAX_FILE = 64 * 1024**2
MAX_TOTAL = 256 * 1024**2
SECTIONS = {'includes.chroot', 'hooks', 'archives'}


def capture_private_overlay(source, destination):
    source = Path(source).absolute()
    if source.is_symlink() or not source.is_dir():
        raise ValueError('Private overlay must be a real directory')
    if os.name == 'posix' and source.stat().st_mode & 0o077:
        raise ValueError('Private overlay directory must have mode 0700')
    destination = Path(destination).absolute()
    if (destination.exists() or destination.is_symlink()
            or destination.resolve().is_relative_to(source.resolve())
            or source.resolve().is_relative_to(destination.resolve())):
        raise ValueError('Private overlay capture needs a separate fresh directory')
    destination.mkdir(mode=0o700)
    count, total = 0, 0
    for path in sorted(source.rglob('*')):
        relative = path.relative_to(source)
        if relative.parts[0] not in SECTIONS:
            raise ValueError('Private overlay supports includes.chroot, hooks and archives only')
        info = path.lstat()
        target = destination / relative
        if stat.S_ISDIR(info.st_mode):
            mode = stat.S_IMODE(info.st_mode) & 0o777
            target.mkdir(mode=mode)
            target.chmod(mode)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Private overlay accepts regular files without links only')
        if info.st_size > MAX_FILE or total + info.st_size > MAX_TOTAL:
            raise ValueError('Private overlay exceeds its configuration-size budget')
        with path.open('rb') as reader:
            opened = os.fstat(reader.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                raise ValueError('Private overlay changed while being captured')
            with target.open('xb') as writer:
                shutil.copyfileobj(reader, writer)
            after = os.fstat(reader.fileno())
            if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns) or target.stat().st_size != info.st_size:
                raise ValueError('Private overlay changed while being captured')
        target.chmod(stat.S_IMODE(info.st_mode) & 0o777)
        count += 1
        total += info.st_size
    if not count:
        raise ValueError('Private overlay must contain files')
    # No paths, secret-file hashes, contents or operator locations in artifacts.
    return {'confidential': True, 'files': count, 'bytes': total,
            'retained_inputs': 'private-build-workspace', 'publication': 'private-only'}


def merge_private_overlay(source, configuration):
    source, configuration = Path(source), Path(configuration)
    for path in sorted(source.rglob('*')):
        target = configuration / path.relative_to(source)
        if path.is_dir():
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                raise ValueError('Private overlay conflicts with base configuration')
            if not target.exists():
                mode = stat.S_IMODE(path.stat().st_mode) & 0o777
                target.mkdir(mode=mode)
                target.chmod(mode)
        else:
            if target.exists() or target.is_symlink():
                raise ValueError('Private overlay cannot replace base configuration files')
            shutil.copy2(path, target)


def protect_private_artifacts(folder):
    folder = Path(folder)
    folder.chmod(0o700)
    for path in folder.rglob('*'):
        if path.is_symlink():
            raise ValueError('Unexpected symlink in private image artifacts')
        path.chmod(0o700 if path.is_dir() else 0o600)

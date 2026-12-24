# SPDX-License-Identifier: GPL-3.0-or-later
"""Bind the shipped package set to exact native APT/cache binary inputs."""
from email.parser import Parser
import hashlib
import os
from pathlib import Path
import subprocess


def sha256(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream, 'sha256').hexdigest()


def tool_output(arguments, **options):
    """Return a native tool's output; its diagnostics stay inside exceptions.

    Children inherit descriptor 2 even while sys.stderr is redirected. An absent
    tool stays FileNotFoundError and a nonzero exit stays CalledProcessError;
    callers reject malformed output with ValueError.
    """
    try:
        # Capture bytes so a warning in the tool's locale cannot break decoding.
        output = subprocess.check_output(arguments, stderr=subprocess.PIPE, **options)
    except subprocess.CalledProcessError as error:
        # The CLI prints stderr or the command. Neither is safe to forward because
        # even a single diagnostic may include arbitrary file names and arguments.
        # The original failure remains available to callers via __context__.
        raise subprocess.CalledProcessError(error.returncode, arguments[0]) from None
    return output.decode('utf-8')


def binary_identity(path):
    text = tool_output(['dpkg-deb', '--show',
        '--showformat=${Package}\t${Version}\t${Architecture}\n', str(path)])
    values = text.strip().split('\t')
    if len(values) != 3 or any(not value or '\n' in value for value in values):
        raise ValueError('Invalid native binary identity: ' + path.name)
    return tuple(values)


def is_installed(row):
    """The first word is only the requested selection; the package is still shipped."""
    fields = row.get('Status', '').split()
    return (len(fields) == 3 and fields[0] in ('unknown', 'install', 'hold', 'deinstall', 'purge')
            and fields[1:] == ['ok', 'installed'])


def verify_media_access(filesystem, repository):
    """Reject a final filesystem whose signed media tree is inaccessible to APT."""
    archive = Path('opt/karyo/archive')
    source = Path('etc/apt/sources.list.d/karyo-media.sources')
    key = Path('usr/share/keyrings/karyo-archive.gpg')
    required = {source: '-rw-r--r--', key: '-rw-r--r--'}
    for path in repository.rglob('*'):
        # Capture copies empty directories too, although its inventory lists files only.
        if path.is_file() or path.is_dir():
            required[archive / path.relative_to(repository)] = 'drwxr-xr-x' if path.is_dir() else '-rw-r--r--'
    for path in list(required):
        for parent in path.parents:
            required[parent] = 'drwxr-xr-x'
    # Listing the image itself includes parent permissions, even for the root.
    # Extracting and statting a copy could apply the caller's mask a second time.
    listing = tool_output(
        ['unsquashfs', '-lln', str(filesystem), str(source), str(key), str(archive)],
        env={**os.environ, 'LC_ALL': 'C'})
    for line in listing.splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            raise ValueError('Invalid media filesystem listing')
        path = Path(fields[5]).relative_to('squashfs-root')
        mode = required.pop(path, None)
        if mode is None or fields[0] != mode or fields[1] != '0/0':
            raise ValueError('Unexpected media path, owner or permissions in SquashFS: ' + str(path))
    if required:
        raise ValueError('Missing media path in SquashFS: ' + str(min(required)))


def installed_identities(squashfs, provides=None):
    raw = tool_output(['unsquashfs', '-cat', str(squashfs), 'var/lib/dpkg/status'])
    result = []
    names = set()
    for paragraph in raw.split('\n\n'):
        row = Parser().parsestr(paragraph)
        if not is_installed(row):continue
        identity = tuple(row.get(key, '') for key in ('Package', 'Version', 'Architecture'))
        if not all(identity) or (identity[0], identity[2]) in names:
            raise ValueError('The shipped package database has an ambiguous installed identity')
        names.add((identity[0], identity[2]));result.append(identity)
        if provides is not None and row.get('Provides'):
            provides[identity] = ' '.join(row['Provides'].split())
    if not result:raise ValueError('The shipped filesystem contains no installed packages')
    return sorted(result)


def package_inputs(build, repository):
    records = {}
    def capture(path, reference):
        if path.is_symlink() or not path.is_file():
            raise ValueError('An input binary is not an ordinary file')
        identity = binary_identity(path)
        digest = sha256(path);size = path.stat().st_size
        if identity in records:
            current = records[identity]
            if current['sha256'] != digest or current['bytes'] != size:
                raise ValueError('Different native binaries share a package/version/architecture identity: ' + identity[0])
        else:
            records[identity] = dict(zip(('package','version','architecture'), identity),
                                     sha256=digest, bytes=size, references=[])
        if reference not in records[identity]['references']:
            records[identity]['references'].append(reference)
    cache = build / 'cache'
    for stage in sorted(cache.glob('packages.*')):
        if not stage.is_dir() or stage.is_symlink():
            raise ValueError('Unexpected native package cache stage')
        for path in sorted(stage.glob('*.deb')):
            capture(path, {'kind':'live-build-cache','stage':stage.name,'file':path.name})
    for path in sorted((repository / 'pool').rglob('*.deb')):
        capture(path, {'kind':'selected-signed-archive','file':path.relative_to(repository).as_posix()})
    if not records:raise ValueError('The completed image retained no binary input evidence')
    return records


def metadata_inputs(build):
    records = []
    for stage in sorted((build / 'cache').glob('indices.*')):
        if not stage.is_dir() or stage.is_symlink():
            raise ValueError('Unexpected native APT metadata cache stage')
        for path in sorted(stage.iterdir()):
            if path.is_dir():continue
            if path.is_symlink() or not path.is_file():raise ValueError('Unexpected native APT metadata object')
            name = path.name
            kind = ('compiled-index' if name.endswith('.bin') else
                    'inrelease' if name.endswith('InRelease') else
                    'release-signature' if name.endswith('Release.gpg') else
                    'release' if name.endswith('Release') else
                    'packages-index' if 'Packages' in name else 'other-index-cache')
            # APT local-source cache filenames encode absolute build paths.
            # Publish their content identity and role, never those filenames.
            records.append({'stage':stage.name,'kind':kind,'bytes':path.stat().st_size,'sha256':sha256(path)})
    return sorted(records, key=lambda row:(row['stage'],row['kind'],row['sha256']))


def resolved_inputs(build, repository):
    build, repository = Path(build), Path(repository)
    provides = {}
    installed = installed_identities(build / 'binary/live/filesystem.squashfs', provides)
    inputs = package_inputs(build, repository)
    missing = [value for value in installed if value not in inputs]
    if missing:
        raise ValueError('Missing exact native binaries for shipped packages: ' +
                         ', '.join(':'.join(value) for value in missing))
    selected = set(installed)
    for identity, field in provides.items():
        inputs[identity]['provides'] = field
    return {'schema':1,'generator_sha256':sha256(Path(__file__)),
        'scope':'Exact shipped binary identities and retained native input hashes; not a byte-reproducibility claim',
        'installed':[inputs[value] for value in installed],
        'additional_build_inputs':[inputs[value] for value in sorted(inputs) if value not in selected],
        'apt_metadata_cache':metadata_inputs(build)}

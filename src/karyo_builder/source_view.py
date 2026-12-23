# SPDX-License-Identifier: GPL-3.0-or-later
"""Export an explicit directory-filtered view without altering captured sources."""
import copy
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import tarfile
import uuid

from . import __version__
from .cli import sha256
from .recipe import fields, text


def policy(path):
    raw = Path(path).read_bytes();value = json.loads(raw)
    fields(value, ('schema', 'snapshot_manifest_sha256', 'exclude_directories', 'reason'), 'source view')
    if type(value['schema']) is not int or value['schema'] != 1:
        raise ValueError('Only source-view schema 1 is supported')
    if not isinstance(value['snapshot_manifest_sha256'], str) or not re.fullmatch('[a-f0-9]{64}', value['snapshot_manifest_sha256']):
        raise ValueError('A source view requires an exact snapshot manifest SHA256')
    text(value['reason'], 'source-view reason')
    paths = value['exclude_directories']
    if not isinstance(paths, list) or not 1 <= len(paths) <= 64:
        raise ValueError('Select one to 64 explicit excluded directories')
    for name in paths:
        if (not isinstance(name, str) or not name or '\\' in name
                or PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts
                or str(PurePosixPath(name)) != name or name == '.'):
            raise ValueError('Excluded directories require canonical relative paths')
    if len(set(paths)) != len(paths) or any(a != b and b.startswith(a + '/') for a in paths for b in paths):
        raise ValueError('Excluded directories must be distinct and non-overlapping')
    return value, hashlib.sha256(raw).hexdigest()


class HashReader:
    def __init__(self, stream):
        self.stream = stream;self.digest = hashlib.sha256()

    def read(self, size=-1):
        data = self.stream.read(size);self.digest.update(data);return data


def check_links(links, external, excluded_by, matched, retained):
    if not links:
        return
    # Git archives may omit directory entries. Dropping the last member of
    # such a directory also removes the target of any link to its parent.
    vanished = {str(parent) for path in matched for parent in PurePosixPath(path).parents if parent.parts}
    for row in retained:
        if not vanished:
            break
        path = row['path']
        while path:
            vanished.discard(path)
            path = path.rpartition('/')[0]
    # Resolve components using archive entries only; the host filesystem is
    # never consulted. Declared external links are the only permitted exits.
    for name in links:
        pending, resolved, followed, outside = name.split('/'), [], 0, False
        while pending:
            part = pending.pop(0)
            if part in ('', '.'):
                continue
            if part == '..':
                if resolved:
                    resolved.pop();continue
                if outside:
                    break
                raise ValueError('A retained symlink escapes the snapshot: ' + name)
            resolved.append(part);current = '/'.join(resolved)
            if current in vanished or excluded_by(current):
                raise ValueError('A retained symlink targets an excluded directory: ' + name)
            if current not in links:
                continue
            target = links[current];followed += 1
            if followed > 40:
                raise ValueError('Retained symlink cycle/depth exceeded: ' + name)
            if external.get(current) == target:
                if pending:
                    raise ValueError('A retained symlink traverses an external symlink: ' + name)
                outside = True
            if target.startswith('/'):
                if outside:
                    break
                raise ValueError('A retained symlink escapes the snapshot: ' + name)
            resolved.pop();pending = target.split('/') + pending


def prepare_view(args):
    spec, recipe_hash = policy(args.recipe)
    snapshot = Path(args.snapshot).resolve(strict=True)
    manifest_file = snapshot / 'manifest.json'
    if sha256(manifest_file) != spec['snapshot_manifest_sha256']:
        raise ValueError('The selected snapshot manifest changed')
    original = json.loads(manifest_file.read_bytes())
    if not isinstance(original, dict) or (original.get('schema'), original.get('kind'), original.get('build_ready')) != (1, 'source-snapshot', True):
        raise ValueError('A source view needs a completed source snapshot')
    if 'source' not in original or 'source_date_epoch' not in original:
        raise ValueError('Snapshot source identity is incomplete')
    external = original.get('external_symlinks', {})
    if not isinstance(external, dict):
        raise ValueError('Snapshot external symlinks must be a path-to-target table')
    archive_info = original.get('archive', {})
    if not isinstance(archive_info, dict):
        raise ValueError('Snapshot archive identity is incomplete')
    name = archive_info.get('file', '')
    if not isinstance(name, str) or not name or Path(name).name != name or '/' in name or '\\' in name:
        raise ValueError('Snapshot archive requires a plain basename')
    source = snapshot / name
    if source.is_symlink() or not source.is_file() or source.stat().st_size != archive_info.get('bytes'):
        raise ValueError('Snapshot source archive is unavailable or changed')
    output = Path(args.output).resolve()
    if output == snapshot or output.is_relative_to(snapshot):
        raise ValueError('Source views must leave the original snapshot directory unchanged')
    output.mkdir(parents=True, exist_ok=True)
    job = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    stage = output / ('.partial-source-view-' + job);stage.mkdir()
    matched = set();excluded = 0;retained = [];links = {}

    def excluded_by(path):
        return next((prefix for prefix in spec['exclude_directories']
                     if path == prefix or path.startswith(prefix + '/')), None)

    try:
        destination = stage / 'source.tar.gz'
        with source.open('rb') as incoming_raw:
            if hashlib.file_digest(incoming_raw, 'sha256').hexdigest() != archive_info.get('sha256'):
                raise ValueError('Snapshot archive SHA256 changed')
            incoming_raw.seek(0)
            with destination.open('wb') as outgoing_raw, gzip.GzipFile(filename='', fileobj=outgoing_raw, mode='wb', mtime=0) as zipped:
                with tarfile.open(fileobj=incoming_raw, mode='r:*') as incoming, tarfile.open(fileobj=zipped, mode='w|', format=tarfile.PAX_FORMAT) as outgoing:
                    for member in incoming:
                        path = member.name.removeprefix('./')
                        if PurePosixPath(path).is_absolute() or '..' in PurePosixPath(path).parts:
                            raise ValueError('Snapshot contains a non-relative member')
                        prefix = excluded_by(path)
                        if prefix is not None:
                            matched.add(prefix);excluded += 1;continue
                        info = copy.copy(member)
                        row = {'path': path, 'mode': member.mode}
                        if member.isfile():
                            reader = HashReader(incoming.extractfile(member));outgoing.addfile(info, reader)
                            row.update(kind='file', bytes=member.size, sha256=reader.digest.hexdigest())
                        elif member.isdir():
                            outgoing.addfile(info);row['kind'] = 'directory'
                        elif member.issym():
                            links[posixpath.normpath(path)] = member.linkname
                            outgoing.addfile(info);row.update(kind='symlink', target=member.linkname)
                        else:
                            raise ValueError('Unsupported source snapshot member type')
                        retained.append(row)
            # Links may refer to later members, so check the complete table.
            check_links(links, external, excluded_by, matched, retained)
            incoming_raw.seek(0)
            if hashlib.file_digest(incoming_raw, 'sha256').hexdigest() != archive_info['sha256']:
                raise ValueError('Snapshot source changed while preparing its view')
        if matched != set(spec['exclude_directories']):
            raise ValueError('An excluded directory did not match the selected snapshot')
        if sha256(manifest_file) != spec['snapshot_manifest_sha256']:
            raise ValueError('Snapshot manifest changed while preparing its view')
        manifest = {'schema': 1, 'kind': 'source-view', 'builder_version': __version__,
                    'source': original['source'], 'source_date_epoch': original['source_date_epoch'],
                    'snapshot_manifest_sha256': spec['snapshot_manifest_sha256'], 'original_archive': archive_info,
                    'recipe_sha256': recipe_hash, 'policy': spec, 'excluded_members': excluded,
                    'retained_members': retained, 'archive': {'file': destination.name, 'sha256': sha256(destination), 'bytes': destination.stat().st_size},
                    'validation': {'source_bytes_unchanged': True, 'build_execution': 'not-run', 'license_verdict': 'not-evaluated'},
                    'exporter_sha256': sha256(Path(__file__))}
        (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        (stage / 'SHA256SUMS').write_text(manifest['archive']['sha256'] + '  source.tar.gz\n', encoding='utf-8')
        final = output / ('karyo-source-view-' + job);stage.rename(final)
    except BaseException:
        stage.rename(output / ('.failed-source-view-' + job));raise
    print('Source view: ' + str(final))
    return final, manifest


def source_view(args):
    prepare_view(args);return 0

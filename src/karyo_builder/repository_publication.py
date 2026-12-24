# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a verified static APT site; never upload or create signing keys."""
from datetime import datetime, timedelta, timezone
from email.parser import Parser
from email.utils import parsedate_to_datetime
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from urllib.parse import urlsplit
import uuid

from . import __version__
from .cli import command, discard_success, sha256
from .image import capture_repository
from .repository import file_inventory


def public_base(value):
    # The prepared site always serves its archive from apt/. Reading the port
    # also rejects a malformed or out-of-range one, which urlsplit accepts.
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.port == 0
            or not parsed.path.endswith('/apt/') or not value.endswith('/')
            or any(c.isspace() or ord(c) < 32 for c in value)):
        raise ValueError('Select an explicit HTTPS archive base URL ending in /apt/')
    return value


def release_date(fields):
    try:
        date, = fields.get_all('Date', [])
        created = parsedate_to_datetime(date)
    except (TypeError, ValueError, IndexError, OverflowError):
        created = None
    if created is None or created.tzinfo is None:
        raise ValueError('Publication requires one valid Date with a time zone')
    return created


def rolling_release(data, *, now=None, minimum_hours=24):
    fields = Parser().parsestr(data.decode('utf-8'))
    now = now or datetime.now(timezone.utc)
    created = release_date(fields)
    try:
        valid_until, = fields.get_all('Valid-Until', [])
        expires = parsedate_to_datetime(valid_until)
    except (TypeError, ValueError, IndexError, OverflowError):
        raise ValueError('Online publication requires dated, expiring Release metadata') from None
    if (expires.tzinfo is None
            or created > now + timedelta(minutes=5)
            or expires <= created or expires - now < timedelta(hours=minimum_hours)):
        raise ValueError('Release metadata is not ready for a fresh online publication')
    return fields, expires.isoformat()


def add_hash_indexes(repository, release):
    """Use signed SHA256 index entries, without rewriting or resigning Release."""
    fields = Parser().parsestr(release.read_text(encoding='utf-8'))
    references = []
    for line in (fields.get('SHA256') or '').splitlines():
        if not line.strip():
            continue
        digest, size, name = line.split()
        path = PurePosixPath(name)
        if (not re.fullmatch('[0-9a-f]{64}', digest) or not size.isdecimal()
                or path.is_absolute() or any(p in ('..', '.') for p in path.parts)):
            raise ValueError('Unexpected signed index reference')
        original = release.parent.joinpath(*path.parts)
        # Native reprepro can advertise an uncompressed Sources digest while
        # exporting only Sources.gz. Materialize that exact signed content in
        # the new site, leaving the captured input snapshot unchanged.
        if not original.exists() and original.name in ('Packages', 'Sources'):
            compressed = original.with_name(original.name+'.gz')
            if compressed.is_file() and not compressed.is_symlink():
                with gzip.open(compressed, 'rb') as stream:
                    data = stream.read(int(size)+1)
                import hashlib
                if len(data) != int(size) or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError('Compressed index does not reproduce its signed plain content')
                original.write_bytes(data)
        if (not original.is_file() or original.is_symlink()
                or original.stat().st_size != int(size) or sha256(original) != digest):
            raise ValueError('A signed index does not match its Release entry')
        target = original.parent / 'by-hash' / 'SHA256' / digest
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if sha256(target) != digest:
                raise ValueError('A retained index hash has conflicting contents')
        else:
            shutil.copyfile(original, target)
        references.append(target.relative_to(repository).as_posix())
    if not references:
        raise ValueError('Release has no SHA256 index entries')
    return sorted(references)


def check_consumer_indexes(fields, component, architectures):
    """Require signed package indexes for everything the consumer source selects."""
    names = {line.split()[-1] for line in fields['SHA256'].splitlines() if line.strip()}
    for architecture in architectures:
        index = component+'/binary-'+architecture+'/Packages'
        if names.isdisjoint(index+suffix for suffix in ('', '.gz', '.xz')):
            raise ValueError('Signed Release has no package index for '+component+' '+architecture)


def retain_previous(previous, expected, site):
    manifest = (previous / 'manifest.json').read_bytes()
    if hashlib.sha256(manifest).hexdigest() != expected:
        raise ValueError('Previous publication manifest does not match the selected input')
    value = json.loads(manifest)
    if (value.get('kind'), value.get('status')) != ('apt-publication', 'prepared'):
        raise ValueError('Previous input must be a prepared APT publication')
    if file_inventory(previous / 'site') != value['files']:
        raise ValueError('Previous publication changed after preparation')
    check_release_order(previous, site / 'apt/dists/trixie/Release')
    retained = []
    for row in value['files']:
        name = row['file']
        # Keep old package/source files and hashed indexes for consumers whose
        # signed index predates this deployment. Never retain an old Release
        # over the new channel metadata or copy unrelated site content.
        if not (name.startswith('apt/pool/') or '/by-hash/SHA256/' in name):
            continue
        target = site / name
        if target.exists():
            if sha256(target) != row['sha256']:
                raise ValueError('A retained package path has conflicting contents')
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(previous / 'site' / name, target)
            if sha256(target) != row['sha256']:
                raise ValueError('Previous publication changed during retention')
            retained.append(name)
    return retained


def check_release_order(previous, release):
    """Compare with a verified previous site, which may itself have expired."""
    try:
        old = Parser().parsestr((previous / 'site/apt/dists/trixie/Release').read_text(encoding='utf-8'))
        new = Parser().parsestr(release.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError('Release order needs a valid Date in both publications') from None
    if release_date(new) < release_date(old):
        raise ValueError('Release Date is older than the previous publication. Sign a freshly dated Release')


def check_previous_location(previous, output, source):
    if previous.is_relative_to(source) or source.is_relative_to(previous):
        raise ValueError('Retained publication must be separate from the signed input')
    # A completed result may share the output directory: each run stages and
    # publishes under its own new sibling name and only reads the previous one.
    completed = previous.parent == output and previous.name.startswith('karyo-apt-publication-')
    if output.is_relative_to(previous) or (previous.is_relative_to(output) and not completed):
        raise ValueError('Publication output must be separate from retained inputs')


def prepare_publication(args):
    base = public_base(args.base_url)
    fingerprint = args.key.upper()
    if not re.fullmatch('[A-F0-9]{40}|[A-F0-9]{64}', fingerprint):
        raise ValueError('Select a complete trusted publisher fingerprint')
    source = Path(args.snapshot).resolve(strict=True)
    output = Path(args.output).resolve()
    if source.is_relative_to(output) or output.is_relative_to(source):
        raise ValueError('Publication output must be separate from its signed input')
    previous = Path(args.previous).resolve(strict=True) if args.previous else None
    if bool(previous) != bool(args.previous_manifest_sha256):
        raise ValueError('Retained publication needs its explicit manifest SHA256')
    if previous:
        check_previous_location(previous, output, source)
    output.mkdir(parents=True, exist_ok=True)
    job = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    staged = output / ('.partial-publication-'+job)
    staged.mkdir()
    try:
        site = staged / 'site';site.mkdir()
        repository = site / 'apt'
        value, raw = capture_repository(source, args.manifest_sha256, repository)
        if value['configuration']['validity']['kind'] != 'rolling':
            raise ValueError('Installation-media archives cannot become an online rolling channel')
        release = repository / 'dists/trixie/Release'
        fields, expires = rolling_release(release.read_bytes())
        if fields.get('Codename') != 'trixie':
            raise ValueError('Unexpected signed distribution')
        with tempfile.TemporaryDirectory(prefix='karyo-publication-verify-') as temporary:
            plain = Path(temporary) / 'release'
            for name, extra in (('InRelease', ['--output', str(plain)]),
                                ('Release.gpg', [])):
                status = command(['gpgv', '--homedir', temporary, '--status-fd=1',
                                  '--keyring', str(repository/'archive-keyring.gpg'), *extra,
                                  str(release.with_name(name)),
                                  *([str(release)] if name == 'Release.gpg' else [])])
                rows = [line.split() for line in status.splitlines()
                        if line.startswith('[GNUPG:] VALIDSIG ')]
                if len(rows) != 1 or fingerprint not in (rows[0][2], rows[0][-1]):
                    raise ValueError('Archive was not signed by the selected publisher key')
            if plain.read_bytes() != release.read_bytes():
                raise ValueError('Clear-signed and detached Release contents differ')
        hashes = add_hash_indexes(repository, release)
        component = value['configuration']['component']
        architectures = [value['configuration']['architecture'],
                         *value['configuration'].get('foreign_architectures', [])]
        check_consumer_indexes(fields, component, architectures)
        retained = retain_previous(previous, args.previous_manifest_sha256, site) if previous else []
        (site/'.nojekyll').write_bytes(b'')
        consumer = staged/'consumer';consumer.mkdir()
        shutil.copyfile(repository/'archive-keyring.gpg', consumer/'karyo-archive-keyring.gpg')
        (consumer/'karyo.sources').write_text(
            'Types: deb\nURIs: '+base+'\nSuites: trixie\nComponents: '+component+
            '\nArchitectures: '+' '.join(architectures)+
            '\nSigned-By: /usr/share/keyrings/karyo-archive-keyring.gpg\nBy-Hash: force\n',
            encoding='utf-8')
        inventory = file_inventory(site)
        total = sum(row['bytes'] for row in inventory)
        if total > args.max_bytes:
            raise ValueError('Static site exceeds its selected byte budget; move large inputs to their own release source')
        # Web servers and APT read copies of these two trees as other users.
        # The staging parent and its receipts keep following the host umask.
        for public in (site, consumer):
            for path in (public, *public.rglob('*')):
                path.chmod(0o755 if path.is_dir() else 0o644)
        (staged/'signed-manifest.json').write_bytes(raw)
        result = {'schema':1, 'kind':'apt-publication', 'status':'prepared',
                  'builder_version':__version__, 'base_url':base,
                  'signed_manifest_sha256':sha256(staged/'signed-manifest.json'),
                  'trusted_fingerprint':fingerprint, 'valid_until':expires,
                  'site_bytes':total, 'max_bytes':args.max_bytes,
                  'by_hash_indexes':hashes, 'retained_files':retained,
                  'previous_manifest_sha256':args.previous_manifest_sha256,
                  'files':inventory, 'consumer_files':file_inventory(consumer),
                  'validation':{'signature_and_publisher':'passed',
                                'signed_indexes':'passed', 'upload':'not-run',
                                'remote_apt':'not-run', 'publisher_trust':'operator-input'}}
        (staged/'manifest.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
        checksums = [row['sha256']+'  site/'+row['file'] for row in inventory]
        checksums += [row['sha256']+'  consumer/'+row['file'] for row in result['consumer_files']]
        checksums += [sha256(staged/name)+'  '+name for name in ('signed-manifest.json','manifest.json')]
        (staged/'SHA256SUMS').write_text('\n'.join(checksums)+'\n',encoding='utf-8')
        final = output/('karyo-apt-publication-'+job);staged.rename(final)
    except BaseException:
        # A signal may arrive just after the rename has already succeeded.
        if staged.exists():
            discard_success(staged)
            staged.rename(output/('.failed-publication-'+job))
        raise
    print('Prepared static APT site and consumer configuration: '+str(final))
    return 0

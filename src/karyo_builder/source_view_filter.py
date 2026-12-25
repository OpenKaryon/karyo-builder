# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the archive filter built from rust/source-view.

Installation puts its executable next to this module. Only an absolute path in
KARYO_SOURCE_VIEW_FILTER replaces it; PATH is never searched. Every problem
stops the export: a fallback would publish a result that nobody selected.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile

from .cli import sha256

VARIABLE = 'KARYO_SOURCE_VIEW_FILTER'
PACKAGED = Path(__file__).with_name('karyo-source-view')
SCHEMA = 1
REJECTED = 65  # The filter works, but refuses this snapshot (EX_DATAERR).

REPORT = {'schema': int, 'version': str, 'input': dict, 'output': dict,
          'matched_directories': list, 'excluded_members': int, 'retained_members': list}
IDENTITY = {'bytes': int, 'sha256': str}
# Rows are published in this field order.
MEMBERS = {
    'file': {'path': str, 'mode': int, 'kind': str, 'bytes': int, 'sha256': str},
    'directory': {'path': str, 'mode': int, 'kind': str},
    'symlink': {'path': str, 'mode': int, 'kind': str, 'target': str},
}


def selected_filter():
    """Return the packaged executable or its explicit replacement."""
    value = os.environ.get(VARIABLE)
    program = PACKAGED if value is None else Path(value)
    if program.is_absolute() and program.is_file() and os.access(program, os.X_OK):
        return program
    if value is None:
        raise RuntimeError(f'The source view filter is not installed: {PACKAGED} is missing or not executable. '
                           'Install Karyo Builder as described in docs/SOURCE_VIEW_STAGE.md')
    # An empty value usually comes from a failed lookup, not from a decision.
    raise ValueError(VARIABLE + ' must be the absolute path of an executable file, '
                     'or unset to use the packaged filter')


def shaped(value, expected):
    """Return a JSON object in canonical field order, or refuse its shape."""
    if not isinstance(value, dict) or {name: type(item) for name, item in value.items()} != expected:
        raise RuntimeError('The source view filter returned an unexpected report')
    return {name: value[name] for name in expected}


def retained_member(row):
    kind = row.get('kind') if isinstance(row, dict) else None
    return shaped(row, MEMBERS[kind] if kind in list(MEMBERS) else None)


def forward(stream, outgoing):
    """Pass on the archive in the records that tarfile would write itself.

    The compressor thus receives the same sequence of writes as in the snapshot
    stage, however the pipe divides the data.
    """
    digest, size = hashlib.sha256(), 0
    while record := stream.read(tarfile.RECORDSIZE):
        digest.update(record)
        size += len(record)
        outgoing.write(record)
    return {'bytes': size, 'sha256': digest.hexdigest()}


def execute(program, request, incoming, outgoing):
    """Run one filter process and return its report and the received identity."""
    with tempfile.TemporaryDirectory(prefix='karyo-source-view-') as private:
        request_file, report_file, log = (
            Path(private) / name for name in ('request.json', 'report.json', 'stderr.log'))
        request_file.write_text(json.dumps(request), encoding='utf-8')
        with log.open('wb') as errors, subprocess.Popen(
                [program, '--request', request_file, '--report', report_file],
                stdin=incoming, stdout=subprocess.PIPE, stderr=errors, env={}) as process:
            try:
                received = forward(process.stdout, outgoing)
            except BaseException:
                process.kill()
                raise
        if process.returncode:
            detail = log.read_text(encoding='utf-8', errors='replace').strip()
            if process.returncode == REJECTED and detail:
                raise ValueError(detail)
            raise RuntimeError(f'The source view filter failed with status {process.returncode}: '
                               + (detail or 'no explanation'))
        try:
            return json.loads(report_file.read_bytes()), received
        except (OSError, ValueError) as error:
            raise RuntimeError('The source view filter succeeded without a readable report') from error


def run_filter(program, incoming, outgoing, archive, directories, external):
    """Filter an open snapshot archive and check the report of the process.

    Returns the matched directories, the number of excluded members, the
    retained members, the SHA256 of the uncompressed archive and the record of
    the filter for the manifest. The caller still has to verify the archive.
    """
    identity = sha256(program)
    report, received = execute(program, {
        'schema': SCHEMA, 'exclude_directories': directories, 'external_symlinks': external,
    }, incoming, outgoing)
    if sha256(program) != identity:
        raise RuntimeError('The source view filter changed during the export')
    report = shaped(report, REPORT)
    if report['schema'] != SCHEMA:
        raise RuntimeError(f'Only source view filter schema {SCHEMA} is supported')
    if shaped(report['input'], IDENTITY) != {name: archive[name] for name in IDENTITY}:
        raise RuntimeError('The source view filter did not read the selected snapshot archive')
    if shaped(report['output'], IDENTITY) != received:
        raise RuntimeError('The source view filter output does not match its report')
    matched, excluded = report['matched_directories'], report['excluded_members']
    if (any(name not in directories for name in matched) or len(set(matched)) != len(matched)
            or excluded < len(matched)):
        raise RuntimeError('The source view filter reported impossible exclusions')
    retained = [retained_member(row) for row in report['retained_members']]
    record = {'name': 'karyo-source-view', 'version': report['version'], 'schema': SCHEMA,
              'executable_sha256': identity, 'adapter_sha256': sha256(Path(__file__))}
    return set(matched), excluded, retained, received['sha256'], record

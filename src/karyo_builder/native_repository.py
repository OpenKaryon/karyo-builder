# SPDX-License-Identifier: GPL-3.0-or-later
"""Check and describe a generated unsigned repository with the packaged recipe program.

The program lists the collected files, checks the records of the SDK and writes the
manifest and the checksums into the staging directory. Builder runs Docker, gives the
directory its final name, and removes both files after any failure. As for recipes, there
is no fallback.
"""
import json
from pathlib import Path
import socket
import subprocess

from . import native_inputs, native_recipe
from .native_recipe import BROKEN

ACCEPTED = b'OK\n'
UNSIGNED = 'Repository stage must produce unsigned package indexes'
LIMIT = 'Repository output exceeds its limit'
# Every refusal that may be shown. Any other text comes from a defect.
REFUSALS = frozenset((
    'Repository artifacts must not contain symlinks',
    UNSIGNED,
    'Repository artifact names must be UTF-8 text',
    'Repository output changed while it was recorded',
    LIMIT,
    'Repository generation left an incomplete or invalid build record',
    'Repository runner identity is missing or invalid; rebuild the SDK image'))


def record_repository(stage, request):
    """Write manifest.json and SHA256SUMS for the results of a successful container.

    The kinds of errors are those of native_recipe.run, except that a stage without
    unsigned indexes has failed itself and raises RuntimeError.
    """
    data = json.dumps(request).encode('ascii')
    if len(data) > native_inputs.MAX_MESSAGE:
        raise ValueError(LIMIT)
    try:
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                process = subprocess.Popen([native_recipe.PROGRAM, 'record-repository', Path(stage)],
                                           stdin=subprocess.DEVNULL, stdout=theirs, stderr=subprocess.PIPE, env={})
            with process:
                try:
                    # Only the request and the end have a time limit: archives may take long.
                    answer, errors = native_inputs.converse(ours, len(data).to_bytes(4, 'big') + data, process.stderr)
                    status = process.wait(native_inputs.TIMEOUT)
                except BaseException:
                    process.kill()
                    # The caller removes the files that the program was writing.
                    process.wait()
                    raise
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(BROKEN) from None
    if status == 0 and not errors and answer == ACCEPTED:
        return
    error = native_recipe.failure(status, errors)
    if isinstance(error, ValueError):
        if str(error) not in REFUSALS:
            raise RuntimeError(BROKEN)
        if str(error) == UNSIGNED:
            raise RuntimeError(UNSIGNED)
    raise error

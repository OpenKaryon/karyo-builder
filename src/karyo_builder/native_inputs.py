# SPDX-License-Identifier: GPL-3.0-or-later
"""Capture, list, check and copy the files of a build with the packaged program.

This is the program that also reads the recipe, see native_recipe.py. It opens each
file once, relative to an open directory, and records what it has read from there.
"""
import json
import os
from pathlib import Path
import re
import selectors
import socket
import subprocess
import time

from . import native_recipe

# The limit that the program has for a request and for an answer.
MAX_MESSAGE = 64 * 1024 * 1024
MAX_DIAGNOSTIC = 4096
# The program reads its request before anything else and ends right after its answer.
# Only these two steps have a limit: archives may take long on a slow disk.
TIMEOUT = 120
# Every refusal of these operations. Any other text could be private and is not shown.
REFUSALS = frozenset((
    'the internal recipe helper received unsupported arguments',
    'Local package input requires a canonical basename',
    'Vendor input paths must not traverse symlinks or junctions',
    'Vendor input must be a bounded single-link regular file',
    'Vendor input changed during capture',
    'Vendor input was truncated during capture',
    'Vendor input grew during capture',
    'Vendor input SHA256 mismatch',
    'Captured distribution files must not be links',
    'Captured distribution inputs must be regular files and directories',
    'Repository artifacts must not contain symlinks',
    'Distribution input file names must be UTF-8 text',
    'Distribution input data changed after capture',
    'Distribution input files exceed their limit',
    'Distribution input manifest differs from the selected digest',
    'Distribution input manifest exceeds its limit',
    'Package input requires a canonical relative path',
    'Repository inputs require distinct basenames',
    'Package input changed during preparation',
    'Signed repository manifest SHA256 does not match the selected input',
    'Image input must be a signed Builder repository snapshot',
    'The signed archive must target trixie amd64',
    'Repository payload changed after signing',
    'Repository changed during image capture',
    'Previous publication manifest does not match the selected input',
    'Previous input must be a prepared APT publication',
    'Previous publication changed after preparation',
    'A retained package path has conflicting contents',
    'Previous publication changed during retention',
    'Previous release metadata has a future modification time',
))


def converse(stream, request, diagnostics):
    """Send the request while reading both streams until they end.

    Neither side can block the other this way, even if the program fails or writes
    before it has read a large request. An answer to an incomplete request is an error.
    """
    output, errors = bytearray(), bytearray()
    pending, complete = memoryview(request), not request
    deadline = None if complete else time.monotonic() + TIMEOUT
    stream.setblocking(False)
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ | (0 if complete else selectors.EVENT_WRITE),
                          (output, 4 + MAX_MESSAGE))
        selector.register(diagnostics, selectors.EVENT_READ, (errors, MAX_DIAGNOSTIC))
        while selector.get_map():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError
            for key, ready in selector.select(remaining):
                if ready & selectors.EVENT_READ:
                    data, limit = key.data
                    try:
                        chunk = os.read(key.fd, 65536)
                    except ConnectionResetError:
                        # The program has ended without reading its whole request.
                        chunk = b''
                    data.extend(chunk)
                    if len(data) > limit or output and not complete:
                        raise OSError
                    if not chunk:
                        selector.unregister(key.fileobj)
                        if key.fileobj is stream:
                            deadline = time.monotonic() + TIMEOUT
                        continue
                if ready & selectors.EVENT_WRITE:
                    try:
                        pending = pending[stream.send(pending[:65536]):]
                    except BlockingIOError:
                        continue
                    except (BrokenPipeError, ConnectionResetError):
                        # The next read finds the end, and the diagnostic tells the reason.
                        selector.modify(stream, selectors.EVENT_READ, key.data)
                        continue
                    if not pending:
                        stream.shutdown(socket.SHUT_WR)
                        selector.modify(stream, selectors.EVENT_READ, key.data)
                        complete, deadline = True, None
    return output, errors


def exchange(operation, *paths, request=None):
    """Return the answer to one request, or raise the reason of its refusal.

    The kinds of errors are those of native_recipe.run.
    """
    frame = b''
    if request is not None:
        data = json.dumps(request).encode('ascii')
        if len(data) > MAX_MESSAGE:
            raise ValueError('Distribution input files exceed their limit')
        frame = len(data).to_bytes(4, 'big') + data
    try:
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                process = subprocess.Popen([native_recipe.PROGRAM, 'inputs', operation, *map(Path, paths)],
                                           stdin=subprocess.DEVNULL, stdout=theirs, stderr=subprocess.PIPE, env={})
            with process:
                try:
                    output, errors = converse(ours, frame, process.stderr)
                    status = process.wait(TIMEOUT)
                except BaseException:
                    process.kill()
                    # After an interrupt, the context manager waits only for a moment.
                    process.wait()
                    raise
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(native_recipe.BROKEN) from None
    if status == 0 and not errors and len(output) >= 4 and int.from_bytes(output[:4], 'big') == len(output) - 4:
        return bytes(output[4:])
    if status == 1:
        if errors == f'karyo-builder: {native_recipe.UNAVAILABLE}\n'.encode('ascii'):
            raise OSError(native_recipe.UNAVAILABLE)
        for message in REFUSALS:
            if errors == f'karyo-builder: {message}\n'.encode('ascii'):
                raise ValueError(message)
    raise RuntimeError(native_recipe.BROKEN)


def is_record(row):
    return (type(row) is dict and list(row) == ['file', 'sha256', 'bytes'] and type(row['file']) is str
            and type(row['sha256']) is str and re.fullmatch('[a-f0-9]{64}', row['sha256']) is not None
            and type(row['bytes']) is int and row['bytes'] >= 0)


def decode(answer):
    """Decode a list of files, each with its path, checksum and size."""
    try:
        rows = json.loads(answer.decode('utf-8'))
    except (ValueError, RecursionError):
        rows = None
    if type(rows) is not list or not all(map(is_record, rows)):
        raise RuntimeError(native_recipe.BROKEN)
    return rows


def capture_files(directory, target, skipped):
    """Copy the visible files of a directory to an existing one, except for some names."""
    return decode(exchange('capture', directory, target, request=list(skipped)))


def inventory(root):
    """List all files of a capture, without the source repository and the manifest."""
    return decode(exchange('inventory', root))


def read_manifest(root, expected):
    """Return the bytes of the capture manifest, which have the expected checksum."""
    return exchange('manifest', root, request=expected)


def copy_inputs(source, target, records):
    """Copy recorded files into a new directory and return the inputs of a repository."""
    target = Path(target)
    selected = [{'file': item['file'], 'sha256': item['sha256']} for item in records]
    return [{'path': target.name + '/' + row['file'], 'sha256': row['sha256']}
            for row in decode(exchange('copy', source, target, request=selected))]

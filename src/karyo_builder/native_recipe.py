# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the packaged program that reads and validates distribution recipes.

Installation puts karyo-recipe next to this module. No setting replaces it, and
PATH is never searched. A failure is final: a second attempt could read another
file, and a second implementation could judge the same recipe differently.
"""
import json
import os
from pathlib import Path
import re
import selectors
import socket
import subprocess
import time

PROGRAM = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'karyo-recipe')
# The size limit of a recipe file, which the program enforces as well.
MAX_RAW = 1024 * 1024
# Escapes, short numbers and defaults can make the normalized recipe several times
# longer than its file, but the limits of the parser keep it well below 8 MiB.
MAX_OUTPUT = 4 + MAX_RAW + 8 * 1024 * 1024
TIMEOUT = 120

UNAVAILABLE = 'distribution input or output is unavailable; check the selected local files'
BROKEN = 'The packaged recipe program is missing or failed'
# The only line that may reach standard output. Anything else could be private.
SUMMARY = re.compile(
    rb'\{"status": "valid", "schema": 1, "confidential": (?:true|false)'
    + b''.join(b', "%s": (?:0|[1-9][0-9]{0,3})' % name for name in (
        b'users', b'workspaces', b'desktops', b'repositories', b'files', b'extensions'))
    + rb'\}\n')


def drain(streams, deadline):
    """Fill the buffer of each stream until all end, so that none can block the program."""
    with selectors.DefaultSelector() as selector:
        for stream, data in streams.items():
            selector.register(stream, selectors.EVENT_READ, data)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := selector.select(remaining)):
                raise TimeoutError
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                key.data.extend(chunk)
                if len(key.data) > MAX_OUTPUT:
                    raise OSError
                if not chunk:
                    selector.unregister(key.fileobj)


def failure(status, errors):
    """Return the exception for a program that has failed or written diagnostics."""
    # Anything but the one expected line, such as a panic message, may be private.
    refusal = re.fullmatch(rb'karyo-builder: ([ -~]+)\n', errors)
    if status != 1 or refusal is None:
        return RuntimeError(BROKEN)
    message = refusal[1].decode('ascii')
    return OSError(message) if message == UNAVAILABLE else ValueError(message)


def run(operation, *paths):
    """Return the output of one operation, or raise the reason of its refusal.

    A broken rule raises ValueError and an inaccessible file OSError, as if Python
    had read the recipe. RuntimeError means that the program itself has failed.
    """
    output, errors = bytearray(), bytearray()
    try:
        # The program passes on a whole recipe only through an unnamed socket.
        # Unlike a pipe or a file, no other process can open it by a path.
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                process = subprocess.Popen([PROGRAM, operation, *map(Path, paths)], stdin=subprocess.DEVNULL,
                                           stdout=theirs, stderr=subprocess.PIPE, env={})
            with process:
                try:
                    deadline = time.monotonic() + TIMEOUT
                    drain({ours: output, process.stderr: errors}, deadline)
                    status = process.wait(max(0, deadline - time.monotonic()))
                except BaseException:
                    process.kill()
                    raise
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(BROKEN) from None
    if status == 0 and not errors:
        return bytes(output)
    raise failure(status, errors)


def report(operation, *paths):
    """Validate or plan, and return the summary line for standard output."""
    line = run(operation, *paths)
    if not SUMMARY.fullmatch(line):
        raise RuntimeError(BROKEN)
    return line.decode('ascii')


def capture(path):
    """Return the normalized recipe and the exact bytes of the file it was read from."""
    output = run('capture', path)
    size = int.from_bytes(output[:4], 'big')
    raw, document = output[4:4 + size], output[4 + size:]
    try:
        value = json.loads(document.decode('utf-8'))
    except (ValueError, RecursionError):
        value = None
    if size > MAX_RAW or len(raw) != size or not isinstance(value, dict):
        raise RuntimeError(BROKEN)
    return value, raw

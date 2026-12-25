# SPDX-License-Identifier: GPL-3.0-or-later
"""Check the secret fields that a distribution recipe selects, without receiving them.

The packaged recipe program reads the private YAML file once. It answers only after
all selected fields are valid, and never with a value. Requests use an unnamed socket:
arguments contain nothing but the path of the file, and the environment is empty. As
for recipes, there is no fallback. native_publication.py exports the values.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import time

from . import native_recipe
from .native_recipe import BROKEN

MAX_REQUEST = 4 * 1024 * 1024
MAX_ERRORS = 65536
READY = b'OK\n'
# The only refusals that may be shown. Unlike recipes, a defect must not be able to
# reveal even one printable line. An inaccessible file is an OSError instead.
REFUSALS = frozenset((
    'A declared secret field is unavailable',
    'Text file input must resolve to a string',
    'Provisioned file exceeds its limit',
    'Expected a bounded external launch inventory',
    'YAML input requires a bounded regular file with appropriate permissions',
    'YAML input changed before capture',
    'YAML input changed during capture',
    'YAML input exceeds its byte or encoding limits',
    'Invalid data-only UTF-8 YAML',
    'YAML input exceeds its token limit',
    'YAML aliases, anchors and explicit tags are unsupported',
    'YAML nesting exceeds its limit',
    'YAML scalar exceeds its limit',
    'YAML integer exceeds its limit',
    'YAML mapping keys must be strings',
    'Duplicate YAML mapping key',
    'YAML values must be finite JSON-compatible data'))


def request(field, encoding='text', *, chain=False):
    """Select one field by its dotted name. A chain must be a complete launch inventory."""
    return {'field': field, 'encoding': encoding, 'chain': chain}


def check(path, requests):
    """Raise the reason if the file or any selected field is invalid. Receive no values."""
    with _started('check-secrets', path) as (process, stream), selectors.DefaultSelector() as selector:
        exchange = _Exchange(process, stream, selector)
        exchange.start(requests)
        exchange.finish()


class _Exchange:
    """The conversation with one running program."""

    def __init__(self, process, stream, selector):
        self.process, self.stream, self.selector = process, stream, selector
        self.errors = bytearray()
        self.deadline = 0
        selector.register(process.stderr, selectors.EVENT_READ)

    def start(self, requests):
        """Send all requests and wait until the program has accepted them."""
        document = json.dumps(requests, separators=(',', ':')).encode()
        with self.guarded():
            if len(document) > MAX_REQUEST:
                raise OSError
            data = memoryview(len(document).to_bytes(4, 'big') + document)
            while data:
                self.wait(selectors.EVENT_WRITE)
                data = data[self.stream.send(data):]
            self.stream.shutdown(socket.SHUT_WR)
            if self.receive(len(READY)) != READY:
                raise OSError

    def finish(self):
        """Require the end of the stream and the success of the program."""
        with self.guarded():
            self.wait(selectors.EVENT_READ)
            if self.stream.recv(1):
                raise OSError
            if self.settle() or self.errors:
                raise EOFError

    @contextmanager
    def guarded(self):
        """Give one step its time limit and replace its failure by a safe reason."""
        self.deadline = time.monotonic() + native_recipe.TIMEOUT
        try:
            yield
        except (EOFError, ConnectionError):
            # The program has ended early, possibly before it read the requests.
            raise self.refusal() from None
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError(BROKEN) from None

    def refusal(self):
        try:
            error = native_recipe.failure(self.settle(), self.errors)
        except (OSError, subprocess.SubprocessError):
            return RuntimeError(BROKEN)
        if isinstance(error, ValueError) and str(error) not in REFUSALS:
            return RuntimeError(BROKEN)
        return error

    def receive(self, size):
        data = bytearray()
        while len(data) < size:
            self.wait(selectors.EVENT_READ)
            chunk = self.stream.recv(min(size - len(data), 65536))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def settle(self):
        """Return the status of a program that has closed the stream."""
        while self.selector.get_map():
            self.poll()
        return self.process.wait(max(0, self.deadline - time.monotonic()))

    def wait(self, event):
        self.selector.register(self.stream, event)
        try:
            while self.stream not in self.poll():
                pass
        finally:
            self.selector.unregister(self.stream)

    def poll(self):
        """Return what is ready. Always read diagnostics, so that they cannot block the program."""
        remaining = self.deadline - time.monotonic()
        ready = [key.fileobj for key, _ in self.selector.select(remaining)] if remaining > 0 else []
        if not ready:
            raise TimeoutError
        if self.process.stderr in ready:
            chunk = os.read(self.process.stderr.fileno(), 65536)
            self.errors += chunk
            if len(self.errors) > MAX_ERRORS:
                raise OSError
            if not chunk:
                self.selector.unregister(self.process.stderr)
        return ready


@contextmanager
def _started(operation, path):
    """Run the program, and leave no process behind, even after an interrupt."""
    try:
        ours, theirs = socket.socketpair()
    except OSError:
        raise RuntimeError(BROKEN) from None
    with ours:
        with theirs:
            try:
                process = subprocess.Popen([native_recipe.PROGRAM, operation, Path(path)], stdin=subprocess.DEVNULL,
                                           stdout=theirs, stderr=subprocess.PIPE, env={})
            except (OSError, subprocess.SubprocessError):
                raise RuntimeError(BROKEN) from None
        try:
            ours.setblocking(False)
            yield process, ours
        finally:
            # This has no effect on a program that has already been waited for.
            process.kill()
            process.wait()
            process.stderr.close()

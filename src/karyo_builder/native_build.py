# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the stages of a distribution build in the order of the packaged recipe program.

The program checks the selected paths, creates the workspace and its result directories,
and checks what each stage has left there. It asks for one stage at a time through an
unnamed socket. This side only decides whether a request is the expected one, runs the
stage and answers. Like for recipes, there is no fallback.

The program receives four paths, two digests of the recipe and the news that a stage has
succeeded. It never receives the recipe, a key, a fingerprint or the output of a stage.
"""
from contextlib import contextmanager
import json
import os
import re
import selectors
import socket
import subprocess
import time

from . import native_recipe
from .native_recipe import BROKEN

MAX_MESSAGE = 65536
MAX_DIAGNOSTIC = 4096
CHANGED = 'Distribution configuration changed after build preflight'
# The only refusals that may be shown. An inaccessible file is an OSError instead.
REFUSALS = frozenset((
    'Image output, native work root and prepared sources must be separate',
    'Signing key storage and the build workspace must remain separate',
    'Image output and native work root must be directories',
    'Native live-build requires a work root without whitespace',
    'The repository stage cannot bind a build workspace path containing a comma',
    CHANGED,
    'Distribution stage did not produce one complete retained result'))


def is_digest(value):
    return type(value) is str and re.fullmatch('[a-f0-9]{64}', value) is not None


def is_revision(value):
    """Git names a commit with 40 digits, or with 64 in a SHA256 repository."""
    return type(value) is str and re.fullmatch('[a-f0-9]{40,64}', value) is not None


def is_name(value):
    """Apply the rule of the program for the directory name of a snapshot."""
    return type(value) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9.+~_-]{0,254}', value) is not None


# All stages in their only order, with the fields of each request.
STAGES = {
    'fetch': {},
    'prepare': {'sha256': is_digest},
    'repository': {},
    'sign': {'snapshot': is_name},
    'image': {'snapshot': is_name, 'sha256': is_digest, 'revision': is_revision}}


def coordinate(workspace, output, work_root, gnupg_home, digest, stages):
    """Run all stages and return the source revision of the finished build.

    Every stage is a function that gets the fields of its request by name. The one for
    fetch returns the digest of the recipe that it has captured; other results are
    ignored. An exception of a stage ends the program and is passed on unchanged.
    """
    with (started('build-flow', workspace, output, work_root, gnupg_home) as (process, stream),
          selectors.DefaultSelector() as selector):
        conversation = Conversation(process, stream, selector)
        conversation.send({'configuration_sha256': digest})
        for name, fields in STAGES.items():
            request = conversation.receive(name, fields)
            conversation.require_silence()
            result = stages[name](**request)
            # The stage may have taken hours. The program had to wait for it.
            conversation.require_silence()
            if name != 'fetch':
                conversation.send({'ok': True})
            elif is_digest(result):
                conversation.send({'configuration_sha256': result})
            else:
                raise ValueError(CHANGED)
        conversation.receive('done', {})
        conversation.finish()
    return request['revision']


class Conversation:
    """The messages from and to one running program, also for native_sign.py.

    A patient conversation waits for each request without a time limit, because the program
    may read large files before it. Everything else keeps its limit.
    """

    def __init__(self, process, stream, selector, *, refusals=REFUSALS, largest=MAX_MESSAGE, patient=False):
        self.process, self.stream, self.selector = process, stream, selector
        self.refusals, self.largest, self.patient = refusals, largest, patient
        self.errors = bytearray()
        self.deadline = 0
        selector.register(stream, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)

    def send(self, message):
        data = json.dumps(message, separators=(',', ':')).encode()
        with self.step():
            # This limits the time of the whole call, not of each part.
            self.stream.settimeout(native_recipe.TIMEOUT)
            self.stream.sendall(len(data).to_bytes(4, 'big') + data)

    def receive(self, name, fields):
        """Return the fields of the next request, which must ask for this stage."""
        with self.step():
            if self.patient:
                self.deadline = None
                while self.stream not in self.poll():
                    pass
                self.deadline = time.monotonic() + native_recipe.TIMEOUT
            size = int.from_bytes(self.read(4), 'big')
            if size > self.largest:
                raise OSError
            data = self.read(size)
            value = json.loads(data.decode('utf-8'))
            # Only a compact message without duplicate fields is the same after a round trip.
            if (type(value) is not dict or set(value) != {'stage', *fields} or value.pop('stage') != name
                    or not all(valid(value[field]) for field, valid in fields.items())
                    or json.dumps({'stage': name, **value}, ensure_ascii=False,
                                  separators=(',', ':')).encode() != data):
                raise OSError
        return value

    def require_silence(self):
        """Refuse a program that has ended or says anything before its answer."""
        with self.step():
            # poll() may have read an early diagnostic or its end together with the request,
            # so an empty pipe alone does not show that the program was silent.
            if (self.errors or self.process.stderr not in self.selector.get_map()
                    or self.selector.select(0)):
                raise OSError

    def finish(self):
        """Require the end of the stream and the success of the program."""
        with self.step():
            while self.stream not in self.poll():
                pass
            if self.stream.recv(1) or self.settle() or self.errors:
                raise OSError

    @contextmanager
    def step(self):
        """Give one step its time limit and replace its failure by a safe reason."""
        self.deadline = time.monotonic() + native_recipe.TIMEOUT
        try:
            yield
        except (EOFError, ConnectionError):
            # The program has ended, possibly without reading the last message.
            raise self.refusal() from None
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            raise RuntimeError(BROKEN) from None

    def refusal(self):
        try:
            error = native_recipe.failure(self.settle(), self.errors)
        except (OSError, subprocess.SubprocessError):
            return RuntimeError(BROKEN)
        if isinstance(error, ValueError) and str(error) not in self.refusals:
            return RuntimeError(BROKEN)
        return error

    def read(self, size):
        data = bytearray()
        while len(data) < size:
            if self.stream in self.poll():
                chunk = self.stream.recv(min(size - len(data), MAX_MESSAGE))
                if not chunk:
                    raise EOFError
                data += chunk
        return bytes(data)

    def settle(self):
        """Return the status of a program that has closed the stream."""
        self.selector.unregister(self.stream)
        while self.selector.get_map():
            self.poll()
        return self.process.wait(max(0, self.deadline - time.monotonic()))

    def poll(self):
        """Return what is ready. Always read diagnostics, so that they cannot block the program."""
        remaining = None if self.deadline is None else self.deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError
        ready = [key.fileobj for key, _ in self.selector.select(remaining)]
        if not ready:
            raise TimeoutError
        if self.process.stderr in ready:
            chunk = os.read(self.process.stderr.fileno(), MAX_DIAGNOSTIC + 1)
            self.errors += chunk
            if len(self.errors) > MAX_DIAGNOSTIC:
                raise OSError
            if not chunk:
                self.selector.unregister(self.process.stderr)
        return ready


@contextmanager
def started(operation, *paths):
    """Run the program, and leave no process behind, even after an interrupt."""
    try:
        ours, theirs = socket.socketpair()
    except OSError:
        raise RuntimeError(BROKEN) from None
    with ours:
        with theirs:
            try:
                process = subprocess.Popen([native_recipe.PROGRAM, operation, *paths], stdin=subprocess.DEVNULL,
                                           stdout=theirs, stderr=subprocess.PIPE, env={})
            except (OSError, subprocess.SubprocessError):
                raise RuntimeError(BROKEN) from None
        try:
            yield process, ours
        finally:
            # This has no effect on a program that has already been waited for.
            process.kill()
            process.wait()
            process.stderr.close()

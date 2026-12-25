# SPDX-License-Identifier: GPL-3.0-or-later
"""Create private temporary directories with the packaged recipe program.

The program chooses a random name and tells it before anything has this name. It then
creates the directory, proves its identity and removes it again unless Builder takes it
over. There is no fallback on Linux, where every installation contains the program.

Neither side removes anything but a directory with a proven identity, not even an empty
one that has taken the name. If the program is killed after it has created the directory
but before it has told the identity, a private directory therefore remains. It is always
empty: nothing is written before Builder has taken it over.

The parent must still be trusted, or have the sticky bit like /tmp: a name can change
right after it was checked.
"""
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import re
import selectors
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

from . import native_recipe
from .native_recipe import BROKEN

# No line of the program and no diagnostic is longer.
MAX_ANSWER = 4096
# How many seconds the program has to remove its directory after Builder has given up.
GRACE = 5
IDENTITY = rb' ([0-9]{1,20}) ([0-9]{1,20})\n'


class Temporary:
    """One private directory from its creation until it is removed or renamed.

    Each step is recorded at once, so that remove() is correct after an interrupt at any
    time. A caller must create the object before the block that calls create() and, in
    any case, finally close().
    """

    def __init__(self, parent, prefix):
        self.parent, self.prefix = Path(parent).absolute(), prefix
        # The path is set as soon as the program may create it, but only the identity
        # proves that a directory is the new one. It is set once the directory is open,
        # so that no other one can get the same identity until close().
        self.path = self.descriptor = self._identity = self._folder = None

    def create(self):
        """Create the directory and return its path, or fail and remove it again."""
        try:
            # This gives access to names only. Not every parent can be listed.
            self._folder = os.open(self.parent, getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY)
            self._negotiate()
        except BaseException:
            try:
                self.remove()
            finally:
                self.close()
            raise
        return self.path

    def at(self, path, *, dir_fd=None):
        """Whether the path itself, not the target of a link, is the original directory."""
        try:
            status = os.lstat(path, dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        return (status.st_dev, status.st_ino) == self._identity

    def intact(self):
        """Whether the directory is open and still has its name."""
        return self.descriptor is not None and self.at(self.path)

    def remove(self):
        """Remove the original directory with its content if it still has its name.

        Without a proven identity, whatever has the name can belong to someone else and
        stays. Failures are raised, because the files can contain secrets.
        """
        if self._identity is None or self._folder is None:
            return
        name = self.path.name
        if self.at(name, dir_fd=self._folder):
            shutil.rmtree(name, dir_fd=self._folder)

    def close(self):
        """Release the directory, whether or not it still exists."""
        descriptors = self.descriptor, self._folder
        self.descriptor = self._folder = None
        for descriptor in descriptors:
            if descriptor is not None:
                os.close(descriptor)

    def _negotiate(self):
        """Run the program. The kinds of errors are those of native_recipe.run."""
        failure = RuntimeError(BROKEN)
        try:
            with _started(self.parent, self.prefix) as exchange:
                try:
                    self._agree(exchange)
                except EOFError:
                    failure = exchange.refusal()
                else:
                    return
        except (OSError, subprocess.SubprocessError):
            pass
        raise failure

    def _agree(self, exchange):
        name, *parent = exchange.receive(rb'NAME (' + re.escape(self.prefix).encode() + rb'[0-9a-f]{32})' + IDENTITY)
        status = os.fstat(self._folder)
        # The path of the parent could have changed between the two times it was opened.
        if (status.st_dev, status.st_ino) != tuple(map(int, parent)):
            raise OSError
        name = name.decode('ascii')
        with suppress(FileNotFoundError):
            os.lstat(name, dir_fd=self._folder)
            raise OSError
        self.path = self.parent / name
        exchange.send(b'CREATE\n')
        created = tuple(map(int, exchange.receive(rb'CREATED' + IDENTITY)))
        self.descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self._folder)
        status = os.fstat(self.descriptor)
        if ((status.st_dev, status.st_ino) != created or stat.S_IMODE(status.st_mode) & 0o777 != 0o700
                or os.listdir(self.descriptor)):
            raise OSError
        self._identity = created
        exchange.send(b'KEEP\n')
        exchange.finish()


@contextmanager
def directory(prefix, parent=None):
    """Yield a private directory, by default among the temporary files of the system.

    It is removed afterwards in any case. The standalone repository and image stages use
    this. Systems for which the program does not exist get an ordinary temporary directory.
    """
    if sys.platform != 'linux':
        with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as path:
            yield Path(path)
        return
    temporary = Temporary(tempfile.gettempdir() if parent is None else parent, prefix)
    try:
        temporary.create()
        yield temporary.path
    finally:
        try:
            temporary.remove()
        finally:
            temporary.close()


class _Exchange:
    """The conversation with one running program, which has one time limit."""

    def __init__(self, process, stream, selector):
        self.process, self.stream, self.selector = process, stream, selector
        self.answer, self.errors = bytearray(), bytearray()
        self.deadline = time.monotonic() + native_recipe.TIMEOUT
        selector.register(stream, selectors.EVENT_READ, self.answer)
        selector.register(process.stderr, selectors.EVENT_READ, self.errors)

    def send(self, message):
        # The program reads each message, and all of them fit into an empty buffer.
        self.stream.sendall(message)

    def receive(self, pattern):
        """Return the fields of the next line. Any further output makes a later step fail."""
        while b'\n' not in self.answer:
            if self.stream not in self.selector.get_map():
                raise EOFError
            self.poll()
        end = self.answer.index(b'\n') + 1
        line = re.fullmatch(pattern, bytes(self.answer[:end]))
        if line is None:
            raise OSError
        del self.answer[:end]
        return line.groups()

    def finish(self):
        """Require the success of the program without any other output."""
        if self.settle() or self.answer or self.errors:
            raise EOFError

    def refusal(self):
        """Return the error for a program that has ended early."""
        error = native_recipe.failure(self.settle(), self.errors)
        # Any other text comes from a defect and could be private.
        return error if isinstance(error, OSError) else RuntimeError(BROKEN)

    def settle(self):
        """Wait for the end of the program and return its status."""
        while self.selector.get_map():
            self.poll()
        return self.process.wait(max(0, self.deadline - time.monotonic()))

    def poll(self):
        """Read what is available from both streams, so that neither can block the program."""
        remaining = self.deadline - time.monotonic()
        ready = self.selector.select(remaining) if remaining > 0 else ()
        if not ready:
            raise TimeoutError
        for key, _ in ready:
            try:
                chunk = os.read(key.fd, MAX_ANSWER)
            except ConnectionResetError:
                # The program has ended without reading the last message.
                chunk = b''
            key.data.extend(chunk)
            if len(key.data) > MAX_ANSWER:
                raise OSError
            if not chunk:
                self.selector.unregister(key.fileobj)


@contextmanager
def _started(parent, prefix):
    """Run the program, and leave no process behind, even after an interrupt."""
    ours, theirs = socket.socketpair()
    with ours:
        with theirs:
            # Ctrl+C at a terminal reaches a whole process group. In its own one, the
            # program can still remove its directory.
            process = subprocess.Popen([native_recipe.PROGRAM, 'temporary', parent, prefix], process_group=0,
                                       stdin=subprocess.DEVNULL, stdout=theirs, stderr=subprocess.PIPE, env={})
        try:
            with selectors.DefaultSelector() as selector:
                yield _Exchange(process, ours, selector)
        finally:
            # None of this has an effect on a program that has already been waited for.
            try:
                # The end of the stream makes the program clean up, and nothing can block it.
                with suppress(OSError):
                    ours.shutdown(socket.SHUT_RDWR)
                process.stderr.close()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(GRACE)
            finally:
                process.kill()
                process.wait()
                process.stderr.close()

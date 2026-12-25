# SPDX-License-Identifier: GPL-3.0-or-later
"""Fill a private directory with the packaged recipe program and publish it completely.

The program writes the plans of a build or the seeds of an installation into a new
private directory beside the destination. It then gives this directory the name of the
destination in one step, which fails if the name is taken. Builder owns the private
directory and removes it after any failure.

Plans are sent through an unnamed socket. Arguments contain nothing but paths, the
environment is empty, and secret values never reach this process. As for recipes,
there is no fallback.
"""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import socket
import subprocess
import tempfile
import time

from . import native_recipe
from .native_inputs import MAX_MESSAGE
from .native_recipe import BROKEN
from .native_secrets import REFUSALS as SECRETS

ACCEPTED = b'OK\n'
MAX_ANSWER = 16
MAX_DIAGNOSTIC = 4096
EXISTS = 'Publication destination already exists'

# Every broken rule of a recipe. The program that exports seeds has read secrets as
# well, so a defect must not be able to show any other text.
RECIPE = frozenset((
    'A local base repository must be an explicit absolute path',
    'A package requires one distribution repository owner',
    'A protected chain requires a child workspace',
    'A protected workspace requires external launch inputs',
    'Additional user requires an explicit new account name',
    'Application visibility requires desktop-file basenames',
    'Base Git reference must be explicit bounded text',
    'Base Git source requires a supported authenticated transport',
    'Base source must select a Git repository',
    'Choose one provisioned file data source',
    'Choose one repository public-key source',
    'Confidential output classification must be explicit boolean data',
    'Distribution URL is malformed',
    'Distribution identifiers require bounded lowercase names',
    'Distribution labels require bounded printable text',
    'Distribution list contains duplicate entries',
    'Distribution list has an invalid size',
    'Distribution mapping has missing or unsupported fields',
    'Distribution package selector is invalid',
    'Distribution path must be a bounded relative path',
    'Distribution requires a bounded user list',
    'Distribution schema 1 currently targets Debian 13 amd64',
    'Distribution supports at most 32 workspace menu roles',
    'Distribution version must be a bounded quoted string',
    'Duplicate account destination',
    'Duplicate distribution user identifier',
    'Duplicate repository identifier',
    'Duplicate workspace handler',
    'Duplicate workspace identifier',
    'Embedded JSON cannot be represented',
    'Encoding applies only to explicit secret references',
    'Exactly one person must bind to the installer account',
    'Extension input must be an explicitly provisioned file',
    'Extension must name a packaged handler, not a command',
    'Extension requires a declared workspace',
    'File destination requires a declared workspace',
    'Installer account has unsupported overrides',
    'Invalid VPN loss policy',
    'Invalid distribution file list',
    'Invalid extension list',
    'Invalid independent user role',
    'Invalid installed VPN service identifier',
    'Invalid masked unit name',
    'Invalid routing group identifier',
    'Invalid workspace list',
    'Literal file content must be text',
    'Main workspace uses its login account and login-manager lifecycle',
    'One native workstation role is supported per user family',
    'Only distribution schema 1 is supported',
    'Only public repository key material is allowed',
    'Package snapshot list exceeds its limit',
    'Package snapshots require distinct directories and exact manifest hashes',
    'Recipe cannot be represented as JSON',
    'Recipe differs from its validated form',
    'Repository binary key must start with public key material',
    'Repository binary key requires valid base64',
    'Repository endpoint must be text',
    'Repository endpoint must use HTTPS without embedded credentials',
    'Repository key hash is invalid',
    'Repository key requires its complete fingerprint',
    'Repository keyring path is invalid',
    'Repository public key exceeds its limit',
    'Repository runtime source ownership is unsupported',
    'Repository scope must name packages without versions',
    'Repository source filename is invalid',
    'Reserved network inputs cannot be installed into a user home',
    'Reserved or duplicate repository keyring',
    'Reserved or duplicate repository source_file',
    'Secret file payload requires confidential output',
    'Secret references require explicit bounded field names',
    'Signing identity must be a complete public fingerprint',
    'Too many distribution repositories',
    'Unsupported Debian archive area',
    'Unsupported foreign architecture',
    'Unsupported secret file encoding',
    'Unsupported workspace protection or storage policy',
    'VPN chain services must be distinct',
    'Workspace catalog must inherit or select explicit application packages',
    'Workspaces share one package database and cannot select conflicting versions'))
# The rules that also name list positions.
POSITIONED = re.compile(
    r'users\[[0-9]{1,4}\]\.(?:account\.name|workspaces\[[0-9]{1,4}\]\.account) '
    r'(?:requires an ordinary account name|collides with a system account of the trixie target)'
    r'|Conflicting file destinations: files\[[0-9]{1,4}\]\.target and '
    r'(?:files\[[0-9]{1,4}\]\.target|workspace\.desktops)')
# Every refusal that may be shown, for each operation.
REFUSALS = {
    'compile-tree': frozenset(('Provisioned file exceeds its limit',
                               'Public images cannot request external credentials')),
    'export-tree': RECIPE | SECRETS | {'Public installations cannot export seeds',
                                       'No external files are declared'},
    'publish-tree': frozenset((EXISTS,))}


def compile_tree(stage, request):
    """Write the plans of an image and its repository, and the overlay, into the stage."""
    data = json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(data) > MAX_MESSAGE:
        raise ValueError('Distribution input files exceed their limit')
    if _run('compile-tree', stage, frame=len(data).to_bytes(4, 'big') + data) != ACCEPTED:
        raise RuntimeError(BROKEN)


def export_tree(configuration, secrets, stage):
    """Write all external files of a recipe and their binding, and return their number."""
    answer = re.fullmatch(rb'OK ([1-9][0-9]{0,3})\n', _run('export-tree', configuration, secrets, stage))
    if answer is None:
        raise RuntimeError(BROKEN)
    return int(answer[1])


def publish_tree(stage, destination):
    """Rename the stage to a vacant name beside it."""
    if _run('publish-tree', stage, destination) != ACCEPTED:
        raise RuntimeError(BROKEN)


@contextmanager
def published(destination, prefix):
    """Yield a private stage, which becomes the destination once the block has succeeded.

    The parent of the destination must exist and be resolved. Nothing but the original
    stage is ever published on purpose or removed, not even another directory that has
    taken its name. The parent must still be trusted: a name can change right after it
    was checked, and a stage that someone else has moved away is not searched for.
    """
    # This only avoids useless work. The program decides about the name in the end.
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, EXISTS)
    stage = Path(tempfile.mkdtemp(prefix=prefix, dir=destination.parent))
    try:
        # While this is open, no other directory can get the same inode number.
        descriptor = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except BaseException:
        stage.rmdir()
        raise
    try:
        yield stage
        if not _names(stage, descriptor):
            raise RuntimeError(BROKEN)
        publish_tree(stage, destination)
        if not _names(destination, descriptor):
            raise RuntimeError(BROKEN)
    except BaseException:
        # An interrupt can follow the publication, and then the stage has its final name.
        # Surface cleanup failures because the files can contain secrets.
        if _names(stage, descriptor):
            shutil.rmtree(stage)
        raise
    finally:
        os.close(descriptor)


def _names(path, descriptor):
    """Whether the path itself, not the target of a link, is the open directory."""
    try:
        return os.path.samestat(os.lstat(path), os.fstat(descriptor))
    except FileNotFoundError:
        return False


def _run(operation, *paths, frame=b''):
    """Return the answer of a successful program, or raise the reason of its refusal.

    The kinds of errors are those of native_recipe.run. The program has ended in any
    case, even after an interrupt, so the caller can remove the files it was writing.
    """
    try:
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                process = subprocess.Popen([native_recipe.PROGRAM, operation, *map(Path, paths)],
                                           stdin=subprocess.DEVNULL, stdout=theirs, stderr=subprocess.PIPE, env={})
            try:
                deadline = time.monotonic() + native_recipe.TIMEOUT
                answer, errors = _converse(ours, frame, process.stderr, deadline)
                status = process.wait(max(0, deadline - time.monotonic()))
            finally:
                # This has no effect on a program that has already been waited for.
                process.kill()
                process.wait()
                process.stderr.close()
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(BROKEN) from None
    if status == 0 and not errors:
        return bytes(answer)
    raise _refusal(operation, status, errors)


def _refusal(operation, status, errors):
    error = native_recipe.failure(status, errors)
    if not isinstance(error, ValueError):
        return error
    message = str(error)
    if message not in REFUSALS[operation] and not (operation == 'export-tree' and POSITIONED.fullmatch(message)):
        return RuntimeError(BROKEN)
    return FileExistsError(errno.EEXIST, EXISTS) if message == EXISTS else error


def _converse(stream, frame, diagnostics, deadline):
    """Send the frame while reading both streams until they end.

    Neither side can block the other this way, even if the program fails or writes
    before it has read a large request. An answer to an incomplete request is an error.
    """
    answer, errors = bytearray(), bytearray()
    pending = memoryview(frame)
    stream.setblocking(False)
    if not pending:
        stream.shutdown(socket.SHUT_WR)
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ | (selectors.EVENT_WRITE if pending else 0),
                          (answer, MAX_ANSWER))
        selector.register(diagnostics, selectors.EVENT_READ, (errors, MAX_DIAGNOSTIC))
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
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
                    if len(data) > limit or answer and pending:
                        raise OSError
                    if not chunk:
                        selector.unregister(key.fileobj)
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
    return answer, errors

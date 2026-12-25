# SPDX-License-Identifier: GPL-3.0-or-later
"""Sign a repository in the order and under the control of the packaged recipe program.

The program checks the snapshot, the selected key and the places, asks for one stage at a
time through an unnamed socket, and verifies what each stage has left or printed. This side
only decides whether a request is the expected one, runs the stage and answers with its
output. A request never has a command, an argument or a path. There is no fallback.

The program receives three paths, the public fingerprint and the output of GnuPG about it.
It never receives a passphrase or a secret key.
"""
import selectors

from .native_build import Conversation, started

# The limit that the program has as well. The last request contains the whole manifest.
MAX_MESSAGE = 256 * 1024 * 1024
# The only refusals that may be shown. An inaccessible file is an OSError instead.
REFUSALS = frozenset((
    'Signing requires a successful unsigned repository snapshot',
    'Repository snapshot no longer matches its manifest',
    'Repository artifacts must not contain symlinks',
    'Repository artifacts must be regular files and directories',
    'Repository file names must be UTF-8 text',
    'Repository snapshot exceeds its limits',
    'Select a complete signing-key fingerprint',
    'An explicit existing GnuPG home is required',
    'The requested public signing key is unavailable',
    'Signed output must be outside the unsigned snapshot',
    'Signing key storage and output must remain separate',
    'Repository changed during signing capture',
    'Unknown repository distribution',
    'The repository has no Release index',
    'The unsigned repository already contains signing output',
    'Signature does not bind the selected signing key',
    'Signing changed the Release input or did not export its public key',
    'The exported keyring contains secret key material',
    'The exported keyring does not belong to the selected signing key',
    'Signing changed an unsigned repository payload',
    'The selected GnuPG executable did not report its version',
    'Signing records differ from the verified result'))


def is_text(value):
    return type(value) is str


# All stages in their only order, with the fields of each request.
STAGES = {
    'keys': {},
    'capture': {},
    'clearsign': {},
    'verify-clearsigned': {},
    'detach-sign': {},
    'verify-detached': {},
    'export': {},
    'show-export': {},
    'version': {},
    'record': {'manifest': is_text, 'checksums': is_text}}


def coordinate(snapshot, output, gnupg_home, selection, stages):
    """Run all stages, and return only after the program has verified the whole result.

    Every stage is a function that gets the fields of its request by name and returns its
    output or None. An exception of a stage ends the program and is passed on unchanged.
    """
    with (started('sign-apt', snapshot, output, gnupg_home) as (process, stream),
          selectors.DefaultSelector() as selector):
        conversation = Conversation(process, stream, selector, refusals=REFUSALS, largest=MAX_MESSAGE, patient=True)
        conversation.send(selection)
        for name, fields in STAGES.items():
            request = conversation.receive(name, fields)
            conversation.require_silence()
            result = stages[name](**request)
            conversation.require_silence()
            conversation.send({'output': result or ''})
        conversation.receive('done', {})
        conversation.finish()

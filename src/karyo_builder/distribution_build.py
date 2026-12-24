# SPDX-License-Identifier: GPL-3.0-or-later
"""One declarative entry to the existing capture, archive and image stages."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
from types import SimpleNamespace

from .distribution_inputs import capture_root, fetch_distribution, sha256, sha256_bytes
from .distribution_prepare import prepare_distribution
from .distribution_recipe import load_distribution


def check_placement(args, workspace):
    """Apply the path rules of later stages before any of them leaves partial results."""
    output, work_root, keys = (Path(path).resolve() for path in (args.output, args.work_root, args.gnupg_home))
    source = workspace / 'prepared/source.git'

    def overlap(first, second):
        return first.is_relative_to(second) or second.is_relative_to(first)

    if overlap(output, work_root) or overlap(output, source) or overlap(work_root, source):
        raise ValueError('Image output, native work root and prepared sources must be separate')
    if overlap(keys, workspace):
        raise ValueError('Signing key storage and the build workspace must remain separate')
    for path in (output, work_root):
        # Missing parents are created later, so the closest existing one decides.
        if not next(parent for parent in (path, *path.parents) if parent.exists()).is_dir():
            raise ValueError('Image output and native work root must be directories')
    if any(character.isspace() for character in str(work_root)):
        raise ValueError('Native live-build requires a work root without whitespace')
    if ',' in str(workspace):
        raise ValueError('The repository stage cannot bind a build workspace path containing a comma')


@contextmanager
def reported(failure, *, image=False):
    """Only fixed diagnostics may cross the distribution CLI boundary."""
    notice = io.StringIO()
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(notice):
            yield
    except ValueError as error:
        if str(error).startswith('Unsatisfied image package selectors: '):
            raise ValueError('Unsatisfied image package selectors') from None
        if str(error) in ('An explicit existing GnuPG home is required',
                          'The selected GnuPG executable is unavailable',
                          'The requested public signing key is unavailable'):
            raise
        raise ValueError(failure) from None
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError):
        raise ValueError(failure) from None
    finally:
        if image and 'Image build failed; workspace and possible mounts retained' in notice.getvalue():
            print('Image build failed; workspace and possible mounts retained below the selected work root '
                  'for native review', file=sys.stderr)


def stage(output, invoke, failure):
    output.mkdir()
    with reported(failure):
        invoke()
    results = [path for path in output.iterdir() if path.is_dir() and not path.name.startswith('.')]
    if len(results) != 1 or not (results[0] / 'manifest.json').is_file():
        raise ValueError('Distribution stage did not produce one complete retained result')
    return results[0]


def build_distribution(args, *, fetch=fetch_distribution, prepare=prepare_distribution,
                       repository=None, sign=None, image=None, native=None):
    from .image import build_image, native_environment
    from .repository import build_repository
    from .repository_sign import sign_repository
    try:
        (native or native_environment)()
    except (OSError, subprocess.SubprocessError):
        raise ValueError('Native host check could not complete; '
                         'verify dpkg and systemd-detect-virt in the Debian 13 VM') from None
    value, raw = load_distribution(args.configuration)
    fingerprint = value['output'].get('signing_key')
    if not fingerprint:
        raise ValueError('Distribution build requires an explicit public signing fingerprint')
    workspace = capture_root(args.configuration, value, args.workspace)
    check_placement(args, workspace)
    workspace.mkdir(mode=0o700, parents=True)
    fetched = workspace / 'inputs'
    captured = fetch(args.configuration, fetched, cache=args.cache, checkout=args.base_checkout)
    if captured['configuration_sha256'] != sha256_bytes(raw):
        raise ValueError('Distribution configuration changed after build preflight')
    prepared = workspace / 'prepared'
    prepare(args.configuration, fetched, sha256(fetched / 'capture.json'), prepared, secrets_path=args.secrets)
    plan = json.loads((prepared / 'build.json').read_bytes())
    unsigned = stage(workspace / 'unsigned', lambda: (repository or build_repository)(SimpleNamespace(
        recipe=prepared / 'repository.json', output=workspace / 'unsigned', image=args.sdk_image)),
        'Distribution repository stage failed; check Docker, the selected SDK image '
        'and any retained .failed-*/build.log')
    signed = stage(workspace / 'signed', lambda: (sign or sign_repository)(SimpleNamespace(
        snapshot=unsigned, output=workspace / 'signed', gnupg_home=args.gnupg_home, key=fingerprint, gpg=args.gpg)),
        'Distribution signing stage failed; check that the selected GnuPG context '
        'has the configured key and can sign unattended')
    image_args = SimpleNamespace(recipe=prepared / 'image.json', configuration=prepared / 'source.git',
        revision=plan['revision'], repository=signed, repository_manifest_sha256=sha256(signed / 'manifest.json'),
        private_overlay=prepared / 'overlay' if value['confidential'] else None,
        configuration_overlay=prepared / 'overlay' if not value['confidential'] else None,
        work_root=args.work_root, output=args.output)
    with reported('Distribution image stage failed; check the selected output, work root '
                  'and any retained .failed-*/build.log', image=True):
        (image or build_image)(image_args)
    return {'status': 'built', 'confidential': value['confidential'], 'source_revision': plan['revision']}

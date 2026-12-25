# SPDX-License-Identifier: GPL-3.0-or-later
"""One declarative entry to the existing capture, archive and image stages.

The packaged recipe program controls the build, see native_build.py. This module checks
the host and the recipe first, and then provides the stages that the program asks for.
"""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tarfile
from types import SimpleNamespace

from .distribution_inputs import capture_root, fetch_distribution, sha256_bytes
from .distribution_prepare import prepare_distribution
from .distribution_recipe import load_distribution
from .native_build import coordinate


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
    # The program creates the workspace, 'unsigned' and 'signed', and the stages the others.
    fetched, prepared, unsigned, signed = (
        workspace / name for name in ('inputs', 'prepared', 'unsigned', 'signed'))

    def run_fetch():
        captured = fetch(args.configuration, fetched, cache=args.cache, checkout=args.base_checkout)
        return captured['configuration_sha256']

    def run_prepare(sha256):
        prepare(args.configuration, fetched, sha256, prepared, secrets_path=args.secrets)

    def run_repository():
        with reported('Distribution repository stage failed; check Docker, the selected SDK image '
                      'and any retained .failed-*/build.log'):
            (repository or build_repository)(SimpleNamespace(
                recipe=prepared / 'repository.json', output=unsigned, image=args.sdk_image))

    def run_sign(snapshot):
        with reported('Distribution signing stage failed; check that the selected GnuPG context '
                      'has the configured key and can sign unattended'):
            (sign or sign_repository)(SimpleNamespace(
                snapshot=unsigned / snapshot, output=signed, gnupg_home=args.gnupg_home, key=fingerprint, gpg=args.gpg))

    def run_image(snapshot, sha256, revision):
        with reported('Distribution image stage failed; check the selected output, work root '
                      'and any retained .failed-*/build.log', image=True):
            (image or build_image)(SimpleNamespace(
                recipe=prepared / 'image.json', configuration=prepared / 'source.git', revision=revision,
                repository=signed / snapshot, repository_manifest_sha256=sha256,
                private_overlay=prepared / 'overlay' if value['confidential'] else None,
                configuration_overlay=prepared / 'overlay' if not value['confidential'] else None,
                work_root=args.work_root, output=args.output))

    output, work_root, keys = (Path(path).resolve() for path in (args.output, args.work_root, args.gnupg_home))
    revision = coordinate(workspace, output, work_root, keys, sha256_bytes(raw), {
        'fetch': run_fetch, 'prepare': run_prepare, 'repository': run_repository, 'sign': run_sign, 'image': run_image})
    return {'status': 'built', 'confidential': value['confidential'], 'source_revision': revision}

# SPDX-License-Identifier: GPL-3.0-or-later
"""One declarative entry to the existing capture, archive and image stages."""
from contextlib import redirect_stdout
import io
import json
from types import SimpleNamespace

from .distribution_inputs import fetch_distribution, outside_git, sha256, sha256_bytes
from .distribution_prepare import prepare_distribution
from .distribution_recipe import load_distribution


def stage(output, invoke):
    output.mkdir()
    with redirect_stdout(io.StringIO()):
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
    (native or native_environment)()
    value, raw = load_distribution(args.configuration)
    fingerprint = value['output'].get('signing_key')
    if not fingerprint:
        raise ValueError('Distribution build requires an explicit public signing fingerprint')
    workspace = outside_git(args.workspace)
    workspace.mkdir(mode=0o700, parents=True)
    fetched = workspace / 'inputs'
    captured = fetch(args.configuration, fetched, cache=args.cache, checkout=args.base_checkout)
    if captured['configuration_sha256'] != sha256_bytes(raw):
        raise ValueError('Distribution configuration changed after build preflight')
    prepared = workspace / 'prepared'
    prepare(args.configuration, fetched, sha256(fetched / 'capture.json'), prepared, secrets_path=args.secrets)
    plan = json.loads((prepared / 'build.json').read_bytes())
    unsigned = stage(workspace / 'unsigned', lambda: (repository or build_repository)(SimpleNamespace(
        recipe=prepared / 'repository.json', output=workspace / 'unsigned', image=args.sdk_image)))
    signed = stage(workspace / 'signed', lambda: (sign or sign_repository)(SimpleNamespace(
        snapshot=unsigned, output=workspace / 'signed', gnupg_home=args.gnupg_home, key=fingerprint, gpg=args.gpg)))
    image_args = SimpleNamespace(recipe=prepared / 'image.json', configuration=prepared / 'source.git',
        revision=plan['revision'], repository=signed, repository_manifest_sha256=sha256(signed / 'manifest.json'),
        private_overlay=prepared / 'overlay' if value['confidential'] else None,
        configuration_overlay=prepared / 'overlay' if not value['confidential'] else None,
        work_root=args.work_root, output=args.output)
    with redirect_stdout(io.StringIO()):
        (image or build_image)(image_args)
    return {'status': 'built', 'confidential': value['confidential'], 'source_revision': plan['revision']}

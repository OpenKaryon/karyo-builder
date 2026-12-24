# SPDX-License-Identifier: GPL-3.0-or-later
"""Build native packages, source snapshots and verified package repositories."""
import argparse
from datetime import datetime, timezone
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

from . import __version__
from .recipe import parse_recipe
from .source_snapshot import environment as git_environment

LFS_POINTER = b"version https://git-lfs.github.com/spec/"


def command(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs).stdout.rstrip("\n")


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def mount(path, destination, readonly=True):
    value = str(Path(path).resolve())
    if "," in value:
        raise ValueError("Docker bind paths containing commas are not supported")
    suffix = ",readonly" if readonly else ""
    return f"type=bind,source={value},target={destination}{suffix}"


def share_inputs(directory):
    """Make a disposable input copy readable by any container UID, whatever the host umask."""
    for path in (directory, *directory.rglob("*")):
        if not path.is_symlink():
            executable = path.is_dir() or path.stat().st_mode & 0o100
            path.chmod(0o755 if executable else 0o644)


def open_exchange(staged, folders=()):
    """Create the only directory that a build container may write into.

    Container root without DAC overrides is just another UID to the files of an
    ordinary host user. The private parent keeps other host users out. Package
    folders are created here because their owner must be able to empty them.
    """
    private = staged / ".exchange"
    private.mkdir(mode=0o700)
    exchange = private / "output"
    for path in (exchange, *(exchange / name for name in folders)):
        path.mkdir()
        path.chmod(0o733)
    return exchange


def collect_output(exchange, staged):
    """Copy container results into staging as files owned by the invoking user."""
    paths = sorted(exchange.rglob("*"))
    if any(path.is_symlink() or not (path.is_file() or path.is_dir()) for path in paths):
        raise ValueError("Container output must contain only regular files and directories")
    for path in paths:
        target = staged / path.relative_to(exchange)
        if path.is_dir():
            target.mkdir()
        else:
            with path.open("rb") as source, target.open("xb") as destination:
                shutil.copyfileobj(source, destination)
        # These modes must not follow the host umask: signing and image capture
        # keep them, and the APT sandbox user reads the captured repository.
        target.chmod(0o755 if path.is_dir() else 0o644)


def discard_success(directory):
    """Keep the artifacts and log, without claiming that publication succeeded."""
    for name in ("manifest.json", "SHA256SUMS"):
        if (directory / name).is_file():
            (directory / name).unlink()


def run_container(invocation, exchange, staged):
    """Run one container, collect its results into staging and return its status."""
    status = None
    try:
        with (staged / "build.log").open("wb") as log:
            status = subprocess.run(invocation, stdout=log, stderr=subprocess.STDOUT).returncode
    finally:
        try:
            collect_output(exchange, staged)
            shutil.rmtree(exchange.parent)
        except (OSError, ValueError):
            # Keep usable partial results without masking the original failure.
            if status == 0:
                raise
    return status


@dataclass(frozen=True)
class PackageInput:
    path: Path
    recipe: dict
    sha256: str
    source: Path
    reference: str
    revision: str


def checkout_environment():
    # Keep settings such as safe.directory while removing inherited paths
    # that could redirect revision lookup to a different checkout.
    return {key: value for key, value in os.environ.items() if key not in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES")}


def resolve_inputs(paths, source_override=None, revision_override=None):
    """Capture recipes and resolve each source reference once before building."""
    for option, value in (("--source", source_override), ("--revision", revision_override)):
        if value == "":
            raise ValueError(f"{option} must not be empty")
    inputs = []
    revisions = {}
    names = set()
    for path in paths:
        path = Path(path).resolve(strict=True)
        data = path.read_bytes()
        recipe = parse_recipe(data, path.parent)
        name = recipe["package"]["name"]
        if name in names:
            raise ValueError("A package set needs distinct package names")
        names.add(name)
        source = Path(source_override or recipe["source"]["path"]).resolve(strict=True)
        directory = PurePosixPath(recipe["build"]["directory"]).as_posix()
        recipe["build"]["directory"] = directory
        if inputs and (source != inputs[0].source or directory != inputs[0].recipe["build"]["directory"]):
            raise ValueError("A package set needs one source repository and CMake directory")
        reference = revision_override or recipe["source"]["revision"]
        key = (source, reference)
        if key not in revisions:
            revisions[key] = command(["git", "-C", str(source), "rev-parse", "--verify",
                                      "--end-of-options", f"{reference}^{{commit}}"], env=checkout_environment())
        revision = revisions[key]
        if inputs and revision != inputs[0].revision:
            raise ValueError("A package set needs one resolved source commit")
        inputs.append(PackageInput(path, recipe, hashlib.sha256(data).hexdigest(), source, reference, revision))
    if not inputs:
        raise ValueError("At least one package recipe is required")
    return inputs


def isolated_git(directory, objects, revision):
    """Prepare Git to read a checkout's objects through an empty repository.

    Git archive always applies info/attributes and conversion settings of its
    own repository. In an empty one, only attributes committed in the selected
    revision can affect the export.
    """
    environment = {**git_environment(), "GIT_ATTR_NOSYSTEM": "1"}
    command(["git", "init", "--quiet", "--bare", "--template=",
             "--object-format=" + ("sha256" if len(revision) == 64 else "sha1"), str(directory)], env=environment)
    environment["GIT_OBJECT_DIRECTORY"] = objects
    return ["git", "--literal-pathspecs", "-c", "core.attributesFile=" + os.devnull,
            "--git-dir=" + str(directory)], environment


def export_source(source, revision, temporary):
    """Archive one commit without attributes or settings local to its checkout."""
    def locate(*arguments):
        return command(["git", "-C", str(source), "rev-parse", *arguments], env=checkout_environment())

    objects = locate("--path-format=absolute", "--git-path", "objects")
    git, environment = isolated_git(temporary / "isolated.git", objects, revision)
    # Git archive exports the directory it runs in. Repeat the position of the
    # source inside its repository, so that a subdirectory remains the root.
    worktree = temporary / "worktree"
    directory = worktree / locate("--show-prefix")
    directory.mkdir(parents=True)
    archive = temporary / "source.tar"
    command([*git, "--work-tree=" + str(worktree), "-C", str(directory), "archive", "--format=tar",
             f"--output={archive}", revision], env=environment)
    return archive


def package(args):
    batch = args.stage == "package-set"
    paths = args.recipe if batch else [args.recipe]
    inputs = resolve_inputs(paths, args.source, args.revision)
    source, revision = inputs[0].source, inputs[0].revision
    # Inspect the same objects as the isolated export, which has no local replacements.
    git = ["git", "--no-replace-objects", "-C", str(source)]
    selected = checkout_environment()
    source_time = int(command([*git, "show", "-s", "--format=%ct", revision], env=selected))
    tree = command([*git, "ls-tree", "-r", revision], env=selected)
    if any(line.startswith("160000 ") for line in tree.splitlines()):
        raise ValueError("Submodule source export is not supported by package stage 1")
    image = json.loads(command(["docker", "image", "inspect", args.image]))[0]
    if image.get("Os") != "linux" or image.get("Architecture") != "amd64":
        raise ValueError("A local Linux amd64 build image is required")
    image_id = image["Id"]
    if not image_id.startswith("sha256:"):
        raise ValueError("Docker did not provide an immutable image ID")
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    job = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    staged = output / f".partial-{job}"
    staged.mkdir()
    try:
        with tempfile.TemporaryDirectory(prefix="karyo-source-") as temporary:
            temporary = Path(temporary)
            archive = export_source(source, revision, temporary)
            exported = temporary / "source"
            exported.mkdir()
            with tarfile.open(archive) as tar:
                # Locally configured filters do not run, so pointers would be built as content.
                if any(member.isfile() and tar.extractfile(member).read(len(LFS_POINTER)) == LFS_POINTER
                       for member in tar.getmembers()):
                    raise ValueError("Git LFS source export is not supported by package stage 1")
                tar.extractall(exported, filter="data")
            input_dir = temporary / "input"
            input_dir.mkdir()
            recipes = [dict(item.recipe, source={"path": "/source", "revision": revision}) for item in inputs]
            (input_dir / ("recipes.json" if batch else "recipe.json")).write_text(
                json.dumps(recipes if batch else recipes[0], indent=2) + "\n", encoding="utf-8")
            runner = Path(__file__).with_name("container.py")
            shutil.copyfile(runner, input_dir / "container.py")
            dependency_runner = runner.with_name("dependencies.py")
            shutil.copyfile(dependency_runner, input_dir / "dependencies.py")
            runner_hash = sha256(input_dir / "container.py")
            dependency_hash = sha256(input_dir / "dependencies.py")
            share_inputs(exported)
            share_inputs(input_dir)
            exchange = open_exchange(staged, [recipe["package"]["name"] for recipe in recipes] if batch else ())
            invocation = [
                "docker", "run", "--rm", "--network=none", "--cpus", str(args.jobs),
                "--memory=4g", "--pids-limit=512", "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--mount", mount(exported, "/source"),
                "--mount", mount(input_dir, "/input"),
                "--mount", mount(exchange, "/output", readonly=False),
                "--env", f"SOURCE_DATE_EPOCH={source_time}",
                "--env", "LANG=C.UTF-8", "--env", "HOME=/tmp/home",
                "--env", "QT_QPA_PLATFORM=offscreen",
                "--entrypoint", "python3", image_id, "/input/container.py",
                "--jobs", str(args.jobs),
            ]
            if args.build_only:
                invocation.append("--build-only")
            elif args.test_regex is not None:
                # Keep a leading dash in the expression from looking like an option.
                invocation.append(f"--test-regex={args.test_regex}")
            status = run_container(invocation, exchange, staged)
            if status:
                raise RuntimeError(f"Package build exited with status {status}")
            environment = {
                "image_id": image_id,
                "packages": json.loads((staged / "environment.json").read_text(encoding="utf-8")),
                "distribution": json.loads((staged / "distribution.json").read_text(encoding="utf-8")),
            }
            source_record = {"revision": revision, "archive_sha256": sha256(archive),
                             "source_date_epoch": source_time}
            records, checksums = [], []
            for item, recipe in zip(inputs, recipes):
                metadata = recipe["package"]
                folder = staged / metadata["name"] if batch else staged
                filename = f'{metadata["name"]}_{metadata["version"].replace(":", "%3a")}_amd64.deb'
                artifact = folder / filename
                if not artifact.is_file():
                    raise RuntimeError("The build did not produce the expected Debian package")
                artifact_hash = sha256(artifact)
                manifest = {
                    "schema": 1, "builder_version": __version__, "status": "success",
                    "source": dict(source_record, reference=item.reference),
                    "recipe": {"sha256": item.sha256, "resolved": recipe},
                    "environment": environment,
                    "runner_sha256": runner_hash,
                    "dependency_runner_sha256": dependency_hash,
                    "dependencies": json.loads((folder / "dependencies.json").read_text(encoding="utf-8")),
                    "maintainer_scripts": json.loads((folder / "maintainer-scripts.json").read_text(encoding="utf-8")),
                    "artifact": {"file": filename, "sha256": artifact_hash, "bytes": artifact.stat().st_size},
                    "validation": {**json.loads((staged / "validation.json").read_text(encoding="utf-8")),
                                   "dpkg_deb": "passed"},
                }
                if batch:
                    manifest["shared_build_log"] = {"file": "../build.log", "sha256": sha256(staged / "build.log")}
                (folder / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                (folder / "SHA256SUMS").write_text(f"{artifact_hash}  {filename}\n", encoding="utf-8")
                records.append({"package": metadata["name"], "directory": metadata["name"],
                                "manifest_sha256": sha256(folder / "manifest.json")})
                checksums.append(f'{artifact_hash}  {metadata["name"]}/{filename}')
            if batch:
                manifest = {"schema": 1, "kind": "package-set", "builder_version": __version__,
                            "status": "success", "source": source_record, "environment": environment,
                            "packages": records, "build_log_sha256": sha256(staged / "build.log")}
                (staged / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                (staged / "SHA256SUMS").write_text("\n".join(checksums) + "\n", encoding="utf-8")
        final = output / f"{'karyo-package-set' if batch else metadata['name']}-{job}"
        if final.parent != output or staged.parent != output:
            raise ValueError("Build result paths must remain in the selected output directory")
        staged.rename(final)
    except BaseException:
        failed = output / f".failed-{job}"
        if staged.parent != output or failed.parent != output:
            raise ValueError("Failed build paths must remain in the output directory")
        discard_success(staged)
        if batch:
            for item in inputs:
                discard_success(staged / item.recipe["package"]["name"])
        staged.rename(failed)
        print(f"Failed build retained at {failed}", file=sys.stderr)
        raise
    print(f"{'Package set' if batch else 'Package'} and build record: {final}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="stage", required=True)
    for operation in ("validate", "plan"):
        configuration = subcommands.add_parser(operation, help="Validate or inspect one declarative distribution YAML")
        configuration.add_argument("configuration")
        if operation == "plan":
            configuration.add_argument("--output", help="Optional new private JSON plan file; file data is redacted")
    for operation in ('fetch', 'prepare'):
        configuration = subcommands.add_parser(operation, help='Capture or compile a declarative distribution YAML')
        configuration.add_argument('configuration')
        configuration.add_argument('--output', required=True, help='Fresh retained directory outside Git')
        if operation == 'fetch':
            configuration.add_argument('--cache', help='Optional SHA256-named package blob cache')
            configuration.add_argument('--base-checkout', help='Explicit development source override; recorded in the lock')
        else:
            configuration.add_argument('--inputs', required=True, help='Completed fetch directory')
            configuration.add_argument('--inputs-sha256', required=True, help='Reviewed SHA256 of capture.json')
            configuration.add_argument('--secrets', help='Optional offline validation only. Use export-seeds separately after installation.')
    release = subcommands.add_parser('check-cohort', help='Compare package recipes, image pins and optional indexes')
    release.add_argument('--recipes', action='append', required=True, help='Directory of package JSON recipes')
    release.add_argument('--image', dest='images', action='append', required=True, help='Release image JSON')
    release.add_argument('--index', dest='indexes', action='append', default=[],
                         help='Already authenticated uncompressed Packages file')
    seeds = subcommands.add_parser('export-seeds', help='Export external files separately from image construction')
    seeds.add_argument('configuration')
    seeds.add_argument('--secrets', required=True)
    seeds.add_argument('--output', required=True, help='Fresh private directory on a separate filesystem')
    distribution = subcommands.add_parser('build', help='Build one YAML through capture, signing and native image stages')
    distribution.add_argument('configuration')
    distribution.add_argument('--workspace', required=True, help='Fresh private retained job directory outside Git')
    distribution.add_argument('--sdk-image', required=True)
    distribution.add_argument('--gnupg-home', required=True, help='Existing external signing context')
    distribution.add_argument('--gpg', default='gpg')
    distribution.add_argument('--work-root', required=True, help='Separate native live-build filesystem')
    distribution.add_argument('--output', required=True)
    distribution.add_argument('--secrets')
    distribution.add_argument('--cache')
    distribution.add_argument('--base-checkout')
    for name, help_text in (("package", "Build one package from source HEAD"),
                            ("package-set", "Build/test one source revision and package several components")):
        build = subcommands.add_parser(name, help=help_text)
        if name == "package-set":
            build.add_argument("recipe", nargs="+")
        else:
            build.add_argument("recipe")
        build.add_argument("--source", help="Override the source repository path")
        build.add_argument("--revision", help="Select a Git tag or revision instead of HEAD")
        build.add_argument("--output", required=True)
        build.add_argument("--image", default="karyo-builder:trixie",
                           help="An existing local Docker image (resolved to its immutable ID)")
        build.add_argument("--jobs", type=int, choices=range(1, 9), default=2)
        validation = build.add_mutually_exclusive_group()
        validation.add_argument("--test-regex", help="Run only matching CTest names and record the selected scope")
        validation.add_argument("--build-only", action="store_true",
                                help="Build/package without CTest and record tests as not run")
    image_build = subcommands.add_parser("image", help="Run live-build in a dedicated Debian 13 VM")
    image_build.add_argument("recipe")
    image_build.add_argument("--configuration", required=True, help="Local Git configuration checkout")
    image_build.add_argument("--revision", default="HEAD")
    image_build.add_argument("--private-overlay", help="Explicit confidential live-build overlay outside Git; produces private-only artifacts")
    image_build.add_argument('--configuration-overlay', help='Explicit nonconfidential generated configuration overlay outside Git')
    image_build.add_argument("--repository", required=True, help="Signed Builder repository snapshot")
    image_build.add_argument("--repository-manifest-sha256", required=True)
    image_build.add_argument("--work-root", required=True, help="Separate native filesystem for retained live-build work")
    image_build.add_argument("--output", required=True)
    repository = subcommands.add_parser("repository", help="Prepare an unsigned APT repository from exact local packages")
    repository.add_argument("recipe")
    repository.add_argument("--output", required=True)
    repository.add_argument("--image", required=True, help="Existing local Debian 13 image with reprepro")
    fetch = subcommands.add_parser("repository-fetch", help="Capture exact packages from reviewed signed APT sources")
    fetch.add_argument("catalog")
    fetch.add_argument("--key-directory", help="Reviewed public-key directory; defaults to keys beside catalog")
    fetch.add_argument("--cache", help="Optional SHA256-named package blob cache")
    fetch.add_argument("--confidential", action="store_true", help="Use a temporary named _apt ACL, then close the retained capture")
    fetch.add_argument("--output", required=True)
    sign = subcommands.add_parser("repository-sign", help="Sign a verified repository using a local GnuPG context")
    sign.add_argument("snapshot")
    sign.add_argument("--output", required=True)
    sign.add_argument("--gnupg-home", required=True)
    sign.add_argument("--key", required=True, help="Complete primary or signing-key fingerprint")
    sign.add_argument("--gpg", default="gpg", help="Existing GnuPG executable; no key is copied to a build image")
    publication = subcommands.add_parser("repository-publication", help="Prepare a verified static APT site without uploading")
    publication.add_argument("snapshot")
    publication.add_argument("--manifest-sha256", required=True)
    publication.add_argument("--key", required=True, help="Complete trusted publisher fingerprint")
    publication.add_argument("--base-url", required=True, help="Explicit HTTPS archive URL ending in /apt/")
    publication.add_argument("--output", required=True)
    publication.add_argument("--previous", help="Previous prepared site whose package and hashed-index files must remain available")
    publication.add_argument("--previous-manifest-sha256")
    publication.add_argument("--max-bytes", type=int, default=950000000, help="Conservative static-site byte budget")
    source_build = subcommands.add_parser("source-package",
        help="Rebuild checksummed Debian quilt source with ordered downstream patches")
    source_build.add_argument("recipe")
    source_build.add_argument("--output", required=True)
    source_build.add_argument("--image", required=True, help="Existing image with native source build dependencies")
    source_build.add_argument("--jobs", type=int, choices=range(1, 9), default=2)
    vendor_build = subcommands.add_parser("vendor-package", help="Repack exact vendor files without install hooks")
    vendor_build.add_argument("recipe")
    vendor_build.add_argument("--output", required=True)
    vendor_build.add_argument("--image", required=True, help="Existing local native Debian/Ubuntu image")
    vendor_build.add_argument("--jobs", type=int, choices=range(1, 9), default=2)
    snapshot = subcommands.add_parser("source-snapshot",
        help="Export exact public Git sources with pinned recursive submodules")
    snapshot.add_argument("recipe")
    snapshot.add_argument("--cache", required=True, help="Separate bare upstream dependency cache")
    snapshot.add_argument("--output", required=True)
    snapshot.add_argument("--fetch", action="store_true", help="Explicitly download missing pinned Git objects")
    snapshot.add_argument("--lfs-objects", help="Local directory of SHA256-named verified LFS objects")
    view = subcommands.add_parser("source-view",
        help="Export an explicit directory-filtered view of a verified source snapshot")
    view.add_argument("recipe")
    view.add_argument("--snapshot", required=True)
    view.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        if args.stage == 'check-cohort':
            from .cohort import check_release
            print(json.dumps(check_release(args), sort_keys=True))
            return 0
        if args.stage == 'export-seeds':
            from .distribution_prepare import export_seeds
            print(json.dumps(export_seeds(args.configuration, args.secrets, args.output)))
            return 0
        if args.stage == 'build':
            from .distribution_build import build_distribution
            print(json.dumps(build_distribution(args)))
            return 0
        if args.stage == 'fetch':
            from .distribution_inputs import fetch_distribution
            value = fetch_distribution(args.configuration, args.output, cache=args.cache, checkout=args.base_checkout)
            print(json.dumps({'status': 'captured', 'packages': len(value['packages']), 'image_build': 'not-run'}))
            return 0
        if args.stage == 'prepare':
            from .distribution_prepare import prepare_distribution
            result = prepare_distribution(args.configuration, args.inputs, args.inputs_sha256,
                                          args.output, secrets_path=args.secrets)
            print(json.dumps(result))
            return 0
        if args.stage in ("validate", "plan"):
            from .distribution_recipe import load_distribution, summary
            value, _ = load_distribution(args.configuration)
            if args.stage == "plan" and args.output is not None:
                for item in value['files']:
                    item['value'] = {'redacted': True}
                for row in value['repositories']:
                    row['key'] = {'fingerprint':row['key']['fingerprint']}
                destination = Path(args.output)
                descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, 'w') as stream:
                    json.dump({'kind':'distribution-plan','base_resolved':False,'configuration':value},stream,indent=2)
                    stream.write('\n')
            print(json.dumps({'status':'valid', **summary(value)}))
            return 0
        if args.stage == "repository-fetch":
            from .apt_sources import Catalog, capture
            report = capture(args.output, Catalog.load(args.catalog, args.key_directory), cache=args.cache,
                             confidential=args.confidential)
            print('Authenticated APT package capture complete: ' + str(len(report['packages'])) + ' packages')
            return 0
        if args.stage == "image":
            from .image import build_image
            return build_image(args)
        if args.stage == "repository-publication":
            from .repository_publication import prepare_publication
            return prepare_publication(args)
        if args.stage == "repository-sign":
            from .repository_sign import sign_repository
            return sign_repository(args)
        if args.stage == "repository":
            from .repository import build_repository
            return build_repository(args)
        if args.stage == "source-view":
            from .source_view import source_view
            return source_view(args)
        if args.stage == "source-snapshot":
            from .source_snapshot import source_snapshot
            return source_snapshot(args)
        if args.stage == "vendor-package":
            from .vendor_package import build_vendor_package
            return build_vendor_package(args)
        if args.stage == "source-package":
            from .source_package import build_source_package
            return build_source_package(args)
        return package(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as error:
        if args.stage in ("validate", "plan", "fetch", "prepare", "build", "export-seeds") and not isinstance(error, ValueError):
            print('karyo-builder: distribution input or output is unavailable; check the selected local files', file=sys.stderr)
            return 1
        detail = error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
        print(f"karyo-builder: {detail}", file=sys.stderr)
        return 1

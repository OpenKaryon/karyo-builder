# SPDX-License-Identifier: GPL-3.0-or-later
"""Native live-build execution inside an explicitly provisioned disposable VM."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

from . import __version__
from .cli import command, sha256
from .image_recipe import image_filename, parse_image_recipe
from .architectures import foreign_architectures
from .image_inputs import resolved_inputs, verify_media_access
from .image_packages import package_plan, reconcile
from .image_size import image_size_report
from .repository import file_inventory
from .private_overlay import capture_private_overlay, merge_private_overlay, protect_private_artifacts
from .source_snapshot import environment as git_environment

LFS_POINTER = b'version https://git-lfs.github.com/spec/'


def native_environment():
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('Image builds require root inside a dedicated Debian Linux VM')
    release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
    if release.get('ID', '').strip('"') != 'debian' or release.get('VERSION_ID', '').strip('"') != '13':
        raise ValueError('The image build host must be Debian 13')
    if command(['dpkg', '--print-architecture']) != 'amd64':
        raise ValueError('The image build host must be amd64')
    # live-build mounts and chroots need a separate guest kernel, not a privileged
    # container on the workstation or its shared Docker kernel.
    virtualization = command(['systemd-detect-virt', '--vm'])
    if not virtualization or Path('/.dockerenv').exists():
        raise ValueError('Run the image stage in a dedicated virtual machine')
    for program in ('lb', 'debootstrap', 'xorriso', 'gpgv', 'chroot', 'mount', 'unsquashfs', 'dpkg-deb'):
        if shutil.which(program) is None:
            raise ValueError('Missing native image tool: ' + program)
    packages = command(['dpkg-query', '-W', '-f=${binary:Package}=${Version}\n'])
    return {'virtualization': virtualization, 'distribution': release,
            'packages': packages.splitlines(), 'kernel': command(['uname', '-r'])}


def capture_repository(source, expected, destination):
    source = Path(source).resolve(strict=True)
    if sha256(source / 'manifest.json') != expected:
        raise ValueError('Signed repository manifest SHA256 does not match the selected input')
    raw = (source / 'manifest.json').read_bytes()
    value = json.loads(raw)
    if (value.get('kind'), value.get('status'), value.get('signatures')) != (
            'signed-apt-repository', 'success', 'verified'):
        raise ValueError('Image input must be a signed Builder repository snapshot')
    if value['configuration']['codename'] != 'trixie' or value['configuration']['architecture'] != 'amd64':
        raise ValueError('The signed archive must target trixie amd64')
    inventory = sorted(value['files'], key=lambda row: row['file'])
    if file_inventory(source / 'repository') != inventory:
        raise ValueError('Repository payload changed after signing')
    shutil.copytree(source / 'repository', destination)
    if file_inventory(destination) != inventory:
        raise ValueError('Repository changed during image capture')
    key = destination / 'archive-keyring.gpg'
    release = destination / 'dists/trixie/Release'
    for arguments in ([str(release.with_name('InRelease'))],
                      [str(release.with_name('Release.gpg')), str(release)]):
        command(['gpgv', '--keyring', str(key), *arguments])
    return value, raw


def install_media_archive(include, repository, component):
    """Use public permissions only on directories and files served to APT."""
    include.mkdir(exist_ok=True)
    for name in ('etc', 'etc/apt', 'etc/apt/sources.list.d', 'opt', 'opt/karyo',
                 'usr', 'usr/share', 'usr/share/keyrings'):
        path = include / name
        if path.is_symlink():
            raise ValueError('Unexpected link in media archive layout')
        path.mkdir(exist_ok=True)
        path.chmod(0o755)
    source = include / 'etc/apt/sources.list.d/karyo-media.sources'
    key = include / 'usr/share/keyrings/karyo-archive.gpg'
    if any(os.path.lexists(path) for path in (source, key)):
        raise ValueError('The media archive source and keyring are reserved')
    source.write_text('Types: deb\nURIs: file:/opt/karyo/archive\nSuites: trixie\nComponents: ' +
                      component + '\nSigned-By: /usr/share/keyrings/karyo-archive.gpg\n')
    source.chmod(0o644)
    archive = include / 'opt/karyo/archive'
    shutil.copytree(repository, archive)
    archive.chmod(0o755)
    for path in archive.rglob('*'):
        path.chmod(0o755 if path.is_dir() else 0o644)
    shutil.copyfile(repository / 'archive-keyring.gpg', key)
    key.chmod(0o644)


def capture_configuration(source, reference, directory, destination):
    source = Path(source).resolve(strict=True)
    # An inherited GIT_DIR must not redirect the selected checkout. Other
    # settings stay: safe.directory may be required to read its metadata.
    selected = {key: value for key, value in os.environ.items() if key not in (
        'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY',
        'GIT_ALTERNATE_OBJECT_DIRECTORIES')}

    def locate(*arguments):
        return command(['git', '-C', str(source), 'rev-parse', *arguments], env=selected)

    revision = locate('--verify', '--end-of-options', reference + '^{commit}')
    objects = locate('--path-format=absolute', '--git-path', 'objects')
    # The selected source may itself be a subdirectory of its repository.
    selection = locate('--show-prefix') + directory
    archive = destination.absolute().parent / 'configuration.tar'
    # Git archive always applies info/attributes and conversion settings of its
    # own repository. Read the objects through an empty one, so that only
    # attributes committed in the selected revision can affect the export.
    with tempfile.TemporaryDirectory(prefix='.configuration-git-', dir=archive.parent) as isolated:
        environment = {**git_environment(), 'GIT_ATTR_NOSYSTEM': '1'}
        command(['git', 'init', '--quiet', '--bare', '--template=',
                 '--object-format=' + ('sha256' if len(revision) == 64 else 'sha1'), isolated], env=environment)
        environment['GIT_OBJECT_DIRECTORY'] = objects
        git = ['git', '--literal-pathspecs', '-c', 'core.attributesFile=' + os.devnull, '--git-dir=' + isolated]
        # Git archive would silently export a submodule as an empty directory.
        entries = command([*git, 'ls-tree', '-r', revision, '--', selection], env=environment)
        if any(line.startswith('160000 ') for line in entries.splitlines()):
            raise ValueError('Image configuration cannot contain submodules')
        command([*git, 'archive', '--format=tar', '--output=' + str(archive),
                 revision, '--', selection], env=environment)
    destination.mkdir()
    with tarfile.open(archive) as tar:
        if any(not member.isfile() and not member.isdir() for member in tar.getmembers()):
            raise ValueError('Initial image configuration supports regular files and directories only')
        tar.extractall(destination, filter='data')
    config = destination / selection
    # tarfile's data filter deliberately leaves directory modes to umask.
    # Normalize only the public Git configuration, before any overlay merge.
    for path in config.rglob('*'):
        if path.is_dir():
            path.chmod(0o755)
            continue
        with path.open('rb') as stream:
            if stream.read(len(LFS_POINTER)) == LFS_POINTER:
                raise ValueError('Image configuration cannot contain Git LFS pointers')
    if not config.is_dir() or any(p.name not in ('includes.chroot', 'hooks', 'bootloaders', 'rootfs') for p in config.iterdir()):
        raise ValueError('Image configuration may provide includes.chroot, hooks, bootloaders and rootfs only')
    return config, {'revision': revision, 'archive_sha256': sha256(archive), 'directory': directory}


def install_configuration(config, destination):
    """Replace stock hook links from lb config; never write to their host targets."""
    for folder, _, _ in os.walk(config):
        relative = Path(folder).relative_to(config)
        if (destination / relative).is_symlink():
            raise ValueError('Image configuration overlaps a linked build directory')

    def replace(source, target):
        if os.path.islink(target):
            os.unlink(target)
        return shutil.copy2(source, target)
    shutil.copytree(config, destination, copy_function=replace, dirs_exist_ok=True)


def live_build_arguments(recipe):
    """Keep native per-job build caches separate from shipped media metadata."""
    return ['lb', 'config', '--mode', 'debian', '--distribution', 'trixie',
        '--architectures', 'amd64', '--binary-image', 'iso-hybrid',
        '--bootloaders', 'grub-pc grub-efi', '--uefi-secure-boot', 'enable',
        '--debian-installer', 'none',
        '--archive-areas', ' '.join(recipe['archive_areas']), '--apt-recommends', 'false',
        '--apt-secure', 'true', '--firmware-chroot', 'false', '--firmware-binary', 'false',
        '--linux-packages', 'linux-image', '--linux-flavours', 'amd64',
        '--mirror-bootstrap', recipe['mirror'], '--mirror-chroot', recipe['mirror'],
        '--mirror-binary', recipe['mirror'], '--mirror-chroot-security', recipe['security_mirror'],
        '--mirror-binary-security', recipe['security_mirror'],
        '--bootappend-live', recipe['boot_arguments'], '--iso-application', 'Karyo Linux',
        '--iso-publisher', 'Karyo Linux', '--iso-volume', 'KARYO_LINUX', '--checksums', 'sha256',
        '--cache', 'true', '--cache-indices', 'true', '--cache-packages', 'true',
        '--apt-indices', 'false', '--apt-source-archives', 'false']


def run_image_stage(arguments, build, log):
    # live-build copies includes with rsync without --perms. The inherited
    # mask also controls the chroot root itself. Keep the parent process mask
    # and the private work directory unchanged, including on failure.
    subprocess.run(arguments, cwd=build, check=True, stdout=log, stderr=subprocess.STDOUT,
                   umask=0o022)


def build_image(args):
    environment = native_environment()
    private_overlay = getattr(args, 'private_overlay', None)
    configuration_overlay = getattr(args, 'configuration_overlay', None)
    if private_overlay and configuration_overlay:
        raise ValueError('Select one explicitly classified image overlay')
    raw = Path(args.recipe).read_bytes()
    recipe = parse_image_recipe(raw)
    plan = package_plan(recipe)
    output, work_root = Path(args.output).resolve(), Path(args.work_root).resolve()
    if output == work_root or output.is_relative_to(work_root) or work_root.is_relative_to(output):
        raise ValueError('Image output and mounted build workspace must be separate')
    source = Path(args.configuration).resolve(strict=True)
    if any(character.isspace() for character in str(work_root)):
        raise ValueError('Native live-build requires a workspace path without whitespace')
    for path in (output, work_root):
        if path.is_relative_to(source) or source.is_relative_to(path):
            raise ValueError('Image outputs and mounted workspaces must be outside the configuration checkout')
        path.mkdir(parents=True, exist_ok=True)
    job = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    work = work_root / ('karyo-image-' + job)
    result = output / ('.partial-image-' + job)
    work.mkdir(mode=0o700); result.mkdir(mode=0o700 if private_overlay else 0o755)
    try:
        captured = work / 'inputs'
        captured.mkdir()
        repository, repository_raw = capture_repository(args.repository, args.repository_manifest_sha256,
                                                         captured / 'repository')
        if recipe['edition'] != 'standard-preview' and repository['configuration'].get('validity') != {'kind': 'installation-media'}:
            raise ValueError('Release images require an explicitly selected installation-media archive validity policy')
        config, source_record = capture_configuration(source, args.revision,
            recipe['configuration_directory'], captured / 'configuration')
        private_record = None
        if private_overlay:
            private_record = capture_private_overlay(private_overlay, captured / 'private-overlay')
            merge_private_overlay(captured / 'private-overlay', config)
        if configuration_overlay:
            public_overlay = capture_private_overlay(configuration_overlay, captured / 'configuration-overlay')
            merge_private_overlay(captured / 'configuration-overlay', config)
        (captured / 'image-recipe.json').write_bytes(raw)
        (captured / 'repository-manifest.json').write_bytes(repository_raw)
        plan_path = result / 'package_plan.json'
        plan_path.write_text(json.dumps(plan, indent=2) + '\n')
        build = work / 'live'
        build.mkdir()
        arguments = live_build_arguments(recipe)
        with (result / 'build.log').open('wb') as log:
            run_image_stage(arguments, build, log)
            install_configuration(config, build / 'config')
            lists = build / 'config/package-lists'
            lists.mkdir(exist_ok=True)
            (lists / 'karyo.list.chroot').write_text('\n'.join(plan['packages']) + '\n')
            archives = build / 'config/archives'
            archives.mkdir(exist_ok=True)
            if plan['build_apt_preferences']:
                (archives / 'karyo-versions.pref.chroot').write_text(plan['build_apt_preferences'])
            component = repository['configuration']['component']
            # Native live-build bind-mounts file repositories before its APT
            # phase and unmounts them afterwards. No unsigned packages.chroot.
            archive = (captured / 'repository').as_posix()
            (archives / 'karyo.list.chroot').write_text(
                'deb [signed-by=/etc/apt/trusted.gpg.d/karyo.key.chroot.gpg] file://' +
                archive + ' trixie ' + component + '\n')
            shutil.copyfile(captured / 'repository/archive-keyring.gpg', archives / 'karyo.key.chroot')
            for name in ('karyo.list.chroot', 'karyo.key.chroot'):
                (archives / name).chmod(0o644)
            # The runtime source is the exact archive carried by the image,
            # never a build-machine path or an invented public update server.
            # A .list.binary is also applied to live-build's temporary installer
            # chroot, which does not carry includes.chroot. Keep this source in
            # the installed payload view only.
            include = build / 'config/includes.chroot'
            install_media_archive(include, captured / 'repository', component)
            # Bootstrap remains native amd64. Enable secondary package targets
            # only inside the fresh stamped chroot before native chroot APT;
            # never change the image-build host's dpkg configuration.
            foreign = foreign_architectures(recipe)
            if foreign:
                run_image_stage(['lb', 'bootstrap'], build, log)
                for architecture in foreign:
                    run_image_stage(['chroot', str(build / 'chroot'), 'dpkg', '--add-architecture',
                                     architecture], build, log)
            run_image_stage(['lb', 'build'], build, log)
        verify_media_access(build / 'binary/live/filesystem.squashfs', captured / 'repository')
        input_record = resolved_inputs(build, captured / 'repository')
        matches = reconcile(plan['selectors'], input_record['installed'], recipe['architecture'])
        input_path = result / 'resolved_inputs.json'
        input_path.write_text(json.dumps(input_record, indent=2) + '\n')
        iso = build / 'live-image-amd64.hybrid.iso'
        if not iso.is_file():
            raise RuntimeError('live-build did not produce the expected amd64 hybrid image')
        # xorriso sends its reports to stderr in some supported versions.
        report = subprocess.run(['xorriso', '-indev', str(iso), '-report_el_torito', 'plain'],
                                check=True, capture_output=True, text=True)
        inspection = report.stdout + report.stderr
        if 'BIOS' not in inspection or 'UEFI' not in inspection:
            raise RuntimeError('Hybrid image is missing BIOS or UEFI El Torito entries')
        artifact = result / (('PRIVATE-' if private_overlay else '') + image_filename(recipe))
        shutil.copyfile(iso, artifact)
        for path in sorted(build.glob('live-image-amd64*')):
            if path.is_file() and path != iso:
                shutil.copyfile(path, result / path.name)
        size_path = result / 'size_report.json'
        size_record = image_size_report(build, artifact)
        if size_record['installed_packages'] != len(input_record['installed']):
            raise ValueError('Image size report package count differs from exact input inventory')
        size_path.write_text(json.dumps(size_record, indent=2) + '\n')
        (result / 'boot-catalog.txt').write_text(inspection)
        (result / 'repository-manifest.json').write_bytes(repository_raw)
        manifest = {'schema': 1, 'kind': 'live-image', 'status': 'built', 'builder_version': __version__,
            'recipe': {'sha256': sha256(captured / 'image-recipe.json'), 'resolved': recipe},
            'package_plan': {'file': plan_path.name, 'sha256': sha256(plan_path),
                             'verified_selectors': matches},
            'configuration': source_record, 'repository_manifest_sha256': args.repository_manifest_sha256,
            'resolved_inputs': {'file': input_path.name, 'sha256': sha256(input_path),
                                'installed_packages': len(input_record['installed']),
                                'additional_build_inputs': len(input_record['additional_build_inputs'])},
            'size_report': {'file':size_path.name, 'sha256':sha256(size_path)},
            'live_build_arguments': arguments, 'runner_sha256': sha256(Path(__file__)), 'build_log_sha256': sha256(result / 'build.log'),
            'environment': environment,
            'artifact': {'file': artifact.name, 'bytes': artifact.stat().st_size, 'sha256': sha256(artifact)},
            'validation': {'boot_catalog': 'bios-and-uefi-present', 'actual_boot': 'not-run',
                           'installation': 'not-run', 'secure_boot': 'not-run'}}
        if configuration_overlay:
            manifest['configuration_overlay'] = {'files': public_overlay['files'], 'bytes': public_overlay['bytes'],
                                                 'classification': 'explicitly-nonconfidential'}
        if private_record:
            manifest['private_overlay'] = private_record
        (result / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        inventory = file_inventory(result)
        (result / 'SHA256SUMS').write_text('\n'.join(f"{p['sha256']}  {p['file']}" for p in inventory) + '\n')
        if private_overlay:
            protect_private_artifacts(result)
        result.rename(output / ('karyo-image-' + job))
    except BaseException:
        if private_overlay:
            protect_private_artifacts(result)
        result.rename(output / ('.failed-image-' + job))
        print('Image build failed; workspace and possible mounts retained for native review: ' + str(work), file=sys.stderr)
        raise
    print('Image built, not boot-accepted: ' + str(output / ('karyo-image-' + job)))
    return 0

# SPDX-License-Identifier: GPL-3.0-or-later
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import copy
from functools import partial
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from karyo_builder import distribution_build, distribution_prepare, native_publication, native_recipe
from karyo_builder.cli import main
from karyo_builder.distribution_build import build_distribution
from karyo_builder.distribution_inputs import encoded, sha256_bytes, write
from karyo_builder.distribution_prepare import copy_inputs, export_seeds, prepare_distribution
from karyo_builder.distribution_recipe import validate_distribution
from karyo_builder.image import native_environment
from karyo_builder.image_packages import package_plan, reconcile
from karyo_builder.native_publication import export_tree
from karyo_builder.repository_recipe import capture_recipe
from test_distribution_recipe import configuration


class DistributionBuildTest(unittest.TestCase):
    def test_stage_order_signing_context_and_overlay_classification(self):
        # The real native image stage is deliberately replaced: this checks the
        # single-entry orchestration without constructing an ISO or signing data.
        for confidential in (True, False):
            with self.subTest(confidential=confidential), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                value = {'schema': 1, 'confidential': confidential, 'system': {'name': 'Example', 'version': '0.1.0',
                    'base': {'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
                    'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [{'id': 'primary', 'title': 'Primary'}]}],
                    'output': {'signing_key': 'A' * 40}}
                configuration = root / 'distribution.yaml'
                raw = encoded(value);configuration.write_bytes(raw)
                args = SimpleNamespace(configuration=configuration, workspace=root / 'job', cache=None, base_checkout=None,
                    secrets=None, sdk_image='example-sdk', gnupg_home=root / 'external-keys', gpg='gpg',
                    work_root=root / 'native', output=root / 'results')
                calls = []
                def fetch(configuration, destination, **kwargs):
                    calls.append('fetch');destination.mkdir();(destination / 'capture.json').write_text('{}')
                    return {'configuration_sha256': sha256_bytes(raw)}
                def prepare(configuration, inputs, expected, destination, **kwargs):
                    calls.append('prepare');destination.mkdir()
                    (destination / 'build.json').write_text(json.dumps({'revision': 'b' * 40}))
                def repository(stage):
                    calls.append('repository');path = stage.output / 'archive';path.mkdir()
                    (path / 'manifest.json').write_text('{}')
                def sign(stage):
                    calls.append('sign');self.assertEqual(stage.key, 'A' * 40)
                    self.assertEqual(stage.gnupg_home, args.gnupg_home)
                    path = stage.output / 'signed';path.mkdir();(path / 'manifest.json').write_text('{}')
                def image(stage):
                    calls.append('image');self.assertEqual(stage.revision, 'b' * 40)
                    self.assertEqual(bool(stage.private_overlay), confidential)
                    self.assertEqual(bool(stage.configuration_overlay), not confidential)
                result = build_distribution(args, fetch=fetch, prepare=prepare, repository=repository, sign=sign,
                                            image=image, native=lambda: calls.append('native'))
                self.assertEqual(calls, ['native', 'fetch', 'prepare', 'repository', 'sign', 'image'])
                self.assertEqual(result['confidential'], confidential)

    def test_native_gate_precedes_reading_distribution_inputs(self):
        def native():
            raise ValueError('wrong host')
        with self.assertRaisesRegex(ValueError, 'wrong host'):
            build_distribution(SimpleNamespace(), native=native)


    def test_invalid_placement_is_rejected_before_creating_the_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            recipe, existing = root / 'distribution.yaml', root / 'existing.iso'
            recipe.write_bytes(encoded(dict(configuration(), output={'signing_key': 'A' * 40})))
            existing.write_bytes(b'earlier result')
            valid = dict(configuration=recipe, workspace=root / 'job', cache=None, base_checkout=None, secrets=None,
                         gnupg_home=root / 'external-keys', work_root=root / 'native', output=root / 'results')

            def build(fetch, change):
                build_distribution(SimpleNamespace(**{**valid, **change}), fetch=fetch, native=lambda: None)

            separate = 'Image output, native work root and prepared sources must be separate'
            directories = 'Image output and native work root must be directories'
            for change, message in (
                    (dict(output=root / 'native/results'), separate), (dict(work_root=root / 'results/native'), separate),
                    (dict(workspace=root / 'results/job'), separate), (dict(workspace=root / 'native/job'), separate),
                    (dict(output=existing), directories), (dict(work_root=existing / 'native'), directories),
                    (dict(work_root=root / 'native work'), 'Native live-build requires a work root without whitespace'),
                    (dict(workspace=root / 'job,1'),
                     'The repository stage cannot bind a build workspace path containing a comma'),
                    (dict(workspace=root / 'external-keys/job'),
                     'Signing key storage and the build workspace must remain separate'),
                    (dict(workspace=root / 'packages/job'),
                     'Generated distribution inputs must remain outside the local package directory')):
                with self.subTest(change=change):
                    fetch = mock.Mock()
                    with self.assertRaises(ValueError) as caught:
                        build(fetch, change)
                    self.assertEqual(str(caught.exception), message)
                    fetch.assert_not_called()
                    self.assertEqual(set(root.iterdir()), {recipe, existing})
            # Results may still be placed in the workspace, beside the prepared sources.
            with self.assertRaisesRegex(RuntimeError, 'capture stage'):
                build(mock.Mock(side_effect=RuntimeError('capture stage')), dict(output=root / 'job/results'))

    def test_an_occupied_workspace_is_neither_followed_nor_replaced(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            recipe, existing = root / 'distribution.yaml', root / 'existing'
            recipe.write_bytes(encoded(dict(configuration(), output={'signing_key': 'A' * 40})))
            existing.mkdir()
            (root / 'link').symlink_to(existing)
            (root / 'dangling').symlink_to(root / 'absent')
            before = set(root.iterdir())
            for workspace, error in ((existing, FileExistsError), (root / 'link', FileExistsError),
                                     (root / 'dangling', FileExistsError), (root / '..', ValueError)):
                fetch = mock.Mock()
                with self.subTest(workspace=workspace.name), self.assertRaises(error):
                    build_distribution(SimpleNamespace(
                        configuration=recipe, workspace=workspace, cache=None, base_checkout=None, secrets=None,
                        gnupg_home=root / 'external-keys', work_root=root / 'native', output=root / 'results'),
                        fetch=fetch, native=lambda: None)
                fetch.assert_not_called()
                self.assertEqual(set(root.iterdir()), before)
                self.assertEqual(list(existing.iterdir()), [])

    def test_a_private_workspace_is_created_with_its_parents(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / 'distribution.yaml').write_bytes(encoded(dict(configuration(), output={'signing_key': 'A' * 40})))
            job = root / 'jobs/first/job'
            fetch = mock.Mock(side_effect=RuntimeError('capture stage'))
            with self.assertRaisesRegex(RuntimeError, 'capture stage'):
                build_distribution(SimpleNamespace(
                    configuration=root / 'distribution.yaml', workspace=job, cache=None, base_checkout=None, secrets=None,
                    gnupg_home=root / 'external-keys', work_root=root / 'native', output=root / 'results'),
                    fetch=fetch, native=lambda: None)
            self.assertEqual(job.stat().st_mode & 0o7777, 0o700)
            # The stage itself creates its directory, and the failed build is retained.
            self.assertEqual(list(job.iterdir()), [])
            self.assertEqual({path.name for path in root.iterdir()}, {'distribution.yaml', 'jobs'})


class PublicOutputTest(unittest.TestCase):
    def invoke(self, *arguments):
        """Run the CLI and keep its public streams, also after an interrupt."""
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        with (mock.patch('sys.argv', ['karyo-builder', *map(str, arguments)]),
              redirect_stdout(self.stdout), redirect_stderr(self.stderr)):
            return main()

    def assert_failure(self, status, *lines):
        self.assertEqual((status, self.stdout.getvalue(), self.stderr.getvalue()),
                         (1, '', ''.join(line + '\n' for line in lines)))


class NativeHostTest(PublicOutputTest):
    BUILD = ('build', 'distribution.yaml', '--workspace', 'job', '--sdk-image', 'sdk', '--gnupg-home', 'keys',
             '--work-root', 'work', '--output', 'images')
    IMAGE = ('image', 'image.json', '--configuration', 'source', '--repository', 'signed',
             '--repository-manifest-sha256', '0' * 64, '--work-root', 'work', '--output', 'images')

    @contextmanager
    def host(self, detection, container=False):
        """Imitate a Debian 13 amd64 root host with one detection result."""
        answers = {'dpkg': (0, 'amd64\n', ''), 'dpkg-query': (0, 'base-files=13\n', ''),
                   'uname': (0, '6.12\n', ''), 'systemd-detect-virt': detection}

        def run(arguments, **options):
            answer = answers[arguments[0]]
            if isinstance(answer, OSError):
                raise answer
            result = subprocess.CompletedProcess(arguments, *answer)
            if options['check']:
                result.check_returncode()
            return result

        with (mock.patch('sys.platform', 'linux'), mock.patch('os.geteuid', return_value=0),
              mock.patch.object(Path, 'read_text', return_value='ID=debian\nVERSION_ID="13"\n'),
              mock.patch.object(Path, 'exists', return_value=container),
              mock.patch('shutil.which', return_value='/usr/bin/tool'),
              mock.patch('subprocess.run', side_effect=run)):
            yield

    def test_bare_metal_is_an_unsuitable_host_not_a_failed_command(self):
        for arguments in (self.BUILD, self.IMAGE):
            with self.subTest(stage=arguments[0]), self.host((1, 'none\n', '')):
                self.assert_failure(self.invoke(*arguments),
                                    'karyo-builder: Run the image stage in a dedicated virtual machine')

    def test_virtual_machine_is_accepted_only_outside_a_container(self):
        with self.host((0, 'kvm\n', '')):
            self.assertEqual(native_environment()['virtualization'], 'kvm')
        with (self.host((0, 'kvm\n', ''), container=True),
              self.assertRaisesRegex(ValueError, 'dedicated virtual machine')):
            native_environment()

    def test_failed_detection_is_not_reported_as_bare_metal(self):
        detail = 'Failed to check for VM: private detail'
        for detection, diagnostic in (((1, '', detail + '\n'), detail),
                                      (FileNotFoundError(2, detail), '[Errno 2] ' + detail)):
            with self.subTest(diagnostic=diagnostic), self.host(detection):
                # The low-level command still shows its own diagnostic.
                self.assert_failure(self.invoke(*self.IMAGE), 'karyo-builder: ' + diagnostic)
                self.assert_failure(self.invoke(*self.BUILD),
                                    'karyo-builder: Native host check could not complete; '
                                    'verify dpkg and systemd-detect-virt in the Debian 13 VM')


class StageFailureTest(PublicOutputTest):
    FAILED = {
        'repository': 'karyo-builder: Distribution repository stage failed; check Docker, the selected SDK image '
                      'and any retained .failed-*/build.log',
        'sign': 'karyo-builder: Distribution signing stage failed; check that the selected GnuPG context '
                'has the configured key and can sign unattended',
        'image': 'karyo-builder: Distribution image stage failed; check the selected output, work root '
                 'and any retained .failed-*/build.log'}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        private = str(self.root)
        self.command_error = subprocess.CalledProcessError(2, ['tool', private, 'A' * 40], private, private)

    def build(self, *, prefix='build-', **stages):
        """Run one build with offline doubles; None selects the real stage."""
        root = Path(tempfile.mkdtemp(prefix=prefix, dir=self.root))
        self.job = root / 'job'
        raw = encoded({'schema': 1, 'system': {'name': 'Example', 'version': '0.1.0', 'base': {
                'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
            'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [{'id': 'primary', 'title': 'Primary'}]}],
            'output': {'signing_key': 'A' * 40}})
        write(root / 'distribution.yaml', raw)
        (root / 'keys').mkdir()

        def fetch(configuration, destination, **_):
            write(destination / 'capture.json', b'{}')
            return {'configuration_sha256': sha256_bytes(raw)}

        def prepare(configuration, inputs, expected, destination, **_):
            write(destination / 'build.json', encoded({'revision': 'b' * 40}))
            write(destination / 'image.json', b'{}')
            (destination / 'source.git').mkdir()

        def complete(stage):
            write(stage.output / 'result/manifest.json', encoded({'schema': 1, 'kind': 'apt-repository',
                'status': 'success', 'signatures': 'absent', 'files': []}))

        doubles = {'native': lambda: None, 'fetch': fetch, 'prepare': prepare, 'repository': complete,
                   'sign': complete, 'image': lambda stage: None, **stages}
        with mock.patch.object(distribution_build, 'build_distribution', partial(build_distribution, **doubles)):
            return self.invoke('build', root / 'distribution.yaml', '--workspace', root / 'job', '--sdk-image', 'sdk',
                               '--gnupg-home', root / 'keys', '--gpg', sys.executable,
                               '--work-root', root / 'work', '--output', root / 'images')

    def test_completed_build_prints_only_its_summary(self):
        self.assertEqual(self.build(), 0)
        self.assertEqual(json.loads(self.stdout.getvalue()),
                         {'status': 'built', 'confidential': True, 'source_revision': 'b' * 40})
        self.assertEqual(self.stderr.getvalue(), '')

    def test_failed_commands_name_their_stage_without_private_details(self):
        for stage, module in (('repository', 'repository'), ('sign', 'repository_sign')):
            # The real stage stops at its first native command.
            with (self.subTest(stage=stage, module=module),
                  mock.patch(f'karyo_builder.{module}.command', side_effect=self.command_error)):
                self.assert_failure(self.build(**{stage: None}), self.FAILED[stage])
        private = str(self.root)
        errors = (self.command_error, RuntimeError(private), FileNotFoundError(2, private, private),
                  tarfile.ReadError(private))
        for stage, line in self.FAILED.items():
            for error in errors:
                with self.subTest(stage=stage, error=type(error).__name__):
                    self.assert_failure(self.build(**{stage: mock.Mock(side_effect=error)}), line)

    def test_stage_diagnostics_cannot_publish_values_without_delimiters(self):
        def noisy(stage):
            print(self.root)
            print('A' * 40, file=sys.stderr)
            raise ValueError('unexpected package private-tool in ' + str(self.root))

        for stage, line in self.FAILED.items():
            with self.subTest(stage=stage):
                self.assert_failure(self.build(**{stage: noisy}), line)

    def test_image_failure_keeps_its_mount_warning_without_the_path(self):
        notice = ('Image build failed; workspace and possible mounts retained below the selected work root '
                  'for native review')
        with (mock.patch('karyo_builder.image.native_environment', return_value={}),
              mock.patch('karyo_builder.image.parse_image_recipe', return_value={'packages': []}),
              mock.patch('karyo_builder.image.capture_repository') as capture):
            capture.side_effect = self.command_error
            self.assert_failure(self.build(image=None), notice, self.FAILED['image'])
            capture.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.build(image=None)
            self.assertEqual(self.stderr.getvalue(), notice + '\n')
        self.assertEqual(len(list(self.root.glob('*/work/karyo-image-*'))), 2)

    def test_validation_text_is_kept_without_private_values(self):
        for check, line in (
                (lambda _: reconcile(['private-tool=1'], [], 'amd64'),
                 'karyo-builder: Unsatisfied image package selectors'),
                (lambda _: package_plan({'packages': ['private-tool=1', 'private-tool=2']}), self.FAILED['image']),
                (lambda _: Path('private-file').relative_to('squashfs-root'), self.FAILED['image'])):
            with self.subTest(line=line):
                self.assert_failure(self.build(image=check), line)
        with mock.patch('karyo_builder.repository_sign.command', return_value=''):
            self.assert_failure(self.build(sign=None), 'karyo-builder: The requested public signing key is unavailable')

    def test_capture_failure_keeps_the_existing_input_message(self):
        self.assert_failure(self.build(fetch=mock.Mock(side_effect=OSError(str(self.root)))),
                            'karyo-builder: distribution input or output is unavailable; check the selected local files')

    def test_each_stage_gets_the_checked_result_of_the_previous_one(self):
        seen = {}

        def prepare(configuration, inputs, expected, destination, **options):
            seen.update(inputs=inputs, expected=expected, prepared=destination, options=options)
            write(destination / 'build.json', encoded({'revision': 'c' * 40}))

        def complete(name):
            def stage(arguments):
                seen[name] = arguments
                # The program has created an empty directory, and ignores hidden names in it.
                self.assertEqual(list(arguments.output.iterdir()), [])
                (arguments.output / '.failed-earlier').mkdir()
                write(arguments.output / f'{name}-1/manifest.json', name.encode())
            return stage

        image = mock.Mock()
        self.assertEqual(self.build(prepare=prepare, repository=complete('repository'), sign=complete('sign'),
                                    image=image), 0)
        self.assertEqual((seen['inputs'], seen['prepared']), (self.job / 'inputs', self.job / 'prepared'))
        self.assertEqual((seen['expected'], seen['options']), (sha256_bytes(b'{}'), {'secrets_path': None}))
        repository, sign, [image] = seen['repository'], seen['sign'], image.call_args.args
        self.assertEqual((repository.recipe, repository.output, repository.image),
                         (self.job / 'prepared/repository.json', self.job / 'unsigned', 'sdk'))
        self.assertEqual((sign.snapshot, sign.output, sign.key),
                         (self.job / 'unsigned/repository-1', self.job / 'signed', 'A' * 40))
        self.assertEqual((image.recipe, image.configuration, image.revision),
                         (self.job / 'prepared/image.json', self.job / 'prepared/source.git', 'c' * 40))
        self.assertEqual((image.repository, image.repository_manifest_sha256),
                         (self.job / 'signed/sign-1', sha256_bytes(b'sign')))
        self.assertEqual({path.name for path in self.job.iterdir()}, {'inputs', 'prepared', 'unsigned', 'signed'})
        self.assertEqual(self.job.stat().st_mode & 0o7777, 0o700)

    def test_the_workspace_can_have_a_parent_with_any_utf8_name(self):
        image = mock.Mock()
        self.assertEqual(self.build(prefix='Сборка-', image=image), 0)
        self.assertEqual(self.stderr.getvalue(), '')
        self.assertTrue(self.job.parent.name.startswith('Сборка-'))
        self.assertEqual(image.call_args.args[0].repository, self.job / 'signed/result')

    def test_the_program_receives_only_paths(self):
        commands, start = [], subprocess.Popen

        def record(command, **options):
            commands.append((command, options))
            return start(command, **options)

        with (mock.patch.object(subprocess, 'Popen', record),
              mock.patch.object(distribution_build, 'load_distribution',
                                wraps=distribution_build.load_distribution) as load):
            self.assertEqual(self.build(), 0)
        load.assert_called_once()
        self.assertEqual([command[1] for command, _ in commands], ['capture', 'build-flow'])
        command, options = commands[1]
        root = self.job.parent
        self.assertEqual(command, [native_recipe.PROGRAM, 'build-flow', self.job, root / 'images', root / 'work',
                                   root / 'keys'])
        self.assertEqual((options['env'], options['stdin']), ({}, subprocess.DEVNULL))

    def test_an_incomplete_result_stops_the_build(self):
        def symlink(output):
            write(output.parent / 'elsewhere/manifest.json', b'{}')
            (output / 'result').symlink_to(output.parent / 'elsewhere')

        def symlinked_manifest(output):
            write(output.parent / 'elsewhere.json', b'{}')
            (output / 'result').mkdir()
            (output / 'result/manifest.json').symlink_to(output.parent / 'elsewhere.json')

        incomplete = 'karyo-builder: Distribution stage did not produce one complete retained result\n'
        unavailable = f'karyo-builder: {native_recipe.UNAVAILABLE}\n'
        results = {
            'nothing': lambda output: None,
            'hidden': lambda output: write(output / '.failed-1/manifest.json', b'{}'),
            'two': lambda output: [write(output / name / 'manifest.json', b'{}') for name in ('first', 'second')],
            'no manifest': lambda output: (output / 'result').mkdir(),
            'directory manifest': lambda output: (output / 'result/manifest.json').mkdir(parents=True),
            'space in name': lambda output: write(output / 'a b/manifest.json', b'{}'),
            'name beyond ASCII': lambda output: write(output / 'Пример/manifest.json', b'{}'),
            'link': symlink, 'linked manifest': symlinked_manifest}
        for name, following in (('repository', ('sign', 'image')), ('sign', ('image',))):
            for result, create in results.items():
                with self.subTest(stage=name, result=result):
                    later = {stage: mock.Mock() for stage in following}
                    status = self.build(**{name: lambda stage: create(stage.output)}, **later)
                    self.assertEqual((status, self.stdout.getvalue()), (1, ''))
                    # The reason for refusing a link or an unusual name may be less exact.
                    accepted = (incomplete, unavailable) if 'link' in result or 'name' in result else (incomplete,)
                    self.assertIn(self.stderr.getvalue(), accepted)
                    for stage in later.values():
                        stage.assert_not_called()
                    self.assertTrue((self.job / 'prepared/build.json').is_file())

    def test_a_changed_recipe_or_invalid_plan_stops_the_build(self):
        def fetch(configuration, destination, **_):
            write(destination / 'capture.json', b'{}')
            return {'configuration_sha256': '0' * 64}

        prepare, repository = mock.Mock(), mock.Mock()
        self.assert_failure(self.build(fetch=fetch, prepare=prepare),
                            'karyo-builder: Distribution configuration changed after build preflight')
        prepare.assert_not_called()
        self.assertEqual([path.name for path in self.job.iterdir()], ['inputs'])
        for revision in ('B' * 40, 'b' * 39, 'b' * 40 + '\n', '../' + 'b' * 37, 7, None):
            def plan(configuration, inputs, expected, destination, **_):
                write(destination / 'build.json', encoded({'revision': revision}))

            with self.subTest(revision=revision):
                self.assertEqual(self.build(prepare=plan, repository=repository), 1)
                self.assertEqual(self.stdout.getvalue(), '')
                self.assertRegex(self.stderr.getvalue(), r'\Akaryo-builder: [^\n]+\n\Z')
                self.assertNotIn(str(self.root), self.stderr.getvalue())
        repository.assert_not_called()

    def test_failures_and_interrupts_retain_the_workspace_and_leave_no_process(self):
        processes, start = [], subprocess.Popen

        def record(*arguments, **options):
            processes.append(start(*arguments, **options))
            return processes[-1]

        order = ('fetch', 'prepare', 'repository', 'sign', 'image')
        retained = ((), ('inputs',), ('inputs', 'prepared', 'unsigned'),
                    *[('inputs', 'prepared', 'unsigned', 'signed')] * 2)
        with mock.patch.object(subprocess, 'Popen', record):
            for position, (name, expected) in enumerate(zip(order, retained)):
                for error in (RuntimeError('synthetic'), KeyboardInterrupt()):
                    with self.subTest(stage=name, error=type(error).__name__):
                        later = {stage: mock.Mock() for stage in order[position + 1:]}
                        stages = {name: mock.Mock(side_effect=error), **later}
                        if isinstance(error, KeyboardInterrupt):
                            with self.assertRaises(KeyboardInterrupt):
                                self.build(**stages)
                        else:
                            self.assertEqual(self.build(**stages), 1)
                        self.assertEqual({path.name for path in self.job.iterdir()}, set(expected))
                        for stage in later.values():
                            stage.assert_not_called()
                        for process in processes:
                            self.assertIsNotNone(process.returncode)


class PackageSourcesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'inputs'
        self.records = []

    def add(self, name, data):
        write(self.source / name, data)
        self.records.append({'file': name, 'sha256': sha256_bytes(data), 'bytes': len(data)})

    def prepare(self, foreign, *selected):
        """Compile the recorded inputs, optionally with additional selected packages."""
        value = validate_distribution({'schema': 1, 'system': {'name': 'Example', 'version': '0.1.0',
            'foreign_architectures': foreign,
            'base': {'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
            'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [{'id': 'primary', 'title': 'Primary'}]}]})
        write(self.source / 'configuration.json', encoded(value))
        write(self.source / 'base-image.json', encoded({'schema': 1, 'distribution': 'trixie', 'architecture': 'amd64',
            'edition': 'standard', 'version': '0.1.0', 'configuration_directory': 'live', 'archive_areas': ['main'],
            'packages': ['linux-image-amd64'], 'boot_arguments': 'boot=live',
            'mirror': 'https://deb.example.invalid/debian/', 'security_mirror': 'https://deb.example.invalid/security/'}))
        (self.source / 'source.git').mkdir()
        record = {'packages': [{'package': 'karyo-linux-composition', 'version': '0.1.0-4', 'architecture': 'all'}],
                  'selected_packages': ['karyo-linux-composition=0.1.0-4', 'linux-image-amd64', *selected],
                  'archive_inputs': self.records, 'source': {'revision': 'b' * 40}}
        prepared = self.root / 'prepared'
        # Input verification needs native Git; the frozen record is synthetic.
        with (mock.patch('os.geteuid', return_value=0),
              mock.patch.object(distribution_prepare, 'verify_inputs', return_value=(value, record))):
            prepare_distribution(self.root / 'distribution.yaml', self.source, 'a' * 64, prepared)
        return prepared

    def test_retained_capture_with_a_disabled_architecture_creates_no_destination(self):
        # Captures retained from before the fetch check can still contain this selection.
        self.add('local-packages/karyo-linux-composition_0.1.0-4_all.deb', b'synthetic runtime')
        with self.assertRaisesRegex(ValueError, 'explicitly enabled'):
            self.prepare([], 'example-tool:i386')
        self.assertEqual([path.name for path in self.root.iterdir()], ['inputs'])

    def test_snapshots_sharing_a_source_closure_prepare_one_repository(self):
        archive = b'synthetic source archive'
        control = ('Format: 3.0 (native)\nSource: example-tool\nVersion: 1.0\nChecksums-Sha256:\n '
                   + sha256_bytes(archive) + ' ' + str(len(archive)) + ' example-tool_1.0.tar.xz\n').encode()
        self.add('local-packages/karyo-linux-composition_0.1.0-4_all.deb', b'synthetic runtime')
        for snapshot, architecture in (('native', 'amd64'), ('foreign', 'i386')):
            pool = 'local-archives/' + snapshot + '/pool/main/e/example-tool/'
            self.add(pool + 'example-tool_1.0_' + architecture + '.deb', architecture.encode())
            self.add(pool + 'example-tool_1.0.dsc', control)
            self.add(pool + 'example-tool_1.0.tar.xz', archive)
        prepared = self.prepare(['i386'])
        repository, _ = capture_recipe(prepared / 'repository.json', self.root / 'captured')
        self.assertEqual(sorted(item['file'] for item in repository['inputs']), [
            'example-tool_1.0.dsc', 'example-tool_1.0.tar.xz', 'example-tool_1.0_amd64.deb',
            'example-tool_1.0_i386.deb', 'karyo-linux-composition_0.1.0-4_all.deb'])

    def test_conflicting_sources_and_repeated_binaries_are_rejected(self):
        for name, contents in (('example_1.0.tar.xz', (b'first', b'second')), ('example_1.0_all.deb', (b'same', b'same'))):
            with self.subTest(name=name):
                self.records = []
                for snapshot, data in zip(('first', 'second'), contents):
                    self.add('local-archives/' + snapshot + '/pool/' + name, data)
                with self.assertRaisesRegex(ValueError, 'distinct basenames'):
                    copy_inputs(self.source, self.root / ('packages-' + name), self.records)


class SeedExportTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'seeds'
        patcher = mock.patch('os.geteuid', return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        value = {'schema': 1, 'confidential': True, 'system': {'name': 'Example', 'version': '0.1.0',
            'base': {'repository': 'https://code.example.invalid/base.git', 'ref': 'main', 'recipe': 'image.json'}},
            'users': [{'id': 'owner', 'account': {'installer': True}, 'workspaces': [
                {'id': 'primary', 'title': 'Primary'},
                {'id': 'work', 'title': 'Work', 'vpn_chain': {
                    'outer': 'org.example.outer', 'inner': 'org.example.inner', 'exit_group': 'example'}}]}],
            'files': [{'user': 'owner', 'workspace': 'primary', 'target': '.config/example/' + name,
                       'value': {'secret': 'example.' + name}} for name in ('first', 'second')]}
        (self.root / 'distribution.yaml').write_bytes(encoded(value))
        self.values = {'example': {'first': 'synthetic-one', 'second': 'synthetic-two'},
            'vpn_chains': {'owner': {'work': {'schema': 1,
                'links': {'physical': 'a', 'carrier': 'b', 'applications': 'c', 'direct': 'd'},
                'dns': {'zone': 'example.invalid', 'upstream': [], 'records': []},
                'inner_sha256': '0' * 64, 'outer_sha256': '1' * 64, 'recovery': {}}}}}
        self.save(self.values)

    def save(self, values):
        path = self.root / 'secrets.yaml'
        path.write_bytes(encoded(values))
        path.chmod(0o600)

    def export(self):
        return export_seeds(self.root / 'distribution.yaml', self.root / 'secrets.yaml', self.output)

    def assert_clean(self):
        self.assertEqual({path.name for path in self.root.iterdir()}, {'distribution.yaml', 'secrets.yaml'})

    def assert_exported(self):
        self.assertEqual(self.export(), {'status': 'exported', 'files': 3})
        names = ['file-0', 'file-1', 'chain-owner.work.json']
        self.assertEqual(json.loads((self.output / 'binding.json').read_bytes())['files'], names)
        self.assertEqual({path.name for path in self.output.iterdir()}, {*names, 'binding.json'})
        self.assertEqual((self.output / 'file-1').read_text(), 'synthetic-two')
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for path in self.output.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual({path.name for path in self.root.iterdir()}, {'distribution.yaml', 'secrets.yaml', 'seeds'})

    def test_invalid_fields_create_nothing_and_corrected_retry_succeeds(self):
        def drop_file(values): del values['example']['second']
        def mistype_file(values): values['example']['second'] = 7
        def drop_chain_field(values): del values['vpn_chains']['owner']['work']['recovery']
        for damage in (drop_file, mistype_file, drop_chain_field):
            with self.subTest(damage=damage.__name__):
                values = copy.deepcopy(self.values)
                damage(values)
                self.save(values)
                stages = []

                def staged(configuration, secrets, stage):
                    try:
                        return export_tree(configuration, secrets, stage)
                    finally:
                        stages.append(list(stage.iterdir()))

                with (mock.patch.object(distribution_prepare, 'export_tree', staged),
                      self.assertRaises(ValueError)):
                    self.export()
                # All fields are checked before the first file is written.
                self.assertEqual(stages, [[]])
                self.assert_clean()
        self.save(self.values)
        self.assert_exported()

    def test_write_failure_removes_staged_data_and_allows_retry(self):
        def fail_last(configuration, secrets, stage):
            self.assertEqual(stage.stat().st_mode & 0o777, 0o700)
            self.assertEqual(stage.parent, self.output.parent.resolve())
            # The program must not replace this name, so it fails after the payloads.
            (stage / 'binding.json').mkdir()
            try:
                return export_tree(configuration, secrets, stage)
            finally:
                self.assertFalse(self.output.exists())
        with (mock.patch.object(distribution_prepare, 'export_tree', fail_last),
              self.assertRaises((OSError, ValueError, RuntimeError))):
            self.export()
        self.assert_clean()
        self.assert_exported()

    def test_publication_failure_leaves_nothing_and_allows_retry(self):
        with (mock.patch.object(native_publication, 'publish_tree', side_effect=OSError('synthetic rename failure')),
              self.assertRaisesRegex(OSError, 'synthetic rename failure')):
            self.export()
        self.assert_clean()
        self.assert_exported()

    def test_dangling_output_link_is_neither_followed_nor_replaced(self):
        elsewhere = self.root / 'elsewhere'
        self.output.symlink_to(elsewhere)
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertTrue(self.output.is_symlink())
        self.assertFalse(elsewhere.exists())

    def test_existing_output_is_never_replaced(self):
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(list(self.output.iterdir()), [])
        (self.output / 'keep').write_text('existing')
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual([path.name for path in self.output.iterdir()], ['keep'])

    def test_output_created_during_staging_is_preserved(self):
        def compete(configuration, secrets, stage):
            count = export_tree(configuration, secrets, stage)
            self.output.mkdir()
            return count
        with (mock.patch.object(distribution_prepare, 'export_tree', compete),
              self.assertRaises(FileExistsError)):
            self.export()
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual({path.name for path in self.root.iterdir()}, {'distribution.yaml', 'secrets.yaml', 'seeds'})

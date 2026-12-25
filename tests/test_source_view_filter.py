# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare exported views with tarfile and test how Builder runs its filter.

The comparisons need the packaged filter, like test_source_view.py. The adapter
tests replace it with a shell stand-in and need no Rust toolchain.
"""
import gzip
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from karyo_builder.cli import sha256
from karyo_builder.source_view import check_links, prepare_view
from karyo_builder.source_view_filter import PACKAGED, VARIABLE
from test_recipe import main_with_args
from test_source_view import completed_snapshot, expected_view, select, view_of
import test_source_snapshot

# The stand-in replays prepared files; its fourth argument is the report path.
REPLAY = 'cat "$0.stream" && cp "$0.report" "$4"'


def member(name, data=b'', **fields):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    for field, value in fields.items():
        setattr(info, field, value)
    return info, data


def link(target, name='link'):
    return member(name, type=tarfile.SYMTYPE, linkname=target)


def git_link(target):
    return '120000', target.encode()


def packed(*members, **options):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz', **options) as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


KEPT = member('kept', b'kept')
DROPPED = member('commercial/private.c', b'separate component\n')


def export(args, program=None):
    """Prepare a view with the packaged filter or with an explicit one."""
    with select(program):
        return prepare_view(args)


class ViewTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def snapshot(self, archive, **options):
        return completed_snapshot(Path(tempfile.mkdtemp(dir=self.root)), archive, **options)

    def assert_exact_view(self, args, folder, program=PACKAGED):
        """Compare a published view with tarfile byte for byte and return its manifest."""
        directories = json.loads(args.recipe.read_bytes())['exclude_directories']
        expected, rows, excluded = expected_view((args.snapshot / 'source.tar.gz').read_bytes(), directories)
        archive = (folder / 'source.tar.gz').read_bytes()
        # Compare the tar streams first to tell them from compression changes.
        self.assertEqual(*map(gzip.decompress, (archive, expected)))
        self.assertEqual(archive, expected)
        identity = {'file': 'source.tar.gz', 'sha256': hashlib.sha256(expected).hexdigest(), 'bytes': len(expected)}
        self.assertEqual((folder / 'SHA256SUMS').read_text(), identity['sha256'] + '  source.tar.gz\n')
        self.assertEqual({path.name for path in folder.iterdir()}, {'source.tar.gz', 'manifest.json', 'SHA256SUMS'})
        manifest = json.loads((folder / 'manifest.json').read_bytes())
        published = [manifest[name] for name in ('archive', 'excluded_members', 'retained_members')]
        # The serialized form also covers the order of fields and members.
        self.assertEqual(json.dumps(published), json.dumps([identity, excluded, rows]))
        self.assertEqual(manifest['archive_filter']['executable_sha256'], sha256(program))
        return manifest

    def assert_failed_export(self, args, error, message, operation):
        """Expect one retained failure without a manifest or checksums."""
        before = set(args.output.iterdir()) if args.output.exists() else set()
        with self.assertRaisesRegex(error, message):
            operation()
        [failed] = set(args.output.iterdir()) - before
        self.assertRegex(failed.name, r'^\.failed-source-view-')
        self.assertEqual([path.name for path in failed.iterdir()], ['source.tar.gz'])


@unittest.skipIf(os.name == 'nt', 'native filter process')
class FilterParityTest(ViewTest):
    """The packaged filter must publish exactly what tarfile would write."""

    def publish(self, args):
        folder, manifest = export(args)
        self.assertEqual(self.assert_exact_view(args, folder), manifest)
        return manifest

    def compare(self, *members):
        return self.publish(self.snapshot(packed(*members, DROPPED)))

    def produced(self, tree):
        """Let the snapshot stage archive a Git tree with its external link guest/git."""
        fixture = test_source_snapshot.SnapshotTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        def stored(value):
            if isinstance(value, dict):
                return {name: stored(item) for name, item in value.items()}
            mode, data = value if isinstance(value, tuple) else ('100644', value)
            return mode, fixture.blob(fixture.repo, data)

        revision = fixture.commit(fixture.repo, stored(tree))
        return fixture.prepare(revision, external={'guest/git': '/usr/bin/git'})[0]

    def test_snapshot_stage_archive(self):
        directory, component = 'directory' * 9, 'component' * 9
        nested = f'{directory}/{component}/source.c'
        snapshot = self.produced({
            'LICENSE': b'original license\n', 'empty': b'', 'binary': bytes(range(256)) * 300,
            'run': ('100755', b'#!/bin/sh\n'), 'документ.txt': 'текст\n'.encode(),
            directory: {component: {'source.c': b'long path\n', 'up': git_link('../../LICENSE')}},
            'nested': git_link(nested), 'ссылка': git_link('документ.txt'), 'guest': {'git': git_link('/usr/bin/git')},
            'commercial': {'private.c': b'separate component\n', 'up': git_link('../LICENSE')},
            'commercial.txt': b'keep\n'})
        manifest = self.publish(view_of(snapshot, self.root))
        self.assertEqual(manifest['excluded_members'], 2)
        self.assertEqual({row['path'] for row in manifest['retained_members']},
                         {'LICENSE', 'empty', 'binary', 'run', 'документ.txt', nested, 'nested', 'ссылка',
                          f'{directory}/{component}/up', 'guest/git', 'commercial.txt'})

    def test_every_exclusion_of_a_linked_snapshot(self):
        """Exclude each directory of one real snapshot, alone and in every pair."""
        # Git keeps both spellings of the same letter as different names.
        long, composed, decomposed = 'длинный' * 15, 'модули/\u00e9', 'модули/e\u0301'
        snapshot = self.produced({
            'LICENSE': b'original license\n',
            'docs': {'ссылка': git_link(f'../{composed}/код.c'), 'цепочка': git_link('ссылка')},
            'guest': {'git': git_link('/usr/bin/git')},
            'include': {'api.h': git_link('..//versions/./current/headers/../headers/api.h'),
                        'latest': git_link('../versions/v2'), 'long': git_link(f'../{long}/{long}/source.c')},
            'vendor': {'private': {'code.c': b'private\n'},
                       'public': {'git': git_link('../../guest/git'), 'private': git_link('../private')}},
            'versions': {'current': git_link('v1'), 'v1': {'README': b'old\n', 'headers': {'api.h': b'old\n'}},
                         'v2': {'headers': {'api.h': b'new\n'}}},
            long: {'up': git_link('../docs/цепочка'), long: {'source.c': b'long path\n'}},
            'модули': {'\u00e9': {'код.c': b'composed\n'}, 'e\u0301': {'код.c': b'decomposed\n'}}})
        # The first link that an exclusion breaks, or None for a published view.
        # Parents precede their children.
        broken = {
            ('docs',): f'{long}/up', ('guest',): 'vendor/public/git', ('include',): None,
            ('vendor',): None, ('vendor/private',): 'vendor/public/private', ('vendor/public',): None,
            ('versions',): 'include/api.h', ('versions/v1',): 'include/api.h', ('versions/v1/headers',): 'include/api.h',
            ('versions/v2',): 'include/latest', ('versions/v2/headers',): 'include/latest',
            (long,): 'include/long', (f'{long}/{long}',): 'include/long',
            ('модули',): 'docs/ссылка', (composed,): 'docs/ссылка', (decomposed,): None,
            # Links may leave with their targets, which can expose another link.
            ('guest', 'vendor/public'): None, ('vendor/private', 'vendor/public'): None,
            ('include', 'versions/v1'): 'versions/current', ('include', 'versions/v1/headers'): None,
            ('docs', 'guest', 'include', 'vendor', 'versions', long, 'модули'): None}
        directories = [names[0] for names in broken if len(names) == 1]
        archive, refusals = (snapshot / 'source.tar.gz').read_bytes(), {}
        for names in dict.fromkeys([*broken, *itertools.combinations(directories, 2)]):
            if any(child.startswith(parent + '/') for parent, child in itertools.combinations(names, 2)):
                continue  # Policies cannot contain overlapping directories.
            with self.subTest(exclude=names):
                args = view_of(snapshot, self.root, names)
                # The independent verification must refuse the same links as the filter.
                try:
                    check_links(expected_view(archive, names)[1], {'guest/git': '/usr/bin/git'}, names)
                except ValueError as error:
                    refusals[names] = str(error)
                    self.assert_failed_export(args, ValueError, f'^{re.escape(str(error))}$', lambda: export(args))
                else:
                    refusals[names] = None
                    self.publish(args)
        self.assertEqual({names: refusals[names] for names in broken},
                         {names: first and f'A retained symlink targets an excluded directory: {first}'
                          for names, first in broken.items()})

    def test_names_and_targets_around_the_header_limits(self):
        for character in ('a', 'ж', '🙂'):
            for length in (1, 99, 100, 101, 255, 4000):
                with self.subTest(character=character, length=length):
                    name, rest = character * length, character * (length - 1)
                    self.compare(member(name, b'data'), member('d' + rest, type=tarfile.DIRTYPE), link(name, 'l' + rest))

    def test_metadata_around_the_header_limits(self):
        identifier, large = 8 ** 7, 8 ** 11
        manifest = self.compare(
            member('ordinary', b'1', mode=0o6755, uid=1000, gid=100, uname='builder', gname='users', mtime=1700000000),
            member('largest', b'2', uid=identifier - 1, gid=identifier - 1, uname='u' * 32, gname='g' * 32, mtime=large - 1),
            member('larger', b'3', uid=identifier, gid=2 ** 31, uname='u' * 33, gname='группа', mtime=large),
            # Redundant records keep their own order and replace the header.
            member('header', b'4', pax_headers={'mtime': '1700000000', 'size': '1', 'gid': '7', 'path': 'record'}),
            member('./src/main.c', b'5'), member('./commercial/main.c', b'6'), member('commercial', type=tarfile.DIRTYPE),
            member('src', type=tarfile.DIRTYPE, mode=0o755), link('', 'empty'))
        self.assertEqual(manifest['excluded_members'], 3)
        self.assertEqual([row['path'] for row in manifest['retained_members']],
                         ['ordinary', 'largest', 'larger', 'record', 'src/main.c', 'src', 'empty'])

    def test_data_around_block_record_and_buffer_limits(self):
        noise = random.Random(0)
        sizes = (0, 1, 511, 512, 513, 8191, 8192, 8193, 10239, 10240, 10241, 65535, 65536, 65537, 400000)
        self.compare(*(member(f'data/{size}', noise.randbytes(size)) for size in sizes))
        self.compare()  # Nothing but the end marker remains.

    def test_repeated_exports_are_identical(self):
        args = self.snapshot(packed(KEPT, DROPPED))
        first, second = (export(args)[0] for _ in range(2))
        for name in ('source.tar.gz', 'manifest.json', 'SHA256SUMS'):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())

    def test_refusals_have_the_same_explanation(self):
        # The last link of each chain has an absent target. Only 40 may be followed.
        chain = [link(f'link{number + 1}', f'link{number}') for number in range(41)]
        self.compare(*chain[:40])
        # Both spellings name one path, and its last target counts.
        self.compare(link('commercial/private.c'), link('kept', './link'))
        relative, kind = 'Snapshot contains a non-relative member', 'Unsupported source snapshot member type'
        escape, excluded = (f'A retained symlink {problem}: link' for problem in
                            ('escapes the snapshot', 'targets an excluded directory'))
        for message, members in (
                (relative, [member('/kept')]), (relative, [member('../kept')]), (relative, [member('a/../kept')]),
                (kind, [member('hard', type=tarfile.LNKTYPE, linkname='kept')]),
                (kind, [member('pipe', type=tarfile.FIFOTYPE)]), (kind, [member('device', type=tarfile.CHRTYPE)]),
                (escape, [link('/etc/passwd')]), (escape, [link('../outside')]),
                (excluded, [link('./commercial/absent')]),
                (excluded, [link('kept', './link'), link('commercial/private.c')]),
                ('Retained symlink cycle/depth exceeded: link', [link('link')]),
                ('Retained symlink cycle/depth exceeded: link0', chain)):
            archive = packed(KEPT, DROPPED, *members)
            args = self.snapshot(archive)
            with self.subTest(message=message, member=members[0][0].name):
                self.assert_failed_export(args, ValueError, f'^{message}$', lambda: export(args))
                if members[0][0].issym():
                    with self.assertRaisesRegex(ValueError, f'^{message}$'):
                        check_links(expected_view(archive)[1], {}, ['commercial'])

    def test_archives_beyond_the_supported_format_are_refused(self):
        archive = packed(KEPT, DROPPED)
        tar = gzip.decompress(archive)
        end = 4 * tarfile.BLOCKSIZE
        for message, data in (
                ('POSIX ustar or PAX', packed(KEPT, DROPPED, format=tarfile.GNU_FORMAT)),
                ('member type', packed(KEPT, DROPPED, pax_headers={'comment': 'global'})),
                ('PAX record .*: comment', packed(member('kept', pax_headers={'comment': 'one'}), DROPPED)),
                ('PAX record .*: hdrcharset', packed(member('caf\udce9'), DROPPED)),
                ('Unsupported PAX mtime', packed(member('kept', mtime=0.5), DROPPED)),
                ('not canonical: a//b', packed(member('a//b'), DROPPED)),
                ('not canonical: [.]', packed(member('.', type=tarfile.DIRTYPE), DROPPED)),
                ('damaged', tar),
                ('damaged', archive[:-8] + bytes([archive[-8] ^ 1]) + archive[-7:]),
                ('truncated|damaged', archive[:len(archive) // 2]),
                ('truncated', archive[:-4]),
                ('after its gzip stream', archive + b'\0'),
                ('after its gzip stream', archive + archive),
                # tarfile ends the archive at this header and omits the rest.
                ('wrong checksum', gzip.compress(tar[:end // 2] + b'X' + tar[end // 2 + 1:])),
                ('truncated', gzip.compress(tar[:end])),
                ('after its end marker', gzip.compress(tar + tar))):
            with self.subTest(message=message):
                args = self.snapshot(data)
                self.assert_failed_export(args, ValueError, message, lambda: export(args))

    def test_command_line_is_unchanged(self):
        for item, status, name in ((KEPT, 0, r'^karyo-source-view-'), (member('/kept'), 1, r'^\.failed-source-view-')):
            args = self.snapshot(packed(item, DROPPED))
            with self.subTest(status=status), select():
                self.assertEqual(status, main_with_args(['source-view', str(args.recipe), '--snapshot',
                                                         str(args.snapshot), '--output', str(args.output)]))
            [result] = args.output.iterdir()
            self.assertRegex(result.name, name)


@unittest.skipIf(os.name == 'nt', 'native filter process')
class FilterAdapterTest(ViewTest):
    """A stand-in replays the expected result, truthfully or not."""

    def setUp(self):
        super().setUp()
        archive = packed(KEPT, link('kept'), DROPPED)
        self.args = self.snapshot(archive)
        view, rows, excluded = expected_view(archive)
        # A search of PATH would find the stand-in under the name of the packaged filter.
        self.program = self.root / PACKAGED.name
        self.stream = self.program.with_suffix('.stream')
        self.stream.write_bytes(gzip.decompress(view))
        self.report = {
            'schema': 1, 'version': 'stand-in', 'input': self.identity(self.args.snapshot / 'source.tar.gz'),
            'output': self.identity(self.stream), 'matched_directories': ['commercial'],
            'excluded_members': excluded, 'retained_members': rows}
        # Requests, reports and diagnostics must not outlive any export.
        self.private = self.root / 'private'
        self.private.mkdir()
        temporary = patch('tempfile.tempdir', str(self.private))
        temporary.start()
        self.addCleanup(temporary.stop)

    def tearDown(self):
        self.assertEqual(list(self.private.iterdir()), [])

    @staticmethod
    def identity(path):
        return {'bytes': path.stat().st_size, 'sha256': sha256(path)}

    def replay(self, script=REPLAY, **changes):
        self.program.with_suffix('.report').write_text(json.dumps(self.report | changes))
        self.program.write_text(f'#!/bin/sh\n{script}\n')
        self.program.chmod(0o755)
        return export(self.args, self.program)

    def assert_refused(self, error, message, script=REPLAY, **changes):
        self.assert_failed_export(self.args, error, message, lambda: self.replay(script, **changes))

    def test_an_explicit_filter_is_recorded(self):
        folder, manifest = self.replay()
        self.assertEqual(self.assert_exact_view(self.args, folder, self.program), manifest)
        self.assertEqual(manifest['archive_filter']['version'], 'stand-in')

    def test_the_command_uses_the_selected_filter(self):
        """A new process also shows that the installed package has the adapter."""
        _, manifest = self.replay()
        command = [sys.executable, '-m', 'karyo_builder', 'source-view', str(self.args.recipe),
                   '--snapshot', str(self.args.snapshot), '--output', str(self.args.output)]
        before = set(self.args.output.iterdir())
        with select(self.program):
            subprocess.run(command, capture_output=True, check=True)
        [view] = set(self.args.output.iterdir()) - before
        self.assertEqual(json.loads((view / 'manifest.json').read_bytes()), manifest)
        with select(self.root / 'absent'):
            refused = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(VARIABLE, refused.stderr)
        self.assertEqual(set(self.args.output.iterdir()), before | {view})

    def test_a_view_appears_only_when_it_is_complete(self):
        folder, _ = self.replay(f'ls -A "{self.args.output}" > "$0.listing"; {REPLAY}')
        [partial] = self.program.with_suffix('.listing').read_text().splitlines()
        self.assertRegex(partial, r'^\.partial-source-view-')
        self.assertEqual([path.name for path in self.args.output.iterdir()], [folder.name])
        self.assertEqual({path.name for path in folder.iterdir()}, {'source.tar.gz', 'manifest.json', 'SHA256SUMS'})

    def test_unusable_selection_never_falls_back(self):
        """A working filter on PATH must not hide a wrong path or an incomplete installation."""
        view, _ = self.replay()
        absent = self.root / 'absent'
        with patch.dict(os.environ, PATH=str(self.root)):
            for value in ('', self.program.name, self.root, absent, self.stream):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, VARIABLE):
                    export(self.args, value)
            for packaged in (self.root, absent, self.stream):
                with self.subTest(packaged=packaged), \
                        patch('karyo_builder.source_view_filter.PACKAGED', packaged), \
                        self.assertRaisesRegex(RuntimeError, re.escape(f'{packaged} is missing')):
                    export(self.args)
        self.assertEqual([path.name for path in self.args.output.iterdir()], [view.name])

    def test_unsuccessful_processes_are_not_published(self):
        for error, message, script in (
                (ValueError, '^the reason$', 'echo the reason >&2; exit 65'),
                (RuntimeError, 'status 65: no explanation', 'exit 65'),
                (RuntimeError, 'status 74: the reason', REPLAY + '; echo the reason >&2; exit 74'),
                (RuntimeError, 'status -9', REPLAY + '; kill -9 $$'),
                (RuntimeError, 'readable report', 'cat "$0.stream"'),
                (RuntimeError, 'readable report', 'cat "$0.stream"; echo { > "$4"'),
                (RuntimeError, 'readable report', 'cat "$0.stream"; mkdir "$4"'),
                (RuntimeError, 'unexpected report', 'cat "$0.stream"; echo null > "$4"'),
                (RuntimeError, 'unexpected report', 'cat "$0.stream"; echo {} > "$4"'),
                (RuntimeError, 'does not match', 'head -c 512 "$0.stream"; cp "$0.report" "$4"'),
                (RuntimeError, 'changed during', REPLAY + '; echo >> "$0"')):
            with self.subTest(script=script):
                self.assert_refused(error, message, script)

    def test_a_program_that_cannot_start_is_not_replaced(self):
        self.program.write_bytes(b'\x7fELF')
        self.program.chmod(0o755)
        self.assert_failed_export(self.args, OSError, 'Exec format error', lambda: export(self.args, self.program))

    def test_malformed_reports_are_not_published(self):
        archive = self.report['input']
        kept, linked = self.report['retained_members']
        for changes in (
                {'addition': 1}, {'schema': True}, {'excluded_members': 1.0}, {'output': None},
                {'input': dict(archive, addition=1)}, {'input': dict(archive, bytes=float(archive['bytes']))},
                {'retained_members': {}}, {'retained_members': ['kept']},
                {'retained_members': [dict(kept, kind=['file']), linked]},
                {'retained_members': [dict(kept, mode='0644'), linked]},
                {'retained_members': [dict(kept, bytes=float(kept['bytes'])), linked]},
                {'retained_members': [dict(kept, target='kept'), linked]}):
            with self.subTest(changes=changes):
                self.assert_refused(RuntimeError, 'unexpected report', **changes)

    def test_untrue_reports_are_not_published(self):
        kept, linked = self.report['retained_members']
        other = {'bytes': 1, 'sha256': '0' * 64}
        for message, changes in (
                ('source view filter schema 1', {'schema': 2}),
                ('did not read', {'input': other}),
                ('does not match', {'output': other}),
                ('impossible exclusions', {'matched_directories': ['commercial_extra']}),
                ('impossible exclusions', {'matched_directories': [['commercial']]}),
                ('impossible exclusions', {'matched_directories': ['commercial'] * 2, 'excluded_members': 2}),
                ('impossible exclusions', {'excluded_members': 0}),
                ('does not confirm', {'retained_members': []}),
                ('does not confirm', {'retained_members': [linked, kept]}),
                ('does not confirm', {'retained_members': [dict(kept, sha256='0' * 64), linked]}),
                ('does not confirm', {'retained_members': [dict(kept, bytes=-1), linked]}),
                ('does not confirm', {'retained_members': [kept, linked, dict(kept, path='commercial/kept')]})):
            with self.subTest(changes=changes):
                self.assert_refused(RuntimeError, message, **changes)
        self.assert_refused(ValueError, 'did not match the selected snapshot', matched_directories=[])

    def test_nothing_can_hide_in_the_archive(self):
        view, source = self.stream.read_bytes(), gzip.decompress((self.args.snapshot / 'source.tar.gz').read_bytes())
        for place, data in (('member', source), ('after the end marker', view + source),
                            ('padding', view[:1000] + b'X' + view[1001:])):
            with self.subTest(place=place):
                self.stream.write_bytes(data)
                self.assert_refused(RuntimeError, 'does not confirm', output=self.identity(self.stream))

    def test_a_truthful_report_does_not_excuse_a_forbidden_view(self):
        """The verification applies the policy itself instead of trusting the filter."""
        for error, message, members in (
                (RuntimeError, 'does not confirm', [KEPT, DROPPED]),
                (RuntimeError, 'does not confirm', [member('../kept')]),
                (ValueError, 'targets an excluded directory: link', [KEPT, link('commercial/private.c')]),
                (ValueError, 'escapes the snapshot: link', [link('../outside')])):
            view, rows, _ = expected_view(packed(*members), directories=())
            self.stream.write_bytes(gzip.decompress(view))
            with self.subTest(member=members[-1][0].name, message=message):
                self.assert_refused(error, message, output=self.identity(self.stream), retained_members=rows)

    def test_an_interrupted_export_stops_the_filter(self):
        for error in (OSError('No space left'), KeyboardInterrupt('Stopped')):
            with self.subTest(error=error):
                with patch.object(gzip.GzipFile, 'write', side_effect=error):
                    self.assert_refused(type(error), str(error), 'echo $$ > "$0.pid"; exec cat /dev/zero')
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(self.program.with_suffix('.pid').read_text()), 0)

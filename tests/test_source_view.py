# SPDX-License-Identifier: GPL-3.0-or-later
"""Test the source-view contract with the filter that Builder installs.

Run these tests with an installed Builder, or build the filter in place first:
python3 setup.py build_ext --inplace
"""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from karyo_builder.source_view import prepare_view
from karyo_builder.source_view_filter import VARIABLE


def select(program=None):
    """Use the packaged filter or an explicit one, whatever the test run itself exports."""
    environment={name:value for name,value in os.environ.items() if name!=VARIABLE}
    if program is not None:
        environment[VARIABLE]=str(program)
    return patch.dict(os.environ,environment,clear=True)


def completed_snapshot(root, archive, external=None, exclude='commercial'):
    """Describe archive bytes like the snapshot stage and select a view of them."""
    source=root/'snapshot';source.mkdir();(source/'source.tar.gz').write_bytes(archive)
    data={'schema':1,'kind':'source-snapshot','build_ready':True,'source':{'url':'https://github.com/example/project.git','revision':'a'*40},
          'external_symlinks':external or {},'source_date_epoch':0,'archive':{'file':'source.tar.gz','sha256':hashlib.sha256(archive).hexdigest(),'bytes':len(archive)}}
    (source/'manifest.json').write_text(json.dumps(data))
    return view_of(source,root,[exclude])


def view_of(snapshot, root, exclude=('commercial',)):
    recipe=root/'view.json';recipe.write_text(json.dumps({'schema':1,'snapshot_manifest_sha256':hashlib.sha256((snapshot/'manifest.json').read_bytes()).hexdigest(),
                                                        'exclude_directories':list(exclude),'reason':'Select the open-source component'}))
    return SimpleNamespace(recipe=recipe,snapshot=snapshot,output=root/'views')


def expected_view(archive, directories=('commercial',)):
    """Archive the retained members with tarfile, as the snapshot stage would.

    Returns the compressed view, its manifest rows and the number of excluded
    members, without using the filter or the code that verifies it.
    """
    packed, rows, excluded = io.BytesIO(), [], 0
    with (tarfile.open(fileobj=io.BytesIO(archive)) as snapshot,
          gzip.GzipFile(filename='', fileobj=packed, mode='wb', mtime=0) as zipped,
          tarfile.open(fileobj=zipped, mode='w|', format=tarfile.PAX_FORMAT) as view):
        for member in snapshot:
            path = member.name.removeprefix('./')
            if any(f'{path}/'.startswith(f'{name}/') for name in directories):
                excluded += 1
                continue
            data = snapshot.extractfile(member).read() if member.isfile() else b''
            view.addfile(member, io.BytesIO(data))
            row = {'path': path, 'mode': member.mode}
            if member.isfile():
                row |= {'kind': 'file', 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
            else:
                row |= {'kind': 'symlink', 'target': member.linkname} if member.issym() else {'kind': 'directory'}
            rows.append(row)
    return packed.getvalue(), rows, excluded


@unittest.skipIf(os.name == 'nt', 'native filter process')
class SourceViewTest(unittest.TestCase):
    def setUp(self):
        selection=select();selection.start();self.addCleanup(selection.stop)

    def inputs(self, root, *, links=(), external=None, files=(), exclude='commercial'):
        stream=io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w:gz') as tar:
            for name, target in links:
                info=tarfile.TarInfo(name);info.type=tarfile.SYMTYPE;info.linkname=target;tar.addfile(info)
            for name, data in [('LICENSE', b'original license\n'), ('src/main.c', b'unchanged code\n'),
                               ('commercial/private.c', b'separate component\n'), ('commercial_extra/keep.c', b'keep\n'), *files]:
                info=tarfile.TarInfo(name);info.size=len(data);info.mode=0o755 if name=='src/main.c' else 0o644;tar.addfile(info,io.BytesIO(data))
        args=completed_snapshot(root,stream.getvalue(),external,exclude)
        return args,args.snapshot/'source.tar.gz'

    def test_explicit_view_preserves_retained_bytes_modes_and_original(self):
        with tempfile.TemporaryDirectory() as folder:
            args,archive=self.inputs(Path(folder));original=archive.read_bytes()
            output,m=prepare_view(args)
            self.assertEqual(json.loads((output/'manifest.json').read_text()),m)
            self.assertEqual(archive.read_bytes(),original)
            with tarfile.open(output/'source.tar.gz') as tar:
                self.assertNotIn('commercial/private.c',tar.getnames())
                self.assertIn('commercial_extra/keep.c',tar.getnames())
                self.assertEqual(tar.extractfile('src/main.c').read(),b'unchanged code\n')
                self.assertEqual(tar.getmember('src/main.c').mode,0o755)
            self.assertEqual(m['excluded_members'],1)
            self.assertEqual(m['validation']['build_execution'],'not-run')
            self.assertEqual(m['validation']['license_verdict'],'not-evaluated')

    def test_changed_source_is_not_published(self):
        with tempfile.TemporaryDirectory() as folder:
            args,archive=self.inputs(Path(folder));archive.write_bytes(archive.read_bytes()+b'changed')
            with self.assertRaisesRegex(ValueError,'unavailable or changed'):
                prepare_view(args)
            self.assertFalse(args.output.exists())

    def test_misspelled_exclusion_is_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            args,archive=self.inputs(Path(folder));v=json.loads(args.recipe.read_text());v['exclude_directories']=['absent'];args.recipe.write_text(json.dumps(v))
            with self.assertRaisesRegex(ValueError,'did not match'):
                prepare_view(args)
            self.assertFalse(list(args.output.glob('karyo-source-view-*')))

    def assert_rejected(self, message, **kwargs):
        with tempfile.TemporaryDirectory() as folder:
            args,archive=self.inputs(Path(folder),**kwargs)
            with self.assertRaisesRegex(ValueError,message):
                prepare_view(args)
            self.assertFalse(list(args.output.glob('karyo-source-view-*')))

    def assert_retained(self, links, **kwargs):
        with tempfile.TemporaryDirectory() as folder:
            args,archive=self.inputs(Path(folder),links=links,**kwargs)
            output,m=prepare_view(args)
            with tarfile.open(output/'source.tar.gz') as tar:
                self.assertEqual([(i.name,i.linkname) for i in tar if i.issym()],list(links))

    def test_retained_link_cannot_reference_removed_component(self):
        self.assert_rejected('symlink targets an excluded',links=[('selected','commercial/private.c')])

    def test_intermediate_links_are_resolved_before_publication(self):
        files=[('versions/v1/headers/api.h',b'old\n'),('versions/v2/headers/api.h',b'new\n')]
        links=[('headers','versions/current/headers'),('versions/current','v1')]
        self.assert_rejected('symlink targets an excluded directory: headers',
                             files=files+[('versions/v1/keep',b'keep')],exclude='versions/v1/headers',links=links)
        self.assert_retained(links, files=files, exclude='versions/v2')
        for current in ('v1','./v2/../v1'):
            self.assert_rejected('symlink targets an excluded directory: headers',files=files,exclude='versions/v1',
                                 links=[('headers','versions/current/headers'),('versions/current',current)])
        self.assert_retained([('headers','versions/current/headers'),('versions/current','v2')],files=files,exclude='versions/v1')

    def test_removing_last_member_of_implicit_directory_breaks_its_link(self):
        links=[('current','version')]
        files=[('version/headers/api.h',b'header')]
        self.assert_rejected('symlink targets an excluded',files=files,exclude='version/headers',links=links)
        self.assert_retained(links, files=files+[('version/keep',b'keep')],exclude='version/headers')

    def test_only_declared_external_links_may_leave_the_archive(self):
        self.assert_retained([('alias','tool'),('sdk','../../sdk'),('tool','/usr/bin/tool')],
                             external={'tool':'/usr/bin/tool','sdk':'../../sdk'})
        for target in ('/usr/bin/tool','../../sdk'):
            self.assert_rejected('escapes the snapshot',links=[('tool',target)])
            self.assert_rejected('escapes the snapshot',links=[('tool',target)],external={'tool':'/other'})
        self.assert_rejected('traverses an external',links=[('alias','tool/bin'),('tool','/usr')],external={'tool':'/usr'})
        self.assert_rejected('symlink targets an excluded',links=[('tool','commercial/private.c')],external={'tool':'commercial/private.c'})

    def test_retained_link_cycle_is_not_published(self):
        self.assert_rejected('cycle/depth',links=[('a','b'),('b','a')])

# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest

from karyo_builder.source_view import prepare_view


class SourceViewTest(unittest.TestCase):
    def inputs(self, root, *, link=False):
        source=root/'snapshot';source.mkdir();archive=source/'source.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            for name, data in [('LICENSE', b'original license\n'), ('src/main.c', b'unchanged code\n'),
                               ('commercial/private.c', b'separate component\n'), ('commercial_extra/keep.c', b'keep\n')]:
                info=tarfile.TarInfo(name);info.size=len(data);info.mode=0o755 if name=='src/main.c' else 0o644;tar.addfile(info,io.BytesIO(data))
            if link:
                info=tarfile.TarInfo('selected');info.type=tarfile.SYMTYPE;info.linkname='commercial/private.c';tar.addfile(info)
        data={'schema':1,'kind':'source-snapshot','build_ready':True,'source':{'url':'https://github.com/example/project.git','revision':'a'*40},
              'source_date_epoch':0,'archive':{'file':'source.tar.gz','sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),'bytes':archive.stat().st_size}}
        m=source/'manifest.json';m.write_text(json.dumps(data))
        recipe=root/'view.json';recipe.write_text(json.dumps({'schema':1,'snapshot_manifest_sha256':hashlib.sha256(m.read_bytes()).hexdigest(),
                                                            'exclude_directories':['commercial'],'reason':'Select the open-source component'}))
        return SimpleNamespace(recipe=recipe,snapshot=source,output=root/'views'),archive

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

    def test_retained_link_cannot_reference_removed_component(self):
        with tempfile.TemporaryDirectory() as folder:
            args,archive=self.inputs(Path(folder),link=True)
            with self.assertRaisesRegex(ValueError,'symlink targets an excluded'):
                prepare_view(args)

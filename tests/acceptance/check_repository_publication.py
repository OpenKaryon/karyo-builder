#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Production repository/signing/publication with ordinary local HTTP APT."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

from karyo_builder.cli import mount


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',required=True,help='Native Debian repository SDK')
    parser.add_argument('--consumer-image',required=True,help='Native Debian/Ubuntu image with Python, APT, dpkg, gpg and gpgv')
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    repo=Path(__file__).resolve().parents[2]
    root=Path(args.output).resolve();root.mkdir(parents=True,exist_ok=False)
    inputs=root/'inputs';inputs.mkdir();snapshots=root/'snapshots';snapshots.mkdir()
    consumer=root/'consumer';consumer.mkdir()
    def image_id(name):
        value=json.loads(subprocess.check_output(['docker','image','inspect',name]))[0]
        assert value['Os']=='linux' and value['Architecture']=='amd64'
        return value['Id']
    producer=image_id(args.image);runtime=image_id(args.consumer_image)
    def execute(argv,log,**kw):
        result=subprocess.run(argv,capture_output=True,timeout=240,**kw)
        (root/log).write_bytes(result.stdout+result.stderr)
        if result.returncode:raise RuntimeError('Inspect retained '+str(root/log)+'; no automatic restart')
    spec=importlib.util.spec_from_file_location('repository_fixture',Path(__file__).with_name('check-repository.py'))
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    execute(['docker','run','--rm','-i','--network=none','--memory=512m','--cpus=1',
             '--mount',mount(inputs,'/output',False),'--entrypoint','python3',producer,'-'],
            'prepare.log',input=fixture.PREPARE.encode())
    sources=sorted(path for path in inputs.iterdir() if path.suffix!='.deb')
    environment=dict(os.environ,PYTHONPATH=str(repo/'src'))
    labels={}
    for label,version in (('first','1.0-1'),('second','1.1-1')):
        recipe={'schema':1,'codename':'trixie','component':'main','architecture':'amd64',
                'origin':'Karyo QA','label':'Karyo QA','validity':{'kind':'rolling','days':7}}
        paths=[inputs/('karyo-repository-fixture_'+version+'_all.deb'),*sources]
        recipe['inputs']=[{'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in paths]
        path=root/(label+'.json');path.write_text(json.dumps(recipe)+'\n')
        before=set(snapshots.iterdir())
        execute([sys.executable,'-m','karyo_builder','repository',str(path),'--image',producer,
                 '--output',str(snapshots)],label+'-repository.log',env=environment)
        new=set(snapshots.iterdir())-before;assert len(new)==1;labels[label]=new.pop().name
    (consumer/'inputs.json').write_text(json.dumps(labels)+'\n')
    execute(['docker','run','--rm','-i','--network=none','--cpus=1','--memory=768m','--pids-limit=128',
             '--security-opt=no-new-privileges','--tmpfs','/tmp:rw,nosuid,nodev,size=128m',
             '--mount',mount(repo/'src','/builder'),'--mount',mount(snapshots,'/snapshots'),
             '--mount',mount(consumer,'/output',False),'--env','PYTHONPATH=/builder',
             '--env','DEBIAN_FRONTEND=noninteractive','--entrypoint','python3',runtime,'-'],
            'native.log',input=Path(__file__).with_name('publication_consumer.py').read_bytes())
    value=json.loads((consumer/'result.json').read_text());assert value['status']=='passed'
    print('PASS native signed HTTP APT publication, cached-index continuity and upgrade/purge. Evidence: '+str(root))
    return 0


if __name__=='__main__':raise SystemExit(main())

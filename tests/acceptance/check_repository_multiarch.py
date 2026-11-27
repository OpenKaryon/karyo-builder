# SPDX-License-Identifier: GPL-3.0-or-later
"""Ordinary signed amd64/i386 APT coinstallation in a disposable native SDK."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

PREPARE = r'''
from pathlib import Path
import subprocess
out=Path('/output')
for version in ('1.0-1','1.1-1'):
 for arch,triple in [('amd64','x86_64-linux-gnu'),('i386','i386-linux-gnu')]:
  root=Path('/tmp')/('fixture-'+version+'-'+arch)
  (root/'DEBIAN').mkdir(parents=True)
  (root/'DEBIAN/control').write_text('Package: karyo-multiarch-fixture\nVersion: '+version+'\nArchitecture: '+arch+'\nMulti-Arch: same\nSection: misc\nPriority: optional\nMaintainer: Karyo QA <qa@karyo.invalid>\nDescription: Disposable multiarch package\n')
  share=root/'usr/share/karyo-multiarch-fixture';share.mkdir(parents=True)
  (share/'shared').write_text('Shared original bytes '+version+'\n')
  lib=root/'usr/lib'/triple/'karyo-multiarch-fixture';lib.mkdir(parents=True)
  (lib/'identity').write_text(arch+' '+version+'\n')
  subprocess.run(['dpkg-deb','--root-owner-group','--build',str(root),str(out/('karyo-multiarch-fixture_'+version+'_'+arch+'.deb'))],check=True)
'''

CONSUME = r'''
from pathlib import Path
from email.parser import Parser
import hashlib,json,shutil,subprocess
root=Path('/output');spec=json.loads((root/'snapshots.json').read_text())
def run(argv):
 p=subprocess.run(argv,capture_output=True,text=True);print(p.stdout+p.stderr,flush=True);p.check_returncode();return p.stdout
assert run(['dpkg','--print-architecture']).strip()=='amd64'
assert not run(['dpkg','--print-foreign-architectures']).strip()
run(['dpkg','--add-architecture','i386'])
home=Path('/tmp/signing');home.mkdir(mode=0o700)
run(['gpg','--homedir',str(home),'--batch','--pinentry-mode','loopback','--passphrase','','--quick-generate-key','Karyo disposable multiarch QA <qa@karyo.invalid>','ed25519','sign','1d'])
keys=run(['gpg','--homedir',str(home),'--batch','--with-colons','--fingerprint','--list-keys'])
fingerprint=next(line.split(':')[9] for line in keys.splitlines() if line.startswith('fpr:'))
signed=[]
for label in ('first','second'):
 dest=root/('signed-'+label)
 run(['python3','-m','karyo_builder','repository-sign','/snapshots/'+spec[label],'--output',str(dest),'--gnupg-home',str(home),'--key',fingerprint])
 path=next(dest.glob('karyo-signed-repository-*'));signed.append(path)
 release=Parser().parsestr((path/'repository/dists/trixie/Release').read_text())
 assert set(release['Architectures'].split())=={'amd64','i386'}
 for arch in ('amd64','i386'):
  index=path/('repository/dists/trixie/main/binary-'+arch+'/Packages')
  record=Parser().parsestr(index.read_text());assert record['Architecture']==arch
  assert record['Multi-Arch']=='same'
key=Path('/usr/share/keyrings/karyo-multiarch-qa.gpg');shutil.copyfile(signed[0]/'repository/archive-keyring.gpg',key);key.chmod(0o644)
for p in Path('/etc/apt/sources.list.d').iterdir():
 if p.is_file():p.unlink()
p=Path('/etc/apt/sources.list')
if p.exists():p.unlink()
source=Path('/etc/apt/sources.list.d/karyo-multiarch.sources')
def select(path):
 source.write_text('Types: deb\nURIs: file:'+str(path/'repository')+'\nSuites: trixie\nComponents: main\nSigned-By: '+str(key)+'\n')
 run(['apt-get','update'])
select(signed[0])
run(['apt-get','-y','--no-install-recommends','install','karyo-multiarch-fixture:amd64=1.0-1','karyo-multiarch-fixture:i386=1.0-1'])
shared=Path('/usr/share/karyo-multiarch-fixture/shared')
assert shared.read_text()=='Shared original bytes 1.0-1\n'
data=Path('/var/lib/karyo-multiarch-qa/user-data');data.parent.mkdir();data.write_text('Owned data outside package\n')
node=data.stat();identity=(node.st_dev,node.st_ino,hashlib.sha256(data.read_bytes()).hexdigest())
select(signed[1])
run(['apt-get','-y','--no-install-recommends','install','karyo-multiarch-fixture:amd64=1.1-1','karyo-multiarch-fixture:i386=1.1-1'])
assert shared.read_text()=='Shared original bytes 1.1-1\n'
for arch,triple in [('amd64','x86_64-linux-gnu'),('i386','i386-linux-gnu')]:
 assert Path('/usr/lib',triple,'karyo-multiarch-fixture/identity').read_text()==arch+' 1.1-1\n'
 assert run(['dpkg-query','-W','-f=${Version} ${Architecture} ${db:Status-Status}','karyo-multiarch-fixture:'+arch]).strip()=='1.1-1 '+arch+' installed'
assert not run(['dpkg','--audit']).strip()
run(['apt-get','-y','purge','karyo-multiarch-fixture:i386'])
assert shared.is_file() and Path('/usr/lib/x86_64-linux-gnu/karyo-multiarch-fixture/identity').is_file()
run(['apt-get','-y','purge','karyo-multiarch-fixture:amd64'])
assert not shared.exists() and not run(['dpkg','--audit']).strip()
node=data.stat();assert (node.st_dev,node.st_ino,hashlib.sha256(data.read_bytes()).hexdigest())==identity
result={'scope':'Native signed repository and APT coinstallation only; whole-image and engine runtime remain separate','network':'none','architectures':['amd64','i386'],'same_name_same_version_indexes':True,'signed_apt_coinstall_upgrade':True,'shared_file_retained_after_one_architecture_removed':True,'clean_dpkg':True,'own_data_identity_preserved':True,'host_architecture_changed':False,'private_signing_key_exported':False}
(root/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    source=Path(__file__).resolve().parents[2]/'src'
    assert (source/'karyo_builder/repository.py').is_file()
    root=Path(args.output).resolve();root.mkdir(parents=True,exist_ok=False)
    inputs=root/'inputs';inputs.mkdir();snapshots=root/'snapshots';snapshots.mkdir();consumer=root/'consumer';consumer.mkdir()
    image=json.loads(subprocess.check_output(['docker','image','inspect',args.image],text=True))[0]
    assert (image['Os'],image['Architecture'])==('linux','amd64')
    image_id=image['Id']
    def mount(path,target,readonly=True):
        return 'type=bind,source='+str(path.resolve())+',target='+target+(',readonly' if readonly else '')
    def execute(argv,name,data=None):
        p=subprocess.run(argv,input=data,capture_output=True,timeout=120)
        (root/name).write_bytes(p.stdout+p.stderr)
        if p.returncode:raise RuntimeError('Multiarch acceptance failed: '+str(root/name))
    execute(['docker','run','--rm','-i','--network=none','--memory=256m','--cpus=1','--mount',mount(inputs,'/output',False),'--entrypoint','python3',image_id,'-'],'prepare.log',PREPARE.encode())
    env=dict(os.environ,PYTHONPATH=str(source));names={}
    for label,version in [('first','1.0-1'),('second','1.1-1')]:
        files=[inputs/('karyo-multiarch-fixture_'+version+'_'+arch+'.deb') for arch in ('amd64','i386')]
        recipe={'schema':1,'codename':'trixie','component':'main','architecture':'amd64','foreign_architectures':['i386'],'origin':'Karyo QA','label':'Karyo QA','inputs':[{'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in files]}
        path=root/(label+'.json');path.write_text(json.dumps(recipe,indent=2)+'\n')
        before=set(snapshots.iterdir())
        p=subprocess.run([sys.executable,'-m','karyo_builder','repository',str(path),'--image',image_id,'--output',str(snapshots)],env=env,capture_output=True,timeout=120)
        (root/(label+'.log')).write_bytes(p.stdout+p.stderr);p.check_returncode()
        created=set(snapshots.iterdir())-before;assert len(created)==1
        snapshot=created.pop();assert snapshot.name.startswith('karyo-repository-');names[label]=snapshot.name
    (consumer/'snapshots.json').write_text(json.dumps(names)+'\n')
    name='karyo-multiarch-qa-'+uuid.uuid4().hex[:12]
    container=subprocess.check_output(['docker','run','-d','--name',name,'--network=none','--memory=512m','--cpus=1','--pids-limit=128','--mount',mount(source,'/builder'),'--mount',mount(snapshots,'/snapshots'),'--mount',mount(consumer,'/output',False),'--env','PYTHONPATH=/builder','--env','DEBIAN_FRONTEND=noninteractive',image_id,'sleep','infinity'],text=True).strip()
    try:
        execute(['docker','exec','-i',container,'python3','-'],'consumer.log',CONSUME.encode())
        state=json.loads(subprocess.check_output(['docker','inspect',container],text=True))[0]
        assert not state['State']['OOMKilled']
        result=json.loads((consumer/'result.json').read_text());result.update(sdk_image_id=image_id,memory_limit_mib=512,consumer_retired=True)
        (root/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    finally:
        subprocess.run(['docker','rm','-f',container],check=True,stdout=subprocess.DEVNULL)
    print(json.dumps(result))
    return 0


if __name__=='__main__':
    raise SystemExit(main())

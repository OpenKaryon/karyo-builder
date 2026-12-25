#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Ordinary signed APT install/upgrade in an owned disposable Debian container."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import karyo_builder
from karyo_builder.cli import mount

# The Builder that runs this script, from a checkout or an installation. Both contain
# the native helper beside the modules, and the container uses the same files.
PACKAGE=Path(karyo_builder.__file__).resolve().parent
RUNNER='/usr/local/bin/karyo-apt-index'

PREPARE = r'''
from pathlib import Path
import shutil,subprocess
out=Path('/output');work=Path('/tmp/fixture');work.mkdir()
for version in ('1.0-1','1.1-1'):
 root=work/version;(root/'DEBIAN').mkdir(parents=True);(root/'etc').mkdir();(root/'usr/share/karyo-repository-fixture').mkdir(parents=True)
 (root/'DEBIAN/control').write_text('Package: karyo-repository-fixture\nVersion: '+version+'\nArchitecture: all\nMaintainer: Karyo QA <qa@karyo.invalid>\nSection: misc\nPriority: optional\nDescription: Disposable repository acceptance data\n')
 (root/'DEBIAN/conffiles').write_text('/etc/karyo-repository-fixture.conf\n');(root/'etc/karyo-repository-fixture.conf').write_text('default '+version+'\n');(root/'usr/share/karyo-repository-fixture/version').write_text(version+'\n')
 subprocess.run(['dpkg-deb','--root-owner-group','--build',str(root),str(out/('karyo-repository-fixture_'+version+'_all.deb'))],check=True)
source=work/'karyo-repository-source-fixture-1.0';(source/'debian/source').mkdir(parents=True)
(source/'debian/source/format').write_text('3.0 (native)\n');(source/'debian/control').write_text('Source: karyo-repository-source-fixture\nSection: misc\nPriority: optional\nMaintainer: Karyo QA <qa@karyo.invalid>\nStandards-Version: 4.7.2\n\nPackage: karyo-repository-source-fixture\nArchitecture: all\nDescription: Disposable source archive\n')
(source/'debian/changelog').write_text('karyo-repository-source-fixture (1.0) trixie; urgency=medium\n\n  * Disposable source fixture.\n\n -- Karyo QA <qa@karyo.invalid>  Thu, 01 Jan 2026 00:00:00 +0000\n')
(source/'debian/rules').write_text('#!/usr/bin/make -f\n');(source/'debian/rules').chmod(0o755);(source/'README').write_text('Original repository source data\n')
subprocess.run(['dpkg-source','--build',str(source)],cwd=work,check=True)
for p in work.iterdir():
 if p.is_file() and p.name.endswith(('.dsc','.tar.xz','.tar.gz')):shutil.copyfile(p,out/p.name)
'''


CONSUME = r'''
from pathlib import Path
import hashlib,json,os,shutil,subprocess
from email.parser import Parser
root=Path('/output');spec=json.loads((root/'acceptance-inputs.json').read_text());home=Path('/tmp/qa-signing-key');home.mkdir(mode=0o700)
def run(args):
 p=subprocess.run(args,capture_output=True,text=True);print(p.stdout+p.stderr,flush=True);p.check_returncode();return p.stdout
run(['gpg','--homedir',str(home),'--batch','--pinentry-mode','loopback','--passphrase','','--quick-generate-key','Karyo disposable repository QA <qa@karyo.invalid>','ed25519','sign','1d'])
rows=run(['gpg','--homedir',str(home),'--batch','--with-colons','--fingerprint','--list-keys']);fingerprint=next(line.split(':')[9] for line in rows.splitlines() if line.startswith('fpr:'))
signed=[]
for version in ('first','second'):
 output=root/('signed-'+version);run(['python3','-m','karyo_builder','repository-sign','/snapshots/'+spec[version],'--output',str(output),'--gnupg-home',str(home),'--key',fingerprint]);paths=list(output.glob('karyo-signed-repository-*'));assert len(paths)==1;signed.append(paths[0]);manifest=json.loads((paths[0]/'manifest.json').read_text());assert manifest['signatures']=='verified'
 assert (Parser().parsestr((paths[0]/'repository/dists/trixie/Release').read_text()).get('Valid-Until') is not None)==(spec['validity']=='rolling')
 assert hashlib.sha256((paths[0]/'unsigned-manifest.json').read_bytes()).hexdigest()==manifest['unsigned_manifest_sha256']
 assert manifest['signer_sha256']==hashlib.sha256(Path('/builder/karyo_builder/repository_sign.py').read_bytes()).hexdigest()
 assert manifest['native_signer_sha256']==hashlib.sha256(Path('/builder/karyo_builder/karyo-recipe').read_bytes()).hexdigest()
 assert not any('private-keys' in p.as_posix() for p in paths[0].rglob('*'))
key=Path('/usr/share/keyrings/karyo-repository-qa.gpg');shutil.copyfile(signed[0]/'repository/archive-keyring.gpg',key);key.chmod(0o644)
for p in Path('/etc/apt/sources.list.d').iterdir():
 if p.is_file():p.unlink()
p=Path('/etc/apt/sources.list')
if p.exists():p.unlink()
sources=Path('/etc/apt/sources.list.d/karyo-qa.sources')
def select(path):
 sources.write_text('Types: deb deb-src\nURIs: file:'+str(path/'repository')+'\nSuites: trixie\nComponents: main\nSigned-By: '+str(key)+'\n');run(['apt-get','update'])
select(signed[0]);run(['apt-get','-y','--no-install-recommends','install','karyo-repository-fixture=1.0-1']);config=Path('/etc/karyo-repository-fixture.conf');assert config.read_text()=='default 1.0-1\n';config.write_text('Own changed configuration\n')
data=Path('/var/lib/karyo-repository-qa/data');data.parent.mkdir();data.write_text('Own user data outside the package\n');node=data.stat();identity=(node.st_dev,node.st_ino,node.st_uid,node.st_gid,node.st_mode,hashlib.sha256(data.read_bytes()).hexdigest())
select(signed[1]);run(['apt-get','-y','--no-install-recommends','-o','Dpkg::Options::=--force-confold','install','karyo-repository-fixture=1.1-1']);assert config.read_text()=='Own changed configuration\n';assert Path('/usr/share/karyo-repository-fixture/version').read_text()=='1.1-1\n'
assert 'karyo-repository-source-fixture' in run(['apt-cache','showsrc','karyo-repository-source-fixture'])
node=data.stat();assert (node.st_dev,node.st_ino,node.st_uid,node.st_gid,node.st_mode,hashlib.sha256(data.read_bytes()).hexdigest())==identity;assert not run(['dpkg','--audit']).strip();run(['apt-get','-y','purge','karyo-repository-fixture']);assert not config.exists();node=data.stat();assert (node.st_dev,node.st_ino,node.st_uid,node.st_gid,node.st_mode,hashlib.sha256(data.read_bytes()).hexdigest())==identity
value={'repository_validity':spec['validity'],'signed_apt_install_upgrade_purge':True,'source_index_readable':True,'modified_conffile_preserved_on_upgrade':True,'user_data_identity_and_content_preserved':True,'private_signing_key_never_exported':True,'temporary_signing_fingerprint':fingerprint,'apt_signature_bypass_used':False,'network':'none','scope':'native Debian container; no graphical or installed-VM claim'};(root/'result.json').write_text(json.dumps(value,indent=2)+'\n');print(json.dumps(value))
'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',required=True)
    parser.add_argument('--output',required=True)
    parser.add_argument('--media',action='store_true',help='Accept the explicit immutable installation-media validity policy')
    args=parser.parse_args()
    root=Path(args.output).resolve();root.mkdir(parents=True,exist_ok=False)
    image=json.loads(subprocess.check_output(['docker','image','inspect',args.image],text=True))[0]
    assert image['Os']=='linux' and image['Architecture']=='amd64'
    image_id=image['Id']
    # Without arguments, the helper only names its usage error. Anything else means that it
    # is missing or was built for another distribution than the container.
    helper=subprocess.run(['docker','run','--rm','--network=none','--mount',mount(PACKAGE,'/builder/karyo_builder'),'--entrypoint','/builder/karyo_builder/karyo-recipe',image_id],capture_output=True,text=True,timeout=120)
    if (helper.returncode,helper.stderr)!=(1,'karyo-builder: the internal recipe helper received unsupported arguments\n'):
        raise RuntimeError('karyo-recipe beside '+str(PACKAGE)+' does not run in the SDK image; build it on Debian 13 first')
    runner=subprocess.check_output(['docker','run','--rm','--network=none','--entrypoint','sha256sum',image_id,RUNNER],text=True).split()[0]
    inputs=root/'inputs';inputs.mkdir();snapshots=root/'snapshots';snapshots.mkdir();consumer=root/'consumer';consumer.mkdir()
    def execute(argv,log,*,data=None,env=None,timeout=120):
        p=subprocess.run(argv,input=data,capture_output=True,env=env,timeout=timeout)
        (root/log).write_bytes(p.stdout+p.stderr)
        if p.returncode:raise RuntimeError('Repository acceptance failed; see '+str(root/log))
    execute(['docker','run','--rm','-i','--network=none','--memory=512m','--cpus=1','--mount',mount(inputs,'/output',readonly=False),'--entrypoint','python3',image_id,'-'],'prepare.log',data=PREPARE.encode())
    source_files=sorted(p for p in inputs.iterdir() if p.suffix!='.deb')
    env=dict(os.environ,PYTHONPATH=str(PACKAGE.parent))
    recipe={'schema':1,'codename':'trixie','component':'main','architecture':'amd64','origin':'Karyo QA','label':'Karyo QA'}
    if args.media:recipe['validity']={'kind':'installation-media'}
    for label,version in (('first','1.0-1'),('second','1.1-1')):
        selected=[inputs/('karyo-repository-fixture_'+version+'_all.deb'),*source_files]
        recipe['inputs']=[{'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in selected]
        path=root/(label+'.json');path.write_text(json.dumps(recipe,indent=2)+'\n')
        before=set(snapshots.iterdir());execute([sys.executable,'-m','karyo_builder','repository',str(path),'--image',args.image,'--output',str(snapshots)],label+'-repository.log',env=env)
        new=set(snapshots.iterdir())-before;assert len(new)==1 and next(iter(new)).name.startswith('karyo-repository-')
        manifest=json.loads((next(iter(new))/'manifest.json').read_text());assert manifest['runner_sha256']==runner and manifest['environment']['image_id']==image_id
        recipe[label]=next(iter(new)).name
        # Labels are controller metadata, not fields in the repository schema.
        if label=='first':first=recipe.pop('first')
        else:second=recipe.pop('second')
    (consumer/'acceptance-inputs.json').write_text(json.dumps({'first':first,'second':second,'validity':'installation-media' if args.media else 'rolling'})+'\n')
    name='karyo-repository-qa-'+uuid.uuid4().hex[:12]
    identity=subprocess.check_output(['docker','run','-d','--name',name,'--network=none','--cpus=1','--memory=512m','--pids-limit=128','--tmpfs','/tmp:rw,nosuid,nodev,size=128m','--mount',mount(PACKAGE,'/builder/karyo_builder'),'--mount',mount(snapshots,'/snapshots'),'--mount',mount(consumer,'/output',readonly=False),'--env','PYTHONPATH=/builder','--env','DEBIAN_FRONTEND=noninteractive',image_id,'sleep','infinity'],text=True).strip()
    (root/'container.json').write_text(json.dumps({'id':identity,'name':name,'image_id':image_id},indent=2)+'\n')
    execute(['docker','exec','-i',identity,'python3','-'],'signed-apt.log',data=CONSUME.encode(),timeout=180)
    assert json.loads((consumer/'result.json').read_text())['signed_apt_install_upgrade_purge']
    actual=json.loads(subprocess.check_output(['docker','inspect',identity],text=True))[0];assert actual['Name']=='/'+name and actual['Image']==image_id
    subprocess.run(['docker','stop','--time','5',identity],check=True,stdout=subprocess.DEVNULL);subprocess.run(['docker','rm',identity],check=True,stdout=subprocess.DEVNULL)
    print('PASS signed repository install/upgrade/purge; owned container and temporary signing context retired. Evidence: '+str(root))


if __name__=='__main__':main()

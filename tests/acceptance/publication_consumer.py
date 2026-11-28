# SPDX-License-Identifier: GPL-3.0-or-later
"""Disposable native consumer; every operation is local and uses a temporary key."""
from pathlib import Path
import hashlib,http.server,json,shutil,subprocess,threading

root=Path('/output');spec=json.loads((root/'inputs.json').read_text())
home=Path('/tmp/publication-signer');home.mkdir(mode=0o700)
def run(args):
    p=subprocess.run(list(map(str,args)),capture_output=True,text=True)
    print(p.stdout+p.stderr,flush=True);p.check_returncode();return p.stdout
baseline=run(['dpkg-query','-W','-f=${Package}=${Version}\n'])
run(['gpg','--homedir',home,'--batch','--pinentry-mode','loopback','--passphrase','','--quick-generate-key','Karyo publication QA <qa@karyo.invalid>','ed25519','sign','1d'])
keys=run(['gpg','--homedir',home,'--with-colons','--list-keys'])
fingerprint=next(line.split(':')[9] for line in keys.splitlines() if line.startswith('fpr:'))
publications=[]
for label in ('first','second'):
    signed=root/('signed-'+label)
    run(['python3','-m','karyo_builder','repository-sign','/snapshots/'+spec[label],'--output',signed,'--gnupg-home',home,'--key',fingerprint])
    snapshot=next(signed.glob('karyo-signed-repository-*'))
    argv=['python3','-m','karyo_builder','repository-publication',snapshot,
          '--manifest-sha256',hashlib.sha256((snapshot/'manifest.json').read_bytes()).hexdigest(),
          '--key',fingerprint,'--base-url','https://archive.karyo.invalid/apt/','--output',root/('publication-'+label)]
    if publications:argv += ['--previous',publications[-1],'--previous-manifest-sha256',hashlib.sha256((publications[-1]/'manifest.json').read_bytes()).hexdigest()]
    run(argv)
    published=next((root/('publication-'+label)).glob('karyo-apt-publication-*'))
    value=json.loads((published/'manifest.json').read_text())
    assert value['validation']['signature_and_publisher']=='passed'
    assert value['validation']['upload']=='not-run'
    assert (published/'site/.nojekyll').is_file()
    assert value['site_bytes']<950000000
    publications.append(published)
current=publications[0]/'site';requests=[]
class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self,*args,**kw):super().__init__(*args,directory=str(current),**kw)
    def do_GET(self):requests.append(self.path);super().do_GET()
    def log_message(self,*args):pass
server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
threading.Thread(target=server.serve_forever,daemon=True).start()
key=Path('/usr/share/keyrings/karyo-archive-keyring.gpg')
shutil.copyfile(publications[0]/'consumer/karyo-archive-keyring.gpg',key);key.chmod(0o644)
apt=Path('/tmp/publication-apt');apt.mkdir(mode=0o755)
for name in ('lists','archives'):(apt/name/'partial').mkdir(parents=True)
source=apt/'karyo.sources';text=(publications[0]/'consumer/karyo.sources').read_text()
assert 'By-Hash: force' in text and 'https://archive.karyo.invalid/apt/' in text
source.write_text(text.replace('https://archive.karyo.invalid/apt/','http://127.0.0.1:'+str(server.server_port)+'/apt/'))
options=['-o','Dir::Etc::sourcelist='+str(source),'-o','Dir::Etc::sourceparts=-','-o','Dir::State::lists='+str(apt/'lists'),'-o','Dir::Cache::archives='+str(apt/'archives')]
data=apt/'retained-data';data.write_bytes(b'ordinary user data\n');before=data.stat()
identity=(before.st_dev,before.st_ino,before.st_mode,hashlib.sha256(data.read_bytes()).hexdigest())
try:
    run(['apt-get',*options,'update'])
    assert any('/by-hash/SHA256/' in p for p in requests),requests
    # Publish version2 after the native client has cached the version1 index.
    # Its in-flight version1 install must still find the retained pool payload.
    current=publications[1]/'site'
    run(['apt-get',*options,'-y','--no-install-recommends','install','karyo-repository-fixture=1.0-1'])
    assert Path('/usr/share/karyo-repository-fixture/version').read_text()=='1.0-1\n'
    config=Path('/etc/karyo-repository-fixture.conf');config.write_text('Own changed configuration\n')
    run(['apt-get',*options,'update'])
    run(['apt-get',*options,'-y','--no-install-recommends','-o','Dpkg::Options::=--force-confold','install','karyo-repository-fixture'])
    assert Path('/usr/share/karyo-repository-fixture/version').read_text()=='1.1-1\n'
    assert config.read_text()=='Own changed configuration\n'
    run(['apt-get',*options,'-y','purge','karyo-repository-fixture'])
    assert not config.exists()
    after=data.stat()
    assert (after.st_dev,after.st_ino,after.st_mode,hashlib.sha256(data.read_bytes()).hexdigest())==identity
    assert run(['dpkg-query','-W','-f=${Package}=${Version}\n'])==baseline
    result={'status':'passed','scope':'Native signed HTTP APT publication/install/upgrade/purge in a disposable container; no GitHub deployment or installed GUI claim',
            'apt':run(['apt-get','--version']).splitlines()[0],
            'temporary_public_fingerprint':fingerprint,'signature_bypass':False,
            'actual_by_hash_requests':sorted(set(p for p in requests if '/by-hash/' in p)),
            'cached_old_index_install_after_channel_switch':True,
            'modified_conffile_and_user_data_preserved':True,
            'retained_file_count':len(json.loads((publications[1]/'manifest.json').read_text())['retained_files']),
            'publication_manifests':[hashlib.sha256((p/'manifest.json').read_bytes()).hexdigest() for p in publications],
            'private_key_exported':False,'network':'loopback only'}
    (root/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
finally:server.shutdown();server.server_close()

"""Admin-only signed updates, clean installation and encrypted recovery."""
import hashlib, json, os, re, shutil, sqlite3, subprocess, tempfile, threading, time, zipfile
from contextlib import closing
from pathlib import Path
from secrets import token_hex
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse
import recovery as rec

ROOT, WORK = rec.ROOT, rec.WORK
EXPORT = WORK/'exports'
LOCK = threading.Lock()
STATE = {}
RESERVE = 256*1024**2
SIGNER='release ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFcor8ZzMlYIw9RGGKP3uKMSBYDqYkD4ea+FAU7MogGs\nrelease ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB7/YEbiUsz86wWklYDQT6VZkhDajreIf4jc/uu0Fzrg'
RELEASE_KEYS=WORK/'trusted-release-keys.json'
KEY_LOCK=threading.Lock()
FILES={'photoview.py','maintenance.py'}
PACK={'release.json','release.json.sig'}|FILES
DATA=('photoview.db','media','pending','music','mailbox.key')

def check(ok,msg):
    if not ok:raise ValueError(msg)

def space(n):
    check(shutil.disk_usage(ROOT).free>n+RESERVE,'Not enough free space on the Pi. Download and remove old exports first.')

def digest(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def number(v):
    check(isinstance(v,str) and re.fullmatch(r'[0-9]+(?:[.][0-9]+){2,4}',v),'Invalid release version.')
    return tuple(map(int,v.split('.')))

def canonical_release_key(value):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    check(isinstance(value,str) and len(value)<=600 and '\n' not in value.strip() and 'PRIVATE' not in value,'Enter one public ssh-ed25519 key, never a private key.')
    try:
        key=serialization.load_ssh_public_key(value.strip().encode())
        check(isinstance(key,Ed25519PublicKey),'Only Ed25519 public release keys are supported.')
        return key.public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH).decode()
    except (ValueError,TypeError):raise ValueError('Enter a valid public ssh-ed25519 key, never a private key.')

def release_key_fingerprint(value):
    import base64
    blob=base64.b64decode(value.split()[1],validate=True)
    return 'SHA256:'+base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')

def custom_release_keys():
    if not RELEASE_KEYS.exists():return []
    check(not RELEASE_KEYS.is_symlink() and RELEASE_KEYS.stat().st_size<16384,'Invalid trusted-key settings.')
    keys=json.loads(RELEASE_KEYS.read_text())
    check(isinstance(keys,list) and len(keys)<=10,'Invalid trusted-key settings.')
    return [canonical_release_key(key) for key in keys]

def release_key_list():
    builtins=[canonical_release_key(' '.join(line.split()[1:3])) for line in SIGNER.splitlines() if line.strip()]
    result=[dict(public_key=key,fingerprint=release_key_fingerprint(key),builtin=True) for key in builtins]
    result.extend(dict(public_key=key,fingerprint=release_key_fingerprint(key),builtin=False) for key in custom_release_keys() if key not in builtins)
    return result

def trusted_release_signers():
    return ''.join('release '+key['public_key']+'\n' for key in release_key_list())

def verify_release(package):
    with zipfile.ZipFile(package) as z:
        check(len(z.infolist())==4 and set(z.namelist())==PACK and sum(i.file_size for i in z.infolist())<24*1024**2,'Invalid update contents.')
        raw=z.read('release.json')
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            keys=Path(tmp)/'trusted'
            keys.write_text(trusted_release_signers())
            sig=Path(tmp)/'signature'
            sig.write_bytes(z.read('release.json.sig'))
            p=subprocess.run(['ssh-keygen','-Y','verify','-f',str(keys),'-I','release','-n','photoview','-s',str(sig)],input=raw,capture_output=True,timeout=10)
            check(not p.returncode,'Untrusted update signature.')
        meta=json.loads(raw)
        check(meta['format']==1 and set(meta['files'])==FILES,'Unsupported release.')
        number(meta['version'])
        for name in FILES:
            data=z.read(name)
            check(hashlib.sha256(data).hexdigest()==meta['files'][name],'Update file failed verification.')
            compile(data,name,'exec')
    return meta['version']

def unpack_release(package,dest):
    with zipfile.ZipFile(package) as z:
        for name in FILES:(dest/name).write_bytes(z.read(name))
    shutil.copyfile(package,dest/'release.pvu')

def records():
    result={}
    for name in DATA[1:]:
        p=ROOT/name
        if not p.exists():continue
        check(not p.is_symlink(),'Cannot back up linked folders.')
        for f in ([p] if p.is_file() else p.rglob('*')):
            check(not f.is_symlink(),'Cannot back up symbolic links.')
            stat=f.stat()
            result[f.relative_to(ROOT).as_posix()]=[stat.st_size,stat.st_mtime_ns,f.is_dir()]
    return result

def dbcheck(path):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        check(db.execute('PRAGMA integrity_check').fetchone()==('ok',),'Database integrity check failed.')
        check(db.execute("select count(*) from users where role='Admin' and active=1").fetchone()[0]>0,'No active administrator in backup.')
        return {table:db.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in ('users','birthdays','submissions')}

def crypt(source,target,password,decrypt=False):
    check(isinstance(password,str) and 12<=len(password)<=256 and not any(c in password for c in '\r\n\0'),'Use a password of 12 to 256 characters.')
    with tempfile.TemporaryDirectory(dir=WORK) as home:
        args=['gpg','--homedir',home,'--no-options','--batch','--pinentry-mode','loopback','--passphrase-fd','0','--no-symkey-cache','--output',str(target)]
        args+=['--max-output',str(shutil.disk_usage(ROOT).free-RESERVE),'--decrypt'] if decrypt else ['--cipher-algo','AES256','--compress-algo','none','--symmetric']
        proc=subprocess.run(args+[str(source)],input=password.encode()+b'\n',capture_output=True)
        check(not proc.returncode,'Incorrect password or damaged backup.' if decrypt else 'Backup encryption failed.')

def make_backup(target,password,version,tmp):
    check(verify_release(ROOT/'release.pvu')==version,'Installed release package is missing or outdated.')
    original=records()
    space(2*(sum(x[0] for x in original.values())+(ROOT/'photoview.db').stat().st_size+3000000))
    snapshot=tmp/'photoview.db'
    archive=tmp/'snapshot.zip'
    with closing(sqlite3.connect(ROOT/'photoview.db')) as db:
        with closing(sqlite3.connect(snapshot)) as copy:db.backup(copy)
    counts=dbcheck(snapshot)
    with zipfile.ZipFile(archive,'w',allowZip64=True) as z:
        z.write(snapshot,'photoview.db')
        z.write(ROOT/'release.pvu','release.pvu')
        for name in original:z.write(ROOT/name,name)
        z.writestr('info.json',json.dumps(dict(format=1,version=version,at=time.strftime('%Y-%m-%d %H:%M'),counts=counts)))
    check(records()==original,'Files changed during backup. Pause imports and try again.')
    crypt(archive,target,password)

def stage_backup(package,password,tmp,version):
    archive=tmp/'snapshot.zip'
    space(package.stat().st_size*2)
    crypt(package,archive,password,True)
    dest=rec.NEW
    with zipfile.ZipFile(archive) as z:
        check(len(set(z.namelist()))==len(z.infolist()),'Duplicate archive paths.')
        space(sum(i.file_size for i in z.infolist()))
        check(z.getinfo('info.json').file_size<4096,'Invalid backup metadata.')
        meta=json.loads(z.read('info.json'))
        check(meta['format']==1,'Unsupported backup format.')
        for item in z.infolist():
            name=item.filename
            if name=='info.json':continue
            p=Path(name)
            check(not p.is_absolute() and '..' not in p.parts and (name in ('photoview.db','mailbox.key','release.pvu') or p.parts[0] in ('media','music','pending')),'Invalid backup path.')
            if item.is_dir():
                (dest/p).mkdir(parents=True,exist_ok=True)
                continue
            (dest/p).parent.mkdir(parents=True,exist_ok=True)
            with z.open(item) as src,(dest/p).open('xb') as out:shutil.copyfileobj(src,out,1024*1024)
    for d in ('media','pending','music'):(dest/d).mkdir(exist_ok=True)
    saved=verify_release(dest/'release.pvu')
    check(saved==meta['version'],'Backup release mismatch.')
    code=number(saved)>=number(version)
    if code:
        with zipfile.ZipFile(dest/'release.pvu') as z:
            for name in FILES:(dest/name).write_bytes(z.read(name))
    if (dest/'mailbox.key').exists():(dest/'mailbox.key').chmod(0o600)
    counts=dbcheck(dest/'photoview.db')
    with closing(sqlite3.connect(dest/'photoview.db')) as db:
        for row in db.execute("SELECT stored_name FROM submissions WHERE state='pending'"):
            check(Path(row[0]).name==row[0] and (dest/'pending'/row[0]).is_file(),'Backup missing pending media.')
    summary=f"Backup {meta['at']} · v{saved} · {counts['users']} accounts · {counts['birthdays']} birthdays · {sum(p.is_file() for p in (dest/'media').rglob('*'))} media files."
    return dict(restore=True,code=code,version=saved if code else version,summary=summary)

def clean_install(target,version):
    check(verify_release(ROOT/'release.pvu')==version,'Release package mismatch.')
    space(400*1024**2)
    with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED,compresslevel=2) as z:
        for name in ('release.pvu','recovery.py','birthday-balloons.jpg','birthday-gold.jpg','face-tools/face_worker.py'):
            z.write(ROOT/name,name)
        with zipfile.ZipFile(ROOT/'release.pvu') as release:
            for name in FILES:z.writestr(name,release.read(name))
        for folder in ('kit','face-tools/models','.venv/lib/python3.13/site-packages','face-tools/venv/lib/python3.13/site-packages'):
            base=ROOT/folder
            check(base.is_dir(),'Base installer components are missing.')
            for f in base.rglob('*'):
                if f.is_file() and not f.is_symlink() and '__pycache__' not in f.parts and f.suffix!='.pyc':
                    z.write(f,f.relative_to(ROOT).as_posix())
        z.writestr('START HERE.txt',(ROOT/'kit/README.txt').read_text())

def usb_sources(roots):
    found={}
    for drive in roots():
        for path in drive.iterdir():
            if path.suffix.lower() not in ('.pvu','.pvb') or path.is_symlink() or not path.is_file():continue
            info=path.stat()
            key=hashlib.sha256(os.fsencode(str((path,info.st_ino,info.st_size,info.st_mtime_ns)))).hexdigest()
            found[key]=path
    return found

def clear_stage():
    if rec.NEW.exists():shutil.rmtree(rec.NEW)
    rec.NEW.mkdir(mode=0o700)

from urllib.request import Request as WebRequest, build_opener, HTTPRedirectHandler
from urllib.parse import urlsplit
from urllib.error import HTTPError

GH_FILE=WORK/'github.json'
GH_LOCK=threading.Lock()
GH_LIMIT=25*1024**2

class GithubRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        u=urlsplit(newurl)
        check(u.scheme=='https' and u.netloc in ('api.github.com','github.com','release-assets.githubusercontent.com','objects.githubusercontent.com'),'Unexpected GitHub redirect.')
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def gh_read(url,limit):
    req=WebRequest(url,headers={'User-Agent':'PhotoView-Updater'})
    with build_opener(GithubRedirect).open(req,timeout=15) as res:
        if limit==GH_LIMIT:
            total=int(res.headers.get('Content-Length') or 0)
            check(total<=limit,'Package too large.')
            raw=bytearray()
            start=time.monotonic()
            while len(raw)<=limit:
                if time.monotonic()-start>90:raise TimeoutError()
                chunk=res.read(32768)
                if not chunk:break
                raw.extend(chunk)
                pct=min(100,len(raw)*100//total) if total else None
                with LOCK:STATE.update(percent=pct,message='Downloading update · '+(str(pct)+'%' if total else str(len(raw)//1024)+' KB'))
            check(not total or len(raw)==total,'Incomplete download.')
        else:raw=res.read(limit+1)
        check(len(raw)<=limit,'GitHub response too large.')
        return raw

GH_INTERVALS=(1800,3600,21600,86400,604800)


def gh_interval(state):
    value=state.get('interval',86400)
    return value if type(value) is int and value in GH_INTERVALS else 86400


def gh_due(state,now):
    age=now-state.get('checked',0)
    return bool(state.get('repo') and state.get('auto') and (age<0 or age>=gh_interval(state)))


def gh_state():
    if GH_FILE.exists():return json.loads(GH_FILE.read_text())
    return dict(repo='',auto=True,install=False,message='No repository configured.')

def gh_check(version,state):
    repo=state['repo']
    result=dict(repo=repo,auto=state['auto'],install=state.get('install',False),interval=gh_interval(state),checked=int(time.time()))
    if state.get('attempted'):result['attempted']=state['attempted']
    try:
        meta=json.loads(gh_read(f'https://api.github.com/repos/{repo}/releases/latest',2*1024**2))
        tag=meta['tag_name']
        v=tag.removeprefix('v')
        number(v)
        check(not meta['draft'] and not meta['prerelease'],'Stable releases only.')
        name=f'PhotoView-{v}.pvu'
        check(any(a['name']==name and 0<a['size']<=GH_LIMIT for a in meta['assets']),'No matching package.')
        result.update(tag=tag,latest=v,message='Update available' if number(v)>number(version) else 'Up to date')
    except HTTPError as e:
        result['message']='No public release found. Check the repository and release.' if e.code==404 else f'GitHub returned HTTP {e.code}. Try again later.'
    except OSError:result['message']='Cannot reach GitHub. Check the internet connection.'
    except Exception:result['message']='Expected a stable version tag and matching PhotoView-<version>.pvu file.'
    rec.write(GH_FILE,result)
    return result

def gh_apply_verified(version):
    """Apply only a verified GitHub job matching the currently enabled repository."""
    if not os.environ.get('PHOTOVIEW_MANAGED'):return False
    with GH_LOCK:
        s=gh_state()
        if not (s.get('repo') and s.get('auto') and s.get('install') and s.get('latest')):return False
        release=s['repo']+'@'+s['latest']
        with LOCK:
            job=STATE.get('job')
            if (STATE.get('busy') or not STATE.get('github') or STATE.get('release')!=release
                or not isinstance(job,dict) or job.get('restore') is not False or job.get('code') is not True
                or job.get('version')!=s['latest'] or number(job['version'])<=number(version)
                or rec.JOB.exists() or rec.ACTIVE.exists()):return False
            s['attempted']=release
            rec.write(GH_FILE,s)
            rec.write(rec.JOB,job)
            STATE.clear()
            STATE.update(busy=True,github=True,message='Automatic update verified. Restarting PhotoView…')
            threading.Timer(1.5,os._exit,args=(75,)).start()
            return True

def gh_auto_install(version,run):
    if gh_apply_verified(version):return
    if not os.environ.get('PHOTOVIEW_MANAGED'):return
    with GH_LOCK:
        s=gh_state()
        if not (s.get('repo') and s.get('auto') and s.get('install') and s.get('latest')):return
        release=s['repo']+'@'+s['latest']
        if number(s['latest'])<=number(version) or s.get('attempted')==release:return
        with LOCK:
            if STATE.get('busy') or STATE.get('job') or STATE.get('upload') or rec.JOB.exists() or rec.ACTIVE.exists():return
            # Persist before installing so a failed startup cannot cause an update loop.
            s['attempted']=release
            rec.write(GH_FILE,s)
            STATE.update(busy=True,github=True,message='Automatically downloading verified update…')
    run('update',dict(github=release),'automatic')
    with LOCK:
        job=STATE.get('job')
        if not job or STATE.get('owner')!='automatic' or job.get('version')!=s['latest']:return
        rec.write(rec.JOB,job)
        STATE.clear()
        STATE.update(busy=True,github=True,message='Automatic update verified. Restarting PhotoView…')
        threading.Timer(1.5,os._exit,args=(75,)).start()

def gh_loop(version,run):
    while True:
        try:
            with GH_LOCK:
                s=gh_state()
                if gh_due(s,time.time()):
                    gh_check(version,s)
            gh_auto_install(version,run)
        except Exception:pass
        time.sleep(300)

def gh_download(package,requested):
    s=gh_state()
    check(s.get('latest') and requested==s['repo']+'@'+s['latest'],'Release changed. Check again.')
    space(GH_LIMIT)
    url="https://github.com/{repo}/releases/download/{tag}/PhotoView-{latest}.pvu".format(**s)
    try:package.write_bytes(gh_read(url,GH_LIMIT))
    except OSError:raise ValueError('Download failed. Check the network and release.')
    return s['latest']


# External destinations only receive the encrypted, completed .pvb archive.
def backup_mounts():
    result={}
    listing=subprocess.run(['findmnt','-J','-l','-o','TARGET,SOURCE,FSTYPE,UUID,OPTIONS,MAJ:MIN'],capture_output=True,timeout=5,check=True)
    for item in json.loads(listing.stdout)['filesystems']:
        target=item['target']
        if not target.startswith(('/mnt/','/media/','/run/media/')):continue
        kind=item['fstype']
        nas=kind in ('nfs','nfs4','cifs','smb3')
        if not nas and '/usb' not in os.path.realpath('/sys/dev/block/'+item['maj:min']):continue
        ident=hashlib.sha256(json.dumps([target,item['source'],kind,item['uuid'],item['maj:min']]).encode()).hexdigest()
        result[ident]=dict(path=target,kind=kind,dev=item['maj:min'],label=('NAS' if nas else 'USB')+' · '+target,
                           readonly='ro' in item['options'].split(','))
    return result

def copy_backup(source,name,ident):
    item=backup_mounts().get(ident)
    check(item and not item['readonly'],'Destination disconnected or read-only. Refresh drives and retry.')
    size=source.stat().st_size
    check(item['kind']!='vfat' or size<2**32,'FAT32 backups must be smaller than 4 GB. Choose another destination.')
    fd=os.open(item['path'],os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        dev=os.fstat(fd).st_dev
        check(item['dev']==f'{os.major(dev)}:{os.minor(dev)}' and dev!=ROOT.stat().st_dev and ident in backup_mounts(),'Drive changed. Refresh drives.')
        check(shutil.disk_usage(fd).free>size+16*1024**2,'Not enough free space on the destination.')
        leaf=name[:-4]+'-'+token_hex(6)+'.pvb'
        tmp=leaf+'.part'
        dest=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=fd)
        try:
            with os.fdopen(dest,'wb') as out,source.open('rb') as inp:
                shutil.copyfileobj(inp,out,1024*1024)
                out.flush()
                os.fsync(out.fileno())
            with os.fdopen(os.open(tmp,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd),'rb') as saved:
                check(hashlib.file_digest(saved,'sha256').hexdigest()==digest(source),'Backup verification failed.')
            os.rename(tmp,leaf,src_dir_fd=fd,dst_dir_fd=fd)
        except Exception:
            try:os.unlink(tmp,dir_fd=fd)
            except OSError:pass
            raise
        return item['label']+' / '+leaf
    finally:os.close(fd)

import http.client
from urllib.parse import urlencode,urlsplit
CLOUD_FILE=WORK/'backup-google.json'
CLOUD_LOCK=threading.Lock()
PAIR={}
def google_call(path,form=None,token='',payload=None,method='POST',headers=None,host='www.googleapis.com'):
    hdr=dict(headers or {})
    if form is not None:
        host='oauth2.googleapis.com'
        payload=urlencode(form)
        hdr['Content-Type']='application/x-www-form-urlencoded'
    if token:hdr['Authorization']='Bearer '+token
    conn=http.client.HTTPSConnection(host,timeout=60)
    try:
        conn.request(method,path,payload,hdr)
        response=conn.getresponse()
        raw=response.read(131072)
        try:data=json.loads(raw) if raw else {}
        except ValueError:data={}
        if response.status not in (200,201,308):
            reason=data.get('error')
            if form and reason in ('authorization_pending','slow_down'):return dict(wait=reason)
            if form:raise ValueError('Google sign-in failed. Check the TV client credentials, consent and expiry.')
            raise ValueError('Google Drive request failed (HTTP %d). Check access and storage.'%response.status)
        if response.status==308:return dict(resume=response.getheader('Range'))
        if response.getheader('Location'):data['location']=response.getheader('Location')
        return data
    except (OSError,http.client.HTTPException):
        raise ValueError('Google connection failed. Check internet access.')
    finally:conn.close()

def save_cloud(cfg):
    with tempfile.NamedTemporaryFile(dir=WORK,mode='w',delete=False) as out:
        json.dump(cfg,out)
    os.replace(out.name,CLOUD_FILE)

def pair_cloud(data,user):
    action=data.get('op')
    with CLOUD_LOCK:
        if action=='disconnect':
            CLOUD_FILE.unlink(missing_ok=True)
            PAIR.clear()
            return dict(connected=False)
        if action=='start':
            client=data.get('client',{})
            check(isinstance(client,dict) and re.fullmatch(r'[\w-]+\.apps\.googleusercontent\.com',str(client.get('client_id',''))) and 1<=len(str(client.get('client_secret','')))<=512,'Select the downloaded TV and Limited Input OAuth client JSON.')
            check(not CLOUD_FILE.exists(),'Disconnect the current backup account first.')
            cfg={k:client[k] for k in ('client_id','client_secret')}
            code=google_call('/device/code',form=dict(client_id=cfg['client_id'],scope='https://www.googleapis.com/auth/drive.file'))
            PAIR.clear()
            PAIR.update(owner=user,cfg=cfg,device=code['device_code'],interval=code.get('interval',5),expires=time.monotonic()+code['expires_in'],after=time.monotonic()+code.get('interval',5))
            return dict(code=code['user_code'],url=code['verification_url'],interval=PAIR['interval'])
        check(action=='poll' and PAIR.get('owner')==user and time.monotonic()<PAIR['expires'],'Sign-in expired. Start again.')
        if time.monotonic()<PAIR['after']:return dict(interval=PAIR['interval'])
        cfg=PAIR['cfg']
        token=google_call('/token',form=dict(cfg,device_code=PAIR['device'],grant_type='urn:ietf:params:oauth:grant-type:device_code'))
        if token.get('wait'):
            if token['wait']=='slow_down':PAIR['interval']+=5
            PAIR['after']=time.monotonic()+PAIR['interval']
            return dict(interval=PAIR['interval'])
        check(token.get('refresh_token'),'Google did not grant offline access.')
        save_cloud(dict(cfg,refresh_token=token['refresh_token']))
        PAIR.clear()
        return dict(connected=True)

def cloud_backup(source,name):
    with CLOUD_LOCK:
        check(CLOUD_FILE.is_file(),'Connect a Google backup account first.')
        cfg=json.loads(CLOUD_FILE.read_text())
        form={k:cfg[k] for k in ('client_id','client_secret','refresh_token')}
        token=google_call('/token',form=dict(form,grant_type='refresh_token'))['access_token']
        if not cfg.get('folder'):
            folder=google_call('/drive/v3/files?fields=id',token=token,payload=json.dumps(dict(name='PhotoView Backups',mimeType='application/vnd.google-apps.folder')),headers={'Content-Type':'application/json'})
            cfg['folder']=folder['id']
            save_cloud(cfg)
    length=source.stat().st_size
    init=google_call('/upload/drive/v3/files?uploadType=resumable&fields=id,size,sha256Checksum',token=token,
        payload=json.dumps(dict(name=name,parents=[cfg['folder']])),headers={'Content-Type':'application/json','X-Upload-Content-Type':'application/octet-stream','X-Upload-Content-Length':str(length)})
    uri=urlsplit(init.get('location',''))
    check(uri.scheme=='https' and uri.netloc in ('www.googleapis.com','content.googleapis.com') and uri.path.startswith('/upload/'),'Invalid Drive upload session.')
    with source.open('rb') as inp:
        while chunk:=inp.read(4*1024**2):
            end=inp.tell()-1
            result=google_call(uri.path+'?'+uri.query,token=token,host=uri.netloc,method='PUT',payload=chunk,
                headers={'Content-Type':'application/octet-stream','Content-Range':f'bytes {end+1-len(chunk)}-{end}/{length}'})
            if end+1<length:check(result.get('resume')=='bytes=0-'+str(end),'Google upload interrupted. Retry the backup.')
    check(result.get('size')==str(length) and result.get('sha256Checksum')==digest(source),'Check the file in Drive. Could not verify its checksum.')
    return 'Google Drive / PhotoView Backups / '+name

def register(app,admin,roots,version,audit_event=None):
    WORK.mkdir(exist_ok=True,mode=0o700)
    EXPORT.mkdir(exist_ok=True,mode=0o700)
    incoming=WORK/'incoming'
    def guard(req:Request,u=Depends(admin)):
        if u.get('must_change') or req.headers.get('x-photoview')!='maintenance':raise HTTPException(403,'Admin session required.')
        return u['username']

    @app.get('/api/maintenance/destinations')
    def destinations(user=Depends(guard)):
        return dict(google=CLOUD_FILE.is_file(),mounts=[dict(id=k,label=v['label'],readonly=v['readonly']) for k,v in backup_mounts().items()])

    @app.post('/api/maintenance/cloud')
    def cloud(data:dict,user=Depends(guard)):
        try:return pair_cloud(data,user)
        except ValueError as e:raise HTTPException(400,str(e))
        except Exception:raise HTTPException(502,'Google sign-in failed. Check the client and connection.')

    @app.get('/api/maintenance/release-keys')
    def release_keys(user=Depends(guard)):
        return release_key_list()

    @app.post('/api/maintenance/release-keys')
    def add_release_key(data:dict,user=Depends(guard)):
        try:
            key=canonical_release_key(data.get('public_key'))
            with KEY_LOCK,LOCK:
                if STATE.get('busy') or STATE.get('job') or STATE.get('upload') or rec.JOB.exists() or rec.ACTIVE.exists():raise HTTPException(409,'Finish the current maintenance task before changing signing keys.')
                if any(row['public_key']==key for row in release_key_list()):raise HTTPException(409,'This public key is already trusted.')
                keys=custom_release_keys()
                check(len(keys)<10,'At most ten additional release keys can be trusted.')
                rec.write(RELEASE_KEYS,keys+[key]);os.chmod(RELEASE_KEYS,0o600)
            return release_key_list()
        except (ValueError,TypeError) as exc:raise HTTPException(400,str(exc))

    @app.post('/api/maintenance/release-keys/remove')
    def remove_release_key(data:dict,user=Depends(guard)):
        with KEY_LOCK,LOCK:
            if STATE.get('busy') or STATE.get('job') or STATE.get('upload') or rec.JOB.exists() or rec.ACTIVE.exists():raise HTTPException(409,'Finish the current maintenance task before changing signing keys.')
            fingerprint=str(data.get('fingerprint',''))
            if any(row['builtin'] and row['fingerprint']==fingerprint for row in release_key_list()):raise HTTPException(400,'Built-in release keys are retained for signed update and backup compatibility.')
            keys=custom_release_keys()
            remaining=[key for key in keys if release_key_fingerprint(key)!=fingerprint]
            if len(remaining)==len(keys):raise HTTPException(404,'Additional key not found.')
            rec.write(RELEASE_KEYS,remaining);os.chmod(RELEASE_KEYS,0o600)
        return release_key_list()

    @app.get('/api/maintenance/github')
    def github(user=Depends(guard)):
        s=gh_state()
        if s.get('latest'):
            s['available']=number(s['latest'])>number(version)
            s['message']='Update available' if s['available'] else 'Up to date'
        return s

    @app.post('/api/maintenance/github')
    def github_save(data:dict,user=Depends(guard)):
        repo=str(data.get('repo','')).strip().removeprefix('https://github.com/').rstrip('/').removesuffix('.git')
        if repo and (not re.fullmatch(r'[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}',repo) or repo.split('/')[1] in ('.','..')):
            raise HTTPException(400,'Enter owner/repository or a public GitHub repository URL.')
        with GH_LOCK:
            previous=gh_state()
            interval=data.get('interval',gh_interval(previous))
            if type(interval) is not int or interval not in GH_INTERVALS:raise HTTPException(400,'Choose a supported update-check interval.')
            state=dict(repo=repo,auto=bool(data.get('auto')),install=bool(data.get('install')),interval=interval)
            if state['install'] and not state['auto']:raise HTTPException(400,'Enable automatic checks for automatic installation.')
            if state['install'] and not os.environ.get('PHOTOVIEW_MANAGED'):raise HTTPException(409,'Service recovery hooks are required for automatic installation.')
            if previous.get('attempted') and previous.get('repo')==repo:state['attempted']=previous['attempted']
            if data.get('check') is False:
                if repo==previous.get('repo'):state={**previous,**state}
                else:state['message']='Repository changed. Choose Check now to check for releases.' if repo else 'No repository configured.'
                rec.write(GH_FILE,state)
            elif repo:gh_check(version,state)
            else:rec.write(GH_FILE,dict(**state,message='No repository configured.'))
            if state.get('install') and (data.get('check') is not False or not previous.get('install')):threading.Thread(target=gh_apply_verified,args=(version,),daemon=True).start()
            return github(user)



    @app.post('/api/maintenance/github/interval')
    def github_interval(data:dict,user=Depends(guard)):
        interval=data.get('interval')
        if type(interval) is not int or interval not in GH_INTERVALS:raise HTTPException(400,'Choose a supported update-check interval.')
        with GH_LOCK:
            state=gh_state()
            state['interval']=interval
            rec.write(GH_FILE,state)
            return github(user)

    def exports():
        return {p.name:p for p in EXPORT.iterdir() if p.is_file() and p.suffix in ('.zip','.pvb') and not p.is_symlink()}

    @app.get('/api/maintenance/status')
    def status(user=Depends(guard)):
        state=dict(STATE)
        if not state and rec.RESULT.exists():state=json.loads(rec.RESULT.read_text())
        if state.get('owner')!=user:state.pop('token',None)
        state['exports']=[dict(name=p.name,size=p.stat().st_size) for p in sorted(exports().values(),reverse=True)]
        return state

    @app.get('/api/maintenance/usb')
    def usb(user=Depends(guard)):
        return [dict(key=k,name=p.name,size=p.stat().st_size) for k,p in usb_sources(roots).items()]

    @app.get('/api/maintenance/download/{name}')
    def download(name:str,u=Depends(admin)):
        p=exports().get(name)
        if not p or u.get('must_change'):raise HTTPException(404)
        return FileResponse(p,filename=name,headers={'Cache-Control':'no-store'})

    def idle():
        if STATE.get('busy') or rec.JOB.exists() or rec.ACTIVE.exists():raise HTTPException(409,'Maintenance already in progress.')

    @app.post('/api/maintenance/chunk')
    async def chunk(req:Request,offset:int,token:str,user=Depends(guard)):
        raw=await req.body()
        if not 0<len(raw)<=8*1024**2:raise HTTPException(400,'Invalid chunk.')
        with LOCK:
            idle()
            if offset==0:
                STATE.clear()
                STATE.update(owner=user,upload=token_hex(20))
                incoming.unlink(missing_ok=True)
            if STATE.get('owner')!=user or not STATE.get('upload') or (offset and (STATE.get('upload')!=token or incoming.stat().st_size!=offset)):
                raise HTTPException(409,'Upload interrupted. Select the file again.')
            if shutil.disk_usage(ROOT).free<len(raw)+RESERVE:raise HTTPException(400,'Not enough free space.')
            with incoming.open('ab') as f:f.write(raw)
            return {'token':STATE['upload']}

    def run(action,data,user):
        out={}
        try:
            with tempfile.TemporaryDirectory(dir=WORK) as tmp:
                folder=Path(tmp)
                if action in ('backup','clean'):
                    file=folder/'export'
                    suffix='.pvb' if action=='backup' else '.zip'
                    if action=='backup':make_backup(file,data.get('password'),version,folder)
                    else:clean_install(file,version)
                    name='PhotoView-'+action+'-'+version+time.strftime('-%Y%m%d-%H%M%S')+suffix
                    destination=data.get('destination','local') if action=='backup' else 'local'
                    if destination=='local':
                        file.rename(EXPORT/name)
                        out=dict(message='Ready to download · '+name)
                    else:
                        with LOCK:STATE['message']='Saving and verifying encrypted backup…'
                        location=cloud_backup(file,name) if destination=='google' else copy_backup(file,name,destination)
                        out=dict(message='Backup verified · '+location)
                        if audit_event:audit_event(user,'backup_completed',location)
                else:
                    clear_stage()
                    package=folder/'package'
                    expected=None
                    if data.get('github'):
                        with LOCK:STATE.update(message='Connecting to GitHub…')
                    if action=='update' and data.get('github'):expected=gh_download(package,data['github'])
                    elif data.get('usb'):
                        source=usb_sources(roots).get(data['usb'])
                        check(source and source.suffix.lower()==('.pvu' if action=='update' else '.pvb'),'USB file unavailable. Scan again.')
                        space(source.stat().st_size)
                        with os.fdopen(os.open(source,os.O_RDONLY|os.O_NOFOLLOW),'rb') as src,package.open('xb') as dst:shutil.copyfileobj(src,dst,1024*1024)
                    else:incoming.rename(package)
                    if action=='update':
                        if expected:
                            with LOCK:STATE.update(percent=None,message='Download complete · Checking signature and version…')
                        target=verify_release(package)
                        check(expected is None or target==expected,'Signed version differs from the GitHub release.')
                        check(number(target)>number(version),'This update is not newer than the installed version.')
                        space((ROOT/'photoview.db').stat().st_size+25000000)
                        unpack_release(package,rec.NEW)
                        job=dict(restore=False,code=True,version=target,summary='Verified release v'+target)
                    else:job=stage_backup(package,data.get('password'),folder,version)
                    out=dict(message=job['summary'],job=job,token=token_hex(20),owner=user,release=data.get('github') if action=='update' else None)
        except Exception as exc:
            if action in ('restore','update'):shutil.rmtree(rec.NEW,ignore_errors=True)
            out={'message':('Could not complete · '+(str(exc)[:200] if isinstance(exc,(ValueError,OSError,zipfile.BadZipFile)) else 'Check the package, password and free space.'))}
        finally:
            if action=='update' and audit_event:
                try:audit_event(user,'update_verified' if out.get('job') else 'update_failed',str(out.get('message',''))[:300])
                except Exception:pass # Logging must not prevent recovery or package cleanup.
            with LOCK:STATE.clear();STATE.update(out,github=bool(data.get('github')))
        if action=='update' and data.get('github'):gh_apply_verified(version)

    threading.Thread(target=gh_loop,args=(version,run),daemon=True,name='github-check').start()

    @app.post('/api/maintenance/action')
    def action(data:dict,user=Depends(guard)):
        op=data.get('action')
        with LOCK:
            idle()
            if op=='delete':
                path=exports().get(data.get('name'))
                if not path:raise HTTPException(404)
                path.unlink()
                return {'ok':True}
            if op in ('apply','cancel'):
                if not STATE.get('job') or STATE.get('owner')!=user or not data.get('token') or data['token']!=STATE.get('token'):raise HTTPException(409,'Verify the package again.')
                if op=='cancel':
                    clear_stage();STATE.clear();return {'ok':True}
                job=STATE['job']
                if data.get('confirm')!=('RESTORE' if job['restore'] else 'UPDATE'):raise HTTPException(400,'Confirmation does not match.')
                if not os.environ.get('PHOTOVIEW_MANAGED'):raise HTTPException(409,'Service recovery hooks are required.')
                rec.write(rec.JOB,job)
                STATE.clear();STATE.update(busy=True,message='Restarting PhotoView…')
                threading.Timer(1.5,os._exit,args=(75,)).start()
                return {'restart':True}
            if op not in ('backup','restore','update','clean'):raise HTTPException(400,'Unknown task.')
            if op in ('restore','update') and not data.get('usb') and not (op=='update' and data.get('github')):
                if not STATE.get('upload') or STATE['upload']!=data.get('token') or STATE['owner']!=user:raise HTTPException(409,'Upload the file first.')
            STATE.clear();STATE.update(busy=True,github=bool(data.get('github')),message={'backup':'Creating encrypted backup…','clean':'Building clean installer…','update':'Verifying release…','restore':'Checking and staging backup…'}[op])
            threading.Thread(target=run,args=(op,data,user),daemon=True).start()
            return {'ok':True}

def panel(version,restart_html=''):
    return r"""<h2>Maintenance</h2>
<style>
#m-cloud .cloud-head,#m-cloud .cloud-controls{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
#maint #m-cloud .cloud-head h3{margin:0 auto 0 0}
#maint #m-cloud .cloud-controls{align-items:flex-end}
#maint #m-cloud .cloud-controls label{margin:0;min-width:0}
#maint #m-client{display:block;margin-top:6px;width:min(310px,100%);box-sizing:border-box}
#maint #m-cloud-guide{background:var(--surface,#192433);color:var(--text,#edf2f8);border:1px solid var(--line,#40546a);max-width:min(540px,84vw);border-radius:14px;padding:22px;line-height:1.55}
#m-cloud-guide::backdrop{background:#0009}
#m-cloud-guide li{margin-bottom:8px}
#maint{max-width:1000px}#maint [hidden]{display:none!important}
#maint [role=tablist]{display:flex;flex-flow:row nowrap;gap:4px;margin:12px 0 0;max-width:100%;overflow-x:auto;overscroll-behavior-x:contain;scrollbar-width:thin;border-bottom:1px solid var(--line)}
#maint [role=tab]{flex:1 0 0;min-width:max-content;white-space:nowrap;border:1px solid var(--line);border-radius:9px 9px 0 0;padding:10px 12px;margin:0;font-weight:600}
#maint [role=tab]:focus-visible{outline:2px solid currentColor;outline-offset:-4px}
#maint [role=tab][aria-selected=false]{background:var(--field);color:var(--text)}
#maint [role=tab][aria-selected=true]{background:var(--accent);color:var(--ink);font-weight:700}
#maint [role=tabpanel]{margin-top:0;border-top-left-radius:0}
#maint #m-methods{margin:0 0 16px;gap:6px;border:0}
#maint #m-methods button{flex:0 1 150px;border-radius:8px;padding:8px 16px}
#m-password-alert{position:fixed;inset:0;margin:auto;width:min(400px,90vw);box-sizing:border-box;border:1px solid var(--line);border-radius:16px;background:var(--surface);color:var(--text);padding:24px;text-align:center}
#m-password-alert::backdrop{background:#050b15a8}
#m-downloads:has(#m-files:empty){display:none}
#m-notes{margin-top:24px;padding-top:18px;border-top:1px solid var(--line)}
#m-notes dl{display:grid;grid-template-columns:auto 1fr;gap:9px 20px;font-size:14px;line-height:1.5}
#m-notes dt{font-weight:600}#m-notes dd{margin:0;color:var(--sub)}
@media(max-width:640px){#m-notes dl{display:block}#m-notes dt{margin-top:12px}}
#maint button[aria-pressed=false],#maint .quiet{background:transparent;border:1px solid var(--line);color:var(--text)}
#maint article,#maint aside{display:block;position:static;width:auto;background:var(--field);padding:18px;border-radius:14px;border:1px solid var(--line);margin:14px 0;overflow-wrap:anywhere}
#maint h3{margin:0 0 8px}#maint input,#maint select{max-width:100%;box-sizing:border-box}
#maint label{display:block;margin:12px 0}#maint .file{display:flex;align-items:center;flex-wrap:wrap;gap:12px;border-bottom:1px solid var(--line);padding:12px 0}
#maint .file a{flex:1;overflow-wrap:anywhere}#maint p{line-height:1.5}
</style>
<div id="maint"><span>Installed vVERSION_NUMBER · FREE_SPACE GB free on the Pi</span> <a href="/api/maintenance/health" target="_blank" rel="noopener">View health log</a>
<div role="tablist" aria-label="Maintenance tasks"><button type="button" role="tab" id="m-tab-update" data-page="update" aria-controls="m-task-panel" aria-selected="true" tabindex="0">Updates</button><button type="button" role="tab" id="m-tab-backup" data-page="backup" aria-controls="m-task-panel" aria-selected="false" tabindex="-1">Full backup</button><button type="button" role="tab" id="m-tab-cloud" data-page="cloud" aria-controls="m-task-panel" aria-selected="false" tabindex="-1">Google Drive backup</button><button type="button" role="tab" id="m-tab-restore" data-page="restore" aria-controls="m-task-panel" aria-selected="false" tabindex="-1">Restore</button><button type="button" role="tab" id="m-tab-clean" data-page="clean" aria-controls="m-task-panel" aria-selected="false" tabindex="-1">Clean install</button><button type="button" role="tab" id="m-tab-keys" data-page="keys" aria-controls="m-task-panel" aria-selected="false" tabindex="-1">Signing keys</button></div>
<article id="m-task-panel" role="tabpanel" aria-labelledby="m-tab-update"><div id="m-update">
<div id="m-methods" role="tablist" aria-label="Update source">
<button type="button" role="tab" id="m-github-tab" aria-selected="true" aria-controls="m-github-panel">GitHub</button>
<button type="button" role="tab" id="m-usb-tab" aria-selected="false" aria-controls="m-usb-panel" tabindex="-1">USB</button>
</div>
<div role="tabpanel" id="m-github-panel" aria-labelledby="m-github-tab"><h3>GitHub updates</h3>
<label>Public GitHub repository <input data-lpignore="true" id="m-repo" placeholder="owner/repository" style="width:min(100%,26rem)"></label>
<p><label><input data-lpignore="true" type="checkbox" id="m-auto" checked> Check automatically for stable releases</label></p>
<label>Check for updates every <select data-lpignore="true" id="m-interval" disabled><option value="1800">30 minutes</option><option value="3600">1 hour</option><option value="21600">6 hours</option><option value="86400" selected>1 day</option><option value="604800">1 week</option></select></label>

<p><label><input data-lpignore="true" type="checkbox" id="m-install"> Automatically install verified updates</label></p>
<button id="m-check" class="quiet">Check now</button> <span id="m-interval-status" role="status"></span>
<p id="m-ghstate" role="status"></p>
<button id="m-get" hidden>Download and verify</button>
</div><div role="tabpanel" id="m-usb-panel" aria-labelledby="m-usb-tab" hidden><h3>USB or local update</h3></div></div>
<div id="m-backup" hidden><h3>Full encrypted backup</h3><label>Save encrypted backup to <select id="m-destination"><option value="local">This Pi · download afterwards</option></select></label>
<button type="button" class="quiet" id="m-rescan">Refresh drives</button>
<small id="m-storage" role="status"></small>
</div>
<div id="m-cloud" hidden>
<div class="cloud-head"><h3>Google Drive backup</h3><button type="button" class="quiet" id="m-guide-open" aria-haspopup="dialog">Read me</button></div>
<dialog id="m-cloud-guide" aria-labelledby="m-guide-title"><h3 id="m-guide-title">Connect your Google Drive</h3>
<ol><li>In the <a href="https://console.cloud.google.com/auth/clients" target="_blank" rel="noopener">Google Cloud project</a> with Drive API enabled, configure the consent screen and add your account as a test user if needed.</li>
<li>Create an OAuth client for <strong>TVs and Limited Input devices</strong> and download its JSON. Use a trusted HTTPS connection. Keep the file private.</li><li>Choose the JSON file here and select Connect. Open the Google link, enter the code and approve access.</li>
<li>Enter and repeat a backup password of at least 12 characters. Keep it safe for restore.</li></ol>

<p>Encrypted backups go to My Drive / PhotoView Backups. This Pi stores a separate authorisation for files created by PhotoView. Disconnecting leaves existing backups and family photo imports untouched.</p>
<form method="dialog"><button autofocus>Close</button></form></dialog>
<p id="m-cloud-state" role="status">Checking connection…</p>
<div id="m-cloud-setup" hidden>
<div class="cloud-controls"><label>OAuth client JSON<input id="m-client" type="file" accept=".json" data-lpignore="true"></label>
<button id="m-connect" type="button">Connect Google Drive</button></div>
<p id="m-code" hidden>Open <a target="_blank" rel="noopener" id="m-google-url"></a> and enter <strong id="m-user-code"></strong> to authorise this Pi.</p></div>
<button type="button" class="quiet" id="m-disconnect" hidden>Disconnect</button></div>
<div id="m-clean" hidden><h3>Set up another Raspberry Pi</h3></div>
<div id="m-restore" hidden><h3>Restore a full backup</h3></div>
<div id="m-keys" hidden>RELEASE_KEYS_CONTENT</div>
<div id="m-source"><label>USB file <select data-lpignore="true" id="m-usb"><option value="">Choose a file on this computer</option></select></label><button class="quiet" id="m-scan">Scan USB</button> <span id="m-found" role="status"></span><br>
<input data-lpignore="true" type="file" id="m-file"></div>
<div id="m-secret" hidden><label>Backup password <input data-lpignore="true" type="password" autocomplete="new-password" id="m-pass" placeholder="12 or more characters"></label>
<label id="m-repeat">Repeat password <input data-lpignore="true" type="password" autocomplete="new-password" id="m-pass2"></label>
<label style="display:flex;align-items:center;gap:8px;width:fit-content;cursor:pointer"><input data-lpignore="true" type="checkbox" id="m-reveal" style="width:1.15rem;height:1.15rem;margin:0"> Show password</label>

</div>
<p id="m-action"><button id="m-run">Verify update</button></p>
<dialog id="m-password-alert" role="alertdialog" aria-labelledby="m-alert-title" aria-describedby="m-alert-text">
<h3 id="m-alert-title">Backup password required</h3>
<p id="m-alert-text">Please enter a password to continue with the backup.</p>
<form method="dialog"><button autofocus>OK</button></form></dialog></article>
<div id="m-feedback"><progress id="m-progress" aria-label="Update progress" style="width:100%;accent-color:var(--accent)" max="100" hidden></progress><p id="m-note" role="status"></p><p id="m-error" role="alert" class="status-error"></p>
<article id="m-review" hidden><h3 id="m-title"></h3><p id="m-warning"></p><label id="m-label"></label><input data-lpignore="true" id="m-confirm" autocomplete="off"> <button id="m-apply">Apply and restart</button> <button class="quiet" id="m-cancel">Cancel</button></article></div><div id="m-home"></div>
<div id="m-downloads"><h3>Downloads on this Pi</h3><div id="m-files"></div></div>
RESTART_CONTENT<section id="m-notes" aria-labelledby="m-notes-title">
<h3 id="m-notes-title">Maintenance notes</h3>
<dl>
<dt>Restart</dt><dd>Finish USB imports and maintenance tasks first. Restarting PhotoView keeps your photos, settings and sign-in.</dd>
<dt>Video uploads</dt><dd>Set 1–5120 MB (5 GB) per video for Import → Upload. Photos have a separate 25 MB limit.</dd>
<dt>GitHub</dt><dd>Settings save automatically. Check now looks for a release immediately. Scheduled checks run while PhotoView is running. Clear the repository to disconnect.</dd>
<dt>Automatic updates</dt><dd>Verified stable releases restart PhotoView when installed. Failed releases need a manual retry.</dd>
<dt>USB and local files</dt><dd>Choose a signed .pvu update or a trusted .pvb backup on this computer, or scan the top level of a FAT or exFAT drive. Updates keep your albums, accounts and settings.</dd>
<dt>Full backup</dt><dd>Use HTTPS on a trusted network. Keep the password safe. It cannot be recovered. Backups include the app, accounts, settings, media, pending uploads, music, people, events, logs and mailbox credentials. Wi-Fi, OS and TLS certificates stay on the Pi.</dd>
<dt>Restore</dt><dd>Save a current backup first. Restoring replaces the library, accounts and settings. Use the original backup password and sign in again afterwards. Newer software is retained.</dd>
<dt>Clean install</dt><dd>The installer includes Python packages and face models for a matching Pi OS setup. It excludes personal data. Follow START HERE.txt on the new Pi.</dd>
<dt>Signing keys</dt><dd>Only add trusted public keys after comparing fingerprints. Never enter a private key. Added keys apply to this Pi. Built-in keys and signature checks remain in place.</dd>
<dt>Downloads</dt><dd>Keep copies of your backup and installer off the Pi. Removing a download here leaves the library intact.</dd>
</dl></section></div>
<script>(()=>{
const el=id=>document.getElementById('m-'+id),buttons=[...document.querySelectorAll('#maint [data-page]')];
let mode='',token='',timer,working=false,staged=false,restarting=false;
const names={update:'Verify update',backup:'Create encrypted backup',cloud:'Back up to Google Drive',restore:'Check backup',clean:'Create clean installer'};
let cloudReady=false,pairTimer;
function cloudView(){
 if(mode!=='cloud')return;
 el('secret').hidden=el('action').hidden=!cloudReady;
 el('cloud-setup').hidden=cloudReady;
 el('disconnect').hidden=!cloudReady;
 el('cloud-state').textContent=cloudReady?'Connected · My Drive / PhotoView Backups':el('code').hidden?'Not connected':'Waiting for Google authorisation…';
}
async function refreshTargets(){
 const old=el('destination').value;
 try{
 const x=await api('destinations');
 cloudReady=x.google;
 const options=[new Option('This Pi · download afterwards','local')];
 for(const t of x.mounts){
 const opt=new Option(t.label+(t.readonly?' (read-only)':''),t.id);opt.disabled=t.readonly;options.push(opt)
 }
 el('destination').replaceChildren(...options);el('destination').value=old;
 el('storage').textContent=!el('destination').value?'Destination changed. Choose again.':x.mounts.length?'':'No mounted USB or NAS drives found.';
 cloudView()
 }catch(e){el('storage').textContent=e.message;if(mode==='cloud')el('cloud-state').textContent=e.message}
}
el('guide-open').onclick=()=>el('cloud-guide').showModal();
el('rescan').onclick=refreshTargets;
async function pair(data){
 clearTimeout(pairTimer);
 try{
 const x=await api('cloud',data);
 if(x.code){
 const url=new URL(x.url);
 if(url.protocol!=='https:'||!url.hostname.endsWith('.google.com'))throw Error('Unexpected Google address.');
 el('google-url').href=url.href;el('google-url').textContent=url.href;
 el('user-code').textContent=x.code;el('code').hidden=false;cloudView();
 }
 if(x.interval){pairTimer=setTimeout(()=>pair({op:'poll'}),1000*x.interval);return}
 cloudReady=x.connected;el('code').hidden=true;cloudView();
 }catch(e){el('cloud-state').textContent=e.message;el('code').hidden=true}
}
el('connect').onclick=async()=>{
 if(location.protocol!=='https:'){el('cloud-state').textContent='Open PhotoView over HTTPS.';return}
 try{
 const file=el('client').files[0];if(!file||file.size>16384)throw Error();
 const {installed}=JSON.parse(await file.text());el('client').value='';
 if(!installed?.client_id||!installed.client_secret)throw Error();
 await pair({op:'start',client:{client_id:installed.client_id,client_secret:installed.client_secret}})
 }catch{el('cloud-state').textContent='Select the downloaded OAuth client JSON for TVs and Limited Input devices.'}
};
el('disconnect').onclick=()=>{if(confirm('Remove backup access from this Pi? Your Drive files will stay.'))pair({op:'disconnect'})};
function revealPassword(visible){
 el('reveal').checked=visible;
 for(const id of ['pass','pass2'])el(id).type=visible?'text':'password';
}
el('reveal').onchange=()=>revealPassword(el('reveal').checked);
window.addEventListener('pagehide',()=>revealPassword(false));
const methods=[el('github-tab'),el('usb-tab')];
let usbMode=false,missingField;
function updateSource(usb){
 usbMode=usb;
 methods.forEach((button,i)=>{
  const selected=i===Number(usb);
  button.setAttribute('aria-selected',String(selected));button.tabIndex=selected?0:-1;
  document.getElementById(button.getAttribute('aria-controls')).hidden=!selected;
 });
 el('source').hidden=mode!=='restore'&&!(mode==='update'&&usb);
 el('action').hidden=mode==='keys'||(mode==='update'&&!usb);
}
methods.forEach((button,i)=>{
 button.onclick=()=>updateSource(i===1);
 button.onkeydown=e=>{
  if(working||staged||!['ArrowRight','ArrowLeft','Home','End'].includes(e.key))return;
  e.preventDefault();
  const next=e.key==='Home'?0:e.key==='End'?1:1-i;
  methods[next].click();methods[next].focus();
 };
});
el('password-alert').onclose=()=>missingField?.focus();
function show(page){
 revealPassword(false);
 mode=page;if(page==='backup'||page==='cloud')refreshTargets();
 for(const b of buttons){const selected=b.dataset.page===page;b.setAttribute('aria-selected',String(selected));b.tabIndex=selected?0:-1;el(b.dataset.page).hidden=!selected}
 el('task-panel').setAttribute('aria-labelledby','m-tab-'+page);
 el('secret').hidden=!['backup','restore'].includes(page);el('repeat').hidden=!['backup','cloud'].includes(page);
 updateSource(usbMode);cloudView();el('file').accept=page==='update'?'.pvu':'.pvb';
 el('file').value=el('pass').value=el('pass2').value=el('error').textContent='';
 el('usb').replaceChildren(new Option('Choose a file on this computer',''));el('file').disabled=false;el('found').textContent='';
 el('run').textContent=names[page]||'';el('run').hidden=page==='keys';
 el('feedback').hidden=el('downloads').hidden=page==='keys';el('downloads').hidden=page==='keys'||page==='cloud';
}
async function api(path,data){
 const headers={'X-PhotoView':'maintenance'};
 const opts={headers,cache:'no-store',signal:AbortSignal.timeout(45000),keepalive:path==='github/interval'||(path==='github'&&data?.check===false)};
 if(data!==undefined){opts.method='POST';if(data instanceof Blob)opts.body=data;else{headers['Content-Type']='application/json';opts.body=JSON.stringify(data)}}
 const r=await fetch('/api/maintenance/'+path,opts);
 if(r.status===401){location.href='/account/login';throw Error('Sign in again.')}
 const result=await r.json();if(!r.ok)throw Error(result.detail||'Request failed');return result;
}
let release='';
function renderGitSchedule(s){
 el('interval').value=String(s.interval||86400);el('interval').disabled=!s.auto;
 el('ghstate').textContent=[s.message,s.latest?'v'+s.latest:'',s.checked?'Last checked '+new Date(s.checked*1000).toLocaleString():'',s.auto&&s.checked?'Next automatic check around '+new Date((s.checked+(s.interval||86400))*1000).toLocaleString():''].filter(Boolean).join(' · ');
}
function renderGit(s){
 el('repo').value=s.repo;el('auto').checked=s.auto;el('install').checked=!!s.install;renderGitSchedule(s);
 release=s.available?s.repo+'@'+s.latest:'';
 el('get').hidden=!release;
 if(!working&&!staged)el('get').textContent=s.install?'Download and install':'Download and verify';
}
const gitFields=['repo','auto','install','interval'],gitStatus=el('interval-status');
let gitSaved=null,gitBusy=false,checkQueued=false,noticeTimer;
function gitLock(busy){
 gitBusy=busy;
 for(const key of gitFields)el(key).disabled=busy;
 el('check').disabled=busy&&!gitSaved;
 if(!busy){el('interval').disabled=el('install').disabled=!el('auto').checked}
}
async function saveGit(check=false){
 if(gitBusy){if(check)checkQueued=true;return}
 const data={repo:el('repo').value.trim(),auto:el('auto').checked,install:el('install').checked,interval:Number(el('interval').value),check};
 gitLock(true);clearTimeout(noticeTimer);el('get').hidden=true;
 gitStatus.textContent=check?'Checking…':'Saving…';
 try{
  gitSaved=await api('github',data);renderGit(gitSaved);
  gitStatus.textContent=check?'':'Saved';
  noticeTimer=setTimeout(()=>gitStatus.textContent='',2500);
 }catch(e){
  checkQueued=false;gitStatus.textContent=e.message;
  if(gitSaved)renderGit(gitSaved);
 }finally{gitLock(false)}
 if(checkQueued){checkQueued=false;saveGit(true)}
}
function loadGit(){
 gitLock(true);
 api('github').then(s=>{gitSaved=s;renderGit(s);gitLock(false);gitStatus.textContent=''}).catch(e=>{gitBusy=false;el('check').disabled=false;gitStatus.textContent=e.message});
}
for(const key of gitFields)el(key).onchange=()=>{
 if(key==='auto'&&!el('auto').checked)el('install').checked=false;
 saveGit();
};
el('repo').onkeydown=e=>{if(e.key==='Enter')el('repo').blur()};
el('check').onclick=()=>gitSaved?saveGit(true):loadGit();
loadGit();
function feedback(github,busy,ready,pct){
 const bar=el('progress');
 el('home').after(el('feedback'));
 bar.hidden=!busy&&!ready;
 if(ready)bar.value=100;else if(Number.isFinite(pct))bar.value=pct;else bar.removeAttribute('value');
 el('get').textContent=github&&ready?'Verified · Ready to install':github&&busy?'Update in progress…':(el('install').checked?'Download and install':'Download and verify');
}
el('get').onclick=async()=>{
 feedback(true,true,false);
 working=true;lock();el('error').textContent='';el('note').textContent='Downloading and verifying…';
 try{await api('action',{action:'update',github:release});await status()}catch(e){fail(e)}
};

function fail(e){el('progress').hidden=true;el('get').textContent='Download and verify';el('error').textContent=e.message;working=false;lock()}
function lock(){for(const b of [...buttons,...methods,el('get'),el('scan'),el('run')])b.disabled=working||staged}
buttons.forEach((b,i)=>{b.onclick=()=>show(b.dataset.page);b.onkeydown=e=>{if(working||staged)return;const n={ArrowRight:(i+1)%buttons.length,ArrowLeft:(i+buttons.length-1)%buttons.length,Home:0,End:buttons.length-1}[e.key];if(n!==undefined){e.preventDefault();buttons[n].click();buttons[n].focus()}}});
el('usb').onchange=()=>el('file').disabled=!!el('usb').value;
el('scan').onclick=async()=>{
 try{
 const items=(await api('usb')).filter(f=>f.name.toLowerCase().endsWith(el('file').accept));
 el('usb').replaceChildren(new Option('Choose a file on this computer',''),...items.map(f=>new Option(f.name,f.key)));
 el('found').textContent=items.length?items.length+' matching files':'No matching files on mounted drives.';
 if(items.length)el('usb').selectedIndex=1;el('usb').onchange()
 }catch(e){fail(e)}
};
function pollStatus(){status().catch(e=>{if(restarting)timer=setTimeout(pollStatus,1500);else fail(e)})}
async function status(){
 clearTimeout(timer);
 const s=await api('status');working=!!s.busy;token=s.token;staged=!!token;lock();
 if(s.busy&&s.message?.includes('Restarting PhotoView'))restarting=true;
 if(restarting&&!working){location.reload();return}
 el('note').textContent=[s.at,s.message].filter(Boolean).join(' · ');el('review').hidden=!staged;
 feedback(s.github,working,staged,s.percent);
 if(staged){
 const restore=s.job.restore;
 el('title').textContent=(restore?'Restore':'Update')+' · v'+s.job.version;
 el('warning').textContent=restore?'This replaces the current library and accounts. Only proceed with a trusted backup.':'Ready to install. Enter UPDATE below and select Apply and restart, or cancel to unlock the download. Keep the Pi powered on.';
 el('label').textContent='Type '+(restore?'RESTORE':'UPDATE')+' to confirm';el('confirm').value='';
 }
 el('files').replaceChildren();
 for(const f of s.exports){
 const row=document.createElement('div'),a=document.createElement('a'),del=document.createElement('button');
 row.className='file';a.textContent=f.name+' · '+(f.size/1048576).toFixed(1)+' MB';a.href='/api/maintenance/download/'+encodeURIComponent(f.name);
 del.className='quiet';del.textContent='Remove';del.disabled=working;
 del.onclick=async()=>{if(confirm('Remove '+f.name+' from this Pi?'))try{await api('action',{action:'delete',name:f.name});await status()}catch(e){fail(e)}};
 row.append(a,del);el('files').append(row);
 }
 if(working||(staged&&s.github&&el('install').checked))timer=setTimeout(pollStatus,s.github?350:2000)
}
el('run').onclick=async()=>{
 if(working||staged||(mode==='update'&&!usbMode))return;
 if((mode==='backup'||mode==='cloud')&&(!el('pass').value.trim()||!el('pass2').value)){
  missingField=el('pass').value.trim()?el('pass2'):el('pass');
  el('alert-text').textContent=missingField===el('pass')?'Please enter a password to continue with the backup.':'Please repeat your password to continue with the backup.';
  el('error').textContent='';el('password-alert').showModal();return;
 }
 working=true;lock();el('error').textContent='';
 try{
 const data={action:mode==='cloud'?'backup':mode};
 if(data.action==='backup'){
  data.destination=mode==='cloud'?'google':el('destination').value;
  if(!data.destination)throw Error('Choose a backup destination.');
  if(data.destination==='google'&&!cloudReady)throw Error('Connect Google Drive before backing up.');
 }
 if(!el('secret').hidden){
 revealPassword(false);
 data.password=el('pass').value;
 if(data.password.length<12)throw Error('Enter at least 12 characters.');
 if((mode==='backup'||mode==='cloud')&&data.password!==el('pass2').value)throw Error('Passwords do not match.');
 }
 if(!el('source').hidden){
 data.usb=el('usb').value;
 if(!data.usb){
 const file=el('file').files[0];if(!file?.size||!file.name.toLowerCase().endsWith(el('file').accept))throw Error('Choose a '+el('file').accept+' file first.');
 const size=4*1024*1024;
 for(let offset=0;offset<file.size;offset+=size){
 el('note').textContent='Uploading '+Math.floor(100*offset/file.size)+'%';
 const r=await api('chunk?offset='+offset+'&token='+(data.token||''),file.slice(offset,offset+size));data.token=r.token;
 }
 }
 }
 await api('action',data);el('pass').value=el('pass2').value='';await status()
 }catch(e){fail(e)}
};
for(const action of ['apply','cancel'])el(action).onclick=async()=>{
 try{
 const result=await api('action',{action,token,confirm:el('confirm').value});
 if(result.restart){feedback(false,true,false);el('review').hidden=true;el('note').textContent='Restarting PhotoView. Sign in again and check Maintenance for the result.';setTimeout(()=>location.href='/account/login',18000)}
 else await status()
 }catch(e){fail(e)}
};
show(location.hash==='#cloud'?'cloud':location.hash==='#backup'?'backup':'update');status().catch(fail);
})();</script>""".replace('VERSION_NUMBER',version).replace('FREE_SPACE',f'{shutil.disk_usage(ROOT).free/1024**3:.1f}').replace('RELEASE_KEYS_CONTENT',RELEASE_KEYS_PANEL).replace('RESTART_CONTENT',restart_html)

RELEASE_KEYS_PANEL=r'''<section id="release-key-panel" class="settings-card"><h2>Release signing keys</h2>
<button id="release-keys-readme" type="button" aria-haspopup="dialog" aria-controls="release-keys-guide">Read me</button>
<dialog id="release-keys-guide" aria-labelledby="release-keys-guide-title" style="width:min(780px,94vw);max-height:85vh;overflow:auto;background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:16px;padding:24px;line-height:1.65">
<form method="dialog" style="float:right"><button aria-label="Close signing key instructions">Close</button></form>
<h2 id="release-keys-guide-title">Release signing keys — Read me</h2>
<p>A public verification key lets PhotoView check that an update was signed by your trusted maintainer. The matching private signing key stays on the maintainer’s PC. A GitHub access token is for uploading releases and is not a signing or verification key.</p>
<h3>Add a public key on this Pi</h3>
<ol><li>Get the maintainer’s <strong>public</strong> Ed25519 key, usually a <code>.pub</code> file containing one line beginning <code>ssh-ed25519</code>. Do not use a private key or GitHub token.</li><li>Sign in as an administrator over HTTPS and open <strong>Maintenance → Release signing keys</strong>.</li><li>Check the built-in and additional fingerprints first. If the required key is already listed, no addition is needed.</li><li>Paste the public key into <strong>Additional public verification key</strong> and click <strong>Check public key</strong>.</li><li>Compare the displayed fingerprint with the fingerprint supplied by your trusted maintainer. If it differs, stop and check the key.</li><li>Click <strong>Trust this public key</strong> and confirm. Check that the fingerprint now appears as an additional key.</li></ol>
<p>Only add keys you trust: this authorizes updates signed by their matching private keys. The page rejects private keys. It supports up to ten additional public keys, and each Pi has its own trusted-key settings.</p>
<h3>Update an existing Pi that already has this section</h3>
<ol><li>Create and save a backup. Finish or cancel any pending update, restore or upload.</li><li>If the new release uses a different signing key, add its public key using the steps above <strong>before</strong> trying to verify the update.</li><li>Under <strong>Maintenance → Updates</strong>, use <strong>Check now</strong> and <strong>Download and verify</strong>, or choose the signed <code>.pvu</code> file from your computer or USB.</li><li>Review the verified version, enter <strong>UPDATE</strong> and click <strong>Apply and restart</strong>. After restart, check the installed version and slideshow.</li></ol>
<h3>Older Pi without the signing-keys section</h3>
<p>Versions before 0.9.33.95 need a one-time migration to trust the 2026-12 key. They cannot install that new-key update automatically until the public key has been added. Follow the <a href="https://github.com/Wilhelm-Integration/PhotoView-Updates/blob/main/release-tools/README.md" target="_blank" rel="noopener noreferrer">existing-Pi migration guide ↗</a>.</p>
<ol><li>Back up the Pi. Download and review <code>PhotoView-trust-release-key-2026-12.py</code> from the trusted release page.</li><li>Use the Pi terminal as its PhotoView service user. Follow the guide to stop PhotoView, run the script against the correct application folder with the published fingerprint, then start PhotoView again.</li><li>The script backs up the maintenance module, adds only the public key, and retains the old key and signature checks. Then install the signed update through Maintenance.</li></ol>
<p>Do not reinstall over an existing library to perform this migration. If the script reports an unexpected key or pending operation, resolve that issue using the guide. Always start PhotoView again after the migration attempt.</p>
<h3>2026-12 PhotoView key</h3>
<p>Expected public fingerprint:</p><p><code style="overflow-wrap:anywhere">SHA256:XGKss6k6fVvDkYj9OwJvy4ZV5cMGMnqMzB3WoEjxFfU</code></p>
<p>Fresh installers from 0.9.33.95 already trust this key. If it is listed as a built-in key, this Pi has already completed the required trust change.</p>
<h3>Remove a key or troubleshoot</h3>
<ul><li><strong>Remove</strong> is available for additional keys. Removing one prevents future verification of packages signed only by that key. Built-in keys are retained for existing releases and backups.</li><li><strong>Signature rejected:</strong> check the release’s expected fingerprint and the Pi’s trusted list. Download the package again from the trusted release page if needed. Never disable verification.</li><li><strong>Maintenance in progress:</strong> finish or cancel the staged update, restore or upload before changing keys.</li><li><strong>Fingerprint check unavailable:</strong> open PhotoView over HTTPS in a supported browser.</li><li><strong>Moving to another Pi:</strong> additional keys are device-local. Keep copies of the public keys and their trusted fingerprints for recovery; the new Pi may need them added separately.</li></ul>
<p><a href="https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/latest" target="_blank" rel="noopener noreferrer">Installer and update downloads ↗</a> · <a href="https://github.com/Wilhelm-Integration/PhotoView-Updates/blob/main/release-tools/README.md" target="_blank" rel="noopener noreferrer">Migration guide ↗</a> · <a href="https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/download/v0.9.33.95/PhotoView-release-key-2026-12.pub" target="_blank" rel="noopener noreferrer">2026-12 public key ↗</a></p>
<form method="dialog"><button>Close signing key instructions</button></form></dialog>
<script>(()=>{const dialog=document.getElementById('release-keys-guide'),button=document.getElementById('release-keys-readme');button.onclick=()=>dialog.showModal();dialog.addEventListener('close',()=>button.focus())})();</script>

<div id="release-key-list"></div><label for="release-key-input">Additional public verification key</label><br>
<textarea data-lpignore="true" id="release-key-input" rows="3" style="width:100%;max-width:48rem" placeholder="ssh-ed25519 AAAA…" spellcheck="false" autocomplete="off"></textarea>

<button type="button" id="release-key-inspect">Check public key</button><p id="release-key-preview" role="status"></p>
<button type="button" id="release-key-add" hidden>Trust this public key</button><p id="release-key-result" role="status"></p>

</section><script>(()=>{
const list=document.getElementById('release-key-list'),input=document.getElementById('release-key-input'),inspect=document.getElementById('release-key-inspect'),add=document.getElementById('release-key-add'),preview=document.getElementById('release-key-preview'),message=document.getElementById('release-key-result');let checked='';
async function request(path='',body){const r=await fetch('/api/maintenance/release-keys'+path,{method:body?'POST':'GET',headers:{'X-PhotoView':'maintenance',...(body?{'Content-Type':'application/json'}:{})},...(body?{body:JSON.stringify(body)}:{})});const x=await r.json();if(!r.ok)throw Error(x.detail||'Could not update trusted keys');return x}
function render(keys){list.replaceChildren();for(const key of keys){const row=document.createElement('p'),label=document.createElement('strong'),code=document.createElement('code');label.textContent=key.builtin?'Built-in key · ':'Additional key · ';code.textContent=key.fingerprint;code.style.overflowWrap='anywhere';row.append(label,code);if(!key.builtin){const remove=document.createElement('button');remove.type='button';remove.textContent='Remove';remove.style.marginLeft='10px';remove.onclick=async()=>{if(!confirm('Stop trusting this additional key? Updates signed only by it will be rejected.'))return;remove.disabled=true;try{render(await request('/remove',{fingerprint:key.fingerprint}));message.textContent='Additional public key removed.'}catch(e){message.textContent=e.message;remove.disabled=false}};row.append(remove)}list.append(row)}}
input.oninput=()=>{checked='';add.hidden=true;preview.textContent=''};
inspect.onclick=async()=>{checked='';add.hidden=true;try{const value=input.value.trim(),parts=value.split(/\s+/);if(parts[0]!=='ssh-ed25519'||parts.length<2||value.includes('PRIVATE')||/[\r\n]/.test(value))throw Error('Enter one public ssh-ed25519 key, never a private key.');const blob=Uint8Array.from(atob(parts[1]),c=>c.charCodeAt(0));if(blob.length!==51)throw Error('Invalid Ed25519 public key.');const digest=new Uint8Array(await crypto.subtle.digest('SHA-256',blob));const fp='SHA256:'+btoa(String.fromCharCode(...digest)).replace(/=+$/,'');preview.textContent='Fingerprint: '+fp+' — compare this with the maintainer’s published fingerprint.';checked=parts.slice(0,2).join(' ');add.hidden=false}catch(e){preview.textContent=e.message}};
add.onclick=async()=>{if(!checked)return;if(!confirm('Trust this public key for PhotoView updates? Only continue if its fingerprint matches your maintainer’s key.'))return;add.disabled=true;try{render(await request('',{public_key:checked}));input.value='';input.oninput();message.textContent='Public verification key trusted. Future updates signed by it can be verified.'}catch(e){message.textContent=e.message}finally{add.disabled=false}};
request().then(render).catch(e=>message.textContent=e.message);
})();</script>'''

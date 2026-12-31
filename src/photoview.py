from contextlib import contextmanager
from pathlib import Path
from html import escape
from secrets import compare_digest, token_urlsafe
from hashlib import pbkdf2_hmac, sha256
from hmac import compare_digest as hmac_compare
from fastapi import FastAPI, Depends, HTTPException, status, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, available_timezones
import ipaddress, json
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
import imaplib
import sqlite3, shutil, zipfile, os, subprocess
import csv, io, mimetypes
import base64, re
import threading, time, asyncio
from urllib.parse import quote

VERSION = "0.9.33.125"
ROOT = Path(__file__).parent
LOW_MEMORY = os.environ.get("PHOTOVIEW_PROFILE", "").strip() == "pi3" or (ROOT/".photoview-profile").is_file() and (ROOT/".photoview-profile").read_text().strip() == "pi3"
BUILD_VERSION = VERSION + ("-light" if LOW_MEMORY else "")
MEDIA = ROOT / "media"
DB = ROOT / "photoview.db"
BACKUPS = ROOT / "backups"
PENDING = ROOT / "pending"
CERTS = ROOT / "certs"
TIME_REQUEST = ROOT / "time-request.json"
TIME_RESULT = Path('/var/lib/photoview-time/result.json')
app = FastAPI(title="PhotoView", version=BUILD_VERSION)
auth = HTTPBasic()
SECTIONS = {"people":("People","Find photos by person."),"events":("Events","Birthdays, anniversaries and special events."),"preview":("Image Preview","Preview and playback."),"database":("Images","Browse folders and choose images."),"import":("Import","Upload media and import USB drives."),"accounts":("Accounts","Admin and view only users."),"playback":("Playback","Choose images, folders, order and timing."),"time":("Time","NTP and timezone settings."),"display":("Display & Sensors","Sleep schedule and sensor settings."),"email":("Email","Inbox and alert email settings."),"network":("Network","Pi network settings."),"security":("Security","HTTP/HTTPS and TLS settings."),"status":("System Status","Health, storage and service status.")}
SECTIONS['email'] = ('Integration', 'Email inbox and WhatsApp group photo sharing.')
METADATA_OVERLAY_FIELDS=('all','filename','capture','dimensions','camera','lens','exposure','gps','file_size','duration','video_codec','frame_rate')


def connect():
    db=sqlite3.connect(DB); db.row_factory=sqlite3.Row; return db

def password_hash(password, salt=None):
    salt=salt or os.urandom(16); digest=pbkdf2_hmac('sha256',password.encode(),salt,240000)
    return salt.hex()+":"+digest.hex()

def verify(password, stored):
    try:
        salt,expected=stored.split(':'); actual=pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),240000).hex(); return hmac_compare(actual,expected)
    except Exception: return False

def sync_birthday_refs(db):
    events={r['id']:r for r in db.execute('SELECT id,name,photo FROM birthdays WHERE kind="birthday" AND photo IS NOT NULL')}
    keys=[r['name'].strip().casefold() for r in events.values()]
    stamps={i:sha256(r['name'].encode()+r['photo']).hexdigest() for i,r in events.items()}
    for link in db.execute('SELECT * FROM birthday_refs').fetchall():
        i=link['event']
        duplicate=i in events and keys.count(events[i]['name'].strip().casefold())>1
        if stamps.get(i)==link['stamp'] and duplicate==(link['issue']=='Duplicate name'):continue
        if link['ref']:
            db.execute('DELETE FROM scan_queue WHERE ref=?',(link['ref'],))
            db.execute('DELETE FROM scan_refs WHERE id=?',(link['ref'],))
        db.execute('DELETE FROM birthday_refs WHERE event=?',(i,))
    for i,r in events.items():
        if db.execute('SELECT 1 FROM birthday_refs WHERE event=?',(i,)).fetchone():continue
        name=r['name'].strip()
        ref=None;issue=''
        existing=db.execute('SELECT id,portrait FROM scan_refs WHERE name=? COLLATE NOCASE',(name,)).fetchone()
        if keys.count(name.casefold())>1:issue='Duplicate name'
        elif existing:
            if existing['portrait']==r['photo']:ref=existing['id']
            else:issue='Using saved reference'
        else:ref=db.execute('INSERT INTO scan_refs(name,portrait) VALUES(?,?)',(name,r['photo'])).lastrowid
        db.execute('INSERT INTO birthday_refs VALUES(?,?,?,?)',(i,ref,stamps[i],issue))

def init_db():
    ROOT.mkdir(parents=True,exist_ok=True); MEDIA.mkdir(exist_ok=True); BACKUPS.mkdir(exist_ok=True); PENDING.mkdir(exist_ok=True)
    TIME_REQUEST.touch(exist_ok=True); os.chmod(TIME_REQUEST,0o600)
    with connect() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='birthdays'").fetchone() and 'frame' not in [r[1] for r in db.execute('PRAGMA table_info(birthdays)')]:
            db.execute("ALTER TABLE birthdays ADD COLUMN frame TEXT DEFAULT ''")
        db.execute('CREATE TABLE IF NOT EXISTS birthday_news(ident INTEGER PRIMARY KEY,dob TEXT,show_age INTEGER,enabled INTEGER,stories TEXT,version TEXT,clipping BLOB)')
        db.execute("CREATE TABLE IF NOT EXISTS birthdays(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,day INTEGER NOT NULL,month INTEGER NOT NULL,year INTEGER,photo BLOB,frame TEXT DEFAULT '')")
        if 'kind' not in [r[1] for r in db.execute('PRAGMA table_info(birthdays)')]:
            db.execute("ALTER TABLE birthdays ADD COLUMN kind TEXT NOT NULL DEFAULT 'birthday'")
        db.execute('CREATE TABLE IF NOT EXISTS person_tags(path TEXT NOT NULL,name TEXT NOT NULL,PRIMARY KEY(path,name))')
        db.execute('CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, email TEXT NOT NULL DEFAULT "", role TEXT NOT NULL, password_hash TEXT NOT NULL, must_change INTEGER NOT NULL DEFAULT 1, alerts INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1)')
        db.execute('CREATE TABLE IF NOT EXISTS web_sessions(token_hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL,credential TEXT NOT NULL,expires_at REAL NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        if db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('web_timeout_minutes','30')").rowcount:
            now=time.time()
            db.execute('UPDATE web_sessions SET expires_at=? WHERE expires_at>?',(now+1800,now))
        db.execute('CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS submissions(id INTEGER PRIMARY KEY, sender TEXT NOT NULL, filename TEXT NOT NULL, stored_name TEXT NOT NULL, state TEXT NOT NULL DEFAULT "pending", received_at TEXT NOT NULL, reviewed_by TEXT NOT NULL DEFAULT "")')
        db.execute('CREATE TABLE IF NOT EXISTS mail_seen(message_id TEXT PRIMARY KEY, received_at TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS usb_imported(content_hash TEXT PRIMARY KEY, filename TEXT NOT NULL, folder TEXT NOT NULL, imported_at TEXT NOT NULL)')
        db.executescript("""
        CREATE TABLE IF NOT EXISTS album_priority(id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS face_boxes(path TEXT NOT NULL,revision TEXT NOT NULL,box TEXT NOT NULL,name TEXT,PRIMARY KEY(path,box));
        CREATE TABLE IF NOT EXISTS birthday_refs(event INTEGER PRIMARY KEY,ref INTEGER,stamp TEXT,issue TEXT);
        CREATE TABLE IF NOT EXISTS scan_refs(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT UNIQUE NOT NULL COLLATE NOCASE,portrait BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS scan_queue(id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT NOT NULL,ref INTEGER NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'waiting',revision TEXT, UNIQUE(path,ref));
        CREATE TRIGGER IF NOT EXISTS scan_approval AFTER UPDATE OF state ON submissions
          WHEN NEW.state='approved' AND OLD.state!='approved'
          BEGIN
            INSERT OR IGNORE INTO scan_queue(path,ref,kind) SELECT NEW.stored_name,id,'manual' FROM scan_refs
            WHERE lower(NEW.stored_name) NOT LIKE '%.mp4' AND (SELECT value FROM settings WHERE key='scan_manual')='1';
          END;
        CREATE TRIGGER IF NOT EXISTS scan_email AFTER INSERT ON submissions WHEN NEW.state='approved'
          BEGIN
            INSERT OR IGNORE INTO scan_queue(path,ref,kind) SELECT NEW.stored_name,id,'auto' FROM scan_refs
            WHERE lower(NEW.stored_name) NOT LIKE '%.mp4' AND (SELECT value FROM settings WHERE key='scan_auto')='1';
          END;
        CREATE TRIGGER IF NOT EXISTS scan_usb AFTER INSERT ON usb_imported
          BEGIN
            INSERT OR IGNORE INTO scan_queue(path,ref,kind) SELECT NEW.folder||'/'||NEW.filename,id,'auto' FROM scan_refs
            WHERE lower(NEW.filename) NOT LIKE '%.mp4' AND (SELECT value FROM settings WHERE key='scan_auto')='1';
          END;
        """)
        db.execute('CREATE TABLE IF NOT EXISTS machine_labels(path TEXT,name TEXT,PRIMARY KEY(path,name))')
        db.executescript('''
        CREATE TRIGGER IF NOT EXISTS clean_machine_label AFTER DELETE ON person_tags
          BEGIN DELETE FROM machine_labels WHERE path=OLD.path AND name=OLD.name; END;
        CREATE TRIGGER IF NOT EXISTS move_machine_label AFTER UPDATE OF path ON person_tags
          BEGIN UPDATE machine_labels SET path=NEW.path WHERE path=OLD.path AND name=OLD.name; END;
        ''')
        db.execute('CREATE TABLE IF NOT EXISTS photo_scans(path TEXT PRIMARY KEY, revision TEXT,boxes TEXT)')
        columns={r[1] for r in db.execute('PRAGMA table_info(scan_queue)')}
        if 'score' not in columns:db.execute('ALTER TABLE scan_queue ADD COLUMN score INTEGER')
        if 'region' not in columns:db.execute('ALTER TABLE scan_queue ADD COLUMN region TEXT')
        sync_birthday_refs(db)
        if db.execute('SELECT count(*) FROM users').fetchone()[0]==0:
            db.execute('INSERT INTO users(username,role,password_hash,must_change) VALUES(?,?,?,1)',('admin','Admin',password_hash('admin')))
        db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)',('version',VERSION))
init_db()

USB_TYPES={'.jpg','.jpeg','.png','.bmp','.mp4','.heic','.heif'}
def mounted_usb_roots():
    try: targets=subprocess.run(['/usr/bin/findmnt','-rn','-o','TARGET'],capture_output=True,text=True,timeout=3).stdout.splitlines()
    except Exception: return []
    roots=[]
    for item in targets:
        p=Path(item)
        if str(p).startswith(('/media/','/run/media/','/mnt/')) and p.is_dir() and os.path.ismount(p): roots.append(p)
    return sorted(set(roots))

import hashlib
usb_lock=threading.Lock()
usb_scanned=set()
usb_results={}
usb_boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()

def usb_mounted_ids():
    return {line.split()[4]:line.split()[0] for line in Path('/proc/self/mountinfo').read_text().splitlines()}




def album_created(folder,db):
    path=folder.relative_to(MEDIA.resolve() if folder.is_absolute() else MEDIA).as_posix()
    top=path.split('/')[0]
    db.execute("INSERT OR REPLACE INTO album_priority(path) VALUES(?)",(path,))
    row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
    cfg=json.loads(row[0]) if row else {}
    folders=cfg.get('folders')
    if isinstance(folders,list):
        if top not in folders and top!=path and cfg.get('items') is None:
            cfg['items']=[i['path'] for i in media_items_in_folders(folders)]
        cfg['folders']=[top]+[f for f in folders if f!=top]
    cfg['new_albums']=[path]+[f for f in cfg.get('new_albums',[]) if f!=path]
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('playback_config',?)",(json.dumps(cfg),))

def album_sorter():
    with connect() as db:recent=[r[0] for r in db.execute('SELECT path FROM album_priority ORDER BY id DESC')]
    ranks={}
    for path in recent:
        parts=path.split('/')
        for i in range(len(parts)):ranks.setdefault('/'.join(parts[:i+1]),len(ranks))
    return lambda p:(ranks.get(p.relative_to(MEDIA).as_posix(),len(ranks)),p.name.lower())

def usb_file_key(mount,path,info):
    return hashlib.sha256(os.fsencode(str((mount,str(path),info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)))).hexdigest()

def usb_library_index(notify=None):
    indexed=None;known={}
    def in_library(digest,size):
        nonlocal indexed
        if digest in known:return known[digest]
        if indexed is None:
            indexed={}
            for folder,dirs,files in os.walk(MEDIA,followlinks=False):
                for fname in files:
                    candidate=Path(folder)/fname
                    if candidate.suffix.lower() not in USB_TYPES or candidate.is_symlink() or not candidate.is_file():continue
                    try:indexed.setdefault(candidate.stat().st_size,[]).append(candidate)
                    except FileNotFoundError:pass
        for candidate in indexed.pop(size,[]):
            try:
                if candidate.is_symlink() or not candidate.resolve().is_relative_to(MEDIA.resolve()):continue
                with candidate.open('rb') as stream:existing=usb_transfer_digest(stream,notify,'Checking Images',candidate.stat().st_size)
                known.setdefault(existing,set()).add(candidate.relative_to(MEDIA).as_posix())
            except FileNotFoundError:continue
        return known.get(digest)
    return in_library,known

usb_verified_matches={}


def remember_usb_matches(key,paths):
    entries=[]
    for relative in paths:
        try:
            info=(MEDIA/relative).stat()
            entries.append((relative,(info.st_ino,info.st_size,info.st_mtime_ns)))
        except OSError:continue
    if len(usb_verified_matches)>=4096:usb_verified_matches.pop(next(iter(usb_verified_matches)))
    usb_verified_matches[key]=entries


class USBImportCancelled(Exception):pass


@contextmanager
def usb_import_guard(progress):
    while not usb_lock.acquire(timeout=.25):
        if progress:progress(stage='Waiting for another USB operation')
    try:
        if progress:progress(stage='Starting import')
        yield
    finally:usb_lock.release()


application_restart_pending=False
usb_import_jobs={}
usb_import_jobs_lock=threading.Lock()


def usb_transfer_digest(stream,notify,stage,total):
    if notify is None:return hashlib.file_digest(stream,'sha256').hexdigest()
    digest=hashlib.sha256();done=0
    while block:=stream.read(4*1024*1024):
        digest.update(block);done+=len(block);notify(stage=stage,bytes_done=done,bytes_total=total)
    return digest.hexdigest()


def usb_transfer_copy(source,target,notify):
    if notify is None:return shutil.copy2(source,target)
    size=source.stat().st_size;done=0
    with source.open('rb') as incoming,target.open('wb') as outgoing:
        while block:=incoming.read(4*1024*1024):
            outgoing.write(block);done+=len(block);notify(stage='Copying',bytes_done=done,bytes_total=size)
    shutil.copystat(source,target)


def start_usb_import_job(actor,selected=None):
    with usb_import_jobs_lock:
        if application_restart_pending:raise HTTPException(409,'PhotoView is restarting. Try again after it reconnects.')
        if any(not job['done'] for job in usb_import_jobs.values()):raise HTTPException(409,'A USB import is already running. Wait for it to finish.')
        ident=token_urlsafe(18)
        while len(usb_import_jobs)>=16:usb_import_jobs.pop(next(iter(usb_import_jobs)))
        usb_import_jobs[ident]=dict(done=False,stage='Waiting for USB',file='',completed=0,total=0,bytes_done=0,bytes_total=0,cancel_requested=False)
    def notify(**values):
        with usb_import_jobs_lock:
            if usb_import_jobs[ident]['cancel_requested'] and not values.get('done'):raise USBImportCancelled()
            usb_import_jobs[ident].update(values)
    def run():
        try:
            result=import_usb_files(actor,selected,notify)
            if result.get('cancelled'):pass
            elif selected is not None:result['failed']=max(0,len(selected)-result['added']-result['duplicates'])
            else:
                with usb_import_jobs_lock:result['failed']=max(0,usb_import_jobs[ident]['completed']-result['added']-result['duplicates'])
            notify(done=True,stage='Cancelled' if result.get('cancelled') else 'Complete',result=result)
        except USBImportCancelled:
            notify(done=True,stage='Cancelled',result=dict(added=0,duplicates=0,folders=[],drives=[],failed=0,cancelled=True))
        except Exception:
            notify(done=True,stage='Failed',error='USB import interrupted. Check the USB log before retrying.')
    threading.Thread(target=run,daemon=True,name='photoview-usb-import').start()
    return {'job':ident}


def import_usb_files(actor='usb-auto',selected=None,progress=None):
    with usb_import_guard(progress):
        roots=mounted_usb_roots(); count=0; folders=[]
        automatic=selected is None and actor=='usb-auto'
        mounts=Path('/proc/self/mountinfo').read_text().splitlines()
        ids={line.split()[4]:line.split()[0] for line in mounts}
        usb_scanned.intersection_update(ids.values())
        for old in set(usb_results)-set(ids.values()):usb_results.pop(old,None)
        in_library,known=usb_library_index(progress)
        remaining=set(selected or ())
        duplicates=0;completed=0;total=0;failed=0
        try:
            if progress:
                progress(stage='Scanning files')
                for root in roots:
                    for candidate in root.rglob('*'):
                        progress(stage='Scanning files')
                        if candidate.suffix.lower() not in USB_TYPES or candidate.is_symlink() or not candidate.is_file():continue
                        try:
                            if selected is None or usb_file_key(ids.get(str(root)),candidate,candidate.stat()) in selected:total+=1
                        except OSError:continue
                progress(total=total,stage='Checking files')
            for source in roots:
                mount_id=ids.get(str(source))
                if automatic and mount_id in usb_scanned:continue
                token=usb_boot+'-'+str(mount_id)
                if automatic and mount_id:
                    with connect() as db:previous=db.execute("SELECT value FROM settings WHERE key=?",('usb_mount_'+source.name,)).fetchone()
                    if previous and previous[0].startswith(token+'|'):
                        usb_results[mount_id]=previous[0].split('|',1)[1];usb_scanned.add(mount_id);continue
                if selected is not None:
                    paths=[]
                    for candidate in source.rglob('*'):
                        if progress:progress(stage='Finding selected files')
                        if candidate.suffix.lower() not in USB_TYPES or candidate.is_symlink() or not candidate.is_file():continue
                        try:key=usb_file_key(mount_id,candidate,candidate.stat())
                        except OSError:continue
                        if key in remaining:
                            paths.append(candidate)
                            remaining.remove(key)
                    if not paths:continue
                else:paths=source.rglob('*')
                usb_results[mount_id]='Scanning…'
                audit(actor,'usb_scan_start','Checking '+str(source))
                unsupported=0
                before=count;skipped=0
                destination=None;complete=True
                for path in paths:
                    if path.is_symlink() or not path.is_file():continue
                    if path.suffix.lower() not in USB_TYPES:
                        unsupported+=1
                        continue
                    if progress:progress(file=str(path.relative_to(source)),stage='Checking',completed=completed,bytes_done=0,bytes_total=path.stat().st_size)
                    try:
                        with path.open('rb') as stream:digest=usb_transfer_digest(stream,progress,'Checking',path.stat().st_size)
                        matches=in_library(digest,path.stat().st_size)
                        source_key=usb_file_key(mount_id,path,path.stat())
                        remember_usb_matches(source_key,matches or [])
                        if matches:
                            for match in sorted(matches):
                                audit(actor,'usb_duplicate',str(path.relative_to(source))+' · Skipped identical file · Images / '+match)
                            skipped+=1;duplicates+=1
                            continue
                        if destination is None:
                            stamp=datetime.now().strftime('%M-%H-%d-%m-%y-USB'); destination=MEDIA/stamp; n=1
                            while destination.exists():
                                n+=1; destination=MEDIA/f'{stamp}-{n:02d}'
                            destination.mkdir()
                            with connect() as db:album_created(destination,db)
                        rel=path.relative_to(source);target=destination/rel;target.parent.mkdir(parents=True,exist_ok=True)
                        temp=target.with_name('.usb-'+token_urlsafe(12)+'.part')
                        try:
                            usb_transfer_copy(path,temp,progress)
                            with temp.open('rb') as stream:
                                if usb_transfer_digest(stream,progress,'Verifying',temp.stat().st_size)!=digest:
                                    audit(actor,'usb_error',str(rel)+' · Copy verification failed')
                                    complete=False;failed+=1;continue
                            temp.rename(target)
                        finally:temp.unlink(missing_ok=True)
                        with connect() as db:db.execute('INSERT OR REPLACE INTO usb_imported(content_hash,filename,folder,imported_at) VALUES(?,?,?,?)',(digest,str(rel),destination.name,datetime.now(timezone.utc).isoformat()))
                        audit(actor,'usb_file',str(rel)+' · Imported to '+destination.name)
                        known.setdefault(digest,set()).add(target.relative_to(MEDIA).as_posix())
                        remember_usb_matches(source_key,known[digest])
                        if destination.name not in folders:folders.append(destination.name)
                        count+=1
                    except OSError as err:
                        complete=False;failed+=1
                        audit(actor,'usb_error',str(path.relative_to(source))+' · '+str(err))
                    finally:
                        completed+=1
                        if progress:progress(completed=completed,bytes_done=0,bytes_total=0,stage='Checking files')
                report=f'{count-before} imported · {skipped} already in Images'
                if destination:report+=' · '+destination.name
                if not complete:report+=' · Some files failed. Retrying.'
                if unsupported:report+=f' · {unsupported} unsupported files skipped'
                audit(actor,'usb_scan_done',report)
                usb_results[mount_id]=report
                if complete and mount_id and selected is None:
                    usb_scanned.add(mount_id)
                    with connect() as db:db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',('usb_mount_'+source.name,token+'|'+report))
            if count:audit(actor,'usb_imported',f'{count} file(s) into {", ".join(folders)}')
            if remaining:audit(actor,'usb_error',f'{len(remaining)} selected file(s) unavailable or changed. Refresh the drive.')
            return {'added':count,'duplicates':duplicates,'folders':folders,'drives':[str(p) for p in roots]}
        except USBImportCancelled:
            audit(actor,'usb_cancelled',f'{count} imported before cancellation')
            for root in roots:
                if ids.get(str(root)):usb_results[ids[str(root)]]='Import cancelled'
            return dict(added=count,duplicates=duplicates,folders=folders,drives=[str(p) for p in roots],failed=failed,cancelled=True)


def usb_auto_loop():
    while True:
        try:
            with connect() as db: row=db.execute("SELECT value FROM settings WHERE key='usb_auto'").fetchone()
            if row and row['value']=='1': import_usb_files()
        except Exception:
            for key in list(usb_results):
                if usb_results[key]=='Scanning…':usb_results[key]='Import interrupted. Retrying.'
            import traceback
            traceback.print_exc()
            try:audit('usb-auto','usb_error','Import interrupted. Retrying in 20 seconds.')
            except Exception:pass
        time.sleep(20)

threading.Thread(target=usb_auto_loop,daemon=True,name='photoview-usb-watch').start()

def audit(actor,action,detail=''):
    with connect() as db: db.execute('INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)',(datetime.now(timezone.utc).isoformat(),actor,action,detail if action=='usb_duplicate' else detail[:300]))

def log_maintenance_result():
    """Record a recovery-confirmed result once, including across normal restarts."""
    work=ROOT/'.maintenance'
    if (work/'active.json').exists() or not (work/'result.json').exists():return False
    raw=(work/'result.json').read_bytes()
    result=json.loads(raw)
    message=str(result.get('message',''))
    match=re.fullmatch(r'(Update|Restore) completed[.] Version ([0-9.]+)',message)
    if match:
        if match[2]!=VERSION:return False
        previous=work/'previous'/'photoview.py'
        old=re.search(r'^VERSION = "([0-9.]+)"',previous.read_text(encoding='utf-8'),re.M) if previous.exists() else None
        detail=('PhotoView '+old[1]+' → '+BUILD_VERSION if old else 'PhotoView '+BUILD_VERSION)+' · '+message
        action='version_updated' if match[1]=='Update' else 'restore_completed'
    elif message=='Startup failed. Previous installation restored.':
        action='update_rolled_back';detail=message+' Running PhotoView '+BUILD_VERSION
    else:return False
    ident=sha256(raw).hexdigest()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("SELECT value FROM settings WHERE key='maintenance_result_logged'").fetchone()
        if row and row['value']==ident:return False
        db.execute('INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)',(datetime.now(timezone.utc).isoformat(),'system',action,detail[:300]))
        db.execute("INSERT INTO settings(key,value) VALUES('maintenance_result_logged',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(ident,))
    return True


def log_policy():
    with connect() as db:
        cfg=dict(db.execute("SELECT key,value FROM settings WHERE key GLOB 'log_*'"))
        if cfg.get('log_level')=='TRACE' and float(cfg.get('log_until',0))<=time.time():
            db.execute('BEGIN IMMEDIATE')
            cfg=dict(db.execute("SELECT key,value FROM settings WHERE key GLOB 'log_*'"))
            if cfg.get('log_level')=='TRACE' and not cfg.get('log_until'):
                row=db.execute("SELECT at FROM audit WHERE action='log_level_changed' AND detail='TRACE' ORDER BY id DESC LIMIT 1").fetchone()
                cfg['log_until']=str((datetime.fromisoformat(row[0]).timestamp() if row else time.time())+1800)
                db.execute("INSERT OR REPLACE INTO settings VALUES('log_until',?)",(cfg['log_until'],))
            if cfg.get('log_level')=='TRACE' and float(cfg['log_until'])<=time.time():
                db.execute("UPDATE settings SET value='INFO' WHERE key='log_level'")
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",(datetime.now(timezone.utc).isoformat(),'system','log_level_changed','INFO (TRACE timer expired)'))
                cfg['log_level']='INFO'
    level=cfg.get('log_level','INFO')
    return dict(level=level,minutes=int(cfg.get('log_minutes',30)),remaining=max(0,int(float(cfg.get('log_until',0))-time.time())) if level=='TRACE' else 0,
                exclude=cfg.get('log_exclude','1')=='1',days=int(cfg.get('log_days',0)),http=int(cfg.get('log_http',0)))

def configured_log_level():
    return log_policy()['level']

@app.middleware('http')
async def request_activity(request:Request,call_next):
    policy=log_policy()
    started=time.monotonic(); status_code=500
    request.state.photo_user='anonymous'
    try:
        response=await call_next(request); status_code=response.status_code
        if response.headers.get('content-type','').startswith('text/html'):
            response.headers['Cache-Control']='no-store'
        return response
    finally:
        path=getattr(request.scope.get('route'),'path','[unmatched]')
        routine=path.startswith(('/api/display/','/api/submissions/pending','/api/usb/status','/api/activity/','/static/','/api/preview/','/api/heartbeat'))
        if status_code>=400 or (policy['level'] in ('DEBUG','TRACE') and path not in ('/api/ui-event','/account/activity','/api/activity/logs') and not (routine and policy['exclude'])):
            elapsed=round((time.monotonic()-started)*1000)
            try:
                audit(request.state.photo_user,'http_request_failed' if status_code>=400 else 'http_request',f'{request.method} {path} · HTTP {status_code} · {elapsed} ms')
            except Exception:
                pass



def format_timestamp(value):
    try: return datetime.fromisoformat(str(value)).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError,ValueError): return str(value).split('.')[0]

from fastapi.responses import RedirectResponse
from time import monotonic
auth=HTTPBasic(auto_error=False)

THEME_CSS=r''':root{color-scheme:dark;--bg:#101722;--surface:#192332;--field:#111b29;--line:#304054;--text:#eef5ff;--sub:#adbed2;--accent:#76dfd0;--ink:#082f33;--wash:#203c43;--danger:#ff9a9a;--glow:#15404566}
:root[data-theme=linen]{color-scheme:light;--bg:#f6f5ef;--surface:#fffefa;--field:#f8f8f4;--line:#dcdfd5;--text:#20342f;--sub:#596960;--accent:#12695a;--ink:white;--wash:#deeee5;--danger:#aa2938;--glow:#f0e6c688}
:root[data-theme=iris]{--bg:#181524;--surface:#231f34;--field:#191629;--line:#413955;--text:#faf6ff;--sub:#c5bdd9;--accent:#cfb1ff;--ink:#2f174b;--wash:#403054;--danger:#ffaebb;--glow:#56346380}
body{background:radial-gradient(ellipse at top right,var(--glow),transparent 52%) fixed,var(--bg);color:var(--text);font:15px/1.5 "Segoe UI",system-ui,sans-serif;min-height:100vh}
body:not(.signin){padding-left:232px}
header,main{max-width:1440px;margin:auto;padding:26px clamp(18px,3vw,50px);background:none}
header{flex-wrap:nowrap;padding-bottom:16px}header h1{letter-spacing:-.04em;font-weight:650;margin:0}
main{padding-top:10px}header small,small,.account small,.status-unknown{color:var(--sub)}
.account .account-role,code,a,.open-media,.status-ok{color:var(--accent)}.status-error{color:var(--danger)}
.account{position:relative;max-width:48%}.account-menu{position:static}.account-menu form{right:0;left:auto;top:calc(100% + 10px);width:min(248px,90vw);padding:16px;border-radius:16px;box-shadow:0 16px 45px #0004}
.account-menu button,.account-menu select{width:100%;margin-top:8px}.account-menu button{background:var(--field);color:var(--text);margin-top:16px}
.account-menu .avatar,.account-menu summary:hover,.account-menu[open] summary{background:var(--wash);color:var(--accent);border-color:var(--line)}
nav{position:fixed;inset:0 auto 0 0;width:232px;padding:26px 16px;background:var(--surface);border-right:1px solid var(--line);display:flex;flex-direction:column;flex-wrap:nowrap;overflow:auto;gap:4px}
.brand{display:flex;align-items:center;gap:10px;padding:0 10px;font-weight:700;letter-spacing:-.045em;font-size:23px;color:var(--text)}
.brand svg{width:36px;height:36px;color:var(--accent)}
nav small{margin:18px 12px 4px;font-size:11px;letter-spacing:.12em;text-transform:uppercase;font-weight:700}
nav a{display:flex;align-items:center;gap:12px;background:none;color:var(--sub);font-size:14px;font-weight:550;padding:10px 12px;white-space:nowrap}
nav a svg{width:19px;height:19px;flex:none}nav a.active,nav a:hover,.folder-drop>summary:hover,.media-entry:hover{background:var(--wash);color:var(--accent);box-shadow:none}
.settings-card label{display:inline-block;margin:4px 12px 6px 0;max-width:100%;vertical-align:middle}.settings-card button{margin:4px 4px 4px 0}.settings-card input[type=checkbox]{margin:0 5px 2px 0}#interval{width:84px}.settings-card input[type=file]{min-width:0;width:100%}.mobile-brand{display:none}nav .version{margin:auto 12px 0;padding-top:20px;color:var(--sub);font-size:12px}
article{background:none;padding:0;border:none;margin:0;overflow-wrap:anywhere}
.settings-card,.account-menu form,.signin form{background:var(--surface);border:1px solid var(--line);box-shadow:0 4px 14px #00000009}
.settings-card{padding:clamp(16px,2vw,28px);border-radius:18px;margin-bottom:18px}
.settings-card>section,.database-tools,.database-preview-panel,.upload-drop,.pending-item{background:var(--field);color:var(--text);border-color:var(--line)}
h2,h3{letter-spacing:-.025em;line-height:1.3}h2{font-size:21px;margin:0 0 10px}h3{font-size:18px}p{margin:10px 0}p:last-child{margin-bottom:0}
td,th,.media-entry{border-color:var(--line)}th{color:var(--sub)}.media-entry{padding:10px 8px;border-radius:9px}
input,select,textarea,.signin input{max-width:100%;background:var(--field);color:var(--text);border:1px solid var(--line);accent-color:var(--accent);border-radius:9px}
input[type=checkbox]{width:17px;height:17px;vertical-align:middle}input[type=range]{vertical-align:middle}
button,.signin button{cursor:pointer;color:var(--ink);background:var(--accent);border:none;font-size:14px;line-height:1.45;font-family:inherit;font-weight:600;padding:10px 16px;max-width:100%}
button:hover{filter:brightness(1.1)}button:disabled{opacity:.55}.delete-file{color:var(--danger)!important;border-color:var(--line)!important;background:var(--field)!important}
:focus-visible{outline:2px solid var(--accent);outline-offset:3px}.upload-drop{border-color:var(--accent)}.upload-drop.upload-dragging{background:var(--wash);color:var(--accent)}
.signin{margin:0;display:grid;place-items:center}.signin form{border-radius:22px;padding:30px;width:min(400px,90vw);box-sizing:border-box}.signin .brand{padding:0}.signin h1{font-size:26px}
@media(max-width:980px){.mobile-brand{display:block}.settings-card label{margin:6px 6px 6px 0}body:not(.signin){padding:0}nav{position:static;width:100%;flex-direction:row;padding:5px 0 12px;background:none;border:0;margin-bottom:10px}nav .brand,nav small,nav .version{display:none}nav a{padding:9px;gap:6px}nav a.active{order:-1}header{padding-top:18px}main{padding-top:0}.account{order:0;width:auto}.account>div{display:none}.account-menu .avatar{width:42px;height:42px}header h1{font-size:24px}.database-layout{grid-template-columns:1fr}.database-preview-panel{position:static}article{padding:0}}
'''
THEME_CSS+="""
#gd-list .gd-drive::before, .database-folders summary[data-provider="google-drive"]>span:first-of-type::before{
 content:"";display:inline-block;width:19px;height:17px;margin-right:7px;vertical-align:-3px;
 background:center/contain no-repeat url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 30 26'%3E%3Cpath fill='%2334a853' d='M0 17L10 0H20L5 26Z'/%3E%3Cpath fill='%23fbbc04' d='M10 0H20L30 17H20Z'/%3E%3Cpath fill='%234285f4' d='M5 26L10 17H30L25 26Z'/%3E%3Cpath fill='%230f9d58' d='M10 0H20L15 8.5Z'/%3E%3Cpath fill='%23ea4335' d='M20 17H30L25 26Z'/%3E%3Cpath fill='%231967d2' d='M0 17H10L5 26Z'/%3E%3C/svg%3E");
}
"""
THEME_CSS+='.database-folders details>summary:hover{background:#ffe58c!important}.database-folders details>summary:before{color:#6a4c00!important}'
THEME_CSS+='.database-layout{grid-template-columns:minmax(0,1fr) clamp(260px,24vw,360px)}\n.database-folders details>summary{background:#f6cf55!important;color:#352700!important;border:1px solid #bd901b;border-radius:8px;margin:5px 0;cursor:pointer;padding:12px 6px;font-weight:600;overflow-wrap:anywhere}\n.database-folders details+details{border-top:1px solid var(--line)}\n.database-folders details details{border-left:2px solid var(--line);padding-left:9px}\n.media-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,164px),1fr));gap:14px;margin:6px 0 20px;padding:0;list-style:none}\n.media-grid .media-entry{min-width:0;overflow:hidden;background:var(--field);border:1px solid var(--line);padding:0;border-radius:13px;color:var(--text);display:flex;flex-direction:column}\n.media-grid .media-entry:is(:hover,:focus-within){border-color:var(--accent);box-shadow:0 3px 14px #0002}\n.tile-photo{position:relative;display:grid;place-items:center;aspect-ratio:4/3;overflow:hidden;background:#111822;color:white}\n.tile-photo img{width:100%;height:100%;position:absolute;object-fit:cover;pointer-events:none}\n.tile-photo span{position:absolute;bottom:8px;right:8px;background:#000a;padding:3px 8px;border-radius:6px;font-size:11px;font-weight:600}\n.media-grid .media-entry input.playlist-item{position:absolute;z-index:1;left:9px;top:9px;margin:0;width:20px;height:20px;box-shadow:0 0 0 3px #1117;border-radius:4px;cursor:pointer}\n.tile-info{padding:10px 11px 6px;min-width:0}\n.tile-info small{display:block;font-size:15px;font-weight:700;line-height:1.35;color:var(--accent);white-space:normal;overflow-wrap:anywhere}.tile-info:has(small:empty){display:none}.tile-tools:empty{display:none}.tile-tools{display:flex;align-items:center;justify-content:space-between;gap:7px;margin:auto 7px 8px;font-size:13px}.tile-tools button.delete-file{margin:0!important;padding:5px 7px!important;font-size:12px}\n@media(max-width:1100px){.database-layout{grid-template-columns:1fr}.database-preview-panel{position:static}}\n@media(max-width:580px){.media-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.tile-tools{margin:0 7px 8px;font-size:12px}.tile-info{padding:8px}.tile-tools button.delete-file{padding:6px!important}.database-folders details details{padding-left:3px}}\n@media(max-width:340px){.media-grid{grid-template-columns:1fr}}'
THEME_CSS+='''
body:not(.signin)>header,body:not(.signin)>main{width:100%;max-width:none;padding-inline:clamp(12px,2vw,42px)}
body:not(.signin)>main>article:not(:has(.database-layout)){max-width:1440px;margin-inline:auto}
.database-layout{grid-template-columns:minmax(0,1fr) clamp(250px,22vw,420px);gap:clamp(12px,1.4vw,24px)}
.media-grid{grid-template-columns:repeat(auto-fill,minmax(min(100%,188px),1fr));gap:clamp(9px,1vw,16px)}
.media-grid .media-entry{container-type:inline-size;position:relative}
.database-preview-panel{min-width:0;overflow-wrap:anywhere}
@media(min-width:981px) and (max-width:1350px){
body:not(.signin){padding-left:196px}body>main>nav{width:196px;padding-inline:9px}
body>main>nav a{padding-inline:8px;gap:8px}
}
@media(max-width:1120px){.database-layout{grid-template-columns:minmax(0,1fr)}.database-preview-panel{position:static}}
@media(max-width:980px){body>main>nav{overflow-x:auto;overscroll-behavior-x:contain;scroll-snap-type:x proximity}body>main>nav a{flex:none;scroll-snap-align:start}}
@media(max-width:720px){
body:not(.signin)>main,body:not(.signin)>header{padding-inline:10px}
body>main .settings-card{padding:12px}
.media-grid{grid-template-columns:repeat(auto-fill,minmax(min(100%,148px),1fr));gap:8px}
.database-folders details details{padding-left:3px}
}
'''
THEME_CSS+='''
/* Explorer-style folder rows: yellow icons, neutral rows and blue selection. */
.database-layout .database-folders details>summary,#drive-browser #drive-folders button{
 position:relative;min-height:44px;margin:3px 0;padding:10px 12px 10px 64px;
 background-color:transparent!important;color:var(--text)!important;
 background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 28'%3E%3Cpath d='M2 6a2 2 0 0 1 2-2h8l3 3h13a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z' fill='%23d99b20'/%3E%3Cpath d='M2 9h28v13a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z' fill='%23f9cd51'/%3E%3Cpath d='M3 10h26v3H3Z' fill='%23ffe99c'/%3E%3Cpath d='M3 23h26' stroke='%23e9ad2e'/%3E%3C/svg%3E")!important;
 background-repeat:no-repeat!important;background-position:29px 8px!important;background-size:27px 26px!important;
 border:1px solid transparent;border-radius:5px;font-size:14px;font-weight:500;line-height:22px;
 list-style:none;box-shadow:none;transition:background-color .12s,border-color .12s;
}
.database-layout .database-folders summary::-webkit-details-marker{display:none}
.database-layout .database-folders details>summary:before,#drive-browser #drive-folders button:before{
 content:'›';position:absolute;left:12px;top:10px;font:22px/22px system-ui;color:var(--sub)!important;
 transform-origin:center;transition:transform .12s;
}
.database-layout .database-folders details[open]>summary:before{content:'›';transform:rotate(90deg)}
.database-layout .database-folders details>summary:hover,#drive-browser #drive-folders button:hover{background-color:#4ba5f51a!important;border-color:#67b2ef55!important}
.database-layout .database-folders details[open]>summary{background-color:#4ba5f526!important;border-color:#67b2ef66}
.database-layout .database-folders details>summary:focus-visible,#drive-browser #drive-folders button:focus-visible{outline:2px solid #62b2f4;outline-offset:2px}
#drive-browser #drive-folders{display:flex!important;flex-direction:column;flex-wrap:nowrap!important;gap:2px!important;align-items:stretch;padding:3px}
#drive-browser #drive-folders button{width:100%;text-align:left;border:1px solid transparent!important;overflow-wrap:anywhere}
#drive-browser #drive-folders button:active{background-color:#4ba5f526!important;border-color:#67b2ef66!important}
.database-layout .database-folders details+details{border-top:0}
.database-layout .database-folders details details{border-left:1px solid var(--line);margin-left:20px;padding-left:12px}
.database-layout .database-folders .media-grid{margin:10px 0 18px 20px}
.database-layout .database-folders .folder-drop.drag-over>summary{background-color:#4ba5f549!important;border-color:#69b8fa;outline:2px dashed #69b8fa}
.database-layout .database-folders summary .remove-folder{float:right;margin:0 0 0 12px;padding:2px 8px;font-size:12px}
@media(max-width:580px){.database-layout .database-folders details details{margin-left:8px;padding-left:6px}.database-layout .database-folders .media-grid{margin-left:0}.database-layout .database-folders details>summary{padding-right:8px}}
'''
BRAND='<div class="brand"><svg viewBox="0 0 36 36" fill="none"><rect width="36" height="36" rx="11" fill="currentColor"/><circle cx="24" cy="11" r="3.5" fill="var(--ink)"/><path d="m6 26 9-13 6 9 4-5 6 9Z" fill="var(--ink)"/></svg>PhotoView</div>'
THEME_SCRIPT='''<script>
function applyTheme(t){document.documentElement.dataset.theme=t;try{localStorage.setItem("pv-theme",t)}catch{}}
try{applyTheme(localStorage.getItem("pv-theme")||"midnight")}catch{}
addEventListener("DOMContentLoaded",()=>{
const select=document.querySelector("#pv-theme");
if(select){select.value=document.documentElement.dataset.theme||"midnight";select.onchange=()=>applyTheme(select.value)}
});
</script>'''
ICONS={
'people':'M3 8V3H8 M16 3H21V8 M21 16V21H16 M8 21H3V16 M8 10V11 M16 10V11 M8 15Q12 19 16 15',
'events':'M3 5H21V21H3Z M3 10H21 M8 3V7 M16 3V7 M8 15H10 M14 15H16',
'preview':'M3 4H21V20H3Z M3 17L10 10L16 16L19 13L21 15 M16 8h.1',
'database':'M3 3H10V10H3Z M14 3H21V10H14Z M3 14H10V21H3Z M14 14H21V21H14Z',
'import':'M12 16V3 M6 9L12 3L18 9 M3 15V21H21V15',
'accounts':'M15 21V18Q15 14 9 14T3 18V21 M13 7A4 4 0 1 1 5 7A4 4 0 1 1 13 7 M17 4Q23 7 17 11 M18 14Q22 15 21 21',
'playback':'M5 3L20 12L5 21Z',
'time':'M22 12A10 10 0 1 1 2 12A10 10 0 1 1 22 12 M12 6V12L16 14',
'display':'M2 4H22V17H2Z M12 17V21 M7 21H17',
'email':'M2 5H22V19H2Z M2 5L12 13L22 5',
'network':'M2 8Q12 0 22 8 M5 12Q12 6 19 12 M8 16Q12 12 16 16 M12 20h.1',
'security':'M12 2L21 6V11Q21 18 12 22Q3 18 3 11V6Z M8 12L11 15L16 9',
'status':'M2 12H7L10 4L14 20L17 12H22'}
SECTIONS['maintenance']=('Maintenance','Offline updates and recovery')
SECTIONS['profile']=('My account','Change your password')
ICONS['profile']=ICONS['accounts']
ICONS['maintenance']='M4 5h16v6H4z M4 14h16v6H4z M7 8h2 M7 17h2'
THEME_CSS+='''#nav-pending{margin-left:auto;min-width:22px;padding:2px 7px;border-radius:20px;background:#ffd363;color:#312500;font-weight:700;text-align:center;line-height:18px}
#nav-pending[hidden]{display:none!important}'''
NAV_PENDING_SCRIPT='''<script>(()=>{
 const badge=document.getElementById('nav-pending'),queue=document.getElementById('pending-count');
 if(!badge)return;
 function render(count){
  badge.hidden=count===0;badge.textContent=String(count);
  badge.setAttribute('aria-label',count+' awaiting approval');
 }
 if(queue){
  const sync=()=>render(Number(queue.textContent));
  new MutationObserver(sync).observe(queue,{childList:true,characterData:true,subtree:true});
  sync();
 }
 let busy=false;
 async function refresh(){
  if(document.hidden||busy)return;
  busy=true;
  try{
   const response=await fetch('/api/submissions/pending-count',{cache:'no-store',signal:AbortSignal.timeout(8000)});
   if(response.ok){
     const {count,space}=await response.json(),meter=document.getElementById('pi-space');
     if(!queue)render(count);
     if(meter&&space){
       meter.querySelector('span').textContent=space.percent+'% used · '+space.free;
       const bar=meter.querySelector('progress');bar.value=space.percent;bar.style.accentColor=space.colour;
     }
   }
  }catch{}finally{busy=false}
 }
 document.addEventListener('visibilitychange',refresh);
 window.addEventListener('pageshow',e=>{if(e.persisted)refresh()});
 setInterval(refresh,10000);
})();</script>'''

def pending_count():
    with connect() as db:return db.execute("SELECT COUNT(*) FROM submissions WHERE state='pending'").fetchone()[0]

def navigation(title,user):
    nav=BRAND
    for key in ('preview','playback','database','people','events','import','accounts','email','display','time','network','security','maintenance','status','profile'):
        if key not in allowed_sections(user):continue
        if key in ('preview','accounts'):nav+='<small>'+('Library' if key=='preview' else 'Settings')+'</small>'
        label=SECTIONS[key][0]
        active=' class="active" aria-current="page"' if title==label else ''
        badge=''
        if key=='import' and can_manage_media(user) and not user.get('must_change'):
            count=pending_count()
            hidden='' if count else ' hidden'
            badge=f'<span id="nav-pending" role="status" aria-label="{count} awaiting approval"{hidden}>{count}</span>'
        nav+=f'<a{active} href="/{key}"><svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="{ICONS[key]}"/></svg>{escape(label)}{badge}</a>'
    return nav+f'<span class="version">PhotoView v{BUILD_VERSION}</span>'

def sign_in_page(error=""):
    return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in · PhotoView</title>
<style>body{{background:#10141d;color:#edf2f8;font:16px system-ui;display:grid;place-items:center;min-height:95vh}}form{{background:#191f2b;padding:30px;border-radius:16px;width:min(320px,75vw)}}input,button{{display:block;width:100%;box-sizing:border-box;padding:12px;margin:7px 0 18px;background:#10141d;color:white;border:1px solid #53667a;border-radius:8px;font:inherit}}button{{background:#315f98;cursor:pointer}}small{{color:#91ceff}}{THEME_CSS}.signin{{min-height:100svh;box-sizing:border-box;padding:24px 0}}.signin-stack{{display:flex;flex-direction:column;align-items:center;gap:14px;max-width:100%}}#signin-version{{margin:0;text-align:center;color:var(--sub);font-size:13px;line-height:1.4}}</style>{THEME_SCRIPT}<body class="signin"><div class="signin-stack"><form method="post" action="/account/login" autocomplete="on">{BRAND}<h1>Sign in</h1><p role="alert">{error}</p><label>Username<input required id="login-username" name="username" autocomplete="username" autocapitalize="none" spellcheck="false"></label><label>Password<input required type="password" name="password" autocomplete="current-password" id="login-password"></label>
<label style="display:flex;align-items:center;gap:9px;cursor:pointer;margin:0 0 18px"><input type="checkbox" id="show-password" aria-controls="login-password" autocomplete="off" style="width:18px;height:18px;margin:0;padding:0;cursor:pointer;accent-color:var(--accent)">Show password</label>
<button>Sign in</button></form><p id="signin-version">PhotoView v{escape(BUILD_VERSION)}</p></div>
<script>
(()=>{{
 const toggle=document.getElementById('show-password'),field=document.getElementById('login-password');
 const hide=()=>{{toggle.checked=false;field.type='password'}};
 toggle.addEventListener('change',()=>{{field.type=toggle.checked?'text':'password'}});
 field.form.addEventListener('submit',hide);
 window.addEventListener('pageshow',hide);
}})();
</script></html>""",headers={"Cache-Control":"no-store"})

@app.get('/account/login')
def login_page():
    return sign_in_page()

@app.post('/account/login')
def login(request:Request,username:str=Form(...),password:str=Form(...)):
    if request.headers.get('sec-fetch-site') in ('cross-site','same-site'):
        raise HTTPException(403)
    with connect() as db:
        user=db.execute('SELECT * FROM users WHERE username=? AND active=1',(username,)).fetchone()
    if not user or not verify(password,user['password_hash']):
        return sign_in_page("Incorrect username or password.")
    now=time.time();token=token_urlsafe(32)
    with connect() as db:
        db.execute('DELETE FROM web_sessions WHERE expires_at<=? OR token_hash=?',(now,sha256((request.cookies.get('pv_session') or '').encode()).hexdigest()))
        db.execute('INSERT INTO web_sessions VALUES(?,?,?,?)',(sha256(token.encode()).hexdigest(),user['id'],sha256(user['password_hash'].encode()).hexdigest(),session_deadline(now,web_timeout(db))))
    response=RedirectResponse('/preview',303)
    session_cookie(response,request,token)
    return response

@app.post('/account/logout')
def logout(request:Request):
    with connect() as db:db.execute('DELETE FROM web_sessions WHERE token_hash=?',(sha256((request.cookies.get('pv_session') or '').encode()).hexdigest(),))
    response=RedirectResponse('/account/login',303,headers={'Cache-Control':'no-store'})
    response.delete_cookie('pv_session')
    return response

def current_user(request:Request,c: HTTPBasicCredentials=Depends(auth)):
    token=request.cookies.get('pv_session')
    user=None
    with connect() as db:
        entry=db.execute('SELECT user_id,credential,expires_at FROM web_sessions WHERE token_hash=?',(sha256((token or '').encode()).hexdigest(),)).fetchone()
        if entry and entry[2]>time.time():
            user=db.execute('SELECT * FROM users WHERE id=? AND active=1',(entry[0],)).fetchone()
            if user and sha256(user['password_hash'].encode()).hexdigest()!=entry[1]: user=None
        elif c and not token and 'sec-fetch-mode' not in request.headers and 'mozilla/' not in request.headers.get('user-agent','').lower():
            user=db.execute('SELECT * FROM users WHERE username=? AND active=1',(c.username,)).fetchone()
            if user and not verify(c.password,user['password_hash']): user=None
    if not user:
        if 'text/html' in request.headers.get('accept',''):
            raise HTTPException(303,headers={'Location':'/account/login'})
        raise HTTPException(401,'Please sign in')
    if dict(user).get('must_change') and getattr(request.url,'path','').startswith('/api/') and request.url.path!='/api/password':
        raise HTTPException(403,'Change your temporary password before using PhotoView.')
    if user['role']!='Admin' and request.url.path.startswith(('/api/network/','/api/time/','/api/security/','/api/email/','/api/activity/','/api/log-','/api/maintenance/','/api/users','/api/display/diagnostics','/api/display/mirror')):
        raise HTTPException(403,'Admin access required')
    request.state.photo_user=user['username']
    return dict(user)
def require_admin(u=Depends(current_user)):
    if u['role']!='Admin': raise HTTPException(403,'Admin access required')
    return u

def web_timeout(db):
    row=db.execute("SELECT value FROM settings WHERE key='web_timeout_minutes'").fetchone()
    return int(row[0]) if row else 30

def session_deadline(now,minutes):
    return now+minutes*60 if minutes else 253402300799

def session_cookie(response,request,token):
    response.set_cookie('pv_session',token,max_age=34560000,httponly=True,samesite='strict',secure=request.url.scheme=='https')

@app.post('/api/security/timeout')
def change_web_timeout(data:dict,request:Request,u=Depends(require_admin)):
    minutes=data.get('minutes')
    if request.headers.get('x-photoview')!='timeout':raise HTTPException(403)
    if type(minutes)!=int or not 0<=minutes<=525600:
        raise HTTPException(400,'Enter a whole number of minutes from 0 to 525600.')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        now=time.time()
        if minutes!=web_timeout(db):
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('web_timeout_minutes',?)",(str(minutes),))
            db.execute('UPDATE web_sessions SET expires_at=? WHERE expires_at>?',(session_deadline(now,minutes),now))
    audit(u['username'],'web_timeout_changed',str(minutes)+' minutes')
    return dict(minutes=minutes)

@app.post('/account/activity')
def web_activity(request:Request,u=Depends(current_user)):
    from fastapi.responses import JSONResponse
    activity=request.headers.get('x-photoview')
    token=request.cookies.get('pv_session')
    if not token or activity not in ('active','idle'):raise HTTPException(403)
    digest=sha256(token.encode()).hexdigest()
    with connect() as db:
        if activity=='active':db.execute('BEGIN IMMEDIATE')
        now=time.time()
        row=db.execute('SELECT expires_at FROM web_sessions WHERE token_hash=? AND expires_at>?',(digest,now)).fetchone()
        if not row:raise HTTPException(401,'Session expired')
        expires=row[0]
        minutes=web_timeout(db)
        if activity=='active' and minutes:
            expires=session_deadline(now,minutes)
            db.execute('UPDATE web_sessions SET expires_at=? WHERE token_hash=?',(expires,digest))
    response=JSONResponse(dict(remaining=max(0,expires-now) if minutes else None),headers={'Cache-Control':'no-store'})
    if activity=='active':session_cookie(response,request,token)
    return response

WEB_TIMEOUT_SCRIPT=r"""<script>(()=>{
 let timer,tail,sending=false,queued=false,last=0;
 async function check(active=false){
   if(sending){queued=queued||active;return}
   sending=true;clearTimeout(timer);
   if(active){last=Date.now();clearTimeout(tail)}
   let delay=5000;
   try{
     const r=await fetch('/account/activity',{method:'POST',headers:{'X-PhotoView':active?'active':'idle'},cache:'no-store',keepalive:active,signal:AbortSignal.timeout(8000)});
     if(r.status===401){location.replace('/account/login');return}
     if(r.ok){
       const {remaining}=await r.json();
       delay=remaining===null?60000:Math.min(60000,Math.max(250,remaining*1000+100));
     }
   }catch{}finally{
     sending=false;
     if(queued){queued=false;check(true)}else timer=setTimeout(()=>check(),delay);
   }
 }
 function input(event){
   if(!event.isTrusted||document.hidden)return;
   if(Date.now()-last>=15000)check(true);
   else{clearTimeout(tail);tail=setTimeout(()=>check(true),1200)}
 }
 for(const type of ['pointerdown','pointermove','keydown','wheel','touchstart'])document.addEventListener(type,input,{passive:true,capture:true});
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)check()});
 window.addEventListener('pv-timeout-change',()=>check(true));
 check();
})()</script>"""

def timeout_panel(minutes):
    return """<h2>Webpage timeout</h2>
<label for="pv-timeout">Sign out after inactivity (minutes)</label>
<input id="pv-timeout" data-lpignore="true" type="number" min="0" max="525600" step="1" required style="width:105px" value="MINUTES">
<span id="pv-timeout-state" role="status"></span>
<p><small>Default 30 minutes. Enter 0 to stay signed in. Applies to all web users. HDMI playback continues.</small></p>
<script>(()=>{
 const field=document.getElementById('pv-timeout'),state=document.getElementById('pv-timeout-state');
 let delay,saved=field.value;
 async function save(){
  clearTimeout(delay);
  if(!field.checkValidity()){state.textContent='Enter whole minutes from 0 to 525600.';return}
  if(field.disabled||field.value===saved)return;
  field.disabled=true;state.textContent='Saving…';
  try{
   const r=await fetch('/api/security/timeout',{method:'POST',keepalive:true,headers:{'Content-Type':'application/json','X-PhotoView':'timeout'},body:JSON.stringify({minutes:field.valueAsNumber})});
   if(!r.ok)throw Error();
   const data=await r.json();saved=field.value=String(data.minutes);
   state.textContent=data.minutes?'Saved':'Saved · Automatic sign-out off';
   window.dispatchEvent(new Event('pv-timeout-change'));
  }catch{field.value=saved;state.textContent='Unable to save. Try again.'}
  finally{field.disabled=false}
 }
 field.oninput=()=>{clearTimeout(delay);state.textContent='';delay=setTimeout(save,900)};
 field.onchange=save;
})()</script>""".replace('MINUTES',str(minutes))

def can_manage_media(user):
    return user.get('role') in ('Admin','Photo manager')


def require_media_manager(u=Depends(current_user)):
    if not can_manage_media(u):raise HTTPException(403,'Photo manager or Admin access required')
    return u


def minimum_password_length(user):
    return 12 if user.get('role','Admin')=='Admin' else 6


def allowed_sections(user):
    if user.get('role')=='Admin':return set(SECTIONS)
    pages={'preview','database','events','import','profile'}
    if can_manage_media(user):pages.add('playback')
    return pages


@app.post('/api/maintenance/restart')
def restart_application(req:Request,u=Depends(require_admin)):
    global application_restart_pending
    if u.get('must_change') or req.headers.get('x-photoview')!='maintenance':raise HTTPException(403,'Use Maintenance as an administrator.')
    if not os.environ.get('PHOTOVIEW_MANAGED'):raise HTTPException(409,'PhotoView must run as the managed system service to restart here.')
    with usb_import_jobs_lock:
        if application_restart_pending:raise HTTPException(409,'PhotoView is already restarting.')
        if any(not job['done'] for job in usb_import_jobs.values()):raise HTTPException(409,'Finish or cancel the USB import before restarting.')
        application_restart_pending=True
    usb_held=False;maintenance_held=False
    try:
        usb_held=usb_lock.acquire(False)
        if not usb_held:raise HTTPException(409,'A USB operation is running. Finish or cancel it before restarting.')
        maintenance_held=maintenance.LOCK.acquire(False)
        if not maintenance_held:raise HTTPException(409,'Maintenance is running. Wait for it to finish.')
        if maintenance.STATE.get('busy') or maintenance.STATE.get('job') or maintenance.rec.JOB.exists() or maintenance.rec.ACTIVE.exists():raise HTTPException(409,'Finish or cancel the current maintenance task first.')
        audit(u['username'],'application_restart_requested','Restart PhotoView from Maintenance')
        timer=threading.Timer(1.5,os._exit,args=(75,));timer.daemon=True;timer.start()
        # Keep locks until process exit so another import or maintenance write cannot start.
        maintenance.STATE.update(busy=True,message='Restarting PhotoView…')
        return {'restarting':True,'message':'Restarting PhotoView. Your sign-in is preserved.'}
    except Exception:
        if maintenance_held:maintenance.LOCK.release()
        if usb_held:usb_lock.release()
        with usb_import_jobs_lock:application_restart_pending=False
        raise


APPLICATION_RESTART_HTML=r'''<section class="database-tools"><h3>Restart application</h3><button type="button" id="restart-photoview">Restart PhotoView</button><p id="restart-photoview-status" role="status"></p></section>
<script>
(()=>{
 const button=document.getElementById('restart-photoview'),status=document.getElementById('restart-photoview-status');
 button.onclick=async()=>{
  button.disabled=true;status.textContent='Requesting restart…';let accepted=false;
  try{
   const response=await fetch('/api/maintenance/restart',{method:'POST',headers:{'X-PhotoView':'maintenance'},signal:AbortSignal.timeout(10000)});
   const data=await response.json();if(!response.ok)throw Error(data.detail||'Could not restart PhotoView.');accepted=true;
   status.textContent='Restarting PhotoView… This page will reconnect automatically.';
   await new Promise(resolve=>setTimeout(resolve,3500));
   for(let attempt=0;attempt<45;attempt++){
    try{
     const ready=await fetch('/api/maintenance/status',{headers:{'X-PhotoView':'maintenance'},cache:'no-store',signal:AbortSignal.timeout(2500)});
     if(ready.ok){status.textContent='PhotoView restarted.';location.reload();return}
     if(ready.status===401){location.href='/account/login';return}
    }catch{}
    await new Promise(resolve=>setTimeout(resolve,1500));
   }
   status.textContent='Restart requested, but PhotoView has not reconnected. Check the Pi power and network, then refresh.';
  }catch(error){status.textContent=error.message||'Could not contact PhotoView.'}
  finally{if(!accepted)button.disabled=false}
 };
})();
</script>
'''

BULK_MOVE_HTML=r'''<style>.media-grid .media-entry input.bulk-move-check{position:absolute;z-index:3;right:10px;top:10px;width:22px;height:22px;margin:0;accent-color:#ba8200;box-shadow:0 0 0 3px #f6cf55;border-radius:3px}.media-grid .bulk-move-selected{outline:3px solid #f6cf55;outline-offset:-3px}</style>
<section class="database-tools" id="bulk-move-panel"><h3>Move multiple files</h3><button type="button" id="bulk-move-toggle">Select files to move</button><small> Move selection is separate from slideshow ticks.</small>
<div id="bulk-move-controls" hidden><p>Click thumbnails or use the yellow move checkboxes. Select all matching includes matching files in closed folders.</p><button type="button" id="bulk-move-all">Select all matching</button> <button type="button" id="bulk-move-clear">Clear move selection</button><p><label>Move to folder <select id="bulk-move-destination"><option value="">Choose a destination…</option></select></label> <button type="button" id="bulk-move-run" disabled>Move selected (0)</button> <span id="bulk-move-count"></span></p></div><p id="bulk-move-status" role="status"></p><ul id="bulk-move-errors"></ul></section>
<script>(()=>{
 const panel=document.getElementById('bulk-move-panel');if(!panel)return;
 const get=id=>document.getElementById('bulk-move-'+id),grid=document.querySelector('.database-folders');
 let active=false,running=false;
 const rows=()=>[...grid.querySelectorAll('.media-entry[data-media-path]')];
 const selected=()=>rows().filter(row=>row.querySelector('.bulk-move-check')?.checked);
 function paint(){
  const chosen=selected();get('run').textContent='Move selected ('+chosen.length+')';get('run').disabled=running||!chosen.length||!get('destination').value;
  get('count').textContent=chosen.length+' selected to move';
  for(const row of rows())row.classList.toggle('bulk-move-selected',!!row.querySelector('.bulk-move-check')?.checked);
 }
 for(const row of rows()){
  const check=document.createElement('input');check.type='checkbox';check.className='bulk-move-check';check.hidden=true;
  check.setAttribute('aria-label','Select '+row.dataset.mediaPath.split('/').pop()+' to move');check.addEventListener('change',paint);row.prepend(check);
 }
 for(const folder of [...grid.querySelectorAll('.folder-drop')].sort((a,b)=>a.dataset.dropFolder.localeCompare(b.dataset.dropFolder))){
  const path=folder.dataset.dropFolder;if(!path||path==='__root__')continue;
  get('destination').add(new Option(path,path));
 }
 get('toggle').onclick=()=>{
  active=!active;get('controls').hidden=!active;get('toggle').textContent=active?'Finish selecting':'Select files to move';
  for(const row of rows()){const check=row.querySelector('.bulk-move-check');check.hidden=!active;if(!active)check.checked=false}paint();
 };
 get('all').onclick=()=>{for(const row of rows())if(!row.hidden&&row.style.display!=='none')row.querySelector('.bulk-move-check').checked=true;paint()};
 get('clear').onclick=()=>{for(const row of rows())row.querySelector('.bulk-move-check').checked=false;paint()};
 get('destination').onchange=paint;
 grid.addEventListener('click',event=>{
  if(!active||running||event.target.closest('input,button,select'))return;
  const row=event.target.closest('.media-entry[data-media-path]');if(!row||!event.target.closest('.tile-photo'))return;
  event.preventDefault();event.stopImmediatePropagation();const check=row.querySelector('.bulk-move-check');check.checked=!check.checked;paint();
 },true);
 grid.addEventListener('dragstart',event=>{if(active||running)event.preventDefault()},true);
 get('run').onclick=async()=>{
  if(running||moveBusy)return;
  const chosen=selected(),destination=get('destination').value;
  const folder=[...grid.querySelectorAll('.folder-drop')].find(item=>item.dataset.dropFolder===destination);
  if(!folder||!chosen.length)return;
  running=true;const locked=[...document.querySelectorAll('article input,article select,article button')].filter(item=>!item.disabled);
  locked.forEach(item=>item.disabled=true);grid.inert=true;
  const failures=[];let moved=0,unchanged=0;
  try{
   for(const [i,row] of chosen.entries()){
    const name=row.dataset.mediaPath;get('status').textContent='Moving '+(i+1)+' of '+chosen.length+' · '+name;
    if(row.closest('.folder-drop')===folder){unchanged++;row.querySelector('.bulk-move-check').checked=false;continue}
    dragCard=row;draggedPath=name;
    const result=await moveTo(folder);
    if(result){moved++;row.querySelector('.bulk-move-check').checked=false}
    else failures.push(name+' · '+document.getElementById('move-result').textContent);
   }
   get('status').textContent=moved+' moved'+(unchanged?' · '+unchanged+' already in that folder':'')+(failures.length?' · '+failures.length+' could not be moved':'');
   get('errors').replaceChildren();for(const failure of failures){const item=document.createElement('li');item.textContent=failure;get('errors').append(item)}
  }finally{
   grid.inert=false;locked.forEach(item=>item.disabled=false);running=false;paint();
  }
 };
 paint();
})();
</script>'''

def playback_tabs(settings,music):
    return r'''<style>
.playback-tabs{display:flex;flex-wrap:wrap;gap:6px;border-bottom:1px solid var(--line);margin-bottom:20px}
.playback-tabs button{border-radius:10px 10px 0 0;margin-bottom:-1px;border:1px solid var(--line)}
.playback-tabs [aria-selected=false]{background:var(--field);color:var(--text)}
#playback-settings[hidden],#playback-music[hidden]{display:none!important}
#playback-feedback:has(#playback-result:empty){display:none}
</style><div id="playback-page"><div class="playback-tabs" role="tablist" aria-label="Playback">
<button type="button" role="tab" id="playback-tab-settings" aria-selected="true" aria-controls="playback-settings">Settings</button>
<button type="button" role="tab" id="playback-tab-music" aria-selected="false" aria-controls="playback-music" tabindex="-1">Music</button>
</div><div id="playback-settings" role="tabpanel" aria-labelledby="playback-tab-settings">'''+settings+r'''</div>
<div id="playback-music" role="tabpanel" aria-labelledby="playback-tab-music" hidden>'''+music+r'''</div></div><script>
(()=>{
 const names=['settings','music'];
 function show(name){
  for(const value of names){const selected=value===name,button=document.getElementById('playback-tab-'+value);button.setAttribute('aria-selected',String(selected));button.tabIndex=selected?0:-1;document.getElementById('playback-'+value).hidden=!selected}
  history.replaceState(null,'','#'+name);
 }
 for(const [index,name] of names.entries()){
  const button=document.getElementById('playback-tab-'+name);
  button.onclick=()=>show(name);
  button.onkeydown=event=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)){event.preventDefault();const next=event.key==='Home'?0:event.key==='End'?names.length-1:(index+(event.key==='ArrowRight'?1:-1)+names.length)%names.length;show(names[next]);document.getElementById('playback-tab-'+names[next]).focus()}};
 }
 const fromHash=()=>location.hash==='#online'?location.replace('/import#tab-online'):show(names.includes(location.hash.slice(1))?location.hash.slice(1):'settings');
 window.addEventListener('hashchange',fromHash);fromHash();
})();
</script>'''


def pi_space():
    usage=shutil.disk_usage(MEDIA)
    capacity=usage.used+usage.free
    percent=round(100*usage.used/max(1,capacity))
    return dict(percent=percent,free=f'{usage.free/1024**3:.1f} GB free',colour='#f87171' if percent>=90 else '#fbbf24' if percent>=80 else '#36bfa5')

def space_header():
    v=pi_space()
    return f"""<div id="pi-space" style="min-width:190px;max-width:100%;font-size:13px;line-height:1.6">
    <strong>Pi storage</strong> &nbsp; <span>{v['percent']}% used · {v['free']}</span>
    <progress aria-label="Pi storage used" value="{v['percent']}" max="100" style="display:block;width:100%;height:10px;accent-color:{v['colour']}"></progress></div>"""

def page(title,content,user):
    if LOW_MEMORY:
        note='<p id="profile-mode-note" role="note">Light mode: Original quality uses more memory. Face scanning is disabled. Local uploads require JPEG, PNG, BMP or MP4. Google Drive can convert HEIC, HEIF and MOV files. Use JPEG photos and H.264 MP4 videos (720p recommended).</p>'
        content=content+note if title=='Playback' else note+content
    if can_manage_media(user):content+=AUTO_SAVE_SCRIPT+SETTINGS_AUTO_SAVE_SCRIPT
    username=user['username']
    email=user.get('email') or ''
    handle=username.split('@')[0]
    parts=re.findall(r'[^\W_]+',re.sub(r'([a-z])([A-Z])',r'\1 \2',handle))
    initials=(parts[0][0]+parts[-1][0] if len(parts)>1 else handle[:2]).upper() or '?'
    email_line=f'<small>{escape(email)}</small>' if email and email.casefold()!=username.casefold() else ''
    profile=f'<div class="account"><details class="account-menu"><summary class="avatar" aria-label="Account menu" title="Account menu">{escape(initials)}</summary><form method="post" action="/account/logout"><label>Website theme<select id="pv-theme"><option value="midnight">Midnight</option><option value="linen">Linen</option><option value="iris">Iris</option></select></label><a href="/profile" class="account-password-link" style="display:block;margin-top:12px;padding:10px 12px;border:1px solid var(--line);border-radius:9px;text-align:center;text-decoration:none">Change password</a><button type="submit">Sign out</button></form></details><div><strong>{escape(username)}</strong>{email_line}<small class="account-role">{escape(user["role"])}</small></div></div>'
    account_css=""".account-menu{position:relative}.account-menu summary{cursor:pointer;list-style:none}.account-menu summary::-webkit-details-marker{display:none}.account-menu summary:hover,.account-menu[open] summary{background:#315f98}.account-menu form{position:absolute;top:100%;left:0;z-index:50;padding:5px;background:#252e3c;border:1px solid #53667a;border-radius:10px;box-shadow:0 8px 18px #0006}.account-menu button{white-space:nowrap}.account-menu button:hover{background:#394b63}header{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}header h1{margin:5px 0 0;font-size:clamp(22px,3vw,32px)}.account{display:flex;align-items:center;gap:12px;margin-left:auto;max-width:100%;font-size:15px}.account div{min-width:0;overflow-wrap:anywhere}.account small{display:block;font-size:13px;line-height:1.5}.account .account-role{color:#91ceff;font-weight:600}.avatar{flex:none;width:46px;height:46px;border:1px solid #6098cf;background:#23446a;color:#e5f4ff;border-radius:50%;display:grid;place-items:center;font-size:17px;font-weight:700}@media(max-width:600px){header{gap:12px}.account{order:-1;width:100%;justify-content:flex-end}.avatar{width:38px;height:38px;font-size:15px}.account small{font-size:12px}}"""

    content+=WEB_TIMEOUT_SCRIPT
    nav=navigation(title,user)
    if 'id="nav-pending"' in nav:content+=NAV_PENDING_SCRIPT
    grouping_script='''<script>(()=>{const root=document.querySelector("article"),children=[...root.children];let card=null;for(const node of children){if(node.matches("script"))continue;if(node.matches("h2,h3")){card=document.createElement("section");card.className="settings-card";root.insertBefore(card,node);card.append(node)}else if(!card){card=document.createElement("section");card.className="settings-card";root.insertBefore(card,node);card.append(node)}else card.append(node)}})()</script>'''
    ui_trace='''<script>document.addEventListener("click",e=>{const b=e.target.closest("button,input[type=submit],[role=button]");if(!b)return;const label=(b.getAttribute("aria-label")||b.innerText||b.value||b.id||b.tagName).replace(/\\s+/g," ").trim().slice(0,80);fetch("/api/ui-event",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({page:document.querySelector("h1")?.innerText||"Page",button:label}),keepalive:true}).catch(()=>{})},true)</script>'''
    return f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · PhotoView</title><style>*{{box-sizing:border-box}}body{{margin:0;background:#10141d;color:#edf2f8;font:16px system-ui}}header{{background:#191f2b;padding:20px 4vw}}header small,small{{color:#a7b6cb}}main{{padding:24px 4vw}}nav{{display:flex;gap:8px;flex-wrap:wrap}}nav a,button{{padding:10px 14px;border-radius:9px;background:#252e3c;color:#d7e4f5;text-decoration:none;border:0;cursor:pointer}}nav a.active{{background:#315f98;color:#fff;box-shadow:inset 0 -3px #72c4ff}}article{{margin-top:20px;padding:22px;background:#191f2b;border:1px solid #30394a;border-radius:14px}}.settings-card{{min-width:0;margin:0 0 16px;padding:18px 20px;background:#202735;border:1px solid #394456;border-radius:12px;box-shadow:0 3px 12px #0002}}.settings-card h2,.settings-card h3{{margin-top:0}}.settings-card>section{{margin:12px 0;padding:14px;background:#1a2230;border:1px solid #394456;border-radius:10px}}.settings-card table{{display:block;overflow-x:auto}}.status-ok{{color:#75dfa0}}.status-error{{color:#ff8d8d}}.status-unknown{{color:#c4cedd}}.pending-item{{margin:12px 0;padding:14px;background:#1a2230;border:1px solid #394456;border-radius:10px}}.media-entry{{position:relative;padding:7px 0}}.media-preview{{display:none;position:absolute;z-index:5;left:clamp(220px,32vw,460px);top:0;width:min(380px,calc(100vw - 48px));padding:8px;background:#10141d;border:1px solid #57677c;border-radius:8px;box-shadow:0 8px 25px #0009}}.media-entry:hover .media-preview,.media-entry:focus-within .media-preview{{display:block}}.media-preview img,.media-preview video{{display:block;width:100%;max-height:260px;object-fit:contain;background:#000}}.open-media{{display:inline-block;margin-left:10px}}.media-viewer{{display:block;width:min(100%,1200px);max-height:78vh;object-fit:contain;background:#080a0e;border-radius:10px}}.database-layout{{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(320px,.8fr);gap:18px;align-items:start}}.database-folders{{min-width:0}}.database-preview-panel{{position:sticky;top:18px;min-height:360px;padding:16px;background:#1a2230;border:1px solid #394456;border-radius:10px}}.database-preview-image{{display:block;width:100%;max-height:72vh;object-fit:contain;background:#080a0e;border-radius:8px;margin:10px 0}}.database-tools{{margin:0 0 14px;padding:10px;background:#1a2230;border:1px solid #394456;border-radius:9px}}.upload-drop{{margin:10px 0;padding:26px 18px;text-align:center;border:2px dashed #6683a3;border-radius:12px;background:#1a2230;color:#cbd9eb;cursor:pointer}}.upload-drop.upload-dragging{{border-color:#43b5ff;background:#18324a;color:#fff}}.folder-drop>summary{{padding:4px;border-radius:7px}}.folder-drop.drag-over>summary{{background:#285478;outline:2px dashed #78c9ff}}.media-entry[draggable=true]{{cursor:grab}}.media-entry[draggable=true]:active{{cursor:grabbing}}input,select{{font:inherit;padding:9px;border-radius:7px;border:1px solid #57677c;background:#10141d;color:white}}table{{border-collapse:collapse;width:100%}}td,th{{padding:8px;border-bottom:1px solid #30394a;text-align:left}}code{{color:#9fd3ff}}@media(max-width:760px){{main{{padding:16px 4vw}}article{{padding:14px}}.settings-card{{padding:14px}}.database-layout{{grid-template-columns:1fr}}.database-preview-panel{{position:static;min-height:220px}}.media-preview{{left:0;top:calc(100% + 4px);width:min(360px,calc(100vw - 48px))}}}}{account_css}{THEME_CSS}</style>{THEME_SCRIPT}</head><body><script>addEventListener("pageshow",e=>{{if(e.persisted)location.reload()}});document.addEventListener("click",e=>{{if(!e.target.closest(".account-menu"))document.querySelector(".account-menu")?.removeAttribute("open")}});document.addEventListener("keydown",e=>{{if(e.key==="Escape")document.querySelector(".account-menu")?.removeAttribute("open")}})</script><header><div><small class="mobile-brand">PhotoView</small><h1>{escape(title)}</h1></div>{space_header() if can_manage_media(user) and not user.get('must_change') else ''}{profile}</header><main><nav>{nav}</nav><article>{content}{grouping_script}{ui_trace}</article></main></body></html>'''

def upload_description(event):
        ok=event['action']=='upload_received'
        label='Received' if ok else 'Failed'
        detail=event['detail'].rsplit(' from ',1)[0] if ok else event['detail']
        ext=Path(detail.split(' — ',1)[0]).suffix[1:].upper()
        if ext=='MOV':
            ext='MOV (QuickTime)'
            if not ok and ' — Supported types:' in detail:detail=detail.split(' — Supported types:')[0]+' — MOV was unsupported at upload time. Upload again to convert.'
        if ext:label+=' · '+ext
        return label,detail

@app.get('/api/import/history')
def import_history(before:int=0,u=Depends(current_user),source:str="all",failed:bool=False):
    if u['must_change']:raise HTTPException(403)
    admin=u['role']=='Admin'
    scope="(action GLOB 'usb_*' OR action IN ('upload_received','upload_failed'))" if admin else "actor=? AND action IN ('upload_received','upload_failed')"
    args=[] if admin else [u['username']]
    if source not in ('all','usb','upload'):raise HTTPException(400,'Unknown source')
    if source!='all':
        scope+=' AND action GLOB ?'
        args.append(source+'_*')
    if failed:scope+=" AND action IN ('usb_error','upload_failed')"
    if before:
        scope+=' AND id<?'
        args.append(before)
    with connect() as db:
        rows=db.execute('SELECT id,at,action,detail,actor FROM audit WHERE '+scope+' ORDER BY id DESC LIMIT 101',args).fetchall()
    entries=[]
    for row in rows[:100]:
        if row['action'].startswith('usb_'):
            label='USB · '+row['action'][4:].replace('_',' ').capitalize()
            detail=row['detail']
        else:
            status,detail=upload_description(row)
            label='Upload · '+status+(' · '+row['actor'] if admin else '')
        entries.append(dict(label=label,detail=detail,at=format_timestamp(row['at'])))
    return dict(entries=entries,cursor=rows[99]['id'] if len(rows)>100 else 0)

VIDEO_CHUNK=8*1024*1024
VIDEO_PARTS=ROOT/'.video-parts'
video_part_lock=threading.Lock()

def video_limit_mb():
    with connect() as db:
        row=db.execute("SELECT value FROM settings WHERE key='video_limit_mb'").fetchone()
    try:value=int(row[0]) if row else 500
    except (ValueError,TypeError):return 500
    return value if 1<=value<=5120 else 500

def video_limit_label(value):
    return f'{value//1024} GB' if value%1024==0 else f'{value} MB'

@app.post('/api/maintenance/video-limit')
def set_video_limit(data:dict,req:Request,u=Depends(require_admin)):
    value=data.get('mb')
    if req.headers.get('x-photoview')!='maintenance' or type(value) is not int or not 1<=value<=5120:
        raise HTTPException(400,'Choose a whole number from 1 to 5120 MB.')
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('video_limit_mb',?)",(str(value),))
    audit(u['username'],'video_limit_changed',video_limit_label(value))
    return dict(mb=value,label=video_limit_label(value))

def video_limit_panel():
    return '''<div class="database-tools" style="margin:12px 0;padding:12px">
<label for="video-limit"><strong>Video upload limit</strong> (MB per file)</label>
<input data-lpignore="true" autocomplete="off" id="video-limit" type="number" min="1" max="5120" step="1" required value="VALUE_MB" style="width:8em" list="video-sizes">
<datalist id="video-sizes"><option value="500">Default</option><option value="1024">1 GB</option><option value="2048">2 GB</option><option value="3072">3 GB</option><option value="4096">4 GB</option><option value="5120">5 GB</option></datalist>

<span id="video-limit-status" role="status"></span></div>
<script>(()=>{const field=document.getElementById('video-limit'),status=document.getElementById('video-limit-status');
let saved=field.value;
field.onchange=async()=>{
 if(!field.reportValidity()){field.value=saved;status.textContent='Enter 1–5120 MB.';return}
 field.disabled=true;status.textContent='Saving…';
 try{
  const r=await fetch('/api/maintenance/video-limit',{method:'POST',keepalive:true,headers:{'Content-Type':'application/json','X-PhotoView':'maintenance'},body:JSON.stringify({mb:field.valueAsNumber})});
  const x=await r.json();if(!r.ok)throw Error();saved=field.value=String(x.mb);status.textContent='Saved · '+x.label;
 }catch{field.value=saved;status.textContent='Could not confirm. Refresh to check.'}
 finally{field.disabled=false}
};
field.onkeydown=e=>{if(e.key==='Enter')field.blur()};
})();</script>'''.replace('VALUE_MB',str(video_limit_mb()))

def clean_video_parts():
    if not VIDEO_PARTS.is_dir():return
    with video_part_lock:
        for part in VIDEO_PARTS.iterdir():
            if part.suffix in ('.part','.ready') and time.time()-part.stat().st_mtime>3600:part.unlink(missing_ok=True)

def append_video_part(stream,uid,filename,total,offset,key):
    suffix=Path(filename).suffix.lower()
    if suffix not in ('.mp4','.mov') or LOW_MEMORY and suffix=='.mov':
        raise HTTPException(415,'Use H.264 MP4 on Light. Standard also supports MOV.')
    mb=video_limit_mb()
    if not 0<total<=mb*1048576:raise HTTPException(413,'Video limit is '+video_limit_label(mb)+' per file.')
    if not 0<=offset<total or (offset==0 and key) or (offset and not re.fullmatch('[a-f0-9]{32}',key)):
        raise HTTPException(400,'Invalid video upload offset or ID.')
    stream.seek(0,2);size=stream.tell();stream.seek(0)
    if size!=min(VIDEO_CHUNK,total-offset):raise HTTPException(400,'Incorrect video chunk length.')
    key=key or os.urandom(16).hex()
    tag=sha256(filename.encode()).hexdigest()[:16]
    path=VIDEO_PARTS/f'{int(uid)}-{key}-{total}-{tag}.part'
    with video_part_lock:
        VIDEO_PARTS.mkdir(mode=0o700,exist_ok=True)
        if offset and (not path.is_file() or path.stat().st_size!=offset):
            raise HTTPException(409,'Upload interrupted. Please select the video again.')
        if not offset and len(list(VIDEO_PARTS.glob(f'{int(uid)}-*.part')))>=8:
            raise HTTPException(429,'Too many unfinished videos. Inactive uploads expire after an hour.')
        reserve=512*1048576+(mb*1048576 if suffix=='.mov' else 0)
        if shutil.disk_usage(VIDEO_PARTS).free<total-offset+reserve:
            if offset:path.unlink(missing_ok=True)
            raise HTTPException(507,'Not enough free space on the Pi for this video and processing.')
        try:
            with path.open('ab' if offset else 'xb') as out:shutil.copyfileobj(stream,out,1024*1024)
        except OSError:
            path.unlink(missing_ok=True)
            raise HTTPException(507,'Could not write video to Pi storage.')
        if offset+size==total:
            ready=path.with_suffix('.ready')
            path.replace(ready)
            return key,ready
    return key,None

@app.post('/api/upload/chunk')
async def upload_video_chunk(file:UploadFile=File(...),total:int=Form(...),offset:int=Form(...),key:str=Form(''),save_as:str=Form(''),u=Depends(current_user)):
    from types import SimpleNamespace
    key,ready=await asyncio.to_thread(append_video_part,file.file,u['id'],file.filename or '',total,offset,key)
    if ready is None:return dict(key=key)
    staged=SimpleNamespace(filename=file.filename,file=ready)
    return await upload_media(staged,save_as,u,True,True)


def import_tabs(upload,usb=None,online=False,reviewer=None):
    limit=video_limit_label(video_limit_mb())
    formats=f'MP4 up to {limit}. Convert MOV to MP4 before uploading on Light.' if LOW_MEMORY else f'MP4 and MOV up to {limit}. Converted MP4 files must fit the same limit.'
    upload+=f'<p style="margin:20px 0 0"><small>Photos up to 25 MB · {formats} Use H.264 video and AAC audio for reliable playback.</small></p>'
    panels=([('usb','USB',usb)] if usb else [])+[('upload','Upload',upload),('logs','Logs','''<h3>Import history</h3>
<label>Source <select id="history-source"><option value="all">All logs</option><option value="usb">USB only</option><option value="upload">Upload only</option></select></label>
<label><input type="checkbox" id="history-failed"> Failed only</label>
<button type="button" id="history-refresh">Refresh</button> <span id="history-note" role="status"></span>
<ol id="history-list" style="list-style:none;padding:0;overflow-wrap:anywhere"></ol>
<button type="button" id="history-more" hidden>Show older entries</button>''')]
    if online:panels.insert(-1,('online','Online video',online_video_panel()))
    if reviewer:
        queue=pending_queue(reviewer)
        title=f'Pending approval <span id="pending-count">{queue["count"]}</span>'
        panel=f'''<h3>Pending approval</h3><p>Review photos and videos from uploads, email, Google Drive and local links.</p>
<p id="review-status" role="status"></p><div id="pending-uploads" data-revision="{queue['revision']}">{queue['html']}</div>'''
        panels.insert(0,('pending',title,panel))
    tabs=''.join(f'<button type="button" role="tab" id="tab-{key}" aria-controls="import-{key}">{title}</button>' for key,title,_ in panels)
    content=''.join(f'<div role="tabpanel" id="import-{key}" aria-labelledby="tab-{key}" hidden>{html}</div>' for key,_,html in panels)
    return '''<h2>Import</h2><style>
#import-tabs{display:flex;flex-wrap:wrap;gap:6px;border-bottom:1px solid var(--line);margin-bottom:18px}
#import-tabs button{flex:1;max-width:160px;margin:0;padding:12px 4px;border-radius:10px 10px 0 0}
#import-tabs #tab-pending{flex:0 1 205px;max-width:none;white-space:nowrap}
#pending-count{display:inline-block;padding:2px 8px;margin-left:4px;border-radius:20px;background:#ffd363;color:#312500;font-weight:700}
.pending-item{padding:16px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
#import-tabs [aria-selected=false]{background:transparent;color:var(--text);border:1px solid var(--line)}
.import-history{margin:16px 0;padding:12px;border:1px solid var(--line);border-radius:12px}
.import-history summary{cursor:pointer;font-weight:600}
.import-history summary:before{content:"Show "}
.import-history[open] summary:before{content:"Hide "}
#history-list li{padding:12px 0;border-bottom:1px solid var(--line)}
</style><div id="import-tabs" role="tablist" aria-label="Import">'''+tabs+'</div>'+content+'''<script>
(()=>{
 const byId=id=>document.getElementById(id),tabs=[...document.querySelectorAll('#import-tabs button')];
 const list=byId('history-list'),more=byId('history-more'),refresh=byId('history-refresh'),note=byId('history-note');
 const source=byId('history-source'),failed=byId('history-failed');
 if(!byId('tab-usb'))source.closest('label').hidden=true;
 let cursor=0;
 source.onchange=failed.onchange=()=>load();
 async function load(older=false){
  if(refresh.disabled)return;
  if(!older){list.replaceChildren();more.hidden=true}
  source.disabled=failed.disabled=more.disabled=refresh.disabled=true;note.textContent='Loading…';
  try{
   const r=await fetch('/api/import/history?'+new URLSearchParams({before:older?cursor:0,source:source.value,failed:failed.checked}),{cache:'no-store'});
   if(!r.ok)throw Error();
   const data=await r.json();
   if(!older)list.replaceChildren();
   for(const x of data.entries){
    const row=document.createElement('li'),label=document.createElement('strong'),time=document.createElement('small');
    label.textContent=x.label;time.textContent=x.at;
    row.append(label,' · ',time,document.createElement('br'),x.detail);list.append(row);
   }
   cursor=data.cursor;more.hidden=!cursor;
   note.textContent=list.children.length?'Newest first':'No matching imports.';
  }catch{note.textContent='Could not load history. Try Refresh.'}
  finally{source.disabled=failed.disabled=more.disabled=refresh.disabled=false}
 }
 refresh.onclick=()=>load();more.onclick=()=>load(true);
 function select(active,focus=false){
  for(const tab of tabs){
   const on=tab===active,panel=byId(tab.getAttribute('aria-controls'));
   tab.setAttribute('aria-selected',String(on));tab.tabIndex=on?0:-1;panel.hidden=!on;
   if(!on)panel.querySelectorAll('video').forEach(video=>video.pause());
  }
  if(focus){active.focus();history.replaceState(null,'','#'+active.id)}
  if(active.id==='tab-logs')load();
 }
 tabs.forEach((tab,i)=>{
  tab.onclick=()=>select(tab,true);
  tab.onkeydown=e=>{
   const j={ArrowRight:i+1,ArrowLeft:i-1,Home:0,End:tabs.length-1}[e.key];
   if(j!==undefined){e.preventDefault();select(tabs[(j+tabs.length)%tabs.length],true)}
  };
 });
 const pending=byId('pending-uploads'),badge=byId('pending-count'),notice=byId('review-status');
 const normal=byId('tab-usb')||byId('tab-upload');
 select(tabs.find(t=>'#'+t.id===location.hash)||(badge&&Number(badge.textContent)?byId('tab-pending'):normal));
 if(!pending)return;
 let reviewing=false,sequence=0;
 async function refreshQueue(){
  if(reviewing)return;
  const ticket=++sequence;
  try{
   const r=await fetch('/api/submissions/pending?revision='+encodeURIComponent(pending.dataset.revision),{cache:'no-store'});
   if(!r.ok)throw Error();
   const data=await r.json();
   if(ticket!==sequence)return;
   if(data.html!==undefined){pending.innerHTML=data.html;pending.dataset.revision=data.revision}
   badge.textContent=String(data.count);
   if(notice.textContent==='Could not refresh approvals.')notice.textContent='';
  }catch{if(ticket===sequence)notice.textContent='Could not refresh approvals.'}
 }
 pending.onclick=async e=>{
  const b=e.target.closest('button[data-review-id],#approve-all');
  if(!b||reviewing)return;
  const all=b.id==='approve-all';
  if(all&&!confirm('Approve every currently pending photo and video?'))return;
  reviewing=true;sequence++;b.disabled=true;notice.textContent='Saving…';
  try{
   const path=all?'approve-all':b.dataset.reviewId+'/review';
   const r=await fetch('/api/submissions/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({state:b.dataset.reviewState})});
   const data=await r.json();
   if(!r.ok)throw Error(data.detail||'Review failed');
   notice.textContent=all?'Approved '+data.approved+' items.':b.dataset.reviewState==='approved'?'Approved.':'Blocked.';
  }catch(err){notice.textContent=err.message}
  finally{b.disabled=false;reviewing=false;await refreshQueue()}
 };
 document.addEventListener('uploads-complete',refreshQueue);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshQueue()});
 setInterval(()=>{if(!document.hidden&&!reviewing)refreshQueue()},10000);
})();
</script>'''

def web_auto_approval():
    with connect() as db:row=db.execute("SELECT value FROM settings WHERE key='web_auto_approve'").fetchone()
    return bool(row and row[0]=='1')

@app.post('/api/upload/approval')
def upload_approval(data:dict,req:Request,u=Depends(require_admin)):
    if req.headers.get('x-photoview')!='upload' or not isinstance(data.get('enabled'),bool):raise HTTPException(400,'Invalid setting')
    enabled=data['enabled']
    with connect() as db:db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('web_auto_approve',?)",('1' if enabled else '0',))
    audit(u['username'],'web_auto_approve','enabled' if enabled else 'disabled')
    return dict(enabled=enabled)

def upload_panel(user):
    automatic=web_auto_approval()
    with connect() as db:
        events=db.execute("SELECT at,action,detail FROM audit WHERE actor=? AND action IN ('upload_received','upload_failed') ORDER BY id DESC LIMIT 20",(user['username'],)).fetchall()
    history=[]
    for event in events:
        label,detail=upload_description(event)
        state='received' if event['action']=='upload_received' else 'failed'
        history.append(f'<li class="upload-result" data-upload-state="{state}"><strong>{escape(label)}</strong> · {escape(detail)} · {escape(str(format_timestamp(event["at"])))}</li>')
    if user['role']=='Admin':
        sender_control='<p><label><input id="upload-auto" type="checkbox" autocomplete="off" '+('checked' if automatic else '')+'> Auto-approve new uploads from all accounts</label> <span role="status" id="upload-auto-result"></span></p>'
    else:
        sender_control='<p>'+('Uploads are approved automatically.' if automatic else 'Uploads will wait for approval.')+'</p>'
    return '''<style>.upload-result::before{display:inline-flex;align-items:center;justify-content:center;width:1.2em;height:1.2em;margin-right:.4em;border-radius:50%;font-weight:700;line-height:1;content:"·";color:var(--sub)}.upload-result[data-upload-state="received"]::before{content:"✓";background:#16803d;color:white}.upload-result[data-upload-state="uploading"]::before{content:"↻";color:#38bdf8}.upload-result[data-upload-state="failed"]::before{content:"×";background:#b91c1c;color:white}.upload-result[data-upload-state="unconfirmed"]::before{content:"?";background:#a16207;color:white}</style><h3>Upload photos and videos</h3>{{SENDER}}<p><label>Save as (optional, enter before choosing one file) <input id="upload-name" type="text" maxlength="180" placeholder="Keep original filename" style="width:min(460px,90vw)"></label></p><div id="upload-drop" class="upload-drop" role="button" tabindex="0" aria-label="Choose or drop photos and videos">Drop one or more photos and videos here, or click to choose files. Uploads start immediately.</div><input id="mediafile" type="file" multiple hidden accept=".jpg,.jpeg,.png,.bmp,.mp4,.mov,.heic,.heif,video/quicktime,image/jpeg,image/png,image/bmp,video/mp4"><p id="uploadresult" role="status">Choose one or more files to begin.</p><progress id="upload-progress" max="100" value="0" hidden aria-label="Upload progress" style="width:min(100%,34rem);height:20px"></progress><p id="upload-progress-text" role="status"></p><ol id="batch-results" hidden style="overflow-wrap:anywhere;max-height:16rem;overflow:auto"></ol><button type="button" hidden id="refresh-uploads">Refresh page and upload history</button><details class="import-history"><summary>Upload log</summary><h3>Your recent uploads</h3><ol id="upload-log" style="overflow-wrap:anywhere;max-height:18rem;overflow:auto">{{HISTORY}}</ol></details><script>(()=>{const file=document.querySelector("#mediafile"),drop=document.querySelector("#upload-drop"),name=document.querySelector("#upload-name"),result=document.querySelector("#uploadresult");
const list=document.getElementById('batch-results'),refresh=document.getElementById('refresh-uploads');
async function sendMedia(form,f,progress){
 const size=8*1024*1024;
 if(f.size<=size||!/[.](mp4|mov)$/i.test(f.name))return uploadWithProgress(form,progress);
 let key='';
 for(let start=0;start<f.size;start+=size){
  const end=Math.min(f.size,start+size);
  form.set('file',f.slice(start,end),f.name);
  form.set('total',String(f.size));form.set('offset',String(start));form.set('key',key);
  const response=await uploadWithProgress(form,(n,total)=>progress(start+(total?Math.floor((end-start)*n/total):0),f.size),'/api/upload/chunk');
  if(!response.ok||end===f.size)return response;
  const part=await response.json();
  if(!part.key)throw Error('Missing upload acknowledgement');
  key=part.key;
 }
}
function uploadWithProgress(form,progress,path='/api/upload'){
 return new Promise((resolve,reject)=>{
  const xhr=new XMLHttpRequest(),encoder=new TextEncoder();let controller,offset=0,started=false;
  const stream=new ReadableStream({start(value){controller=value}});
  const chunk=()=>{const text=xhr.responseText.slice(offset);offset=xhr.responseText.length;if(text)controller.enqueue(encoder.encode(text))};
  xhr.open('POST',path);
  xhr.upload.onprogress=event=>progress(event.loaded,event.lengthComputable?event.total:null);
  xhr.onreadystatechange=()=>{
   if(xhr.readyState===2&&xhr.status){
    started=true;resolve(new Response(stream,{status:xhr.status,headers:{'Content-Type':xhr.getResponseHeader('Content-Type')||'application/json'}}));
   }
  };
  xhr.onprogress=chunk;
  xhr.onload=()=>{chunk();controller.close();if(!started)reject(Error('Upload response unavailable'))};
  const fail=()=>{const error=Error('Upload interrupted. Check Pending before retrying.');controller.error(error);if(!started)reject(error)};
  xhr.onerror=fail;xhr.onabort=fail;xhr.send(form);
 });
}

const transferBar=document.getElementById('upload-progress'),transferText=document.getElementById('upload-progress-text');
let files=[],busy=false;
const auto=document.getElementById('upload-auto');
if(auto)auto.onchange=async()=>{
 const status=document.getElementById('upload-auto-result');
 auto.disabled=true;status.textContent='Saving…';
 try{
  const r=await fetch('/api/upload/approval',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'upload'},body:JSON.stringify({enabled:auto.checked})});
  if(!r.ok)throw Error();
  auto.checked=(await r.json()).enabled;status.textContent=auto.checked?'Auto-approval enabled':'Manual approval enabled';
 }catch{auto.checked=!auto.checked;status.textContent='Could not save. Refresh to check.'}
 finally{auto.disabled=false}
};
refresh.onclick=()=>location.reload();
function selectFiles(input){
 if(!input.length)return;
 if(!busy){files=[];list.replaceChildren();list.hidden=false;refresh.hidden=true}
 const batch=Array.from(input);
 const rename=batch.length===1?name.value.trim():'';
 name.value='';file.value='';
 for(const f of batch){
  files.push({file:f,rename});
  const row=document.createElement('li');row.className='upload-result';row.dataset.uploadState='queued';row.textContent=f.name+' · '+(f.size/1048576).toFixed(2)+' MB';list.append(row);
 }
 if(!busy)uploadQueue();
}
file.onchange=()=>selectFiles(file.files);
drop.onclick=()=>file.click();
drop.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();drop.click()}};
for(const event of ['dragenter','dragover','dragleave','drop'])drop.addEventListener(event,e=>{
 e.preventDefault();drop.classList.toggle('upload-dragging',(event==='dragenter'||event==='dragover'));
 if(event==='drop')selectFiles(e.dataTransfer.files);
});
async function uploadQueue(){
 busy=true;
 let received=0;
 for(const [i,item] of files.entries()){
  const f=item.file,filename=item.rename||f.name,row=list.children[i];
  result.textContent='Uploading '+(i+1)+' of '+files.length+' · '+filename+' · Keep this page open.';
  row.dataset.uploadState='uploading';
  row.textContent=filename+' · Uploading…';
  const format=f.name.includes('.')?f.name.split('.').pop().toUpperCase():'Unknown format';
  if(format==='MOV')row.textContent=filename+' · Uploading and converting MOV to MP4…';
  let message,uploadState='unconfirmed';
  try{
   const form=new FormData();
   form.append('stream_result','true');form.append('progress_events','true');form.append('file',f);form.append('save_as',item.rename);
   transferBar.hidden=false;transferBar.value=0;transferBar.setAttribute('aria-label','Upload progress');
   transferText.textContent='Starting upload '+(i+1)+' of '+files.length+'…';
   const response=await sendMedia(form,f,(loaded,total)=>{
    if(total){
     const percent=Math.min(100,Math.round(loaded/total*100));transferBar.value=percent;
     transferText.textContent='File '+(i+1)+' of '+files.length+' · '+percent+'% · '+(loaded/1048576).toFixed(1)+' / '+(total/1048576).toFixed(1)+' MB'+(loaded>=total?' · Processing…':'');
    }else{transferBar.removeAttribute('value');transferText.textContent=(loaded/1048576).toFixed(1)+' MB uploaded'}
   });
   let data;
   if(response.headers.get('content-type')?.includes('ndjson')){
    const reader=response.body.getReader(),decoder=new TextDecoder(),bar=document.createElement('progress');
    bar.max=100;bar.style.width='min(100%,22rem)';bar.setAttribute('aria-label','MOV conversion');
    let buffer='';
    while(true){
     const chunk=await reader.read();
     if(chunk.done)break;
     buffer+=decoder.decode(chunk.value,{stream:true});
     const lines=buffer.split(String.fromCharCode(10));buffer=lines.pop();
     for(const line of lines){
      if(!line.trim())continue;
      const event=JSON.parse(line);
      if(event.id||event.detail){data=event;continue}
      const pct=event.percent;
      if(pct==null)bar.removeAttribute('value');else bar.value=pct;
      const status=event.stage+(pct==null?'…':' · '+pct+'%');
      transferText.textContent='File '+(i+1)+' of '+files.length+' · '+status;transferBar.setAttribute('aria-label',event.stage);if(pct==null)transferBar.removeAttribute('value');else transferBar.value=pct;
      result.textContent=(i+1)+' of '+files.length+' · '+filename+' · '+status;
      row.replaceChildren(filename+' · '+status,document.createElement('br'),bar);
     }
    }
   }else data=await response.json().catch(()=>null);
   if(!response.ok||data?.detail){uploadState='failed';message='Failed · '+(data?.detail||'HTTP '+response.status)}
   else if(!data?.id)message='Unconfirmed · Check Pending before retrying';
   else{uploadState='received';received++;message='Received · #'+data.id+(data.state==='approved'?' · Auto-approved':data.warning?' · Pending approval (automatic approval failed)':' · Pending approval')}
  }catch(error){message='Unconfirmed · Check your connection and Pending before retrying'}
  row.dataset.uploadState=uploadState;
  row.textContent=filename+' · '+(format==='MOV'&&message.startsWith('Received')?'MOV → MP4 · 100%':format)+' · '+message;
  const log=document.getElementById('upload-log'),entry=document.createElement('li');
  entry.className='upload-result';entry.dataset.uploadState=uploadState;
  entry.textContent=row.textContent+' · '+new Date().toLocaleString();
  document.getElementById('empty-uploads')?.remove();log.prepend(entry);
  if(log.children.length>20)log.lastElementChild.remove();
 }
 result.textContent=received+' of '+files.length+' received. '+(files.length-received)+' failed or unconfirmed.';
 transferText.textContent=result.textContent;if(received===files.length)transferBar.value=100;
 files=[];busy=false;refresh.hidden=false;
 if(received)document.dispatchEvent(new Event('uploads-complete'));
};
})()</script>'''.replace('{{SENDER}}',sender_control).replace('{{HISTORY}}',''.join(history) or '<li id="empty-uploads">No uploads yet.</li>')

@app.get('/health')
def health(_=Depends(current_user)):
    return {'app':'PhotoView','version':VERSION,'status':'ok'}
@app.get('/')
def home(_=Depends(current_user)): return RedirectResponse('/preview',303)

@app.post('/api/password')
async def change_password(req:Request,u=Depends(current_user)):
    data=await req.json(); new=str(data.get('new_password',''))
    minimum=minimum_password_length(u)
    if len(new)<minimum: raise HTTPException(400,f'Use at least {minimum} characters')
    with connect() as db: db.execute('UPDATE users SET password_hash=?,must_change=0 WHERE id=?',(password_hash(new),u['id']))
    audit(u['username'],'password_changed'); return {'ok':True}
@app.post('/api/users')
async def add_user(req:Request,u=Depends(require_admin)):
    data=await req.json(); name=str(data.get('username','')).strip(); role=data.get('role','Photo manager'); email=str(data.get('email','')).strip()
    if not name or len(name)>64 or role not in ('Admin','Photo manager','View only'): raise HTTPException(400,'Enter username and valid role')
    initial=token_urlsafe(18) if role=='Admin' else 'photos'
    try:
        with connect() as db: db.execute('INSERT INTO users(username,email,role,password_hash,must_change,alerts) VALUES(?,?,?,?,1,?)',(name,email,role,password_hash(initial),int(bool(data.get('alerts')))))
    except sqlite3.IntegrityError: raise HTTPException(409,'Username already exists')
    audit(u['username'],'user_created',name); return {'username':name,'temporary_password':initial}

@app.patch('/api/users/{username}')
async def update_user(username:str,req:Request,u=Depends(require_admin)):
    data=await req.json()
    with connect() as db: target=db.execute('SELECT * FROM users WHERE username=?',(username,)).fetchone()
    if not target: raise HTTPException(404,'User not found')
    role=data.get('role',target['role']); email=str(data.get('email',target['email'])).strip(); active=int(bool(data.get('active',target['active']))); alerts=int(bool(data.get('alerts',target['alerts'])))
    if role not in ('Admin','Photo manager','View only'): raise HTTPException(400,'Invalid role')
    if username==u['username'] and (role!='Admin' or not active): raise HTTPException(400,'Cannot remove your own admin access')
    with connect() as db: db.execute('UPDATE users SET role=?,email=?,active=?,alerts=?,must_change=CASE WHEN ? THEN 1 ELSE must_change END WHERE id=?',(role,email,active,alerts,role=='Admin' and target['role']!='Admin',target['id']))
    audit(u['username'],'user_updated',username); return {'ok':True}

@app.post('/api/users/{username}/reset-password')
def reset_user_password(username:str,u=Depends(require_admin)):
    temporary=token_urlsafe(18)
    with connect() as db:
        cur=db.execute('UPDATE users SET password_hash=?,must_change=1 WHERE username=?',(password_hash(temporary),username))
        if cur.rowcount==0: raise HTTPException(404,'User not found')
    audit(u['username'],'password_reset',username)
    return {'username':username,'temporary_password':temporary}

CLOCK_CORNERS={'top-left':'Top left','top-right':'Top right','bottom-left':'Bottom left','bottom-right':'Bottom right'}

def playback_state():
    default={'clock_corner':'top-right','clock_format':'off','show_date':False,'clock_size':'medium','date_size':'medium','folders':None,'items':None,'shuffle':False,'interval':15,'transition':'fade','video_muted':True,'overlay_enabled':False,'overlay_fields':['filename','capture','dimensions']}
    with connect() as db: row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
    if row:
        try: default.update(json.loads(row['value']))
        except Exception: pass
    default.setdefault('image_quality','standard' if LOW_MEMORY else 'original')
    default.setdefault('include_approved',True)
    default.setdefault('clock_background',True)
    default.setdefault('show_time',default.get('clock_format','off') in ('12','24'))
    default.setdefault('show_day',default.get('show_date') is True)
    folders=[p.name for p in sorted((p for p in MEDIA.iterdir() if p.is_dir() and not p.is_symlink()),key=album_sorter())]
    available=folders
    if default['folders'] is None: default['folders']=available
    default['folders']=[x for x in default['folders'] if x in available]
    if isinstance(default.get('items'),list) and default.get('new_albums'):
        selected=set(default['items'])
        for album in default['new_albums']:
            if album.split('/')[0] in default['folders']:
                selected.update(i['path'] for i in media_items_in_folders([album]))
        default['items']=sorted(selected)
    return default,available

def media_items_in_folders(folders):
    items=[]; root=MEDIA.resolve()
    for folder in folders:
        base=MEDIA if folder=='__root__' else MEDIA/folder
        if not base.is_dir(): continue
        candidates=base.iterdir() if folder=='__root__' else base.rglob('*')
        for path in sorted(candidates):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in USB_TYPES: continue
            resolved=path.resolve()
            if not resolved.is_relative_to(root): continue
            relative=path.relative_to(MEDIA).as_posix()
            items.append({'path':relative,'name':path.name,'folder':'(Root)' if folder=='__root__' else folder,'kind':'video' if path.suffix.lower()=='.mp4' else 'image'})
    return items

from functools import lru_cache

ORDER_OPTIONS={'manual':'Manual / filename order','oldest':'Oldest first · year by year','newest':'Newest first · date taken','added':'Recently added','shuffle':'Shuffle'}
def current_order(cfg):
    return 'shuffle' if cfg.get('shuffle') else cfg.get('order','manual')

@lru_cache(maxsize=4096)
def capture_date(path,mtime_ns,size):
    try:
        if path.suffix.lower()=='.mp4':
            result=subprocess.run(['ffprobe','-v','error','-protocol_whitelist','file','-show_entries','format_tags=creation_time:stream_tags=creation_time','-of','default=nw=1:nk=1',str(path)],capture_output=True,text=True,timeout=5)
            for stamp in result.stdout.splitlines():
                try:
                    value=datetime.fromisoformat(stamp.replace('Z','+00:00')).astimezone().replace(tzinfo=None)
                    if value.year>1904:return value,'video'
                except ValueError:pass
        else:
            from PIL import Image
            source=browser_media(path).path if path.suffix.lower() in ('.heic','.heif') else path
            with Image.open(source) as photo:
                exif=photo.getexif()
                sub=exif.get_ifd(34665) if 34665 in exif else {}
                for key in (36867,36868,306):
                    stamp=sub.get(key) or exif.get(key)
                    if stamp:
                        try:return datetime.strptime(str(stamp)[:19],'%Y:%m:%d %H:%M:%S'),'photo'
                        except ValueError:pass
    except Exception:pass
    match=re.search(r'(?<!\d)((?:19|20)\d\d)[._-]?(\d\d)[._-]?(\d\d)(?:[T_ -]?(\d\d)[-:]?(\d\d)[-:]?(\d\d))?',path.stem)
    if match:
        try:return datetime(*(int(x or 0) for x in match.groups())),'name'
        except ValueError:pass
    return datetime.fromtimestamp(mtime_ns/1e9),'file'

def timeline(items,cfg):
    mode=current_order(cfg)
    if mode=='added':
        with connect() as db:
            dates=dict(db.execute("SELECT stored_name,MAX(received_at) FROM submissions WHERE state='approved' GROUP BY stored_name"))
    keys={}
    for item in items:
        path=MEDIA/item['path']
        try:st=path.stat()
        except OSError:continue
        if mode in ('oldest','newest') or cfg.get('show_year'):
            when,source=capture_date(path,st.st_mtime_ns,st.st_size)
            keys[item['path']]=when.timestamp()
            if cfg.get('show_year'):item['year']=str(when.year)
        if mode=='added':
            try:keys[item['path']]=datetime.fromisoformat(dates[item['path']]).timestamp()
            except (KeyError,ValueError,TypeError):keys[item['path']]=st.st_mtime
    if mode in ('added','oldest','newest'):
        items.sort(key=lambda i:keys.get(i['path'],0),reverse=mode!='oldest')

def local_audio_modes():
    with connect() as db:
        return {k[12:]:v for k,v in db.execute("SELECT key,value FROM settings WHERE key GLOB 'video_audio:*'")}

@app.post('/api/database/video-audio')
def set_video_audio(data:dict,req:Request,u=Depends(require_media_manager)):
    path=data.get('path')
    mode=data.get('mode')
    if req.headers.get('x-photoview')!='video-audio':raise HTTPException(403)
    if mode not in ('default','play','mute'):raise HTTPException(400,'Unknown audio option.')
    if not isinstance(path,str):raise HTTPException(400,'Choose a video.')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if path.startswith('youtube:'):
            if not db.execute('UPDATE online_videos SET muted=? WHERE id=?',({'default':2,'play':0,'mute':1}[mode],path[8:])).rowcount:
                raise HTTPException(404,'Saved link not found.')
        else:
            if editable_media(path).suffix.lower()!='.mp4':raise HTTPException(400,'Choose an MP4 video.')
            if mode=='default':db.execute('DELETE FROM settings WHERE key=?',('video_audio:'+path,))
            else:db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',('video_audio:'+path,mode))
    audit(u['username'],'video_audio',path+' '+mode)
    return dict(mode=mode)

def audio_controls(path,mode,default_muted,editable):
    muted=default_muted if mode=='default' else mode=='mute'
    icon='🔇' if muted else '🔊'
    if not editable:return '<small style="padding:6px">'+icon+(' Muted' if muted else ' Audio on')+'</small>'
    options=''.join(f'<option value="{v}" {"selected" if mode==v else ""}>{label}</option>' for v,label in [('default','Default'),('play','Play audio'),('mute','Mute')])
    return f'<div class="video-sound"><span aria-hidden="true">{icon}</span><select data-default="{int(default_muted)}" data-mode="{mode}" aria-label="Audio for {escape(path,quote=True)}">{options}</select></div>'

AUDIO_CONTROLS_HTML="""<style>
.video-sound{display:flex;gap:6px;align-items:center;padding:5px 9px;min-width:0;flex-wrap:wrap}
.video-sound select{min-width:0;flex:1;padding:5px;font-size:13px;max-width:180px}
.video-sound span{font-size:17px}
.video-sound small{width:100%;color:var(--sub)}
</style><script>
document.addEventListener('change',async e=>{
 const field=e.target.closest('.video-sound select');if(!field)return;
 const box=field.parentElement,path=box.dataset.online||field.closest('[data-media-path]').dataset.mediaPath;
 const msg=box.querySelector('small')||box.appendChild(document.createElement('small'));
 msg.setAttribute('role','status');msg.textContent='Saving…';field.disabled=true;
 try{
  const r=await fetch('/api/database/video-audio',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'video-audio'},body:JSON.stringify({path,mode:field.value}),keepalive:true});
  if(!r.ok)throw Error();
  field.dataset.mode=field.value;
  box.querySelector('span').textContent=(field.value==='default'?field.dataset.default==='1':field.value==='mute')?'🔇':'🔊';
  msg.remove();
  box.dispatchEvent(new CustomEvent('audio-saved',{detail:field.value}));
 }catch{field.value=field.dataset.mode;msg.textContent='Could not save. Try again.'}
 finally{field.disabled=false}
});
</script>"""

def playback_items(include_seasonal=False):
    config,available=playback_state(); items=media_items_in_folders(config['folders'])
    if isinstance(config.get('items'),list):
        chosen=set(config['items']); items=[item for item in items if item['path'] in chosen]
    if include_seasonal and 'seasonal_playback' in globals():
        items.extend(online_video_items(selected_only=True))
        items,seasonal=seasonal_playback(items)
        config=dict(config,_seasonal=seasonal)
    modes=local_audio_modes()
    for item in items:
        if item.get('kind')=='video':
            mode=modes.get(item['path'],'default')
            item['muted']=config['video_muted'] if mode=='default' else mode=='mute'
    if config.get('shuffle') and config.get('order_seed'):
        items=ordered_slides(items,config['order_seed'])
    elif not config.get('shuffle') and config.get('manual_order'):
        ranks={p:i for i,p in enumerate(config['manual_order'])}
        items.sort(key=lambda x:ranks.get(x['path'],len(ranks)))
    if current_order(config)=='manual' and config.get('new_albums'):
        prefixes=[p+'/' for p in config['new_albums']]
        ranks=set(config.get('manual_order',[]))
        items.sort(key=lambda item:len(prefixes) if item['path'] in ranks else next((i for i,p in enumerate(prefixes) if item['path'].startswith(p)),len(prefixes)))
    if current_order(config) in ('added','oldest','newest') or config.get('show_year'):
        timeline(items,config)
    return config,available,items

def ordered_slides(items,seed):
    return sorted(items,key=lambda item:sha256((seed+item['path']).encode()).digest())

@app.post('/api/playback/reorder')
async def reorder_slide(req:Request,u=Depends(require_media_manager)):
    data=await req.json()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _,_,items=playback_items()
        paths=[i['path'] for i in items]
        source=data.get('source'); position=data.get('position')
        if data.get('playlist')!=playlist_id(items):
            raise HTTPException(409,'The playlist changed. Refresh Images and try again.')
        if source not in paths or type(position)!=int or not 1<=position<=len(paths):
            raise HTTPException(400,'Choose a valid slideshow position.')
        paths.remove(source)
        paths.insert(position-1,source)
        row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
        saved=json.loads(row['value']) if row else {}
        saved.update(shuffle=False,order='manual',manual_order=paths)
        saved.pop('order_seed',None)
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('playback_config',?)",(json.dumps(saved),))
    return {'paths':paths,'playlist':playlist_id([{'path':x} for x in paths])}

@app.post('/api/playback/reshuffle')
def reshuffle(u=Depends(require_media_manager)):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        cfg,_,items=playback_items()
        if len(items)<2:
            raise HTTPException(400,'Select at least two slideshow items first.')
        row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
        saved=json.loads(row['value']) if row else {}
        seed=token_urlsafe(16)
        while ordered_slides(items,seed)[0]['path']==items[0]['path']:
            seed=token_urlsafe(16)
        saved.pop('manual_order',None)
        saved.update(shuffle=True,order='shuffle',order_seed=seed)
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('playback_config',?)",(json.dumps(saved),))
    return {'count':len(items)}


def safe_user_folder(sender):
    return re.sub(r'[^a-zA-Z0-9._+-]','_',sender)

def safe_media_filename(value):
    name=re.split(r'[\\/]',str(value or ''))[-1]
    name=''.join(c for c in name if ord(c)>=32 and ord(c)!=127).strip().strip('.')
    if not name: name='image'
    suffix=Path(name).suffix
    stem=Path(name).stem[:160]
    return (stem or 'image')+suffix[:20]

def unique_media_path(folder,name):
    name=safe_media_filename(name); target=folder/name
    if not os.path.lexists(target): return target
    stem=Path(name).stem; suffix=Path(name).suffix; index=2
    while True:
        candidate=folder/f'{stem} ({index}){suffix}'
        if not os.path.lexists(candidate): return candidate
        index+=1

def migrate_approved_filenames():
    """Restore sender filenames for previously approved files that used opaque IDs."""
    try:
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows=db.execute('SELECT id,sender,filename,stored_name FROM submissions WHERE state="approved"').fetchall()
            for row in rows:
                if '/' in row['stored_name']:continue  # Already stored with a folder and collision-safe filename
                owner=safe_user_folder(row['sender'])
                source=(MEDIA/owner/Path(row['stored_name']).name).resolve()
                if source.parent!=(MEDIA/owner).resolve() or not source.is_file(): continue
                if source.name==safe_media_filename(row['filename']): continue
                target=unique_media_path(source.parent,row['filename'])
                shutil.move(str(source),str(target))
                db.execute('UPDATE submissions SET stored_name=? WHERE id=?',(target.relative_to(MEDIA).as_posix(),row['id']))
            db.commit()
    except Exception:
        # A bad legacy row should not prevent the app from starting; it will be
        # visible in the database and can be repaired by a later startup.
        return

migrate_approved_filenames()

def media_metadata(path):
    st=path.stat(); info={'filename':path.name,'type':mimetypes.guess_type(path.name)[0] or path.suffix.lower().lstrip('.').upper(),'size_bytes':st.st_size,'modified':format_timestamp(datetime.fromtimestamp(st.st_mtime).astimezone().isoformat())}
    if path.suffix.lower() in ('.jpg','.jpeg','.png','.bmp','.heic','.heif'):
        try:
            from PIL import Image, ExifTags
            with Image.open(path) as image:
                info['dimensions']=f'{image.width} × {image.height} px'
                info['format']=image.format or path.suffix.lower().lstrip('.').upper()
                exif=image.getexif()
                ifd_values=[exif]
                for ifd in (ExifTags.IFD.Exif,ExifTags.IFD.GPSInfo,ExifTags.IFD.Interop):
                    try: ifd_values.append(exif.get_ifd(ifd))
                    except Exception: pass
                for values in ifd_values:
                    for tag_id,value in values.items():
                        tag=ExifTags.TAGS.get(tag_id,str(tag_id))
                        if tag in ('MakerNote','JPEGThumbnail'): continue
                        if isinstance(value,bytes):
                            try: value=value.decode('utf-8').strip('\x00 ')
                            except UnicodeDecodeError: continue
                        rendered=str(value)
                        if rendered and len(rendered)<=300: info[tag]=rendered
                try:
                    gps=exif.get_ifd(ExifTags.IFD.GPSInfo)
                    def coordinate(values,ref):
                        if len(values)!=3: return None
                        def numeric(v): return float(v.numerator)/float(v.denominator) if hasattr(v,'numerator') else float(v)
                        result=numeric(values[0])+numeric(values[1])/60+numeric(values[2])/3600
                        ref=ref.decode(errors='ignore') if isinstance(ref,bytes) else str(ref)
                        return -result if ref in ('S','W') else result
                    lat=coordinate(gps.get(2,()),gps.get(1,'')); lon=coordinate(gps.get(4,()),gps.get(3,''))
                    if lat is not None and lon is not None: info['GPS coordinates']=f'{lat:.6f}, {lon:.6f}'
                except Exception: pass
        except ImportError: info['metadata_note']='Install Pillow to read image dimensions and EXIF metadata.'
        except Exception as exc: info['metadata_note']='Image metadata could not be read: '+type(exc).__name__
    elif path.suffix.lower()=='.mp4':
        probe=shutil.which('ffprobe')
        if probe:
            try:
                result=subprocess.run([probe,'-v','error','-show_entries','format=duration,bit_rate:format_tags=creation_time:stream=codec_type,codec_name,width,height,avg_frame_rate,bit_rate','-of','json',str(path)],capture_output=True,text=True,timeout=8)
                if result.returncode==0:
                    details=json.loads(result.stdout); fmt=details.get('format',{}); streams=details.get('streams',[])
                    if fmt.get('duration'): info['duration']=f'{float(fmt["duration"]):.1f} seconds'
                    if fmt.get('bit_rate'): info['container_bit_rate']=f'{int(fmt["bit_rate"]):,} bit/s'
                    if fmt.get('tags',{}).get('creation_time'): info['creation_time']=fmt['tags']['creation_time']
                    video=next((stream for stream in streams if stream.get('codec_type')=='video'),None)
                    if video:
                        if video.get('codec_name'): info['video_codec']=video['codec_name']
                        if video.get('width') and video.get('height'): info['dimensions']=f'{video["width"]} × {video["height"]} px'
                        if video.get('avg_frame_rate') and video['avg_frame_rate']!='0/0': info['frame_rate']=video['avg_frame_rate']+' fps'
                    audio=next((stream for stream in streams if stream.get('codec_type')=='audio'),None)
                    if audio and audio.get('codec_name'): info['audio_codec']=audio['codec_name']
                else: info['metadata_note']='ffprobe could not read this video.'
            except Exception as exc: info['metadata_note']='Video metadata could not be read: '+type(exc).__name__
        else: info['metadata_note']='Install ffmpeg to read video stream metadata.'
    return info

EVENT_FORM=r'''<button type="button" id="ev-add">＋ Add event</button>
<dialog id="ev-dialog" aria-labelledby="ev-title"><form method="post" id="ev-form" enctype="multipart/form-data">
<h2 id="ev-title">Add event</h2><input type="hidden" name="ident" value="0">
<label>Event type<select name="kind"><option value="birthday">Birthday</option><option value="anniversary">Anniversary</option><option value="other">Other event</option></select></label>
<label>Name or event name<input name="name" required maxlength="100" placeholder="For example: Alex &amp; Sam’s anniversary" autocomplete="off"></label>
<div class="ev-date"><label>Day<input type="number" name="day" required min="1" max="31" placeholder="DD"></label>
<label>Month<select name="month" required></select></label>
<label>Year <small>(optional)</small><input type="number" name="year" min="1" placeholder="YYYY"></label></div>
<p><small>Repeats every year. For birthdays, the optional year is the birth year. For other events, it is the year the event began.</small></p>
<label>Choose from Images<select name="library"><option value="">Select a photo…</option>PHOTO_OPTIONS</select></label>
<label>Or upload a photo<input type="file" name="photo" accept=".jpg,.jpeg,.png,.heic,.heif,.bmp"></label>
<div class="ev-bar"><img id="ev-photo" hidden alt="Event photo"><label id="ev-clear" hidden><input type="checkbox" name="remove_photo" value="true"> Remove photo</label></div>
<label id="ev-frame-label">Birthday frame<select name="frame" id="ev-frame"><option value="">Standard greeting and banner</option><option value="gold">Gold Celebration</option><option value="balloons">Colourful Balloons</option></select></label>
<button type="button" id="ev-preview">Preview event</button>
<iframe hidden title="Event preview" id="ev-screen" style="width:100%;aspect-ratio:16/9;border:0;border-radius:10px" srcdoc="FRAME_SCREEN"></iframe>
<small id="ev-tip"></small>
<p id="ev-error"  role="alert" class="status-error"></p>
<div class="ev-bar"><button type="button" id="ev-delete">Delete event</button><div><button type="button" id="ev-cancel">Cancel</button> <button id="ev-save">Save event</button></div></div>
</form></dialog>'''
EVENT_HTML=r'''<h2>Family events</h2>
<style>
.ev-bar{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.ev-layout{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(245px,1fr);gap:24px;margin-top:20px}
.ev-layout h3{margin:0}.ev-nav{display:flex;gap:4px}
.ev-nav button,#ev-cancel,#ev-delete{color:var(--text);background:var(--field);border:1px solid var(--line);padding:7px 12px}
#ev-delete{color:var(--danger)}
#ev-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px;margin-top:14px}
#ev-grid>small{text-align:center;padding:6px 0}
#ev-grid .ev-cell{margin:0;display:flex;flex-direction:column;align-items:center;gap:4px;justify-content:flex-start;min-height:76px;background:var(--field);color:var(--text);border:1px solid transparent;border-radius:10px;padding:6px 1px;font-size:14px}
#ev-grid button.ev-cell:hover,#ev-grid .ev-today{border-color:var(--accent)}
#ev-grid .ev-birthday{background:var(--wash);color:var(--accent)}
.ev-list{margin-top:14px;max-height:540px;overflow:auto}
.ev-list .ev-person{width:100%;display:flex;align-items:center;text-align:left;gap:12px;padding:12px 4px;color:var(--text);background:none;border-bottom:1px solid var(--line);border-radius:0;margin:0;font:inherit;overflow-wrap:anywhere;white-space:normal}
.ev-person small{display:block}.ev-person b{display:block}.ev-person span:last-child{min-width:0}
.ev-list button.ev-person:hover{background:var(--wash)}
.ev-face,#ev-photo{border-radius:50%;width:50px;height:50px;object-fit:cover;flex:none}
span.ev-face{display:grid;place-items:center;background:var(--wash);color:var(--accent);font-weight:700}
#ev-grid .ev-face{width:30px;height:30px;max-width:95%;font-size:11px}
#ev-dialog{background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:20px;width:min(520px,95vw);max-height:92vh;padding:22px}
#ev-dialog::backdrop{background:#0009}
#ev-form label:not([hidden]){display:block;margin:9px 0}
#ev-form input:not([type=checkbox]),#ev-form select{width:100%;display:block;margin-top:5px}
.ev-date{display:grid;grid-template-columns:1fr 1.6fr 1.3fr;gap:8px;align-items:end}
@media(max-width:1120px){.ev-layout{grid-template-columns:1fr}}
@media(max-width:580px){#ev-grid{gap:2px}#ev-grid .ev-cell{min-height:59px;font-size:12px}#ev-grid .ev-face{width:22px;height:22px}.ev-date{grid-template-columns:1fr 1.8fr}.ev-date label:last-child{grid-column:1/-1}}
</style>
<div class="ev-bar"><small id="ev-count" role="status">Loading events…</small>EVENT_CONTROLS</div>
<div class="ev-layout"><div><div class="ev-bar"><h3 id="ev-month"></h3><div class="ev-nav"><button id="ev-prev" aria-label="Previous month">‹</button><button id="ev-today">Today</button><button id="ev-next" aria-label="Next month">›</button></div></div>
<div id="ev-grid"></div><p><small id="ev-hint"></small></p></div>
<div><h3>Upcoming events</h3><div class="ev-list" id="ev-list"></div></div></div>
<script>
(()=>{
const $=id=>document.getElementById('ev-'+id),form=$('form'),admin=!!form,months=Array.from({length:12},(_,i)=>new Date(2000,i,1).toLocaleString('en',{month:'long'}));
let people=[],today,month,localPic;
const make=(tag,text,cls)=>{const x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x};
async function api(path='',opts={}){
 const r=await fetch('/api/events'+path,{...opts,headers:{'X-PhotoView':'events'}});
 if(r.status===401){location.replace('/account/login');throw Error('Sign in again.')}
 if(r.status===413)throw Error('Choose a photo under 25 MB.');
 const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:'Check the event details.');return data;
}
function date(p,y){return new Date(y,p.month-1,Math.min(p.day,new Date(y,p.month,0).getDate()))}
function next(p){let d=date(p,Math.max(today.getFullYear(),p.year||0));return d<today?date(p,today.getFullYear()+1):d}
function face(p){
 const x=make(p.picture?'img':'span',undefined,'ev-face');
 if(p.picture){x.src='/api/events/'+p.id+'/photo';x.alt=''}else x.textContent=p.name.split(/\s+/).slice(0,2).map(w=>w[0]).join('').toUpperCase();
 return x;
}
function draw(){
 const m=month.getMonth(),y=month.getFullYear(),grid=$('grid'),list=$('list');
 $('month').textContent=months[m]+' '+y;
 $('count').textContent=people.length?people.length+' '+(people.length===1?'event':'events')+' · Repeats every year':'No events yet';
 $('hint').textContent=(admin?'Select a day to add an event or select an event to edit. ':'')+(people.some(p=>p.month===2&&p.day===29)?'February 29 events appear on February 28 in non-leap years.':'');
 grid.replaceChildren();list.replaceChildren();
 for(const label of ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'])grid.append(make('small',label));
 for(let i=0;i<(month.getDay()+6)%7;i++)grid.append(make('div'));
 for(let day=1;day<=new Date(y,m+1,0).getDate();day++){
  const d=new Date(y,m,day),matches=people.filter(p=>(!p.year||p.year<=y)&&+date(p,y)===+d);
  const cell=make(admin||matches.length?'button':'div',String(day),'ev-cell');
  if(+d===+today)cell.classList.add('ev-today');
  cell.title=day+' '+months[m]+' '+y+' '+matches.map(p=>p.name).join(', ');
  cell.setAttribute('aria-label',cell.title);
  if(matches.length){cell.classList.add('ev-birthday');cell.append(face(matches[0]));if(matches.length>1)cell.append(make('small','+'+(matches.length-1)))}
  cell.onclick=()=>{if(!matches.length){if(admin)edit(null,day,m+1);return}
   if(matches.length===1&&admin){edit(matches[0]);return}
   const person=$('person-'+matches[0].id);person.scrollIntoView({block:'nearest'});person.focus({preventScroll:true})};
  grid.append(cell);
 }
 for(const p of [...people].sort((a,b)=>next(a)-next(b))){
  const d=next(p),row=make(admin?'button':'div',undefined,'ev-person'),info=make('span');
  row.id='ev-person-'+p.id;row.tabIndex=0;
  const years=d.getFullYear()-p.year,age=p.year>=1000?(p.kind==='birthday'?' · Turns '+years:years>0?' · '+years+' year'+(years===1?'':'s'):''):'';
  const type=p.kind==='anniversary'?'Anniversary':p.kind==='other'?'Event':'Birthday';
  info.append(make('b',p.name),make('small',(+d===+today?'Today · ':'')+p.day+' '+months[p.month-1]+' · '+type+age));
  row.append(face(p),info);if(admin)row.onclick=()=>edit(p);list.append(row);
 }
 if(!people.length)list.append(make('p',admin?'Add an event to start your family calendar.':'No events have been added.'));
}
async function load(){const data=await api();today=new Date(data.today+'T00:00:00');people=data.people;if(!month)month=new Date(today.getFullYear(),today.getMonth(),1);draw()}
$('today').onclick=()=>{month=new Date(today.getFullYear(),today.getMonth(),1);draw()};
for(const [id,step] of [['prev',-1],['next',1]])$(id).onclick=()=>{month.setMonth(month.getMonth()+step);draw()};
function picture(src){$('photo').hidden=!src;if(src)$('photo').src=src;else $('photo').removeAttribute('src')}
function edit(p,day,m){
 form.reset();const f=form.elements;f.kind.value=p?.kind||'birthday';f.frame.value=p?.frame||'';eventType();$('screen').hidden=true;$('tip').textContent='';
 $('title').textContent=p?'Edit event':'Add event';$('error').textContent='';
 f.ident.value=p?.id||0;f.namedItem('name').value=p?.name||'';f.day.value=p?.day||day||'';f.month.value=p?.month||m||month.getMonth()+1;f.year.value=p?.year||'';
 $('delete').hidden=!p;$('clear').hidden=!p?.picture;picture(p?.picture?'/api/events/'+p.id+'/photo':'');
 $('dialog').showModal();f.namedItem('name').focus();
}
function eventType(){const birthday=form.elements.kind.value==='birthday';$('frame-label').hidden=!birthday;form.elements.frame.disabled=!birthday}
if(admin){
 const f=form.elements;
 f.kind.onchange=eventType;
 months.forEach((name,i)=>f.month.add(new Option(name,i+1)));
 $('add').onclick=()=>edit(null);
 let revision=0;
 form.addEventListener('input',()=>{revision++;$('screen').hidden=true;$('tip').textContent=''});
 $('dialog').addEventListener('close',()=>revision++);
 $('preview').onclick=async()=>{
  if(!form.reportValidity())return;
  const seq=++revision,screen=$('screen'),data=new FormData(form);
  data.set('preview','true');if(!f.photo.files.length)data.delete('photo');
  $('error').textContent='';
  try{
   const person=await api('',{method:'POST',body:data});
   if(seq!==revision)return;
   screen.hidden=false;screen.contentWindow.celebrate(person,false);
   $('tip').textContent=person.portraitURL||person.first?'Preview only. Save event to apply.':'Choose a photo to show inside the frame.';
   screen.scrollIntoView({block:'nearest'});
  }catch(err){$('error').textContent=err.message}
 };$('cancel').onclick=()=>$('dialog').close();
 $('dialog').onclose=()=>{if(localPic)URL.revokeObjectURL(localPic)};
 f.library.onchange=()=>{f.photo.value='';f.remove_photo.checked=false;picture(f.library.value?'/api/database/thumbnail?path='+encodeURIComponent(f.library.value):'')};
 f.photo.onchange=()=>{if(!f.photo.files.length)return;f.library.value='';f.remove_photo.checked=false;if(localPic)URL.revokeObjectURL(localPic);localPic=URL.createObjectURL(f.photo.files[0]);picture(localPic)};
 f.remove_photo.onchange=()=>{f.library.value='';f.photo.value='';picture(f.remove_photo.checked?'':'/api/events/'+f.ident.value+'/photo')};
 form.onsubmit=async e=>{
  e.preventDefault();$('save').disabled=true;
  try{const data=new FormData(form);if(!f.photo.files.length)data.delete('photo');await api('',{method:'POST',body:data});month=new Date(today.getFullYear(),Number(f.month.value)-1,1);$('dialog').close();await load()}
  catch(err){$('error').textContent=err.message}finally{$('save').disabled=false}
 };
 $('delete').onclick=async()=>{if(!confirm('Delete this event from Events?'))return;try{await api('/'+f.ident.value,{method:'DELETE'});$('dialog').close();await load()}catch(err){$('error').textContent=err.message}};
}
load().catch(err=>$('count').textContent=err.message);
})();
</script>'''
def birthday_access(user):
    if user.get('must_change'): raise HTTPException(403,'Change your password first.')

@app.get('/api/events')
def birthdays(u=Depends(current_user)):
    birthday_access(u)
    with connect() as db:
        rows=db.execute('SELECT id,name,day,month,year,frame,kind,photo IS NOT NULL AS picture FROM birthdays ORDER BY name COLLATE NOCASE').fetchall()
    return {'today':datetime.now().date().isoformat(),'people':[dict(row) for row in rows]}

@app.get('/api/events/{ident}/photo')
def birthday_photo(ident:int,u=Depends(current_user)):
    from fastapi.responses import Response
    birthday_access(u)
    with connect() as db: row=db.execute('SELECT photo FROM birthdays WHERE id=?',(ident,)).fetchone()
    if not row or not row['photo']: raise HTTPException(404,'No birthday photo')
    return Response(row['photo'],media_type='image/jpeg',headers={'Cache-Control':'private, no-store'})

def birthday_portrait(upload,library):
    import tempfile
    from PIL import Image,ImageOps
    with tempfile.TemporaryDirectory() as tmp:
        if library:
            source=(MEDIA/library).resolve()
            if not source.is_relative_to(MEDIA.resolve()) or not source.is_file() or source.suffix.lower() not in USB_TYPES-{'.mp4'}:
                raise HTTPException(400,'Choose a photo from Images.')
        else:
            suffix=Path(upload.filename or '').suffix.lower()
            if suffix not in USB_TYPES-{'.mp4'}:raise HTTPException(415,'Choose a JPG, HEIC, PNG or BMP photo.')
            source=Path(tmp)/('picture'+suffix)
            raw=upload.file.read(25*1024*1024+1)
            if len(raw)>25*1024*1024:raise HTTPException(413,'Photos must be 25 MB or smaller.')
            source.write_bytes(raw)
        try:
            if source.suffix.lower() in ('.heic','.heif'):
                output=Path(tmp)/'portrait.jpg'
                subprocess.run(['heif-convert',str(source),str(output)],capture_output=True,timeout=30,check=True)
                source=output
            with Image.open(source) as im:
                im.draft('RGB',(800,800));im.thumbnail((800,800))
                result=io.BytesIO()
                ImageOps.exif_transpose(im).convert('RGB').save(result,'JPEG',quality=88)
                return result.getvalue()
        except Exception:raise HTTPException(415,'Could not read this picture. Try a JPEG or PNG.')

@app.post('/api/events')
def save_birthday(req:Request,name:str=Form(...),day:int=Form(...),month:int=Form(...),year:str=Form(''),ident:int=Form(0),library:str=Form(''),remove_photo:bool=Form(False),frame:str=Form(''),kind:str=Form('birthday'),preview:bool=Form(False),photo:UploadFile=File(None),u=Depends(require_admin)):
    birthday_access(u)
    from_people=req.headers.get('x-photoview')=='people'
    if not from_people and req.headers.get('x-photoview')!='events':raise HTTPException(403,'Use Events or People to save birthdays.')
    if kind not in ('birthday','anniversary','other') or (from_people and kind!='birthday'):raise HTTPException(400,'Choose a valid event type.')
    if kind!='birthday':frame=''
    name=name.strip()
    if not 1<=len(name)<=100:raise HTTPException(400,'Enter a name up to 100 characters.')
    try:
        birth=int(year) if year else None
        if birth is not None and birth<1000:raise ValueError()
        date=datetime(birth or 2000,month,day).date()
        if kind=='birthday' and birth and date>datetime.now().date():raise ValueError()
    except (ValueError,OverflowError):raise HTTPException(400,'Enter a valid event date. The year can be blank; birth years must not be in the future.')
    if frame not in ('','gold','balloons'):raise HTTPException(400,'Choose a birthday frame.')
    picture=birthday_portrait(photo,library) if library or (photo and photo.filename) else None
    with connect() as db:
        if from_people:
            db.execute('BEGIN IMMEDIATE')
            matches=[r for r in db.execute('SELECT id,name,frame FROM birthdays WHERE kind="birthday"') if r['name'].strip().casefold()==name.casefold()]
            if len(matches)>1:raise HTTPException(409,'Multiple birthdays share this name. Rename them in Events first.')
            if (matches[0]['id'] if matches else 0)!=ident:raise HTTPException(409,'Birthday changed. Refresh the page.')
            if matches and req.headers.get('x-profile-edit')!='1':frame=matches[0]['frame']
        if preview:
            if ident and not picture and not remove_photo:
                row=db.execute("SELECT photo FROM birthdays WHERE id=?",(ident,)).fetchone()
                if row:picture=row[0]
            result=dict(name=name,kind=kind,frame=frame,banner=banner_version() if kind=='birthday' else '',id=ident)
            if picture:result['portraitURL']='data:image/jpeg;base64,'+base64.b64encode(picture).decode()
            elif kind=='birthday':
                paths={r[0] for r in db.execute("SELECT path,name FROM person_tags") if r[1].strip().casefold()==name.casefold()}
                result['first']=next((i['path'] for i in playback_items()[2] if i['kind']=='image' and i['path'] in paths),'')
            if kind=='birthday' and birth and (not ident or event_preferences(db,ident)['show_age']):
                today=datetime.now().date()
                import calendar
                age=today.year-birth+int((month,min(day,calendar.monthrange(today.year,month)[1])) < (today.month,today.day))
                result['born']='Born '+date.strftime('%d %B %Y').lstrip('0')+' · Age '+str(age)
            return result
        if ident:
            cur=db.execute('UPDATE birthdays SET name=?,day=?,month=?,year=?,photo=CASE WHEN ? THEN ? ELSE photo END WHERE id=?',(name,day,month,birth,picture is not None or remove_photo,picture,ident))
            if not cur.rowcount:raise HTTPException(404,'Birthday not found.')
        else:
            ident=db.execute('INSERT INTO birthdays(name,day,month,year,photo) VALUES(?,?,?,?,?)',(name,day,month,birth,picture)).lastrowid
        db.execute('UPDATE birthdays SET frame=?,kind=? WHERE id=?',(frame,kind,ident))
        if kind!='birthday':db.execute('DELETE FROM birthday_news WHERE ident=?',(ident,))
        sync_birthday_refs(db)
        if from_people:return event_preferences(db,ident)
    return {'id':ident}

@app.delete('/api/events/{ident}')
def delete_birthday(ident:int,u=Depends(require_admin)):
    birthday_access(u)
    with connect() as db:
        db.execute('DELETE FROM birthday_news WHERE ident=?',(ident,))
        db.execute('DELETE FROM birthdays WHERE id=?',(ident,))
        sync_birthday_refs(db)
    return {'ok':True}

def valid_dob(row):
    if not row['year'] or not 1000<=row['year']<=datetime.now().year:return None
    try:return datetime(row['year'],row['month'],row['day']).date()
    except ValueError:return None

def current_age(dob,today):
    import calendar
    if not dob or dob>today:return None
    anniversary=dob.replace(year=today.year,day=min(dob.day,calendar.monthrange(today.year,dob.month)[1]))
    return today.year-dob.year-int(today<anniversary)

def event_preferences(db,ident):
    row=db.execute("SELECT * FROM birthdays WHERE id=?",(ident,)).fetchone()
    if not row:raise HTTPException(404,'Add a birthday in Events first.')
    dob=valid_dob(row)
    key=dob.isoformat() if dob else ''
    prefs=db.execute('SELECT show_age,enabled,stories,version FROM birthday_news WHERE ident=? AND dob=?',(ident,key)).fetchone()
    return dict(id=ident,age=current_age(dob,datetime.now().date()),picture=bool(row["photo"]),frame=row["frame"] or "",day=row["day"],month=row["month"],year=row["year"],dob=key,label=dob.strftime('%d %B %Y').lstrip('0') if dob else '',show_age=bool(prefs['show_age']) if prefs else True,enabled=bool(prefs and prefs['enabled']),stories=json.loads(prefs['stories']) if prefs else [],version=prefs['version'] if prefs else '')

def guardian_archive(date):
    from html.parser import HTMLParser
    from urllib.request import urlopen,Request as WebRequest
    from urllib.parse import urlsplit
    stamp=date.strftime('%Y/%b/%d').lower()
    articles={}
    class Headlines(HTMLParser):
        link=None
        def handle_starttag(self,tag,attrs):
            if tag!='a':return
            attrs=dict(attrs);href=attrs.get('href','')
            if href.startswith('/'):href='https://www.theguardian.com'+href
            parts=urlsplit(href)
            if parts.scheme=='https' and parts.netloc=='www.theguardian.com' and '/'+stamp+'/' in parts.path and attrs.get('data-link-name')=='article':
                self.link=href;self.words=[]
        def handle_data(self,text):
            if self.link:self.words.append(text)
        def handle_endtag(self,tag):
            if tag=='a' and self.link:
                text=' '.join(' '.join(self.words).split())
                if 8<len(text)<=180:articles.setdefault(self.link,text)
                self.link=None
    if date.year<1999:return []
    for section in ('world','theguardian'):
        url='https://www.theguardian.com/'+section+'/'+stamp+('/all' if section=='world' else '')
        try:
            with urlopen(WebRequest(url,headers={'User-Agent':'PhotoView birthday archive/1.0'}),timeout=10) as response:
                Headlines().feed(response.read(3000000).decode('utf8','replace'))
        except OSError:
            if section=='theguardian':raise HTTPException(502,'The archive is unavailable. Try again or upload a clipping.')
        if articles:break
    return [{'title':title,'url':link} for link,title in list(articles.items())[:16]]

@app.post('/api/people/{ident}/archive')
def search_archive(ident:int,req:Request,u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    with connect() as db:dob=event_preferences(db,ident)['dob']
    if not dob:raise HTTPException(400,'Set the complete birth date in Events first.')
    return {'articles':guardian_archive(datetime.fromisoformat(dob).date())}

@app.post('/api/people/{ident}/birthday-settings')
def save_event_preferences(ident:int,req:Request,options:str=Form(...),clipping:UploadFile=File(None),u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    data=json.loads(options)
    with connect() as db:pref=event_preferences(db,ident)
    if data.get('dob')!=pref['dob'] or not pref['dob']:raise HTTPException(409,'Check the birthday in Events and refresh.')
    stories=data.get('stories',[])
    stamp=datetime.fromisoformat(pref['dob']).strftime('%Y/%b/%d').lower()
    if len(stories)>3 or any(not x['url'].startswith('https://www.theguardian.com/') or '/'+stamp+'/' not in x['url'] or not 1<=len(x['title'])<=180 for x in stories):
        raise HTTPException(400,'Select up to three headlines from that date.')
    image=None
    if clipping and clipping.filename:
        from PIL import Image,ImageOps
        raw=clipping.file.read(25*1024*1024+1)
        if len(raw)>25*1024*1024:raise HTTPException(413,'Choose an image under 25 MB.')
        try:
            with Image.open(io.BytesIO(raw),formats=['PNG','JPEG','WEBP']) as im:
                if im.width*im.height>40000000:raise ValueError()
                im.thumbnail((2400,1600));out=io.BytesIO()
                ImageOps.exif_transpose(im).convert('RGB').save(out,'JPEG',quality=92)
                image=out.getvalue()
        except Exception:raise HTTPException(415,'Choose a JPEG, PNG or WebP clipping.')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if event_preferences(db,ident)['dob']!=pref['dob']:raise HTTPException(409,'Birthday changed. Refresh.')
        version=token_urlsafe(10) if image else ''
        if not image and not data.get('remove') and pref['version']:
            image=db.execute('SELECT clipping FROM birthday_news WHERE ident=?',(ident,)).fetchone()[0]
            version=pref['version']
        if data.get('enabled') and not stories and not image:raise HTTPException(400,'Choose a headline or upload a clipping first.')
        db.execute('INSERT OR REPLACE INTO birthday_news VALUES(?,?,?,?,?,?,?)',(ident,pref['dob'],int(bool(data.get('show_age'))),int(bool(data.get('enabled'))),json.dumps(stories),version,image))
        return event_preferences(db,ident)

def clipping_image(ident,local):
    from fastapi.responses import Response
    with connect() as db:
        pref=event_preferences(db,ident)
        if local and (not pref['enabled'] or not any(p['id']==ident for p in (birthday_plan([]) or {}).get('people',[]))):raise HTTPException(404)
        if not pref['version']:raise HTTPException(404)
        image=db.execute('SELECT clipping FROM birthday_news WHERE ident=?',(ident,)).fetchone()[0]
    return Response(image,media_type='image/jpeg',headers={'Cache-Control':'private,no-store'})

@app.get('/api/display/clipping/{ident}')
def display_clipping(ident:int):return clipping_image(ident,True)

@app.get('/api/events/{ident}/clipping')
def view_clipping(ident:int,u=Depends(current_user)):
    birthday_access(u)
    return clipping_image(ident,u['role']!='Admin')

def reminder_enabled():
    with connect() as db:
        row=db.execute("SELECT value FROM settings WHERE key='birthday_reminder'").fetchone()
    return not row or row[0]=='1'

def birthday_reminder(today=None):
    from datetime import timedelta
    import calendar
    if birthday_mode()=='off' or not reminder_enabled():return []
    day=(today or datetime.now().date())+timedelta(days=1)
    with connect() as db:
        return [r[0] for r in db.execute('SELECT name FROM birthdays WHERE kind="birthday" AND month=? AND min(day,?)=? ORDER BY name',(day.month,calendar.monthrange(day.year,day.month)[1],day.day))]

def reminder_photos(items,names):
    if not names:return {}
    wanted={name.strip().casefold():name for name in names}
    photos={item['path'] for item in items if item['kind']=='image'}
    matches={}
    with connect() as db:
        for path,tag in db.execute('SELECT path,name FROM person_tags ORDER BY name'):
            name=wanted.get(tag.strip().casefold())
            if name and path in photos and name not in matches.setdefault(path,[]):
                matches[path].append(name)
    return matches

def birthday_mode():
    with connect() as db:
        row=db.execute("SELECT value FROM settings WHERE key='birthday_mode'").fetchone()
    return row['value'] if row else 'spotlight'

@app.post('/api/events/display')
async def birthday_setting(req:Request,u=Depends(require_admin)):
    birthday_access(u)
    data=await req.json()
    mode=data.get('mode')
    if req.headers.get('x-photoview')!='events' or mode not in ('off','greeting','spotlight'):
        raise HTTPException(400,'Choose a birthday display option.')
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('birthday_mode',?)",(mode,))
        if 'reminder' in data:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('birthday_reminder',?)",('1' if data['reminder'] else '0',))
    return {'mode':mode}

def birthday_plan(items,today=None):
    import calendar
    today=today or datetime.now().date()
    mode=birthday_mode()
    if mode=='off':return None
    last=calendar.monthrange(today.year,today.month)[1]
    with connect() as db:
        people=[dict(r) for r in db.execute('SELECT id,name,frame,kind,year,photo IS NOT NULL AS picture FROM birthdays WHERE month=? AND min(day,?)=? AND (year IS NULL OR year<=?) ORDER BY name,id',(today.month,last,today.day,today.year))]
        if not people:return None
        tags={}
        for path,name in db.execute('SELECT path,name FROM person_tags'):
            tags.setdefault(name.strip().casefold(),set()).add(path)
    order=[]
    featured=[]
    version=banner_version()
    for person in people:
        person['banner']=version if person['kind']=='birthday' else ''
        photos=tags.get(person['name'].strip().casefold(),set()) if person['kind']=='birthday' else set()
        indices=[i for i,item in enumerate(items) if item['path'] in photos and item['kind']=='image']
        person['first']=items[indices[0]]['path'] if indices else ''
        person['count']=len(indices)
        featured.append(indices)
    # Negative indices represent the greeting cards. Never rewrite the saved playlist.
    with connect() as db:
        for i,person in enumerate(people):
            pref=event_preferences(db,person['id'])
            if person['picture']:
                portrait=db.execute('SELECT photo FROM birthdays WHERE id=?',(person['id'],)).fetchone()
                person['portraitVersion']=sha256(portrait[0]).hexdigest()[:16] if portrait and portrait[0] else ''
            order.append(-i-1)
            if person['kind']!='birthday':continue
            if not pref['dob']:continue
            if pref['show_age']:
                years=today.year-int(pref['dob'][:4])
                person['age']=years
                person['born']='Born '+pref['label']+' · Age '+str(years)
            if pref['enabled']:
                for story in pref['stories']:
                    order.append(dict(id=person['id'],name=person['name'],edition=pref['label'],headline=story['title']))
                if pref['version']:
                    order.append(dict(id=person['id'],name=person['name'],edition=pref['label'],clip=pref['version']))
    if mode=='greeting':
        order.extend(range(len(items)))
    else:
        focus=list(dict.fromkeys(i for pos in range(max(map(len,featured))) for group in featured for i in group[pos:pos+1]))
        chosen=set(focus)
        others=[i for i in range(len(items)) if i not in chosen]
        # Space out a small collection of portraits and keep every original slide.
        for i in range(max(len(focus),(len(others)+2)//3)):
            if i<len(focus):order.append(focus[i])
            elif focus and i%2==0:order.append(focus[(i//2)%len(focus)])
            elif not focus and i and i%4==0 and len(others)-3*i>=3:
                order.extend(-j-1 for j,p in enumerate(people) if p['picture'])
            order.extend(others[3*i:3*i+3])
    greetings={}
    for person,indices in zip(people,featured):
        label=person['name']+(f" · {person['age']} today" if 'age' in person else '')
        for index in indices:greetings.setdefault(items[index]['path'],[]).append(label)
    return dict(people=people,order=order,date=today.isoformat(),mode=mode,greetings=greetings)

@app.get('/api/display/birthday/{ident}')
def display_portrait(ident:int):
    plan=birthday_plan([])
    if not plan or not any(p['id']==ident for p in plan['people']):raise HTTPException(404)
    from fastapi.responses import Response
    with connect() as db:row=db.execute('SELECT photo FROM birthdays WHERE id=?',(ident,)).fetchone()
    if not row or not row['photo']:raise HTTPException(404)
    return Response(row['photo'],media_type='image/jpeg',headers={'Cache-Control':'no-store'})


def banner_version():
    with connect() as db:
        row=db.execute("SELECT value FROM settings WHERE key='birthday_banner_version'").fetchone()
    return row['value'] if row else ''

@app.post('/api/events/banner')
def change_banner(req:Request,art:UploadFile=File(None),restore:bool=Form(False),u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='events':raise HTTPException(403)
    if restore:
        with connect() as db:db.execute("DELETE FROM settings WHERE key IN ('birthday_banner_version','birthday_banner_png')")
        return {'ok':True}
    if not art or not art.filename:raise HTTPException(400,'Choose a banner image first.')
    raw=art.file.read(25*1024*1024+1)
    if len(raw)>25*1024*1024:raise HTTPException(413,'Choose a banner under 25 MB.')
    from PIL import Image,ImageOps
    try:
        with Image.open(io.BytesIO(raw),formats=['PNG','JPEG','WEBP']) as pic:
            if pic.width*pic.height>40000000:raise ValueError()
            pic.thumbnail((2560,1440))
            buf=io.BytesIO()
            ImageOps.exif_transpose(pic).convert('RGBA').save(buf,'PNG')
    except Exception:raise HTTPException(415,'Choose a valid PNG, JPEG or WebP image under 40 megapixels.')
    version=token_urlsafe(12)
    with connect() as db:
        db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",[('birthday_banner_png',buf.getvalue()),('birthday_banner_version',version)])
    return {'version':version}

def read_banner():
    from fastapi.responses import Response
    with connect() as db:row=db.execute("SELECT value FROM settings WHERE key='birthday_banner_png'").fetchone()
    if not row:raise HTTPException(404)
    return Response(row['value'],media_type='image/png',headers={'Cache-Control':'private, no-cache'})

@app.get('/api/events/banner')
def web_banner(u=Depends(current_user)):
    birthday_access(u)
    return read_banner()

@app.get('/api/display/banner')
def kiosk_banner():
    return read_banner()

BIRTHDAY_VIEW='<style>\n#celebration .born-line{font:500 2.25cqw/1.4 system-ui;color:#fff7e5;margin-top:1.2cqw;display:block}\n#celebration .edition{position:absolute;inset:0;background:#f8f1de;color:#242324;max-width:none;width:100%;z-index:3;display:flex;flex-direction:column;justify-content:center;align-items:center;padding:4cqw;box-sizing:border-box}\n#celebration .edition[hidden]{display:none}\n#celebration .edition header{display:block;background:none;color:#302c28;width:90%;text-align:center;font:700 2.4cqw/1.3 Georgia,serif;padding:1cqw;border-top:.35cqw double currentColor;border-bottom:.12cqw solid currentColor;margin:0}\n#celebration .edition p{font:700 4.2cqw/1.14 Georgia,serif;max-width:90%;margin:3cqw 0;overflow-wrap:anywhere}\n#celebration .edition footer{font:600 2cqw/1.3 system-ui;color:#705441}\n#celebration .edition img{border:none;box-shadow:none;border-radius:0;width:90%;height:38cqw;object-fit:contain}\n</style><style>\n#celebration{position:absolute;inset:0;z-index:15;container-type:inline-size;overflow:hidden;background:radial-gradient(ellipse at 80% 20%,#553053,transparent 55%),radial-gradient(ellipse at 0% 100%,#1c545d,transparent 60%),#10172e;color:#fff8ee;display:flex;align-items:center;justify-content:center;gap:5%;font-family:system-ui}\n#celebration[hidden],#celebration img[hidden]{display:none}\n#celebration img{position:static;opacity:1;width:33cqw;height:33cqw;border-radius:50%;object-fit:cover;border:.45cqw solid #ffdb95;box-shadow:0 0 0 .65cqw #ffdb9526,0 2cqw 6cqw #0005}\n#celebration div{max-width:52%;text-align:center;line-height:1.12}\n#celebration b{display:block;font-size:4.6cqw;letter-spacing:-.04em;font-weight:500}\n#celebration strong{display:block;font:italic 700 8cqw/1.12 Georgia,serif;color:#ffdd9f;overflow-wrap:anywhere}\n#celebration span{font-size:2.6cqw;display:block;color:#ffda94;margin:1.3cqw}\n#celebration:before,#celebration:after{position:absolute;inset:0;content:"";pointer-events:none;background:radial-gradient(ellipse at 8% 12%,#ffc4b0 .36cqw,transparent .4cqw),radial-gradient(ellipse at 88% 9%,#ffdf93 .4cqw,transparent .5cqw),radial-gradient(circle at 92% 88%,#79d9d2 .35cqw,transparent .4cqw),radial-gradient(circle at 47% 90%,#ffbdc6 .4cqw,transparent .44cqw)}\n#celebration:after{transform:rotate(180deg)}\n#celebration #birthday-art{border:none;border-radius:0;box-shadow:none;object-fit:contain;width:47cqw;height:28cqw}\n#celebration.custom b,#celebration.custom span{display:none}\n#celebration.custom strong{font-size:5cqw!important;max-height:18cqw}\n#celebration.custom div{width:49cqw}\n#celebration.custom>img[hidden]+div{width:80cqw;max-width:80cqw}\n#celebration.custom>img[hidden]+div #birthday-art{width:76cqw;height:35cqw}\n</style><div id="celebration" hidden><img hidden alt=""><div><img hidden id="birthday-art" alt="Happy Birthday"><span>✦\u3000 ✧\u3000 ✦</span><b>Happy Birthday</b><strong></strong><small class="born-line"></small><span>✦</span></div><div class="edition" hidden></div></div>\n<script>\nwindow.celebrate=function(person,local){\n const box=document.getElementById("celebration");\n if(!person){box.hidden=true;delete box.dataset.person;return}\n const key=JSON.stringify(person);if(box.dataset.person===key)return;\n box.dataset.person=key;box.hidden=false;\n const news=box.querySelector(\'.edition\');\n news.hidden=!person.edition;news.replaceChildren();\n if(person.edition){\n  const h=document.createElement(\'header\');h.textContent=\'On the day you were born · \'+person.edition;news.append(h);\n  if(person.clip){\n   const img=document.createElement(\'img\');img.alt=\'Newspaper clipping\';\n   img.src=(local?\'/api/display/clipping/\'+person.id:\'/api/events/\'+person.id+\'/clipping\')+\'?v=\'+person.clip;news.append(img)\n  }else{\n   const headline=document.createElement(\'p\'),source=document.createElement(\'footer\');\n   headline.textContent=person.headline;source.textContent=\'The Guardian\';\n   if(person.headline.length>110)headline.style.fontSize=\'3.4cqw\';\n   news.append(headline,source)\n  }\n  return;\n }\n box.querySelector(\'.born-line\').textContent=person.born||\'\';\n const art=document.getElementById(\'birthday-art\');art.hidden=true;box.classList.remove(\'custom\');\n art.onload=()=>{art.hidden=false;box.classList.add(\'custom\')};\n if(person.banner)art.src=(local?\'/api/display/banner?v=\':\'/api/events/banner?v=\')+encodeURIComponent(person.banner);\n else art.removeAttribute(\'src\');\n const pic=box.querySelector("img"),name=box.querySelector("strong");\n name.textContent=person.name+"!";\n name.style.fontSize=(person.name.length>32?2.5:person.name.length>17?4:person.name.length>10?6:8)+"cqw";\n pic.hidden=true;pic.onload=()=>pic.hidden=false;pic.onerror=()=>pic.hidden=true;\n if(person.picture)pic.src=(local?"/api/display/birthday/"+person.id:"/api/events/"+person.id+"/photo")+"?v="+(person.portraitVersion||"");\n else if(person.first)pic.src=(local?"/api/display/media?path=":"/api/playback/media?path=")+encodeURIComponent(person.first);\n else pic.removeAttribute("src");\n};\n</script>'
@app.get('/api/birthday-frames/{style}')
def birthday_frame(style:str):
    if style not in ('gold','balloons'):raise HTTPException(404)
    return FileResponse(Path(__file__).with_name('birthday-'+style+'.jpg'),media_type='image/jpeg')

BIRTHDAY_VIEW=BIRTHDAY_VIEW.replace(' const news=box.querySelector', ''' box.querySelector('.framed')?.remove();
 if(person.frame && !person.edition){
  const layer=document.createElement('section'),card=document.createElement('article'),inner=document.createElement('main');
  layer.className='framed '+person.frame;
  const url=person.portraitURL||(person.picture?((local?'/api/display/birthday/'+person.id:'/api/events/'+person.id+'/photo')+'?v='+(person.portraitVersion||'')):person.first?(local?'/api/display/media?path=':'/api/playback/media?path=')+encodeURIComponent(person.first):'');
  if(url){
   const photo=new Image();photo.alt=person.name;photo.src=url;
   photo.onerror=()=>photo.remove();inner.append(photo);
  }
  const title=document.createElement('h2');title.textContent=person.name;
  title.style.fontSize=(person.name.length>30?3:person.name.length>16?4.4:6.3)+'cqh';
  inner.append(title);
  if(person.born){const line=document.createElement('footer');line.textContent=person.born;inner.append(line)}
  card.append(inner);layer.append(card);box.append(layer);return
 }
 const news=box.querySelector''').replace('if(person.picture)pic.src=', 'if(person.portraitURL)pic.src=person.portraitURL;else if(person.picture)pic.src=')
BIRTHDAY_VIEW+='''<style>
#celebration:has(.framed)>:not(.framed){display:none}
#celebration .framed{position:absolute;inset:0;z-index:4;display:grid;place-items:center;container-type:size;background:radial-gradient(ellipse,#735b35,#171424)}
#celebration .balloons{background:radial-gradient(ellipse,#35659f,#182041)}
.framed article{position:relative;width:min(100cqw,99.72cqh);aspect-ratio:1083/1086;background:center/100% 100% url(/api/birthday-frames/gold);container-type:size}
.balloons article{width:min(100cqw,129.19cqh);aspect-ratio:863/668;background-image:url(/api/birthday-frames/balloons)}
.framed main{position:absolute;inset:22% 12% 29%;display:flex;flex-direction:column;align-items:center;justify-content:center;color:#62420d;text-align:center}
.balloons main{inset:27% 10% 16%;color:#16477f}
#celebration .framed img{display:block;flex:1;min-height:0;width:100%;height:0;border:0;box-shadow:none;border-radius:0;object-fit:contain}
#celebration .framed h2{margin:1cqh 0 0;font:bold 6cqh/1.1 Georgia;color:inherit;overflow-wrap:anywhere;max-width:100%}
.framed footer{font:600 3.4cqh/1.35 system-ui}
</style>'''

# Custom occasions use their own heading instead of birthday text or artwork.
BIRTHDAY_VIEW=BIRTHDAY_VIEW.replace(' const news=box.querySelector', " box.querySelector('b').textContent=person.kind==='anniversary'?'Happy Anniversary':person.kind==='other'?'Celebrating':'Happy Birthday';\n const news=box.querySelector")

BANNER_FORM='<h3>Birthday banner</h3>\n<p>Use one banner for every birthday. Choose PNG, JPEG or WebP up to 25 MB. Your design replaces the greeting text. The name and portrait are added separately.</p>\n<form id="banner-form" method="post" enctype="multipart/form-data">\n<label>Banner image <input id="banner-file" name="art" type="file" accept="image/png,image/jpeg,image/webp" required></label>\n<button id="banner-save">Save banner</button> <button id="banner-reset" type="button">Restore built-in banner</button>\n<p id="banner-status" role="status"></p>\n<div style="width:min(100%,760px);aspect-ratio:16/9;position:relative;overflow:hidden;border-radius:14px">BANNER_PREVIEW</div>\n</form>\n<script>\n(()=>{\n const form=document.getElementById("banner-form"),file=document.getElementById("banner-file"),status=document.getElementById("banner-status"),reset=document.getElementById("banner-reset");\n let url;\n const version="BANNER_VERSION";\n reset.hidden=!version;\n const show=async()=>{\n  const x=await (await fetch(\'/api/events\')).json();\n  const person=x.people.find(p=>p.picture)||x.people[0]||{id:0,name:\'Your name\'};\n  window.celebrate({...person,kind:"birthday",frame:"",banner:version},false);\n };\n show().catch(()=>status.textContent=\'Preview unavailable.\');\n file.onchange=()=>{\n  if(!file.files.length)return;\n  const f=file.files[0];\n  if(f.size>25*1024*1024){status.textContent=\'Choose a file under 25 MB.\';file.value=\'\';return}\n  if(url)URL.revokeObjectURL(url);\n  url=URL.createObjectURL(f);\n  const art=document.getElementById(\'birthday-art\');\n  art.onload=()=>{art.hidden=false;art.closest(\'#celebration\').classList.add(\'custom\');status.textContent=\'Preview only. Select Save banner to use this artwork.\'};\n  art.onerror=()=>{status.textContent=\'Unable to preview this image.\'};art.src=url;\n };\n async function save(restore){\n  const data=restore?new FormData():new FormData(form);\n  if(restore)data.append(\'restore\',\'true\');\n  status.textContent=\'Saving…\';\n  try{\n   const r=await fetch(\'/api/events/banner\',{method:\'POST\',headers:{\'X-PhotoView\':\'events\'},body:data});\n   if(!r.ok)throw Error((await r.json()).detail||\'Could not save the banner.\');\n   location.reload()\n  }catch(e){status.textContent=e.message}\n }\n form.onsubmit=e=>{e.preventDefault();save(false)};\n reset.onclick=()=>save(true);\n})();\n</script>'
def birthday_panel(admin):
    controls=''
    if admin:
        options=''.join(f'<option value="{escape(p.relative_to(MEDIA).as_posix(),quote=True)}">{escape(p.relative_to(MEDIA).as_posix())}</option>' for p in sorted(MEDIA.rglob('*')) if p.is_file() and not p.is_symlink() and p.suffix.lower() in USB_TYPES-{'.mp4'})
        controls=EVENT_FORM.replace('FRAME_SCREEN',escape(BIRTHDAY_VIEW,quote=True)).replace('PHOTO_OPTIONS',options)
    html=EVENT_HTML.replace('EVENT_CONTROLS',controls)
    if admin:
        mode=birthday_mode()
        options=''.join(f'<option value="{key}" {"selected" if mode==key else ""}>{label}</option>' for key,label in [('spotlight','Event spotlight'),('greeting','Greeting at start of loop'),('off','Off')])
        plan=birthday_plan(playback_items()[2])
        today=' · '.join(escape(p['name'])+' ('+str(p['count'])+' confirmed photos in playlist)' for p in plan['people']) if plan else ''
        html+='''<h3>Event slideshow</h3><label>On the event date <select id="birthday-mode">'''+options+'''</select></label> <label><input type="checkbox" id="birthday-reminder" '''+('checked' if reminder_enabled() else '')+'''> Show tomorrow’s birthdays on tagged photos. If no tagged photo is playing in the playlist, remind every 15 minutes. Requires birthday slideshows.</label> <button id="birthday-save">Save event settings</button> <span role="status" id="birthday-result"></span>
<p>All event types use these display settings. Anniversary and other event cards show the event name and photo. Spotlight opens each loop with an eight-second greeting and brings their photos forward throughout the day. Confirm photos in People using the same name as the birthday. Without matches, the birthday portrait returns between groups of slides.</p>
<p>'''+today+'''</p><script>
document.getElementById("birthday-save").onclick=async()=>{
 const r=await fetch("/api/events/display",{method:"POST",headers:{"Content-Type":"application/json","X-PhotoView":"events"},body:JSON.stringify({mode:document.getElementById("birthday-mode").value,reminder:document.getElementById("birthday-reminder").checked})});
 if(r.ok)location.reload();else document.getElementById("birthday-result").textContent="Could not save. Please sign in again.";
};
</script>'''
        html+=BANNER_FORM.replace('BANNER_PREVIEW',BIRTHDAY_VIEW).replace('BANNER_VERSION',banner_version())
    return html

PEOPLE_HTML=r'''<style>
#people-hub [hidden]{display:none!important}
#people-hub{min-width:0}
#people-hub .people-head,#people-hub .people-nav,#people-hub .people-bar,#people-hub #person-tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#people-hub .people-head{justify-content:space-between}
#people-hub .people-head h2{margin:0;font-size:1.65rem}
#people-hub .people-nav{margin:18px 0;padding:5px;border-radius:14px;background:var(--field);gap:4px}
#people-hub .people-nav button{flex:1 1 auto;background:transparent;color:var(--text);border:1px solid transparent;margin:0;padding:10px 13px}
#people-hub .people-nav button[aria-pressed=true]{background:var(--surface);color:var(--accent);border-color:var(--line);box-shadow:0 2px 5px #0001}
#people-hub .people-nav b{font-size:.86em;padding:2px 7px;background:var(--wash);border-radius:20px;color:var(--accent)}
#people-hub .people-bar{justify-content:space-between}
#people-hub .people-bar h3,#people-hub #auto-progress,#people-hub #auto-status{margin:6px 0}
#people-hub #auto-progress,#people-hub #auto-status{font-size:.87rem;color:var(--sub)}
#people-hub #auto-note:empty{display:none}
#people-hub #auto-note{display:block;padding:8px;color:var(--accent)}
#people-hub #person-title{font-size:1.45rem}
#people-hub #person-list{margin-top:10px}
#people-hub #person-list button{margin:0 0 5px;border:1px solid transparent;border-radius:12px}
#people-hub #person-list button[aria-pressed=true]{border-color:var(--accent)}
#people-hub #person-tools{margin-top:12px}
#people-hub #auto-refs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,255px),1fr));gap:9px;margin-top:12px}
#people-hub #auto-refs>div,#people-hub #auto-refs>p{display:flex;align-items:center;justify-content:space-between;gap:8px;background:var(--field);border-radius:12px;padding:12px;margin:0;overflow-wrap:anywhere}
#people-hub #auto-refs button,#people-hub .quiet,#people-hub #auto-results button:last-child{background:var(--surface);color:var(--text);border:1px solid var(--line);padding:7px 10px;font-size:.85rem}
#people-hub #auto-results{grid-template-columns:repeat(auto-fill,minmax(min(100%,225px),1fr));gap:15px}
#people-hub #auto-results img{height:200px}
#people-hub #auto-results button{margin:0 5px 3px 0;padding:9px 12px}
#people-hub #auto-results p{margin:10px 0;font-weight:600}
#people-hub .hub-panel{padding:16px;border:1px solid var(--line);border-radius:14px;margin:12px 0}
#people-hub .hub-panel h3{margin-top:0}
#people-hub select,#people-hub input{max-width:100%}
#people-hub .people-layout>div{min-width:0}
@media(max-width:650px){#people-hub .people-nav button{flex:1 1 42%;padding:10px 4px}#people-hub .people-head button{width:100%}#people-hub .people-layout{gap:12px}}
</style>
<div id="people-hub">
<div class="people-head"><h2>People</h2><button id="auto-relearn" type="button" disabled>Re-scan with learned faces</button></div>
<div class="people-bar"><p id="auto-progress" role="status"></p><button id="auto-stopall" type="button" hidden>Stop library scan</button><button hidden id="auto-retry">Retry failed checks</button></div>
<span id="auto-note" role="status"></span>
<div class="people-nav" role="group" aria-label="People sections">
<button data-pane="albums" aria-pressed="true">Albums <b id="album-count">0</b></button>
<button data-pane="review" aria-pressed="false">Review matches <b id="match-count">0</b></button>
<button data-pane="unknown" aria-pressed="false">Unidentified faces <b id="unknown-count">0</b></button>
<button data-pane="find" aria-pressed="false">Find someone</button>
<button data-pane="settings" aria-pressed="false">Scan settings</button>
</div>
<div id="pane-albums">
<style>
#people-hub .people-layout{display:grid;grid-template-columns:minmax(0,1fr);gap:16px}
#people-hub .album-picker{border-bottom:1px solid var(--line);padding-bottom:6px}
#people-hub .album-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
#people-hub .album-actions>*{margin:0}
#people-hub #person-filter{flex:1 1 160px;min-width:0;max-width:320px}
#people-hub .album-arrows{display:flex;gap:4px;margin-left:auto}
#people-hub .album-arrows button{margin:0;font-size:22px;padding:4px 12px;line-height:1.2}
#people-hub #person-list{display:flex;gap:6px;overflow-x:auto;padding:4px 0 8px;scroll-snap-type:x proximity}
#people-hub #person-list button{flex:0 0 86px;scroll-snap-align:start;display:grid;justify-items:center;align-content:start;gap:5px;min-width:0;margin:0;padding:7px 3px;border-radius:14px;background:transparent;color:var(--text);font-size:13px;text-align:center;overflow-wrap:anywhere}
#people-hub #person-list button:hover{background:var(--field)}
#people-hub #person-list button[aria-pressed=true]{color:var(--accent);background:var(--wash);border-color:var(--accent)}
#person-list button>span{max-width:78px}
#person-list small{display:block;font-size:11px;font-weight:400;margin-top:3px}
#person-list .person-dob{font-size:12px;font-weight:500;line-height:1.35;white-space:nowrap}
#people-hub #person-list button{flex-basis:104px}
#person-list button>span:not(.person-icon){max-width:96px}
#person-list .person-icon{display:grid;place-items:center;width:58px;height:58px;border-radius:50%;object-fit:cover;background:var(--field);color:var(--accent);font-size:20px}
#person-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(140px,100%),1fr));gap:10px;max-height:62vh;overflow:auto}
#person-grid button{background:var(--field);color:var(--text);padding:5px;width:100%;margin:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#person-grid img{width:100%;height:130px;object-fit:contain;display:block;border-radius:7px;margin-bottom:5px}
#person-grid button[aria-pressed=true]{box-shadow:inset 0 0 0 3px var(--accent);background:var(--wash);color:var(--accent)}
#person-dialog{background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:16px;width:min(94vw,980px);max-height:96vh;padding:18px}
#person-dialog::backdrop{background:#000c}
#person-full{width:100%;display:block;height:60vh;object-fit:contain;background:#090c10;border-radius:10px;margin:10px 0}
#person-remove,#person-back{background:var(--field);color:var(--text);border:1px solid var(--line)}
#person-msg{color:var(--sub)}#person-title{overflow-wrap:anywhere}
@media(max-width:780px){#person-grid{grid-template-columns:repeat(2,minmax(0,1fr))}#person-full{height:48vh}}
body:not(.signin)>main>article:has(#people-hub){max-width:none;min-width:0;width:100%}
#people-hub{container:albums / inline-size;width:100%;overflow-wrap:anywhere}
#people-hub :is(.people-bar,.people-head,.album-actions,.people-nav,#person-tools,.people-layout,.hub-panel)>*{min-width:0;max-width:100%}
#people-hub #person-list button{flex-basis:clamp(94px,9cqw,124px)}
#people-hub #person-list .person-icon{width:clamp(54px,6cqw,78px);height:clamp(54px,6cqw,78px)}
#people-hub #person-grid{grid-template-columns:repeat(auto-fill,minmax(min(100%,clamp(135px,14cqw,208px)),1fr));max-height:none;overflow:visible;gap:clamp(7px,1cqw,16px)}
#people-hub #person-grid img{height:auto;aspect-ratio:4/3}
#people-hub #person-grid button{min-width:0}
#people-hub #auto-results,#people-hub #face-review{grid-template-columns:repeat(auto-fill,minmax(min(100%,230px),1fr))}
#people-hub .hub-panel,#people-hub #person-birthday{min-width:0;max-width:100%}
#people-hub #bn-edit label{min-width:0;max-width:100%;margin:0}
#people-hub #person-dialog{width:min(94vw,1200px);max-width:96vw}
#people-hub #person-full{height:min(68dvh,78vw)}
@container albums (max-width:620px){
 #people-hub .album-actions{display:grid;grid-template-columns:minmax(0,1fr) auto}
 #people-hub #person-filter{grid-column:1/-1;max-width:none;width:100%}
 #people-hub #person-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
 #people-hub .album-actions button,#people-hub #person-tools button{padding:7px;font-size:13px}
 #people-hub #person-tools button{flex:1 1 auto}
 #people-hub #person-list button{flex-basis:92px}
 #people-hub .hub-panel{padding:10px}
 #people-hub #person-dialog{padding:10px}
 #people-hub #person-dialog button{padding:7px 9px;margin:3px 2px}
}


</style>
<div class="people-layout"><div class="album-picker"><div class="album-actions">
<input id="person-filter" placeholder="Find a person" type="search" aria-label="Find a person">
<button type="button" id="bn-new">+ Add birthday profile</button>
<div class="album-arrows" id="person-arrows" hidden>
<button class="quiet" type="button" id="person-earlier" aria-label="Scroll people left">‹</button>
<button class="quiet" type="button" id="person-later" aria-label="Scroll people right">›</button></div></div>
<div id="person-list" role="group" aria-label="Choose a person"></div></div>
<div><strong id="person-title"></strong><details id="person-birthday" class="database-tools" style="margin-top:12px"><summary style="cursor:pointer;font-weight:700;padding:8px 0">Edit profile &amp; birthday</summary>
<form id="bn-edit" style="display:flex;flex-wrap:wrap;align-items:end;gap:10px;margin-top:12px">
<label id="bn-name-label">Name <input id="bn-name" maxlength="100" required></label>
<label>Day <input type="number" id="bn-day" min="1" max="31" required style="width:5em"></label>
<label>Month <select id="bn-month" required><option value="">Choose month</option></select></label>
<label>Year (optional) <input type="number" id="bn-year" min="1000" max="9999" style="width:7em"></label>
<div style="flex-basis:100%;display:flex;flex-wrap:wrap;align-items:center;gap:12px;min-width:0">
<img id="bn-portrait" hidden alt="Profile photo" style="width:92px;height:92px;object-fit:cover;border-radius:50%">
<label style="max-width:100%">Profile photo from Images <select id="bn-library" style="display:block;max-width:100%;width:270px"><option value="">Choose a photo</option></select></label>
<label style="max-width:100%">Or upload a photo <input type="file" id="bn-upload" style="display:block;max-width:100%" accept=".jpg,.jpeg,.png,.bmp,.heic,.heif"></label>
<label id="bn-clear-label"><input type="checkbox" id="bn-clear"> Remove profile photo</label></div>
<label>Birthday frame <select id="bn-frame"><option value="">Standard</option><option value="gold">Gold Celebration</option><option value="balloons">Colourful Balloons</option></select></label>
<button id="bn-submit">Save profile &amp; birthday</button><button type="button" id="bn-cancel">Cancel</button></form>
<span role="status" id="bn-status"></span>
<p id="bn-date"></p><div id="bn-fields">
<label><input type="checkbox" id="bn-age"> Show date of birth and age on the greeting</label>
<p><label><input type="checkbox" id="bn-enabled"> Show news after the birthday greeting</label></p>
<div id="bn-news">
<p><small>Find exact-date headlines from The Guardian (1999 onwards). Searching sends the birth date to the archive. Only selected headlines appear on the display.</small></p>
<button id="bn-find">Find headlines</button> <small id="bn-note"></small>
<div id="bn-results" style="max-height:270px;overflow:auto"></div>
<p><label>Upload a newspaper clipping<br><input id="bn-file" type="file" accept="image/jpeg,image/png,image/webp"></label></p>
<img id="bn-img" alt="Clipping preview" hidden style="max-width:100%;max-height:220px">
<p><label><input id="bn-remove" type="checkbox"> Remove saved clipping</label></p>
</div>
<button id="bn-save">Save event settings</button> <span role="status" id="bn-result"></span>
</div></details><div id="person-tools"><button id="person-add">Add photos</button> <button id="person-pending" hidden>Review matches</button> <button id="person-scan" class="quiet">Find matches</button> <button id="person-save" hidden>Save selected</button> <button id="person-back" hidden>Cancel</button></div>
<p id="person-msg" role="status">Loading people…</p><div id="person-grid"></div></div></div>
<dialog id="person-dialog"><strong id="person-caption"></strong><img id="person-full" alt="">
<button id="person-prev">‹ Previous</button> <button id="person-next">Next ›</button> <button id="person-identify">Identify faces</button> <button id="person-edit">Edit details</button> <button id="person-remove">Remove name</button> <button id="person-close">Close</button></dialog>
</div>
<div id="pane-unknown" hidden><h3>Unidentified faces</h3><p id="unknown-note"></p><div class="face-cards" id="unknown-grid"></div></div>
<div id="pane-review" hidden>
<div class="people-bar"><h3>Review possible matches</h3><select id="review-person" aria-label="Filter matches by person"><option value="">Everyone</option></select></div>
<div class="people-bar"><p id="review-summary"></p><div><button id="review-prev" class="quiet" hidden>← Previous</button> <button id="review-next" class="quiet" hidden>Next →</button></div></div>
<div class="face-cards" id="auto-results"></div>
</div>
<div id="pane-settings" hidden>
<div class="hub-panel"><h3>Automatic scanning</h3>
<p><label><input type="checkbox" id="auto-manual"> Scan approved PC uploads, including automatic approvals</label></p>
<p><label><input type="checkbox" id="auto-auto"> Scan automatic Gmail approvals and USB imports</label></p>
<div style="margin:16px 0">
<label for="auto-threshold">Auto-confirm threshold</label> <output id="auto-percent" for="auto-threshold" style="color:var(--accent);font-weight:700">75%</output>
<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
<input id="auto-threshold" type="range" min="42" max="100" step="1" value="75" style="width:min(100%,360px);margin:0" aria-describedby="threshold-help">
<button type="button" class="quiet" id="auto-default">Reset to 75%</button></div>
<small id="threshold-help">Lower values can add more incorrect names. Higher values send more matches to review. Saving a new threshold also checks pending matches. Ambiguous matches stay in review. Existing tags are kept.</small>
</div><button id="auto-save">Save scan settings</button></div>
<div class="hub-panel"><div class="people-bar"><h3>Photo library</h3><button id="auto-all" type="button" disabled>Scan all photos</button></div>
<p id="auto-status"></p><small>Scans use the profile portrait and up to 10 confirmed examples, including labelled faces in group photos. Clear matches at or above the saved threshold are tagged automatically. Lower or ambiguous matches go to Review matches. Similarity is not a probability. Removing a name stops that photo being used. Re-scanning rebuilds the examples and keeps review decisions. Videos are skipped.</small></div>
<h3>Reference portraits</h3>
<p>Birthday portraits sync from Events. Use Find someone to save a different person. Pausing clears pending suggestions for that person and keeps confirmed names.</p>
<div id="auto-refs"></div></div>
<div id="pane-find" hidden>
<h2>Find someone in photos</h2>
<p>Choose one clear, front-facing portrait with permission. The Pi compares it with still photos in Images. Review suggestions before saving names. Video is excluded.</p>
<form id="face-form" method="post" enctype="multipart/form-data">
<label>Person’s name<br><input name="name" required maxlength="80" autocomplete="off"></label>
<label>Reference photo<br><select id="face-source"><option value="library">Images</option><option value="event">Events portrait</option><option value="photo">Upload a photo</option></select></label>
<p><select aria-label="Select an image" name="library" required><option value="">Select from Images…</option>LIBRARY_OPTIONS</select>
<select aria-label="Select a birthday portrait" name="event" disabled hidden><option value="">Choose a person with a picture…</option>EVENT_OPTIONS</select>
<input aria-label="Upload reference photo" type="file" name="photo" accept=".jpg,.jpeg,.heic,.heif,.png,.bmp" hidden disabled></p>
<img id="face-ref" hidden alt="Reference" style="max-width:180px;max-height:160px;border-radius:12px">
<p><button type="button" id="auto-reference">Save reference</button> <button id="face-go">Scan existing photos</button> <span id="auto-feedback" role="status"></span> <button type="button" hidden id="face-stop">Discard scan</button></p>
<small>Learned face measurements stay in memory on the Pi and are rebuilt from confirmed photos after restart. Confirmed names are visible to everyone who can browse Images and are included in backups.</small>
</form>
<p id="face-message" role="status"></p><progress hidden id="face-progress" style="width:100%"></progress>
<div id="face-review"></div><button hidden id="face-save">Save selected matches</button></div></div>

<style>.face-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(170px,100%),1fr));gap:12px}.face-cards>div{padding:10px;background:var(--field);border-radius:12px;overflow-wrap:anywhere}.face-cards img{width:100%;height:160px;object-fit:contain;background:#10141d;border-radius:8px}.face-cards label{cursor:pointer}#face-form [hidden],#face-save[hidden],#face-stop[hidden]{display:none}</style>
<script>
(()=>{
const el=id=>document.getElementById('face-'+id),form=el('form'),f=form.elements,msg=el('message');
let job=null,url='';
async function api(path='',body){
 const r=await fetch('/api/people'+path,{method:body?'POST':'GET',headers:{'X-PhotoView':'people'},body});
 if(r.status===401){location.replace('/account/login');throw Error('Sign in again.')}
 if(r.status===413)throw Error('Choose a photo under 25 MB.');
 const x=await r.json();if(!r.ok)throw Error(typeof x.detail==='string'?x.detail:'Check your selections.');return x
}
function photo(p){return '/api/database/thumbnail?path='+encodeURIComponent(p)}
function preview(){
 const src=el('source').value;
 for(const k of ['event','photo','library']){f[k].hidden=f[k].disabled=k!==src;f[k].required=k===src}
 if(url)URL.revokeObjectURL(url);
 let link='';
 if(src==='event'&&f.event.value){link='/api/events/'+f.event.value+'/photo';f.namedItem('name').value=f.event.selectedOptions[0].textContent}
 if(src==='library'&&f.library.value)link=photo(f.library.value);
 if(src==='photo'&&f.photo.files.length)link=url=URL.createObjectURL(f.photo.files[0]);
 el('ref').hidden=!link;if(link)el('ref').src=link
}
for(const input of [el('source'),f.library,f.photo,f.event])input.onchange=preview;
function card(p){
 const div=document.createElement('div'),a=document.createElement('a'),im=document.createElement('img');
 im.src=photo(p);im.loading='lazy';im.alt=p;a.href='/database/view?path='+encodeURIComponent(p);a.target='_blank';a.rel='noopener';a.append(im);div.append(a);return div;
}
async function review(action,more={}){
 try{await api('/review',JSON.stringify({action,token:job?.token,...more}));await refresh();await reloadPeople()}catch(e){msg.textContent=e.message}
}
const pe=id=>document.getElementById("person-"+id);
let albums=[],person=null,adding=false,pos=0;
const chosen=new Set();
const hub=document.getElementById('people-hub'),reviewFilter=document.getElementById('review-person');
let pending=[],matchPage=0,activePane='albums';
let anonymous=[],anonymousKey='';
async function updateUnidentified(){
 const r=await fetch('/api/people/scan-status',{cache:'no-store'});
 if(!r.ok)return;
 const results=await r.json();
 const rows=Object.entries(results).filter(([path,s])=>s.review);
 const key=JSON.stringify(rows);
 if(key===anonymousKey)return;
 anonymousKey=key;anonymous=rows;
 document.getElementById('unknown-count').textContent=rows.length;
 const grid=document.getElementById('unknown-grid');
 grid.replaceChildren();
 document.getElementById('unknown-note').textContent=rows.length?'Check these photos for unnamed or missed faces. Use Draw face box to add someone.':'No scanned photos need identification.';
 for(const [path,s] of rows){
  const cell=card(path),btn=document.createElement('button'),label=document.createElement('p');
  label.textContent=s.label+' · '+path.split('/').pop();
  btn.type='button';btn.textContent='Identify faces';
  btn.onclick=()=>window.identifyFaces(path,async()=>{await reloadPeople();await autoLoad()});
  cell.firstChild.onclick=e=>{e.preventDefault();btn.click()};
  cell.append(label,btn);grid.append(cell)
 }
}

function showPane(name){
 activePane=name;
 for(const btn of hub.querySelectorAll('[data-pane]')){
  const selected=btn.dataset.pane===name;
  btn.setAttribute('aria-pressed',String(selected));document.getElementById('pane-'+btn.dataset.pane).hidden=!selected
 }
 if(name==='review')drawMatches();if(name==='unknown')updateUnidentified().catch(()=>{})
}
for(const btn of hub.querySelectorAll('[data-pane]'))btn.onclick=()=>showPane(btn.dataset.pane);
function updatePending(){
 const count=pending.filter(hit=>hit.name===person?.name).length;
 pe('pending').hidden=!count||adding;pe('pending').textContent='Review matches ('+count+')';
}
pe('pending').onclick=()=>{matchPage=0;reviewFilter.value=person.name;showPane('review')};
reviewFilter.onchange=()=>{matchPage=0;drawMatches()};
document.getElementById('review-prev').onclick=()=>{matchPage--;drawMatches()};
document.getElementById('review-next').onclick=()=>{matchPage++;drawMatches()};

function albumArrows(){
 const bar=pe('list'),end=bar.scrollWidth-bar.clientWidth;
 pe('arrows').hidden=end<=1;
 pe('earlier').disabled=bar.scrollLeft<=1;
 pe('later').disabled=bar.scrollLeft>=end-1;
}
for(const [id,dir] of [['earlier',-1],['later',1]])pe(id).onclick=()=>pe('list').scrollBy({left:dir*Math.max(92,pe('list').clientWidth-92),behavior:'smooth'});
pe('list').addEventListener('scroll',albumArrows,{passive:true});
new ResizeObserver(albumArrows).observe(pe('list'));
function directory(){
 const box=pe("list");box.replaceChildren();
 for(const p of albums){
  if(!p.name.toLowerCase().includes(pe("filter").value.toLowerCase()))continue;
  const b=document.createElement("button"),name=document.createElement("span"),count=document.createElement("small");
  const icon=document.createElement(p.portrait||p.photos.length?"img":"span");
  icon.className="person-icon";icon.setAttribute("aria-hidden","true");if(icon.tagName==="IMG")icon.alt="";
  if(p.portrait)icon.src="/api/events/"+p.portrait+"/photo";
  else if(p.photos.length)icon.src=photo(p.photos[0]);
  else icon.textContent=p.name.slice(0,2).toUpperCase();
  name.textContent=p.name;count.textContent=p.photos.length+(p.photos.length===1?" photo":" photos");
  const dob=document.createElement('small'),birth=p.birthday;
  dob.className='person-dob';
  if(birth){
   const month=new Date(2000,birth.month-1,1).toLocaleString('en-AU',{month:'short'});
   dob.textContent=birth.day+' '+month+(birth.year?' '+birth.year:'');
   if(birth.age!=null)dob.append(document.createElement('br'),'Age '+birth.age);
  }else dob.textContent='No birthday';
  name.append(dob,count);b.append(icon,name);b.setAttribute("aria-pressed",String(p===person));
  b.onclick=()=>{
   person=p;album(false);
   for(const entry of box.children)entry.setAttribute('aria-pressed',String(entry===b));
   b.scrollIntoView({block:'nearest',inline:'nearest'});
  };box.append(b)
 }
 requestAnimationFrame(albumArrows);
 if(!box.children.length)box.textContent=albums.length?"No matching names":"Choose Add birthday profile or confirm a suggestion in Review matches.";
}
async function reloadPeople(){
 const x=await api("/albums");albums=x.people;document.getElementById("album-count").textContent=albums.length;
 person=albums.find(p=>p.name===person?.name)||albums[0];
 directory();album(false);
}
const bn=id=>document.getElementById('bn-'+id);
let prefs=null,choices=[],previewUrl=null;
function showChoices(list,selected){
 choices=list;bn('results').replaceChildren();
 for(const x of choices){
  const row=document.createElement('p'),box=document.createElement('input'),a=document.createElement('a');
  box.type='checkbox';box.checked=selected.some(y=>y.url===x.url);box.setAttribute('aria-label','Include '+x.title);
  a.href=x.url;a.target='_blank';a.rel='noopener noreferrer';a.textContent=x.title;
  row.append(box,' ',a);bn('results').append(row);
 }
}
function picked(){return choices.filter((x,i)=>bn('results').querySelectorAll('input')[i].checked)}
for(let i=0;i<12;i++)bn('month').add(new Option(new Date(2000,i,1).toLocaleString('en',{month:'long'}),i+1));
let portraitObject=null;
function showPortrait(){
 if(portraitObject){URL.revokeObjectURL(portraitObject);portraitObject=null}
 const upload=bn('upload').files[0],path=bn('library').value,img=bn('portrait');
 const url=bn('clear').checked?'':upload?(portraitObject=URL.createObjectURL(upload)):path?photo(path):person?.portrait?'/api/events/'+person.portrait+'/photo?v='+Date.now():'';
 img.hidden=!url;if(url)img.src=url;else img.removeAttribute('src');
}
bn('portrait').onerror=()=>{bn('portrait').hidden=true};
bn('library').onchange=()=>{bn('upload').value='';bn('clear').checked=false;showPortrait()};
bn('upload').onchange=()=>{bn('library').value='';bn('clear').checked=false;showPortrait()};
bn('clear').onchange=()=>{bn('library').value='';bn('upload').value='';showPortrait()};
bn('new').onclick=()=>{
 person={draft:true,name:'',photos:[]};album(false);directory();
 pe('title').textContent='New birthday profile';pe('tools').hidden=true;pe('msg').textContent='';
 pe('birthday').open=true;bn('name').focus();
};
bn('cancel').onclick=()=>{if(person?.draft)person=albums[0];album(false);directory();pe('birthday').open=false};
bn('edit').onsubmit=async e=>{
 e.preventDefault();
 const target=person,data=new FormData();
 const profileName=target.draft?bn('name').value.trim():target.name;
 if(target.draft&&albums.some(p=>p.name.toLowerCase()===profileName.toLowerCase())){bn('status').textContent='Select the existing person to edit their profile.';return}
 data.set('frame',bn('frame').value);
 if(bn('clear').checked)data.set('remove_photo','true');
 else if(bn('upload').files[0])data.set('photo',bn('upload').files[0]);
 else if(bn('library').value)data.set('library',bn('library').value);
 data.set('name',profileName);data.set('ident',target.birthday?.id||0);
 for(const key of ['day','month','year'])data.set(key,bn(key).value);
 bn('submit').disabled=true;bn('status').textContent='Saving…';
 try{
  const res=await fetch('/api/events',{method:'POST',headers:{'X-PhotoView':'people','X-Profile-Edit':'1'},body:data});
  const x=await res.json();if(!res.ok||!x.id)throw Error(x.detail||'Could not save birthday.');
  target.birthday=x;target.portrait=x.picture?x.id:null;
  if(target.draft){
   target.name=profileName;target.draft=false;albums.push(target);albums.sort((a,b)=>a.name.localeCompare(b.name));
   document.getElementById('album-count').textContent=albums.length;pe('filter').value='';
  }
  directory();
  if(target===person){album(false);bn('status').textContent='Profile saved in People and Events.'}
 }catch(err){if(target===person)bn('status').textContent=err.message}
 finally{bn('submit').disabled=false}
};
function updateBirthday(){
 prefs=person?.birthday;
 pe("birthday").hidden=!person;
 bn('name-label').hidden=!person?.draft;bn('name').disabled=!person?.draft;bn('name').value=person?.name||'';
 bn('frame').value=prefs?.frame||'';bn('clear').checked=false;bn('clear-label').hidden=!person?.portrait;
 bn('upload').value='';
 if(bn('library').options.length===1)for(const opt of f.library.options)if(opt.value)bn('library').add(new Option(opt.text,opt.value));
 bn('library').value='';showPortrait();
 for(const key of ['day','month','year'])bn(key).value=prefs?.[key]||'';
 bn('status').textContent='';
 bn('fields').hidden=!prefs?.dob;
 bn('date').textContent=prefs?.label?'Born '+prefs.label+' · Changing the date resets age and news settings.':'Include the birth year to enable age and birthday news. Changing the date resets these settings.';
 bn('note').textContent=bn('result').textContent='';
 bn('file').value='';bn('remove').checked=false;
 if(previewUrl){URL.revokeObjectURL(previewUrl);previewUrl=null}
 if(!prefs?.dob)return;
 bn('age').checked=prefs.show_age;bn('enabled').checked=prefs.enabled;bn('news').hidden=!prefs.enabled;
 bn('img').hidden=!prefs.version;bn('remove').closest('p').hidden=!prefs.version;
 if(prefs.version)bn('img').src='/api/events/'+prefs.id+'/clipping?v='+prefs.version;
 bn('find').disabled=Number(prefs.dob.slice(0,4))<1999;
 if(bn('find').disabled)bn('note').textContent='For this year, upload a clipping below.';
 showChoices(prefs.stories,prefs.stories);
}
bn('enabled').onchange=()=>bn('news').hidden=!bn('enabled').checked;
bn('file').onchange=()=>{
 const file=bn('file').files[0];if(!file)return;
 if(previewUrl)URL.revokeObjectURL(previewUrl);
 previewUrl=URL.createObjectURL(file);bn('img').src=previewUrl;bn('img').hidden=false;bn('remove').checked=false;
};
bn('find').onclick=async()=>{
 const p=prefs;bn('find').disabled=true;bn('note').textContent='Searching…';
 try{
 const x=await api('/'+p.id+'/archive','{}');if(p!==prefs)return;
 const saved=picked();showChoices([...new Map([...saved,...x.articles].map(t=>[t.url,t])).values()],saved);
 bn('note').textContent=x.articles.length?'Choose up to three headlines.':'No exact results. You can upload a clipping.';
 }catch(e){if(p===prefs)bn('note').textContent=e.message}finally{if(p===prefs)bn('find').disabled=false}
};
bn('save').onclick=async()=>{
 const p=prefs,formData=new FormData();bn('save').disabled=true;bn('result').textContent='Saving…';
 formData.append('options',JSON.stringify({dob:p.dob,enabled:bn('enabled').checked,show_age:bn('age').checked,stories:picked(),remove:bn('remove').checked}));
 if(bn('file').files[0])formData.append('clipping',bn('file').files[0]);
 try{
 const x=await api('/'+p.id+'/birthday-settings',formData);
 if(p===prefs){person.birthday=x;updateBirthday();bn('result').textContent='Saved.'}
 }catch(e){if(p===prefs)bn('result').textContent=e.message}finally{bn('save').disabled=false}
};
function album(editing){
 updateBirthday();
 adding=editing;chosen.clear();updatePending();
 const grid=pe("grid");grid.replaceChildren();
 pe("tools").hidden=!person;pe("title").textContent=person?.name||"";
 if(!person){pe("msg").textContent="No people yet.";return}
 pe("add").hidden=pe("scan").hidden=adding;
 pe("save").hidden=pe("back").hidden=!adding;pe("save").disabled=true;
 pe("save").textContent="Save selected";
 const paths=adding?[...f.library.options].map(o=>o.value).filter(p=>p&&!person.photos.includes(p)):person.photos;
 pe("msg").textContent=adding?(paths.length?"Select the photos that include "+person.name+".":"No other photos to add."):(paths.length?"Choose a photo to review. Use the arrow keys to move between photos.":"No confirmed photos yet. Add photos or find matches.");
 paths.forEach((path,i)=>{
  const button=document.createElement("button"),im=document.createElement("img");
  im.src=photo(path);im.loading="lazy";im.alt="";button.title=path;button.append(im,path.split("/").pop());
  button.onclick=()=>{
   if(!adding){openReview(i);return}
   if(chosen.has(path))chosen.delete(path);else chosen.add(path);
   button.setAttribute("aria-pressed",String(chosen.has(path)));pe("save").disabled=!chosen.size;pe("save").textContent="Save selected ("+chosen.size+")";
  };
  grid.append(button)
 })
}
function openReview(i){
 const count=person.photos.length;pos=(i+count)%count;
 const path=person.photos[pos],dlg=pe("dialog");
 pe("caption").textContent=person.name+" · "+(pos+1)+" of "+count+" · "+path.split("/").pop();
 pe("full").src="/api/database/preview?path="+encodeURIComponent(path);
 pe("prev").disabled=pe("next").disabled=count<2;
 if(!dlg.open)dlg.showModal();
}
pe("prev").onclick=()=>openReview(pos-1);pe("next").onclick=()=>openReview(pos+1);
pe("close").onclick=()=>pe("dialog").close();
pe("dialog").onkeydown=e=>{if(e.key==="ArrowLeft")openReview(pos-1);if(e.key==="ArrowRight")openReview(pos+1)};
pe("filter").oninput=()=>{directory();pe("list").scrollLeft=0};
pe("add").onclick=()=>album(true);pe("back").onclick=()=>album(false);
pe("save").onclick=async()=>{
 pe("save").disabled=true;
 try{await api("/assign",JSON.stringify({name:person.name,paths:[...chosen]}));await reloadPeople()}
 catch(e){pe("msg").textContent=e.message;pe("save").disabled=false}
};
pe("scan").onclick=()=>{
 showPane("find");
 form.reset();el("source").value=person.portrait?"event":"library";if(person.portrait)f.event.value=person.portrait;
 preview();f.namedItem("name").value=person.name;form.scrollIntoView({block:"center"});el("source").focus({preventScroll:true})
};
pe("identify").onclick=()=>{
 const path=person.photos[pos];
 window.identifyFaces(path,async()=>{
  await reloadPeople();await autoLoad();
  if(!person?.photos.length)pe('dialog').close();else openReview(Math.min(pos,person.photos.length-1))
 })
};
pe("edit").onclick=()=>window.editPhoto(person.photos[pos],async x=>{
 const old=person.name;
 await reloadPeople();
 if(person?.name!==old||!person.photos.length){pe("dialog").close();return}
 const n=person.photos.indexOf(x.path);openReview(n>=0?n:Math.min(pos,person.photos.length-1))
});
pe("remove").onclick=async()=>{
 const name=person.name,path=person.photos[pos];
 pe("remove").disabled=true;
 try{
  await api("/review",JSON.stringify({action:"remove",path,name}));await reloadPeople();
  if(person?.name===name&&person.photos.length)openReview(Math.min(pos,person.photos.length-1));else pe("dialog").close()
 }catch(e){pe("caption").textContent=e.message}finally{pe("remove").disabled=false}
};
reloadPeople().catch(e=>pe("msg").textContent=e.message);
const autoEl=id=>document.getElementById('auto-'+id);
let signature='',refsKey='';
const threshold=autoEl('threshold');
function showThreshold(value){
 threshold.value=value;
 autoEl('percent').textContent=threshold.value+'%';
 threshold.setAttribute('aria-valuetext',threshold.value+'% similarity');
}
threshold.oninput=()=>showThreshold(threshold.value);
autoEl('default').onclick=()=>showThreshold(75);
async function autoLoad(settings=false){
 try{
 const data=await api('/automation');
 updateUnidentified().catch(()=>document.getElementById('unknown-note').textContent='Could not load scan results.');
 if(settings){
  autoEl('manual').checked=data.manual;autoEl('auto').checked=data.auto;showThreshold(data.threshold);
 }
 const key=JSON.stringify([data.refs,data.issues]);
 if(key!==refsKey){
  refsKey=key;
  const refs=autoEl('refs');refs.replaceChildren();
  for(const issue of data.issues){
   const row=document.createElement('p');row.textContent=issue.name+' · '+issue.issue+' ';
   if(issue.issue==='Paused'){
    const resume=document.createElement('button');resume.textContent='Resume';resume.onclick=()=>autoChange('resume',issue.id);row.append(resume)
   }
   refs.append(row)
  }
  if(!data.refs.length&&!data.issues.length)refs.textContent="No saved references.";
  for(const ref of data.refs){
   const row=document.createElement('div'),btn=document.createElement('button');
   btn.textContent=ref.event?'Pause':'Remove reference';btn.onclick=()=>{if(confirm('Stop scanning and clear pending suggestions for '+ref.name+'?'))autoChange('remove',ref.id)};
   row.append(ref.name+(ref.event?' · Birthday portrait':'')+' · '+ref.learned+' learned ',btn);refs.append(row)
  }
 }
 const c=data.counts;
 autoEl('relearn').disabled=autoEl('all').disabled=!data.refs.length||!!data.remaining;
 autoEl('stopall').hidden=!data.remaining;
 autoEl('progress').textContent=!data.refs.length?'Save a reference below for each person you want to find.':
 data.remaining?'Library scan · '+data.remaining+' photo and person checks remaining. You can leave this page.':
 data.refs.length+' active profiles · '+data.refs.reduce((n,r)=>n+r.learned,0)+' learned photos'+(c.waiting?' · '+c.waiting+' checks queued':'')+(c.failed?' · '+c.failed+' failed':'');
 autoEl('status').textContent=(c.waiting||0)+' checks queued · '+(c.review||0)+' to review · '+(c.failed||0)+' failed'+(data.last?' · Last check '+data.last:'');
 autoEl('retry').hidden=!c.failed;
 const next=JSON.stringify(data.results);if(signature===next)return;signature=next;
 pending=data.results;
 document.getElementById('match-count').textContent=c.review||0;
 const selected=reviewFilter.value;
 const names=[...new Set(pending.map(hit=>hit.name))];
 reviewFilter.replaceChildren(new Option('Everyone',''),...names.map(n=>new Option(n,n)));
 if(selected&&!names.includes(selected))reviewFilter.add(new Option(selected,selected));
 reviewFilter.value=selected;
 updatePending();if(activePane==='review')drawMatches()
 }catch(e){autoEl('note').textContent=e.message}
}
function drawMatches(){
 const results=autoEl('results');results.replaceChildren();
 const hits=pending.filter(hit=>!reviewFilter.value||hit.name===reviewFilter.value);
 const size=24;
 matchPage=Math.max(0,Math.min(matchPage,Math.ceil(hits.length/size)-1));
 const start=matchPage*size,end=Math.min(start+size,hits.length);
 document.getElementById('review-prev').hidden=!matchPage;
 document.getElementById('review-next').hidden=end>=hits.length;
 document.getElementById('review-summary').textContent=hits.length?(start+1)+'–'+end+' of '+hits.length+' to review. Open a photo for a closer look.':'All caught up. New suggestions will appear here.';
 for(const hit of hits.slice(start,end)){
  const div=card(hit.path),label=document.createElement('p');label.textContent='Is this '+hit.name+'?'+(hit.score==null?'':' · '+hit.score+'% similarity');div.append(label);
  const locate=document.createElement('button');locate.textContent='Identify faces';locate.type='button';
  locate.onclick=()=>window.identifyFaces(hit.path,async()=>{await reloadPeople();await autoLoad()});
  div.append(locate);
  for(const [action,title] of [['accept','Confirm'],['dismiss','Not them']]){
   const btn=document.createElement('button');btn.textContent=title;btn.onclick=()=>autoChange(action,hit.id);div.append(btn)
  }
  results.append(div)
 }
}
async function autoChange(action,id){
 const note=autoEl('note');
 try{
  const saved=await api('/automation',JSON.stringify({action,id,threshold:Number(threshold.value),manual:autoEl('manual').checked,auto:autoEl('auto').checked}));
  note.textContent=action==='settings'?'Settings saved.':'';
  if(saved.review)note.textContent+=' '+saved.review.confirmed+' auto-confirmed · '+saved.review.remaining+' still in review'+(saved.review.queued?' · '+saved.review.queued+' queued for scoring':'');
  await autoLoad(action==='settings'||action==='remove');if(action==='accept'||saved.review?.confirmed)await reloadPeople()
 }catch(e){note.textContent=e.message}
}
async function startLibrary(relearn){
 const button=autoEl('all'),label=autoEl('progress');
 autoEl('relearn').disabled=button.disabled=true;label.textContent=relearn?'Rebuilding learned faces…':'Preparing library…';
 try{await api('/scan-all'+(relearn?'?relearn=true':''),'{}');await autoLoad()}
 catch(e){autoEl('relearn').disabled=button.disabled=false;label.textContent=e.message;autoEl('note').textContent=e.message}
}
autoEl('all').onclick=()=>startLibrary(false);
autoEl('relearn').onclick=()=>startLibrary(true);
autoEl('stopall').onclick=()=>autoChange('stopall');
autoEl('save').onclick=()=>autoChange('settings');
autoEl('retry').onclick=()=>autoChange('retry');
autoEl('reference').onclick=async()=>{
 if(!form.reportValidity())return;
 const button=autoEl('reference'),note=autoEl('feedback');
 button.disabled=true;note.textContent='Checking portrait…';
 try{await api('/automation/reference',new FormData(form));note.textContent='Reference saved. Choose your scan settings above.';await autoLoad(false);
 const manual=autoEl('manual').checked,automatic=autoEl('auto').checked,cutoff=threshold.value;
 await autoLoad(true);autoEl('manual').checked=manual;autoEl('auto').checked=automatic;showThreshold(cutoff);
 }catch(e){note.textContent=e.message}finally{button.disabled=false}
};
autoLoad(true);setInterval(()=>{if(!document.hidden)autoLoad()},8000);
let poll;
async function refresh(){
 clearTimeout(poll);
 try{
 const x=await api();job=x.job;el('go').disabled=!!job;el('stop').hidden=!job;
 el('review').replaceChildren();el('save').hidden=true;
 const progress=el('progress');progress.hidden=!job?.running;
 if(job?.running){
  progress.max=job.total||1;progress.value=job.done;
  msg.textContent='Scanning for '+job.name+' · '+job.done+' of '+job.total;poll=setTimeout(refresh,1200);return
 }
 msg.textContent=job?(job.error||job.name+' · '+job.matches.length+' possible matches from '+job.total+' photos · '+job.skipped+' skipped. Select only correct matches.'):'';
 if(job&&!job.error){
  el('review').className='face-cards';
  for(const m of job.matches){
   const div=card(m.path),label=document.createElement('label'),cb=document.createElement('input');cb.type='checkbox';cb.value=m.path;label.append(cb,' '+m.path.split('/').pop());div.append(label);el('review').append(div)
  }
  el('save').hidden=!job.matches.length
 }
 }catch(e){msg.textContent=e.message}
}
form.onsubmit=async e=>{
 e.preventDefault();el('go').disabled=true;msg.textContent='Preparing scan…';
 try{await api('/scan',new FormData(form));await refresh()}catch(e){el('go').disabled=false;msg.textContent=e.message}
};
el('stop').onclick=()=>review('cancel');
el('save').onclick=()=>{const paths=[...el('review').querySelectorAll('input:checked')].map(i=>i.value);if(paths.length)review('confirm',{paths});else msg.textContent='Select the correct matches first.'};
refresh();
})();
</script>'''
face_jobs={}
face_lock=threading.Lock()
import logging
from logging.handlers import RotatingFileHandler

health=logging.getLogger('photoview.health')
health.setLevel(logging.INFO)
health.propagate=False
if not health.handlers:
    handler=RotatingFileHandler(ROOT/'health.log',maxBytes=524288,backupCount=3)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    health.addHandler(handler)

def memory_free():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):return int(line.split()[1])//1024
    raise RuntimeError('Memory reading unavailable')

def health_loop():
    health.info('PhotoView %s started',VERSION)
    last=0
    last_cleanup=-600
    while True:
        if time.monotonic()-last_cleanup>=600:
            last_cleanup=time.monotonic()
            try:clean_video_parts()
            except OSError:health.warning('Video cleanup unavailable')
        try:
            if 'display_health_tick' in globals():display_health_tick()
        except Exception:health.exception('Display diagnostics check failed')
        try:log_maintenance_result()
        except (OSError,ValueError,sqlite3.Error):health.warning('Could not record maintenance result; will retry.')
        try:
            free=memory_free()
            if time.monotonic()-last>=300 or free<768 or face_lock.locked():
                health.info('Available %d MiB | scanner %s',free,'busy' if face_lock.locked() else 'idle')
                last=time.monotonic()
        except OSError:health.warning('Memory reading unavailable')
        time.sleep(15)

@app.get('/api/maintenance/health')
def health_report(u=Depends(require_admin)):
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse((ROOT/'health.log').read_text(errors='replace')[-32000:],headers={'Cache-Control':'no-store'})

def scan_command(base):
    if LOW_MEMORY:raise HTTPException(503,"Face scanning is disabled in Pi 3 lightweight mode.")
    import sys
    cmd=[str(base/'venv/bin/python'),'-I']
    if sys.platform!='linux':return cmd
    if memory_free()<1280:
        health.warning('Scanner paused for low memory')
        raise HTTPException(503,'Low memory. Try again later.')
    health.info('Starting scanner | one core | 1024 MiB address limit')
    return ['nice','-n','15','taskset','-c',str(max(os.sched_getaffinity(0))),
            'prlimit','--as=1073741824:1073741824','--','env','OPENBLAS_NUM_THREADS=1',
            'OMP_NUM_THREADS=1','MALLOC_ARENA_MAX=2',*cmd]




def face_photos():
    return [p for p in sorted(MEDIA.rglob('*')) if p.suffix.lower() in USB_TYPES-{'.mp4'} and not p.is_symlink() and p.is_file() and p.resolve().is_relative_to(MEDIA.resolve())]

def face_revision(p):
    st=p.stat()
    return f'{st.st_ino}-{st.st_mtime_ns}-{st.st_size}'

def run_faces(job,portrait,photos,release=True):
    import select
    base=ROOT/'face-tools'
    proc=None
    try:
        proc=subprocess.Popen([*scan_command(base),str(base/'face_worker.py')],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        def ask(msg):
            proc.stdin.write(msg+'\n');proc.stdin.flush()
            if not select.select([proc.stdout],[],[],45)[0]:raise TimeoutError()
            return json.loads(proc.stdout.readline())
        if ask(base64.b64encode(portrait).decode())['faces']!=1:
            job['error']='Choose a clear photo with exactly one visible face.'
            return
        for p in photos:
            if job.get('cancel'):break
            try:
                rev=face_revision(p)
                src=browser_media(p).path if p.suffix.lower() in ('.heic','.heif') else p
                result=ask(json.dumps(str(Path(src).resolve())))
                if result.get('error'):job['skipped']+=1
                elif result['score']>=0.42:
                    job['matches'].append(dict(path=p.relative_to(MEDIA).as_posix(),rev=rev,score=result['score']))
            except (FileNotFoundError,HTTPException,PermissionError):job['skipped']+=1
            job['done']+=1
    except Exception:job['error']='Scan stopped. Check the local face tools and try again.'
    finally:
        if proc:
            proc.kill();proc.wait()
        job['running']=False
        if release:face_lock.release()

# Cache only in memory. Rebuild from current confirmed tags after restarting.
learn_cache={}
learn_counts={}
learn_generation=0
learn_seen=None

GROUP_SCANNER=r'''import os,resource
os.sched_setaffinity(0,{max(os.sched_getaffinity(0))})
resource.setrlimit(resource.RLIMIT_AS,(536870912,536870912))
resource.setrlimit(resource.RLIMIT_CPU,(300,301))
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
os.environ.update(OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1',OPENCV_FOR_THREADS_NUM='1',MALLOC_ARENA_MAX='1')
"""One local scan per process. No face vectors are written to disk."""
import base64, io, json, os, sys
from pathlib import Path
os.environ['OPENBLAS_NUM_THREADS']='1'
os.nice(10)
import cv2 as cv
import numpy as np
from PIL import Image,ImageOps
cv.setNumThreads(1)
models=Path(sys.argv[1])/'models'
detect=cv.FaceDetectorYN.create(str(models/'face_detection_yunet_2023mar.onnx'),'',(320,320),0.78,0.3,1000)
recognize=cv.FaceRecognizerSF.create(str(models/'face_recognition_sface_2021dec.onnx'),'')
def overlap(r,s):
    x,y,w,h=r
    a,b,c,d=s
    area=max(0,min(x+w,a+c)-max(x,a))*max(0,min(y+h,b+d)-max(y,b))
    return area>0.5*min(w*h,c*d)


def detail_vectors(src,regions,features):
    # Look at enlarged overlapping tiles, retaining the original boxes for existing labels.
    with Image.open(src) as image:
        image.draft('RGB',(1152,1152))
        image.thumbnail((1152,1152))
        frame=cv.cvtColor(np.asarray(ImageOps.exif_transpose(image).convert('RGB')),cv.COLOR_RGB2BGR)
    h,w=frame.shape[:2]
    def starts(size):
        return sorted(set(list(range(0,max(0,size-420),365))+[max(0,size-420)]))
    detect.setScoreThreshold(.57)
    for y in starts(h):
        for x in starts(w):
            tile=cv.resize(frame[y:y+420,x:x+420],None,fx=2,fy=2)
            detect.setInputSize((tile.shape[1],tile.shape[0]))
            boxes=detect.detect(tile)[1]
            if boxes is None:continue
            for f in boxes[:32]:
                if len(features)>=32:return features
                if min(f[2:4])<30:continue
                a,b,c,d=[float(t)/2 for t in f[:4]]
                left=max(0,x+a);top=max(0,y+b)
                r=[round(t*10000) for t in (left/w,top/h,(min(w,x+a+c)-left)/w,(min(h,y+b+d)-top)/h)]
                if min(r[2:])<=0 or any(overlap(r,old) for old in regions):continue
                features.append(recognize.feature(recognize.alignCrop(tile,f)).copy())
                regions.append(r)
    return features

def labelled_crop(src,box):
    # A user-drawn rectangle locates the subject. Require usable landmarks before learning.
    a,b,c,d=map(int,box.split(','))
    with Image.open(src) as im:
        im.draft('RGB',(1800,1800))
        im.thumbnail((1800,1800))
        im=ImageOps.exif_transpose(im).convert('RGB')
        w,h=im.size
        x,y,bw,bh=a*w/10000,b*h/10000,c*w/10000,d*h/10000
        if min(bw,bh)<12:return []
        left=max(0,int(x-bw*.3));top=max(0,int(y-bh*.3))
        crop=im.crop((left,top,min(w,int(x+1.3*bw)),min(h,int(y+1.3*bh))))
        scale=384/max(crop.size)
        tile=cv.cvtColor(np.asarray(crop.resize((max(1,round(crop.width*scale)),max(1,round(crop.height*scale))))),cv.COLOR_RGB2BGR)
    detect.setScoreThreshold(.48)
    detect.setInputSize((tile.shape[1],tile.shape[0]))
    found=detect.detect(tile)[1]
    if found is None:return []
    return [recognize.feature(recognize.alignCrop(tile,f)).copy() for f in found
            if x<=left+(f[0]+f[2]/2)/scale<=x+bw and y<=top+(f[1]+f[3]/2)/scale<=y+bh]


def vectors(src,solo=False,regions=None,detail=True):
    with Image.open(src) as image:
        image.draft('RGB',(1024,1024))
        image.thumbnail((1024,1024))
        pixels=cv.cvtColor(np.asarray(ImageOps.exif_transpose(image).convert('RGB')),cv.COLOR_RGB2BGR)
    h,w=pixels.shape[:2]
    if min(h,w)<32:return []
    detect.setScoreThreshold(0.57 if regions is not None else 0.78)
    detect.setInputSize((w,h))
    faces=detect.detect(pixels)[1]
    if faces is None:faces=[]
    if solo and (len(faces)!=1 or min(faces[0][2:4])<50):return []
    if regions is not None:
        for f in faces[:32]:
            x,y,bw,bh=map(float,f[:4])
            if min(bw,bh)<30:continue
            left=max(0,x);top=max(0,y)
            regions.append([round(10000*t) for t in (left/w,top/h,(min(w,x+bw)-left)/w,(min(h,y+bh)-top)/h)])
    output=[recognize.feature(recognize.alignCrop(pixels,f)).copy() for f in faces[:32] if min(f[2:4])>=30]
    if detail and regions is not None and not solo:return detail_vectors(src,regions,output)
    return output

def say(value):
    print(json.dumps(value),flush=True)
refs={}
for key,raw in json.loads(sys.stdin.readline()).items():
    try:found=vectors(io.BytesIO(base64.b64decode(raw)))
    except (MemoryError,cv.error):raise
    except Exception:found=[]
    if len(found)==1:refs[key]=found[0]
examples={}
say({'valid':list(refs)})
for line in sys.stdin:
    try:
        req=json.loads(line)
        if 'examples' in req:
            examples={k:[np.frombuffer(base64.b64decode(raw),dtype=np.float32).reshape(1,-1) for raw in values[:10]] for k,values in req['examples'].items() if k in refs}
            say({'ok':True})
            continue
        regions=[]
        if 'learn' in req:
            box=req.get('box')
            found=vectors(req['learn'],solo=not box,regions=regions,detail=False)
            if box:
                found=[v for b,v in zip(regions,found) if ','.join(map(str,b))==box]
                if not found:found=labelled_crop(req['learn'],box)
            say({'feature':base64.b64encode(found[0].astype(np.float32).tobytes()).decode() if len(found)==1 else None})
            continue
        output=[]
        for feature,bounds in zip(vectors(req['locate'],regions=regions),regions):
            scores=[]
            for key,ref in refs.items():
                score=float(recognize.match(ref,feature,cv.FaceRecognizerSF_FR_COSINE))
                extra=examples.get(key,[])
                learned=max((float(recognize.match(x,feature,cv.FaceRecognizerSF_FR_COSINE)) for x in extra),default=-1)
                if score>=.42 or learned>=.46:scores.append((max(score,learned),key))
            scores.sort(reverse=True)
            if scores:
                score,key=scores[0]
                ambiguous=len(scores)>1 and score-scores[1][0]<.035
            else:score,key,ambiguous=0,None,False
            output.append(dict(bounds=bounds,ref=key,score=score,ambiguous=ambiguous))
        say({'regions':sorted(output,key=lambda x:x['bounds'][0])})
    except Exception:say({'error':True})

'''

def overlap(r,s):
    x,y,w,h=r
    a,b,c,d=s
    area=max(0,min(x+w,a+c)-max(x,a))*max(0,min(y+h,b+d)-max(y,b))
    return area>0.5*min(w*h,c*d)


def record_detection(db,path,rev,faces):
    named=[list(map(int,r[0].split(','))) for r in db.execute('SELECT box FROM face_boxes WHERE path=? AND revision=? AND name IS NOT NULL',(path,rev))]
    faces[:]=[f for f in faces if f['bounds'] in named or not any(overlap(f['bounds'],b) for b in named)]
    keys=[','.join(map(str,f['bounds'])) for f in faces]
    db.execute('INSERT OR REPLACE INTO photo_scans(path,revision,boxes) VALUES(?,?,?)',(path,rev,json.dumps(keys)))

def photo_states(db):
    queue={}
    for path,status in db.execute("SELECT path,status FROM scan_queue WHERE status!='dismissed'"):
        queue.setdefault(path,set()).add(status)
    labelled={}
    for path,rev,box in db.execute('SELECT path,revision,box FROM face_boxes WHERE name IS NOT NULL'):
        labelled.setdefault((path,rev),set()).add(box)
    results={}
    for path,rev,boxes in db.execute('SELECT path,revision,boxes FROM photo_scans ORDER BY rowid DESC'):
        saved=labelled.get((path,rev),set())
        found=set(json.loads(boxes))
        unknown=len(found-saved)
        if not found and not saved:label='No faces detected'
        elif unknown:label=str(unknown)+' unidentified'
        else:label='All faces named'
        results[path]=(rev,label,bool(unknown or not (found or saved)))
    for path,status in queue.items():
        if 'waiting' in status:results[path]=(None,'Scan queued',False)
        elif 'failed' in status:results[path]=(None,'Scan failed',True)
        elif 'review' in status and path not in results:results[path]=(None,'Review matches',False)
    return results

@app.get('/api/people/scan-status')
def photo_status(u=Depends(require_admin)):
    birthday_access(u)
    with connect() as db:states=photo_states(db)
    response={}
    for path,(rev,label,review) in states.items():
        if review:
            try:
                if rev and face_revision(editable_media(path))!=rev:continue
            except (OSError,HTTPException):continue
        response[path]=dict(revision=rev,label=label,review=review)
    return response


def best_face_matches(regions):
    best={}
    for face in regions:
        key=face['ref']
        if key is not None and (key not in best or best[key]['score']<face['score']):
            best[key]=face
    return best

def scan_threshold(db):
    setting=db.execute("SELECT value FROM settings WHERE key='scan_threshold'").fetchone()
    if setting and setting[0].isdigit() and 42<=int(setting[0])<=100:return int(setting[0])
    return 75

def confirm_automatic(db,row,rev,box):
    path,name=row['path'],row['name']
    db.execute('INSERT OR IGNORE INTO person_tags(path,name) VALUES(?,?)',(path,name))
    db.execute('INSERT OR REPLACE INTO face_boxes(path,revision,box,name) VALUES(?,?,?,?)',(path,rev,box,name))
    db.execute('INSERT OR REPLACE INTO machine_labels(path,name) VALUES(?,?)',(path,name))
    db.execute('DELETE FROM scan_queue WHERE id=?',(row['id'],))

def apply_review_threshold(db,threshold):
    confirmed=queued=0
    rows=db.execute('''SELECT q.id,q.path,q.score,q.region,q.revision,r.name
        FROM scan_queue q JOIN scan_refs r ON r.id=q.ref
        WHERE q.status='review' AND (q.score IS NULL OR (q.score>=? AND q.region IS NOT NULL))
        ORDER BY q.score DESC,q.id''',(threshold,)).fetchall()
    for row in rows:
        path,name=row['path'],row['name']
        try:rev=face_revision(editable_media(path))
        except (HTTPException,OSError):continue
        if rev!=row['revision']:continue
        if db.execute('SELECT 1 FROM person_tags WHERE path=? AND name=? COLLATE NOCASE',(path,name)).fetchone():continue
        if row['score'] is None:
            db.execute("UPDATE scan_queue SET status='waiting' WHERE id=?",(row['id'],))
            queued+=1
            continue
        if db.execute('SELECT 1 FROM face_boxes WHERE path=? AND revision=? AND box=? AND name IS NOT NULL',(path,rev,row['region'])).fetchone():continue
        confirm_automatic(db,row,rev,row['region'])
        confirmed+=1
    remaining=db.execute("SELECT count(*) FROM scan_queue WHERE status='review'").fetchone()[0]
    return dict(confirmed=confirmed,queued=queued,remaining=remaining)

def save_match(db,row,rev,face):
    path,name=row['path'],row['name']
    if not db.execute("SELECT 1 FROM scan_queue WHERE id=? AND path=? AND status='waiting'",(row['id'],path)).fetchone():return
    box=','.join(map(str,face['bounds']))
    existing=db.execute('SELECT name FROM face_boxes WHERE path=? AND revision=? AND box=?',(path,rev,box)).fetchone()
    if existing and existing[0]:
        db.execute('DELETE FROM scan_queue WHERE id=?',(row['id'],))
        return
    if face['score']>=scan_threshold(db)/100 and not face['ambiguous']:
        confirm_automatic(db,row,rev,box)
    else:
        db.execute("UPDATE scan_queue SET status='review',revision=?,score=?,region=? WHERE id=?",(rev,int(100*face['score']),None if face['ambiguous'] else box,row['id']))

def learning_sources(db):
    return [(str(r[0]),r[1],r[2],r[3]) for r in db.execute("""
        SELECT r.id,t.path,b.box,b.revision FROM person_tags t JOIN scan_refs r ON r.name=t.name COLLATE NOCASE
        LEFT JOIN face_boxes b ON b.path=t.path AND b.name=t.name COLLATE NOCASE
        WHERE lower(t.path) NOT LIKE '%.mp4'
        AND NOT EXISTS(SELECT 1 FROM machine_labels m WHERE m.path=t.path AND m.name=t.name)
        AND (b.box IS NOT NULL OR NOT EXISTS
        (SELECT 1 FROM person_tags p WHERE p.path=t.path AND p.name<>t.name))
        ORDER BY t.rowid DESC""")]


def learn_examples(ask,sources,generation):
    global learn_cache,learn_counts,learn_seen
    refreshed={};examples={}
    for key,path,box,box_revision in sources:
        selected=examples.setdefault(key,[])
        if len(selected)>=10:continue
        try:
            p=editable_media(path)
            rev=face_revision(p)
            if box and rev!=box_revision:continue
            token=(key,path,rev,box)
            if token in learn_cache:feature=learn_cache[token]
            else:
                src=browser_media(p).path if p.suffix.lower() in ('.heic','.heif') else p
                answer=ask({'learn':str(src),'box':box})
                if 'feature' not in answer or face_revision(p)!=rev:continue
                feature=answer['feature']
            refreshed[token]=feature
            if feature and feature not in selected:selected.append(feature)
        except (HTTPException,OSError):continue
    if generation==learn_generation:
        learn_cache=refreshed
        learn_counts={k:len(v) for k,v in examples.items()}
        learn_seen=(generation,sources)
    return examples

def auto_face_batch():
    if LOW_MEMORY:return
    if os.name=='posix' and Path('/proc/meminfo').exists() and memory_free()<1280:return
    import select
    with connect() as db:
        rows=db.execute("""WITH batch AS (SELECT path FROM scan_queue WHERE status='waiting'
            GROUP BY path ORDER BY min(kind='library'),min(id) LIMIT 3)
            SELECT q.id,q.path,q.ref,r.name FROM scan_queue q JOIN batch USING(path)
            JOIN scan_refs r ON q.ref=r.id WHERE q.status='waiting'""").fetchall()
        generation=learn_generation
        sources=learning_sources(db)
        if not rows and (generation,sources)==learn_seen:return
        portraits={str(r['id']):base64.b64encode(r['portrait']).decode() for r in db.execute('SELECT id,portrait FROM scan_refs') if rows}
    if not face_lock.acquire(False):return
    proc=None
    try:
        base=ROOT/'face-tools'
        proc=subprocess.Popen([*scan_command(base),'-c',GROUP_SCANNER,str(base)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        def ask(data):
            proc.stdin.write(json.dumps(data)+'\n');proc.stdin.flush()
            if not select.select([proc.stdout],[],[],60)[0]:raise TimeoutError()
            return json.loads(proc.stdout.readline())
        valid=set(ask(portraits)['valid'])
        examples=learn_examples(ask,sources,generation)
        if not rows:return
        if not ask({'examples':{k:v for k,v in examples.items() if k in valid}}).get('ok'):
            raise RuntimeError('Unable to prepare learned photos')
        with connect() as db:
            for key in (portraits.keys()-valid)&{str(row['ref']) for row in rows}:
                if db.execute('SELECT 1 FROM birthday_refs WHERE ref=?',(key,)).fetchone():
                    db.execute("UPDATE birthday_refs SET ref=NULL,issue='Choose a clear photo of one face in Events' WHERE ref=?",(key,))
                    db.execute("DELETE FROM scan_queue WHERE ref=?",(key,))
                    db.execute('DELETE FROM scan_refs WHERE id=?',(key,))
                else:db.execute("UPDATE scan_queue SET status='failed' WHERE ref=? AND status='waiting'",(key,))
        for path in dict.fromkeys(r['path'] for r in rows):
            checks=[r for r in rows if r['path']==path and str(r['ref']) in valid]
            if not checks:continue
            with connect() as db:
                if not db.execute("SELECT 1 FROM scan_queue WHERE path=? AND status='waiting'",(path,)).fetchone():continue
            try:
                p=editable_media(path)
                rev=face_revision(p)
                src=browser_media(p).path if p.suffix.lower() in ('.heic','.heif') else p
                result=ask(dict(locate=str(src)))

                if rev!=face_revision(p):continue
            except (HTTPException,OSError):result={'error':True}
            with connect() as db:
                if not result.get('error'):
                    record_detection(db,path,rev,result['regions'])
                    matches=best_face_matches(result['regions'])
                for row in checks:
                    args=(row['id'],path)
                    if result.get('error'):
                        db.execute("UPDATE scan_queue SET status='failed' WHERE id=? AND path=? AND status='waiting'",args)
                    elif str(row['ref']) in matches and not db.execute('SELECT 1 FROM person_tags WHERE path=? AND name=? COLLATE NOCASE',(path,row['name'])).fetchone():
                        save_match(db,row,rev,matches[str(row['ref'])])
                    else:db.execute("DELETE FROM scan_queue WHERE id=? AND path=? AND status='waiting'",args)
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('scan_last',?)",(datetime.now().astimezone().strftime('%d %b %Y, %H:%M'),))
    except Exception:
        with connect() as db:
            db.executemany("UPDATE scan_queue SET status='failed' WHERE id=? AND status='waiting'",[(row['id'],) for row in rows])
        raise
    finally:
        if proc:
            if proc.poll() not in (None,0):health.warning('Scanner exited with status %s',proc.returncode)
            proc.kill();proc.wait()
        face_lock.release()

def auto_face_loop():
    if LOW_MEMORY:return
    while True:
        time.sleep(4)
        try:auto_face_batch()
        except Exception as exc:
            health.error('Automatic scan failed (%s)',type(exc).__name__)
            time.sleep(20)

@app.get('/api/people/automation')
def auto_face_state(u=Depends(require_admin)):
    birthday_access(u)
    with connect() as db:
        settings=dict(db.execute("SELECT key,value FROM settings WHERE key IN ('scan_manual','scan_auto','scan_last','scan_bulk')"))
        threshold=scan_threshold(db)
        issues=[dict(r) for r in db.execute("SELECT b.id,b.name,l.issue FROM birthday_refs l JOIN birthdays b ON b.id=l.event WHERE l.issue!='' ORDER BY b.name")]
        refs=[dict(r) for r in db.execute('SELECT r.id,r.name,l.event FROM scan_refs r LEFT JOIN birthday_refs l ON l.ref=r.id ORDER BY r.name')]
        for ref in refs:ref['learned']=learn_counts.get(str(ref['id']),0)
        results=[dict(r) for r in db.execute("SELECT q.id,q.path,q.score,r.name FROM scan_queue q JOIN scan_refs r ON q.ref=r.id WHERE q.status='review' ORDER BY r.name,q.id")]
        counts=dict(db.execute('SELECT status,count(*) FROM scan_queue GROUP BY status'))
        remaining=db.execute("SELECT count(*) FROM scan_queue WHERE kind='library' AND status='waiting'").fetchone()[0]
    return dict(threshold=threshold,issues=issues,remaining=remaining,bulk=settings.get('scan_bulk'),manual=settings.get('scan_manual')=='1',auto=settings.get('scan_auto')=='1',last=settings.get('scan_last'),refs=refs,results=results,counts=counts)

@app.post('/api/people/automation/reference')
def save_scan_reference(req:Request,name:str=Form(...),library:str=Form(''),event:int=Form(0),photo:UploadFile=File(None),u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    name=name.strip()
    if not 1<=len(name)<=80:raise HTTPException(400,'Enter a name first.')
    if event:portrait=birthday_photo(event,u).body
    elif library or (photo and photo.filename):portrait=birthday_portrait(photo,library)
    else:raise HTTPException(400,'Choose a portrait first.')
    if not face_lock.acquire(False):raise HTTPException(409,'Another scan is running. Try again shortly.')
    job=dict(done=0,skipped=0,matches=[],running=True)
    run_faces(job,portrait,[])
    if job.get('error'):raise HTTPException(400,job['error'])
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM scan_refs WHERE name=?',(name,)).fetchone():
            raise HTTPException(409,'Remove the existing reference first to replace it.')
        db.execute('INSERT INTO scan_refs(name,portrait) VALUES(?,?)',(name,portrait))
        db.execute("UPDATE birthday_refs SET issue='Using saved reference' WHERE ref IS NULL AND event IN (SELECT id FROM birthdays WHERE name=? COLLATE NOCASE)",(name,))
    return {'ok':True}

@app.post('/api/people/automation')
async def auto_face_change(req:Request,u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    data=await req.json();action=data.get('action');ident=data.get('id')
    review=None
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if action=='settings':
            if (data.get('manual') or data.get('auto')) and not db.execute('SELECT 1 FROM scan_refs').fetchone():
                raise HTTPException(400,'Save a reference photo below before enabling scans.')
            if 'threshold' in data:
                threshold=data['threshold']
                if type(threshold) is not int or not 42<=threshold<=100:
                    raise HTTPException(400,'Choose a whole percentage from 42 to 100.')
                if threshold!=scan_threshold(db):
                    review=apply_review_threshold(db,threshold)
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('scan_threshold',?)",(str(threshold),))
            for kind in ('manual','auto'):
                enabled=data.get(kind) is True
                db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',('scan_'+kind,'1' if enabled else '0'))
                if not enabled:db.execute("DELETE FROM scan_queue WHERE kind=? AND status NOT IN ('review','dismissed')",(kind,))
        elif action=='remove':
            db.execute("UPDATE birthday_refs SET ref=NULL,issue='Paused' WHERE ref=?",(ident,))
            db.execute("DELETE FROM birthday_refs WHERE issue='Using saved reference' AND event IN (SELECT b.id FROM birthdays b JOIN scan_refs r ON r.name=b.name WHERE r.id=?)",(ident,))
            db.execute('DELETE FROM scan_refs WHERE id=?',(ident,))
            db.execute('DELETE FROM scan_queue WHERE ref=?',(ident,))
            sync_birthday_refs(db)
            if not db.execute('SELECT 1 FROM scan_refs').fetchone():
                db.execute("UPDATE settings SET value='0' WHERE key IN ('scan_manual','scan_auto')")
        elif action in ('accept','dismiss'):
            if 'path' in data and not db.execute("SELECT 1 FROM scan_queue WHERE id=? AND path=? AND status='review'",(ident,data['path'])).fetchone():
                raise HTTPException(409,'Suggestion changed. Refresh the preview.')
            if action=='accept':
                row=db.execute("SELECT q.path,q.revision,q.region,r.name FROM scan_queue q JOIN scan_refs r ON r.id=q.ref WHERE q.id=? AND q.status='review'",(ident,)).fetchone()
                if not row or face_revision(editable_media(row['path']))!=row['revision']:raise HTTPException(409,'Photo changed. Dismiss this suggestion.')
                db.execute('INSERT OR IGNORE INTO person_tags(path,name) VALUES(?,?)',(row['path'],row['name']))
                if row['region']:
                    db.execute('INSERT OR IGNORE INTO face_boxes(path,revision,box) VALUES(?,?,?)',(row['path'],row['revision'],row['region']))
                    db.execute('UPDATE face_boxes SET name=? WHERE path=? AND revision=? AND box=? AND name IS NULL',(row['name'],row['path'],row['revision'],row['region']))
                db.execute("DELETE FROM scan_queue WHERE id=? AND status='review'",(ident,))
            else:db.execute("UPDATE scan_queue SET status='dismissed' WHERE id=? AND status='review'",(ident,))
        elif action=='resume':
            db.execute("DELETE FROM birthday_refs WHERE event=? AND ref IS NULL",(ident,))
            sync_birthday_refs(db)
        elif action=='stopall':
            db.execute("DELETE FROM scan_queue WHERE kind='library' AND status='waiting'")
            db.execute("INSERT OR REPLACE INTO settings VALUES('scan_bulk','Library scan stopped. Suggestions kept.')")
        elif action=='retry':db.execute("UPDATE scan_queue SET status='waiting' WHERE status='failed'")
        else:raise HTTPException(400,'Invalid action.')
    return {'ok':True,'review':review}

@app.post('/api/people/scan-all')
def scan_library(req:Request,u=Depends(require_admin),relearn:bool=False):
    global learn_generation,learn_cache,learn_seen
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    with connect() as db:
        if not db.execute('SELECT 1 FROM scan_refs').fetchone():raise HTTPException(400,'Save a reference first.')
    photos=[]
    for p in face_photos():
        try:photos.append((p.relative_to(MEDIA).as_posix(),face_revision(p)))
        except FileNotFoundError:continue
    if not photos:raise HTTPException(400,'No photos to scan in Images.')
    with connect() as db:
        db.execute('CREATE TEMP TABLE library_files(path TEXT PRIMARY KEY,revision TEXT)')
        db.executemany('INSERT INTO library_files VALUES(?,?)',photos)
        db.commit()
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM scan_queue WHERE kind='library' AND status='waiting'").fetchone():
            raise HTTPException(409,'Library scan already in progress.')
        db.execute("""DELETE FROM scan_queue WHERE status='dismissed' AND EXISTS
          (SELECT 1 FROM library_files f WHERE f.path=scan_queue.path AND f.revision!=scan_queue.revision)""")
        db.execute("DELETE FROM scan_queue WHERE status='failed' AND kind='library'")
        count=db.execute("""INSERT OR IGNORE INTO scan_queue(path,ref,kind)
            SELECT f.path,r.id,'library' FROM scan_refs r CROSS JOIN library_files f
            WHERE NOT EXISTS (SELECT 1 FROM person_tags t WHERE t.path=f.path AND t.name=r.name COLLATE NOCASE)""").rowcount
        note='Library scan finished. Check suggestions and failures below.' if count else 'No additional checks needed. See current queue below.'
        db.execute("INSERT OR REPLACE INTO settings VALUES('scan_bulk',?)",(note,))
        if relearn:
            learn_generation+=1
            learn_cache={}
            learn_seen=None
    return dict(queued=count)

@app.post('/api/people/scan')
def scan_person(req:Request,name:str=Form(...),library:str=Form(''),event:int=Form(0),photo:UploadFile=File(None),u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    name=name.strip()
    if not 1<=len(name)<=80:raise HTTPException(400,'Enter a name up to 80 characters.')
    if not face_lock.acquire(False):raise HTTPException(409,'A scan is already running.')
    try:
        if event:portrait=birthday_photo(event,u).body
        elif library or (photo and photo.filename):portrait=birthday_portrait(photo,library)
        else:raise HTTPException(400,'Select a reference photo.')
        photos=face_photos()
        job=dict(name=name,total=len(photos),done=0,skipped=0,matches=[],running=True,token=token_urlsafe(16),started=time.monotonic())
        face_jobs[u['username']]=job
        threading.Thread(target=run_faces,args=(job,portrait,photos),daemon=True).start()
        return {'ok':True}
    except Exception:
        face_lock.release()
        raise

@app.get('/api/people')
def people_status(u=Depends(require_admin)):
    birthday_access(u)
    job=face_jobs.get(u['username'])
    if job and time.monotonic()-job['started']>3600 and not job['running']:
        face_jobs.pop(u['username'],None);job=None
    if job and job['running']:return {'job':{k:v for k,v in job.items() if k!='matches'}}
    with connect() as db:tags=[dict(r) for r in db.execute('SELECT path,name FROM person_tags ORDER BY name COLLATE NOCASE,path')]
    if job:job={**job,'matches':sorted(job['matches'],key=lambda v:-v['score'])}
    return {'job':job,'tags':tags}

@app.post('/api/people/review')
async def review_person(req:Request,u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    data=await req.json()
    if data.get('action')=='remove':
        with connect() as db:
            for tag in db.execute('SELECT name FROM person_tags WHERE path=?',(data['path'],)).fetchall():
                if tag['name'].strip().casefold()==data['name'].strip().casefold():
                    db.execute('DELETE FROM person_tags WHERE path=? AND name=?',(data['path'],tag['name']))
                    db.execute('DELETE FROM face_boxes WHERE path=? AND name=?',(data['path'],tag['name']))
        return {'ok':True}
    job=face_jobs.get(u['username'])
    if not job or data.get('token')!=job['token']:raise HTTPException(409,'Scan changed. Reload People.')
    if data.get('action')=='confirm':
        if job['running'] or job.get('error'):raise HTTPException(409,'Please wait for a completed scan.')
        chosen=set(data.get('paths',[]))
        with connect() as db:
            for match in job['matches']:
                path=match['path']
                if path not in chosen:continue
                target=MEDIA/path
                if not target.is_file() or face_revision(target)!=match['rev']:raise HTTPException(409,'A photo changed. Scan again.')
                db.execute('INSERT OR IGNORE INTO person_tags(path,name) VALUES(?,?)',(path,job['name']))
    job['cancel']=True
    face_jobs.pop(u['username'],None)
    return {'ok':True}

@app.get('/api/people/albums')
def people_albums(u=Depends(require_admin)):
    birthday_access(u)
    groups={}
    with connect() as db:
        for r in db.execute('SELECT id,name,photo IS NOT NULL AS picture FROM birthdays WHERE kind="birthday" ORDER BY id'):
            name=r['name'].strip()
            groups[name.casefold()]=dict(name=name,birthday=event_preferences(db,r['id']),portrait=r['id'] if r['picture'] else None,photos=[])
        for r in db.execute('SELECT name,path FROM person_tags ORDER BY path'):
            name=r['name'].strip()
            person=groups.setdefault(name.casefold(),dict(name=name,portrait=None,photos=[]))
            if r['path'] not in person['photos']:person['photos'].append(r['path'])
    return {'people':sorted(groups.values(),key=lambda p:p['name'].casefold())}

@app.post('/api/people/assign')
async def assign_photos(req:Request,u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    data=await req.json()
    name=str(data.get('name','')).strip()
    paths=data.get('paths')
    if not 1<=len(name)<=100 or not isinstance(paths,list) or not paths or not all(isinstance(p,str) for p in paths):
        raise HTTPException(400,'Choose a person and at least one photo.')
    valid={p.relative_to(MEDIA).as_posix() for p in face_photos()}
    if not set(paths)<=valid:raise HTTPException(409,'Photos have changed. Refresh and try again.')
    with connect() as db:
        for path in set(paths):
            if not any(r['name'].strip().casefold()==name.casefold() for r in db.execute('SELECT name FROM person_tags WHERE path=?',(path,))):
                db.execute('INSERT INTO person_tags(path,name) VALUES(?,?)',(path,name))
    return {'ok':True}

def editable_media(path):
    if not isinstance(path,str) or not path or '\\' in path or '\0' in path or any(part in ('','.','..') for part in path.split('/')):
        raise HTTPException(400,'Invalid path.')
    target=MEDIA
    for part in path.split('/'):
        target=target/part
        if target.is_symlink():raise HTTPException(400,'Cannot rename a link.')
    if not target.is_file() or target.suffix.lower() not in USB_TYPES or not target.resolve().is_relative_to(MEDIA.resolve()):
        raise HTTPException(404,'File has moved. Refresh and try again.')
    return target

@app.get('/api/database/details')
def file_details(path:str,u=Depends(require_media_manager)):
    birthday_access(u)
    p=editable_media(path)
    with connect() as db:
        tags=[r[0] for r in db.execute('SELECT name FROM person_tags WHERE path=? ORDER BY name',(path,))]
        names=[r[0] for r in db.execute('SELECT name FROM birthdays WHERE kind="birthday" UNION SELECT name FROM person_tags UNION SELECT name FROM scan_refs ORDER BY name')]
    return dict(stem=p.stem,extension=p.suffix,revision=face_revision(p),tags=tags,names=names)

@app.post('/api/database/details')
async def edit_file_details(req:Request,u=Depends(require_media_manager)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='details':raise HTTPException(403)
    data=await req.json()
    path=data.get('path');src=editable_media(path)
    stem=src.stem if data.get('peopleOnly') else data.get('stem','')
    if not isinstance(stem,str):raise HTTPException(400,'Invalid filename.')
    if not data.get('peopleOnly'):stem=stem.strip()
    if not data.get('peopleOnly') and (not stem or stem.startswith('.') or stem.endswith('.') or any(ch in '/\\' or ord(ch)<32 for ch in stem) or len((stem+src.suffix).encode())>255):
        raise HTTPException(400,'Choose a filename without slashes or leading or trailing dots.')
    tags=data.get('tags')
    if not isinstance(tags,list) or not all(isinstance(t,str) and 0<len(t.strip())<=100 for t in tags):
        raise HTTPException(400,'Each name must contain 1 to 100 characters.')
    tags=list({t.strip().casefold():t.strip() for t in tags}.values())
    target=src if data.get('peopleOnly') else src.with_name(stem+src.suffix)
    new=target.relative_to(MEDIA).as_posix()
    moved=False
    try:
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current=[r[0] for r in db.execute('SELECT name FROM person_tags WHERE path=? ORDER BY name',(path,))]
            if face_revision(src)!=data.get('revision') or current!=data.get('previous'):
                raise HTTPException(409,'This file has changed. Close and reopen Edit details.')
            if src!=target:
                if os.path.lexists(target):raise HTTPException(409,'That filename already exists. Choose another name.')
                row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
                if row:
                    cfg=json.loads(row[0])
                    for k in ('items','manual_order'):
                        if isinstance(cfg.get(k),list):cfg[k]=[new if v==path else v for v in cfg[k]]
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(cfg),))
                db.execute("UPDATE submissions SET stored_name=?,filename=? WHERE stored_name=? AND state='approved'",(new,target.name,path))
                db.execute('UPDATE scan_queue SET path=? WHERE path=?',(new,path))
                db.execute('UPDATE face_boxes SET path=? WHERE path=?',(new,path));db.execute('UPDATE photo_scans SET path=? WHERE path=?',(new,path))
                if 'seasonal_media_moved' in globals():seasonal_media_moved(db,path,new)
                db.execute("UPDATE OR REPLACE settings SET key=? WHERE key=?",('video_audio:'+new,'video_audio:'+path))
                src.rename(target);moved=True
            machine=[r[0] for r in db.execute('SELECT name FROM machine_labels WHERE path=?',(path,)) if r[0] in tags]
            db.execute('DELETE FROM person_tags WHERE path=?',(path,))
            db.executemany('INSERT OR IGNORE INTO machine_labels VALUES(?,?)',[(new,t) for t in machine])
            db.executemany('INSERT INTO person_tags(path,name) VALUES(?,?)',[(new,t) for t in tags])
            db.execute('DELETE FROM face_boxes WHERE path=? AND name NOT IN (SELECT name FROM person_tags WHERE path=?)',(new,new))
            db.executemany("DELETE FROM scan_queue WHERE path=? AND status='review' AND ref IN (SELECT id FROM scan_refs WHERE name=? COLLATE NOCASE)",[(new,t) for t in tags])
    except Exception:
        if moved:target.rename(src)
        raise
    return dict(path=new,name=target.name,tags=tags)

IMAGE_NAV=r"""
<style>
.media-entry.is-current{outline:3px solid var(--accent);outline-offset:2px}
.photo-step{display:flex;align-items:center;justify-content:center;gap:8px;margin:10px 0;flex-wrap:wrap}
.photo-step button{padding:8px 11px;font-size:14px}
.photo-step button:disabled{opacity:.45;cursor:default}
</style>
<script>
(()=>{
const key='pv.images.last.'+document.currentScript.dataset.account;
function remember(path){
 try{localStorage.setItem(key,path)}catch{}
}
function controls(host,where,step){
 const bar=document.createElement('div');bar.className='photo-step';
 const prev=document.createElement('button'),next=document.createElement('button'),count=document.createElement('small');
 prev.textContent='← Previous';next.textContent='Next →';count.setAttribute('aria-live','polite');
 prev.onclick=()=>step(-1);next.onclick=()=>step(1);bar.append(prev,count,next);where.before(bar);
 let x,y,last=-Infinity,total=0;
 host.addEventListener('touchstart',e=>{
  x=e.touches.length===1?e.touches[0].clientX:null;y=e.touches[0].clientY
 },{passive:true});
 host.addEventListener('touchend',e=>{
  const t=e.changedTouches[0],dx=t.clientX-x;
  if(x!==null&&Math.abs(dx)>55&&Math.abs(dx)>1.6*Math.abs(t.clientY-y))step(dx<0?1:-1);
  x=null
 },{passive:true});
 if(host.id==='full-photo')host.addEventListener('wheel',e=>{
  if(e.ctrlKey||e.metaKey||!e.target.closest('img,video'))return;
  e.preventDefault();
  const now=performance.now(),delta=Math.abs(e.deltaX)>Math.abs(e.deltaY)?e.deltaX:e.deltaY;
  if(now-last<330)return;
  total+=delta*(e.deltaMode?40:1);
  if(Math.abs(total)>=45){last=now;step(Math.sign(total));total=0}
 },{passive:false});
 document.addEventListener('keydown',e=>{
  if(!host.isConnected||e.altKey||e.metaKey||e.ctrlKey||e.target.closest('input,textarea,select,video,[contenteditable]')||document.querySelector('dialog[open]'))return;
  if(e.key==='ArrowLeft'||e.key==='ArrowRight'){e.preventDefault();step(e.key==='ArrowRight'?1:-1)}
 });
 return (i,len)=>{prev.disabled=i<=0;next.disabled=i<0||i>=len-1;count.textContent=(i+1)+' / '+len;bar.hidden=i<0;bar.style.display=i<0?'none':''}
}
const edits=typeof BroadcastChannel==='function'?new BroadcastChannel(key+'.changes'):null;
 const full=document.querySelector('#full-photo');
if(full){
 if(location.hash==='#filtered'){
  try{
   const order=JSON.parse(localStorage.getItem(key+'.order')||'[]'),index=order.indexOf(full.dataset.path);
   if(index>=0){
    full.dataset.prev=order[index-1]||'';full.dataset.next=order[index+1]||'';
    full.dataset.index=index;full.dataset.count=order.length
   }
  }catch{}
 }
 remember(full.dataset.path);
 window.publishPhotoEdit=x=>edits?.postMessage({old:full.dataset.path,...x});
 const update=controls(full,full.querySelector('h2'),direction=>{
  const path=direction<0?full.dataset.prev:full.dataset.next;
  if(path)location.replace('/database/view?path='+encodeURIComponent(path)+location.hash)
 });
 update(+full.dataset.index,+full.dataset.count);return
}
const panel=document.querySelector('#database-preview'),folders=document.querySelector('.database-folders');
let active,hover,renderDelay;
if(edits)edits.onmessage=({data:x})=>{
 const row=[...folders.querySelectorAll('.media-entry')].find(r=>r.dataset.mediaPath===x.old);
 if(!row)return;
 row.querySelector('.tile-info small:last-child').textContent=x.tags.join(', ');
 if(x.path!==x.old){
  const url=encodeURIComponent(x.path);
  row.dataset.mediaPath=x.path;row.dataset.previewUrl='/api/database/preview?path='+url;
  row.querySelectorAll('a').forEach(a=>a.href='/database/view?path='+url);
  const img=row.querySelector('img');img.alt=x.name;img.src='/api/database/thumbnail?path='+url;
  row.querySelector('.tile-photo').setAttribute('aria-label','Preview '+x.name);
  row.querySelector('.playlist-item').value=x.path;
  window.checkCopies?.()
 }
 row.dataset.names=JSON.stringify(x.tags);window.filterImages?.()
};
const content=document.createElement('div');panel.replaceChildren(content);
const update=controls(panel,content,dir=>{
 if(!active?.isConnected){const first=folders.querySelector('details[open] > ul > .media-entry');if(first)select(first,true);return}
 const list=[...(filtering?folders:active.parentElement).querySelectorAll('.media-entry:not([hidden])')];
 const row=list[list.indexOf(active)+dir];
 if(row?.matches('.media-entry'))select(row,true)
});
function select(row,scroll=false){
 clearTimeout(hover);active?.classList.remove('is-current');active=row;row.classList.add('is-current');
 const path=row.dataset.mediaPath;
 remember(path);panel.dataset.path=path;
 const siblings=filtering?folders.querySelectorAll(".media-entry:not([hidden])"):row.parentElement.querySelectorAll('.media-entry:not([hidden])');
 update(Array.prototype.indexOf.call(siblings,row),siblings.length);
 clearTimeout(renderDelay);
 if(scroll||!row.isConnected)render(content,row);
 else renderDelay=setTimeout(()=>{if(row.isConnected&&row===active&&!row.hidden)render(content,row)},120);
 if(scroll){
  clearTimeout(hover);
  for(let el=row.parentElement;el&&el!==folders;el=el.parentElement)if(el.tagName==='DETAILS')el.open=true;
  row.scrollIntoView({block:'center',behavior:'instant'})
 }
}
function restore(){
 let path;try{path=localStorage.getItem(key)}catch{}
 const rows=[...folders.querySelectorAll('.media-entry:not([hidden])')];
 const row=rows.find(r=>r.dataset.mediaPath===path)||rows.find(r=>path&&r.dataset.mediaPath.split('/').slice(0,-1).join('/')===path.split('/').slice(0,-1).join('/'))||rows[0];
 if(row){
  if(path)select(row,true);
  else{for(let el=row.parentElement;el&&el!==folders;el=el.parentElement)if(el.tagName==='DETAILS')el.open=true;
  update(-1,0);content.textContent='Hover over a photo to preview it.'}
 }
 else{update(-1,0);content.textContent='No photos available.'}
}
folders.addEventListener('pointermove',e=>{
 if(e.pointerType!=='mouse'||!(e.movementX||e.movementY))return;
 clearTimeout(hover);
 const row=e.target.closest('.media-entry');if(row&&row!==active)hover=setTimeout(()=>select(row),250)
});
folders.addEventListener('pointerleave',()=>clearTimeout(hover));
folders.querySelectorAll('.media-entry').forEach(row=>{
 row.addEventListener('mouseenter',e=>{if(!e.isTrusted)select(row)});
 for(const event of ['focusin','click'])row.addEventListener(event,()=>{if(row!==active)select(row)})
});
panel.addEventListener('empty-folder',()=>{active=null;update(-1,0);content.textContent='No photos in this folder.'});
let pendingRestore=false;
window.addEventListener('storage',e=>{if(e.key===key&&e.newValue&&document.hidden)pendingRestore=true});
document.addEventListener('visibilitychange',()=>{if(pendingRestore&&!document.hidden){pendingRestore=false;restore()}});
window.addEventListener('pageshow',e=>{if(e.persisted)restore()});
const strip=document.getElementById('people-strip'),sort=document.getElementById('person-sort');
const portraits=JSON.parse(document.getElementById('image-people').dataset.profiles);
async function updateScanLabels(){
 if(document.hidden||!document.querySelector('.scan-label'))return;
 try{
  const r=await fetch('/api/people/scan-status',{cache:'no-store'});if(!r.ok)return;
  const states=await r.json();
  document.querySelectorAll('.scan-label').forEach(el=>{
   const row=el.closest('.media-entry'),state=states[row.dataset.mediaPath];
   el.textContent=state&&(!state.revision||state.revision===el.dataset.rev)?state.label:'No scan record';
  });
 }catch{}
}
updateScanLabels();setInterval(updateScanLabels,12000);

const picked=new Set(),opened=new Set();
const tags=row=>JSON.parse(row.dataset.names||'[]');
for(const dir of [-1,1])document.getElementById(dir<0?'strip-prev':'strip-next').onclick=()=>strip.scrollBy({left:dir*strip.clientWidth*.8,behavior:'smooth'});
let filtering=false;
const selectionFilter=document.getElementById('selection-filter');
const mediaFilter=document.getElementById('media-filter');mediaFilter.onchange=selectionFilter.onchange=()=>filterImages(true);
function filterImages(change=false,checksOnly=false){
 const mode=selectionFilter.value,type=mediaFilter.value,hasFilters=type!=="all"||!!picked.size||mode!=='all';
 let eligible=0;
 const all=[...folders.querySelectorAll('.media-entry')],people=new Map(),lists=[...folders.querySelectorAll('.media-grid')];
 for(const [name,id] of portraits)people.set(name.toLowerCase(),{name,id,count:0});
 for(const row of all){
  const checked=row.querySelector('.playlist-item')?.checked??!!row.dataset.rank;
  if(type!=='all'&&row.dataset.mediaPath.toLowerCase().endsWith('.mp4')!==(type==='video')){row.hidden=true;continue}
  if(mode!=='all'&&checked!==(mode==='ticked')){row.hidden=true;continue}
  eligible++;
  for(const name of tags(row)){
   const k=name.toLowerCase();
   if(!people.has(k))people.set(k,{name,count:0});
   const p=people.get(k);p.count++;if(!p.src)p.src=row.querySelector('img').src
  }
  const names=new Set(tags(row).map(n=>n.toLowerCase()));row.hidden=![...picked].every(n=>names.has(n))
 }
 const left=strip.scrollLeft;strip.replaceChildren();
 function option(p,k){
  const btn=document.createElement('button'),label=document.createElement('span'),count=document.createElement('small');
  const url=p.id?'/api/events/'+p.id+'/photo':p.src;
  const pic=document.createElement(url?'img':'span');
  if(url){pic.src=url;pic.alt='';pic.loading='lazy'}else{pic.className='initial';pic.textContent=k?p.name.slice(0,2).toUpperCase():'☷'}
  label.className='who';label.textContent=p.name;count.textContent=p.count;
  btn.type='button';btn.setAttribute('aria-pressed',String(k?picked.has(k):!picked.size));
  btn.append(pic,label,count);strip.append(btn);
  btn.onclick=()=>{
   if(!k)picked.clear();else if(picked.has(k))picked.delete(k);else picked.add(k);
   filterImages(true)
  }
 }
 for(const name of picked)if(!people.has(name))people.set(name,{name,count:0});
 option({name:'Everyone',count:eligible},'');
 for(const [k,p] of [...people].sort((a,b)=>a[0].localeCompare(b[0])))option(p,k);
 strip.scrollLeft=left;
 const dirs=folders.querySelectorAll('details:not(#online-folder)');
 if(!filtering&&hasFilters){opened.clear();for(const d of dirs)if(d.open)opened.add(d)}
 const rank=r=>Number(r.dataset.rank)||Infinity;
 const first=r=>tags(r).sort((a,b)=>a.localeCompare(b))[0]||'';
 for(const list of lists){
  const rows=[...list.querySelectorAll('.media-entry')];
  rows.sort((a,b)=>{
   if(sort.value==='name'){
    const x=first(a),y=first(b);
    if(x&&!y)return -1;if(!x&&y)return 1;
    const n=x.localeCompare(y);if(n)return n
   }
   return rank(a)-rank(b)||a.dataset.mediaPath.localeCompare(b.dataset.mediaPath)
  });
  if(!checksOnly)for(const r of rows)list.append(r);
  list.hidden=hasFilters&&!rows.some(r=>!r.hidden)
 }
 for(const d of dirs){
  d.hidden=hasFilters&&!d.querySelector('.media-entry:not([hidden])');
  if(hasFilters){if(!checksOnly||!d.hidden&&d.dataset.emptyMatch)d.open=!d.hidden;d.dataset.emptyMatch=d.hidden?"1":""}
  else if(filtering)d.open=opened.has(d)
 }
 filtering=hasFilters;window.updateSelection?.(filtering);
 const visible=[...folders.querySelectorAll('.media-entry:not([hidden])')];
 const custom=filtering||sort.value==='name';
 try{if(custom)localStorage.setItem(key+'.order',JSON.stringify(visible.map(row=>row.dataset.mediaPath)))}catch{}
 for(const row of visible)row.querySelector('.tile-photo').hash=custom?'filtered':'';
 document.getElementById('filtered-count').textContent=visible.length+' of '+all.length+' files · '+(picked.size?'Showing photos with everyone selected. Select again to remove.':'Select people to show photos they appear in together.');
 if(active?.hidden||(active&&!active.isConnected)||change||(!active&&checksOnly)){
  const next=visible.find(r=>r.closest('details').open)||visible[0];
  if(next)select(next);
  else{active?.classList.remove('is-current');active=null;update(-1,0);content.textContent='No matching photos.'}
 }else if(active)select(active)
}
sort.onchange=()=>filterImages(true);
window.filterImages=filterImages;
filterImages();

restore();
function render(panel,row){panel.dataset.path=row.dataset.mediaPath||"";panel.replaceChildren();let heading=document.createElement("h3");heading.textContent=row.querySelector("b")?.textContent||"Image preview";panel.append(heading);let url=row.dataset.previewUrl,kind=row.dataset.previewKind;if(kind==="image"){let image=document.createElement("img");image.className="database-preview-image";image.alt=heading.textContent;image.src=url;image.onerror=()=>{if(!panel.contains(image))return;panel.append(Object.assign(document.createElement("p"),{textContent:"Could not load this image preview."}))};panel.append(image)}else if(kind==="video"){let video=document.createElement("video");video.className="database-preview-image";video.controls=true;video.muted=true;video.preload="metadata";video.src=url;panel.append(video)}else panel.append(Object.assign(document.createElement("p"),{textContent:"Preview is not available for this file type. Use Open preview."}));let link=document.createElement("a");link.href="/database/view?path="+encodeURIComponent(row.dataset.mediaPath||"");link.href=row.querySelector('.tile-photo').href;link.target="_blank";link.rel="noopener";link.textContent="Open preview in a new tab";panel.append(link);
 if(kind==='image'){
  const names=document.createElement('p');
  names.textContent=row.querySelector('.tile-info small:last-child').textContent||'No names yet';
  panel.append(names)
 }
}
})();
</script>
"""
def locate_photo(path):
    p=editable_media(path)
    if p.suffix.lower() not in USB_TYPES-{'.mp4'}:raise HTTPException(400,'Choose a still photo.')
    rev=face_revision(p)
    if not face_lock.acquire(timeout=12):raise HTTPException(409,'A scan is running. Try again in a moment.')
    try:
        with connect() as db:
            refs={str(r['id']):r for r in db.execute('SELECT id,name,portrait FROM scan_refs')}
            sources=set(learning_sources(db))
        portraits={k:base64.b64encode(r['portrait']).decode() for k,r in refs.items()}
        examples={}
        for (key,source,version,box),feature in learn_cache.items():
            if not feature or source==path or (key,source,box,version if box else None) not in sources:continue
            try:
                if face_revision(editable_media(source))==version:examples.setdefault(key,[]).append(feature)
            except (HTTPException,OSError):continue
        src=browser_media(p).path if p.suffix.lower() in ('.heic','.heif') else p
        base=ROOT/'face-tools'
        payload='\n'.join(json.dumps(x) for x in (portraits,dict(examples=examples),dict(locate=str(src))))+'\n'
        proc=subprocess.run([*scan_command(base),'-c',GROUP_SCANNER,str(base)],input=payload,capture_output=True,text=True,timeout=75,check=True)
        faces=json.loads(proc.stdout.splitlines()[-1])['regions']
    except (OSError,ValueError,IndexError,KeyError,subprocess.SubprocessError):
        raise HTTPException(503,'Unable to detect faces in this photo. Try again.')
    finally:face_lock.release()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if face_revision(editable_media(path))!=rev:raise HTTPException(409,'Photo changed. Open it again.')
        db.execute('DELETE FROM face_boxes WHERE path=? AND revision<>?',(path,rev))
        dismissed={str(r[0]) for r in db.execute("SELECT ref FROM scan_queue WHERE path=? AND status='dismissed' AND revision=?",(path,rev))}
        choices=[r[0] for r in db.execute('SELECT name FROM birthdays WHERE kind="birthday" UNION SELECT name FROM person_tags UNION SELECT name FROM scan_refs ORDER BY name COLLATE NOCASE')]
        tags=[r[0] for r in db.execute('SELECT name FROM person_tags WHERE path=?',(path,))]
        existing={r['box']:r['name'] for r in db.execute('SELECT box,name FROM face_boxes WHERE path=?',(path,))}
        record_detection(db,path,rev,faces)
        detected={','.join(map(str,f['bounds'])) for f in faces}
        for box,name in existing.items():
            if name and box not in detected:
                faces.append(dict(bounds=list(map(int,box.split(','))),ref=None,score=0))
        used={n.casefold() for n in existing.values() if n}
        for face in faces:
            key=','.join(map(str,face['bounds']))
            db.execute('INSERT OR IGNORE INTO face_boxes(path,revision,box) VALUES(?,?,?)',(path,rev,key))
            face.update(key=key,name=existing.get(key),suggestion=None)
        for face in sorted(faces,key=lambda f:-f['score']):
            ref=face['ref']
            if not face['name'] and not face.get('ambiguous') and ref in refs and ref not in dismissed:
                candidate=refs[ref]['name']
                if candidate.casefold() not in used:
                    face['suggestion']=candidate
                    used.add(candidate.casefold())
            del face['ref'],face['score']
    return dict(faces=faces,revision=rev,choices=choices,tags=tags)

@app.get('/api/people/boxes')
def get_face_boxes(path:str,u=Depends(require_admin)):
    birthday_access(u)
    return locate_photo(path)

@app.post('/api/people/boxes')
async def label_face(req:Request,u=Depends(require_admin)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='people':raise HTTPException(403)
    data=await req.json()
    if not isinstance(data,dict) or not all(isinstance(data.get(k),str) for k in ('path','revision','key','name')):raise HTTPException(400,'Invalid face.')
    path,rev,key,name=data['path'],data['revision'],data['key'],data['name'].strip()
    if len(name)>100 or (not name and not data.get('remove')):raise HTTPException(400,'Enter a name up to 100 characters.')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if data.get('manual') is True:
            if not name or not re.fullmatch(r'[0-9]{1,5}(,[0-9]{1,5}){3}',key):raise HTTPException(400,'Draw a valid face box.')
            x,y,w,h=map(int,key.split(','))
            if min(w,h)<50 or x+w>10000 or y+h>10000:raise HTTPException(400,'Keep the box inside the photo.')
            if editable_media(path).suffix.lower() not in USB_TYPES-{'.mp4'}:raise HTTPException(400,'Choose a photo.')
            if face_revision(editable_media(path))!=rev:raise HTTPException(409,'Reopen the changed photo.')
            db.execute('INSERT OR IGNORE INTO face_boxes(path,revision,box) VALUES(?,?,?)',(path,rev,key))
        current=db.execute('SELECT name FROM face_boxes WHERE path=? AND revision=? AND box=?',(path,rev,key)).fetchone()
        if not current or current[0]!=data.get('previous') or face_revision(editable_media(path))!=rev:
            raise HTTPException(409,'Photo or name changed. Reopen Identify faces.')
        if name:
            other=db.execute("SELECT 1 FROM face_boxes WHERE path=? AND box<>? AND name=? COLLATE NOCASE",(path,key,name)).fetchone()
            if other:raise HTTPException(409,'That name is already on another face. Remove it there first.')
            known=db.execute('SELECT name FROM person_tags WHERE path=? AND name=? COLLATE NOCASE',(path,name)).fetchone()
            if known:name=known[0]
            db.execute('INSERT OR IGNORE INTO person_tags(path,name) VALUES(?,?)',(path,name))
            db.execute('DELETE FROM machine_labels WHERE path=? AND name=?',(path,name))
            db.execute("DELETE FROM scan_queue WHERE path=? AND ref IN (SELECT id FROM scan_refs WHERE name=? COLLATE NOCASE)",(path,name))
        if current[0] and current[0]!=name:
            db.execute('DELETE FROM person_tags WHERE path=? AND name=?',(path,current[0]))
        db.execute('UPDATE face_boxes SET name=? WHERE path=? AND box=?',(name or None,path,key))
        if data.get('manual') and name:
            sample=db.execute('SELECT boxes FROM photo_scans WHERE path=? AND revision=?',(path,rev)).fetchone()
            boxes=json.loads(sample[0]) if sample else []
            boxes=[b for b in boxes if not overlap(list(map(int,b.split(','))),[x,y,w,h])]
            boxes.append(key)
            db.execute('INSERT OR REPLACE INTO photo_scans VALUES(?,?,?)',(path,rev,json.dumps(boxes)))
        tags=[r[0] for r in db.execute('SELECT name FROM person_tags WHERE path=? ORDER BY name',(path,))]
    return dict(name=name or None,tags=tags)


FACE_UI=r'''<style>
#box-dialog{width:min(1100px,96vw);max-height:95dvh;box-sizing:border-box;overflow:auto;background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:18px;padding:16px}
#box-dialog::backdrop{background:#000c}
#box-dialog [hidden]{display:none!important}
#box-dialog header{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
#box-layout{display:grid;grid-template-columns:minmax(0,1fr) 250px;gap:16px;align-items:start}
#box-stage{display:grid;place-items:center;background:#080e17;border-radius:10px;min-height:120px}
#box-wrap{position:relative;width:fit-content;max-width:100%;line-height:0}
#box-image{display:block;width:auto;max-width:100%;max-height:73vh;height:auto;margin:0}
#box-over{position:absolute;inset:0;user-select:none}#box-over button{position:absolute;display:block;padding:0;margin:0;border-radius:5px;border:2px solid #ffd066;box-shadow:0 0 0 1px #1118;background:transparent;min-width:0;min-height:0}
#box-over button.saved{border-color:#5af5cd}
#box-over button[aria-pressed=true]{box-shadow:0 0 0 3px white,0 0 8px 4px #0008;z-index:3}
#box-over span{position:absolute;left:-2px;bottom:100%;background:#121b2af2;color:white;padding:3px 5px;font:600 12px/1.25 system-ui;border-radius:4px;white-space:nowrap;max-width:135px;text-overflow:ellipsis;overflow:hidden}
#box-list{display:flex;gap:5px;flex-wrap:wrap;max-height:23vh;overflow:auto;margin:10px 0}
#box-list button,#box-clear{background:var(--field);color:var(--text);border:1px solid var(--line);padding:7px 10px;overflow-wrap:anywhere}
#box-list button[aria-pressed=true]{color:var(--accent);border-color:var(--accent)}
#box-name{display:block;box-sizing:border-box;width:100%;margin:8px 0}
#box-status,#box-tags{overflow-wrap:anywhere}
@media(max-width:760px){#box-layout{grid-template-columns:1fr}#box-image{max-height:45vh}#box-over span{font-size:10px}#box-dialog{padding:10px}}
</style>
<dialog id="box-dialog" aria-labelledby="box-heading">
<header><strong id="box-heading">Identify faces</strong><button type="button" id="box-close">Done</button></header>
<div id="box-layout"><div id="box-stage"><div id="box-wrap"><img id="box-image" alt="Selected photo"><div id="box-over"></div></div></div>
<div><button type="button" id="box-draw" disabled>Draw face box</button><div role="status" id="box-status"></div><div id="box-list"></div>
<form id="box-form" hidden><label><span id="box-label"></span><input id="box-name" required maxlength="100" autocomplete="off" list="box-options" placeholder="Choose or type a name"></label>
<datalist id="box-options"></datalist><button id="box-save">Confirm</button> <button type="button" id="box-clear" hidden>Remove name</button></form>
<p id="box-tags"></p><small>Question marks indicate suggestions. Draw a box around a missed face, then confirm the name. Learning requires an active reference and a clear face.</small></div></div></dialog>
<script>
(()=>{
 const b=k=>document.getElementById('box-'+k),dialog=b('dialog');
 let path,data,index,seq=0,dirty=false,after,busy=false;
 let drawing=false,origin=null;
 function mode(active){
  drawing=active;origin=null;
  b('over').style.touchAction=active?'none':'auto';
  b('over').style.cursor=active?'crosshair':'';
  b('draw').textContent=active?'Cancel drawing':'Draw face box';
  b('over').querySelectorAll('button').forEach(x=>x.style.pointerEvents=active?'none':'');
  b('draft')?.remove();
  b('form').hidden=active||!data?.faces[index];
 }
 b('draw').onclick=()=>{
  if(busy||!data)return;
  mode(!drawing);b('status').textContent=drawing?'Drag around one face, then enter their name.':'Choose a box or draw another.';
 };
 function point(e){
  const rect=b('over').getBoundingClientRect();
  return [Math.round(10000*Math.min(1,Math.max(0,(e.clientX-rect.left)/rect.width))),Math.round(10000*Math.min(1,Math.max(0,(e.clientY-rect.top)/rect.height)))];
 }
 function rectangle(e){
  const [x,y]=point(e),[a,c]=origin;
  return [Math.min(x,a),Math.min(y,c),Math.abs(x-a),Math.abs(y-c)]
 }
 b('over').onpointerdown=e=>{
  if(!drawing||!e.isPrimary||e.button!==0)return;
  e.preventDefault();origin=point(e);b('over').setPointerCapture(e.pointerId);
  const marker=document.createElement('div');marker.id='box-draft';marker.style.cssText='position:absolute;pointer-events:none;border:2px dashed #fff;background:#3ee4cb44;z-index:5';b('over').append(marker)
 };
 b('over').onpointermove=e=>{
  if(!origin||!e.isPrimary)return;
  const [x,y,w,h]=rectangle(e).map(v=>v/100+'%');
  Object.assign(b('draft').style,{left:x,top:y,width:w,height:h})
 };
 b('over').onpointercancel=()=>mode(false);
 b('over').onpointerup=e=>{
  if(!origin||!e.isPrimary)return;
  const bounds=rectangle(e);mode(false);
  if(Math.min(...bounds.slice(2))<50){b('status').textContent='Box too small. Draw around the whole face.';return}
  const key=bounds.join(',');
  const duplicate=data.faces.findIndex(f=>f.key===key);
  if(duplicate>=0){draw(duplicate);return}
  data.faces=data.faces.filter(f=>!f.draft);
  data.faces.push({key,bounds,name:null,draft:true,manual:true});draw(data.faces.length-1);
  b('status').textContent='Choose or type a name and press Confirm.';b('name').focus()
 };

 function draw(i){
  index=i;
  const face=data.faces[i];
  b('over').replaceChildren();b('list').replaceChildren();b('form').hidden=!face;
  b('tags').textContent=data.tags.length?'In this photo · '+data.tags.join(', '):'';
  if(!face)return;
  data.faces.forEach((f,j)=>{
   const [x,y,w,h]=f.bounds.map(v=>v/100);
   const label=(j+1)+' · '+(f.name||(f.suggestion?f.suggestion+'?':'Unknown'));
   for(const where of ['over','list']){
    const button=document.createElement('button');button.type='button';button.setAttribute('aria-pressed',String(i===j));
    button.onclick=()=>{if(!busy)draw(j)};
    if(where==='over'){
     Object.assign(button.style,{left:x+'%',top:y+'%',width:w+'%',height:h+'%'});
     const span=document.createElement('span');span.textContent=label;
     if(y<12){span.style.bottom='auto';span.style.top='100%'}
     if(x>60){span.style.left='auto';span.style.right='-2px'}
     button.classList.toggle('saved',!!f.name);button.append(span)
    }else button.textContent=label;
    b(where).append(button)
   }
  });
  b('label').textContent='Name for face '+(i+1);b('name').value=face.name||face.suggestion||'';
  b('save').textContent=face.name?'Save name':'Confirm';b('clear').hidden=!face.name
 }
 window.identifyFaces=async(p,callback)=>{
  if(dialog.open)return;
  window.holdForReview?.();path=p;after=callback;dirty=false;const token=++seq;
  for(const k of ['list','over','tags'])b(k).replaceChildren();
  data=null;mode(false);b('draw').disabled=true;b('form').hidden=true;b('status').textContent='Finding faces on the Pi…';
  b('image').src='/api/database/preview?path='+encodeURIComponent(path);dialog.showModal();
  try{
   const r=await fetch('/api/people/boxes?path='+encodeURIComponent(path),{cache:'no-store'}),res=await r.json();
   if(token!==seq)return;
   if(!r.ok)throw Error(res.detail);
   data=res;b('draw').disabled=false;b('options').replaceChildren(...data.choices.map(n=>new Option(n,n)));
   b('status').textContent=data.faces.length?data.faces.length+' detected · Select a box':'No clear faces detected. Draw a box to add a person.';
   draw(0)
  }catch(e){if(token===seq)b('status').textContent=e.message}
 };
 async function save(remove){
  if(busy)return;
  const f=data.faces[index];busy=true;b('close').disabled=b('save').disabled=b('clear').disabled=true;
  try{
   const r=await fetch('/api/people/boxes',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'people'},body:JSON.stringify({path,key:f.key,manual:!!f.draft,revision:data.revision,previous:f.name,name:remove?'':b('name').value,remove})}),res=await r.json();
   if(!r.ok)throw Error(res.detail);
   dirty=true;f.draft=false;f.name=res.name;f.suggestion=null;data.tags=res.tags;
   for(const other of data.faces)if(other.suggestion===res.name)other.suggestion=null;
   b('status').textContent=remove?'Name removed.':'Saved · '+f.name;
   if(remove&&f.manual){
    data.faces.splice(index,1);draw(0)
   }else{
    const next=data.faces.findIndex(x=>!x.name);draw(!remove&&next>=0?next:index)
   }
  }catch(e){b('status').textContent=e.message}
  finally{busy=false;b('close').disabled=b('save').disabled=b('clear').disabled=false}
 }
 b('form').onsubmit=e=>{e.preventDefault();save(false)};b('clear').onclick=()=>save(true);
 b('close').onclick=()=>dialog.close();dialog.oncancel=e=>{if(busy)e.preventDefault()};
 dialog.onkeydown=e=>e.stopPropagation();
 dialog.onclose=()=>{seq++;mode(false);if(dirty){window.publishPhotoEdit?.({path,tags:data.tags});after?.(data.tags)}}
})();
</script>
'''
PHOTO_NAMES=r"""
<style>
.people-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(210px,24%);align-items:start;gap:16px}
#preview-stage.has-video{max-height:65vh;max-height:65dvh}
#photo-names{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:15px;overflow-wrap:anywhere;max-height:66vh;overflow:auto}
#photo-names h3{margin:0 0 10px}#photo-names button{font-size:13px;padding:7px;margin:4px 4px 0 0}
@media(max-width:850px){.people-layout{grid-template-columns:1fr}}
</style>
<script>
(()=>{
let seq=0;
window.photoNames=async path=>{
 const ticket=++seq,box=document.getElementById('photo-names');
 box.hidden=!path;box.replaceChildren();if(!path)return;
 const add=(tag,text,parent=box)=>{
  const el=document.createElement(tag);el.textContent=text;parent.append(el);return el
 };
 add('h3','Who’s in this photo?');
 const note=add('small','Checking names…');
 try{
  const res=await fetch('/api/playback/people?path='+encodeURIComponent(path),{cache:'no-store'});
  if(ticket!==seq)return;
  if(!res.ok)throw Error('Unable to load names.');
  const data=await res.json();if(ticket!==seq)return;
  note.textContent=data.names.length?'Confirmed':'No confirmed names yet.';
  for(const name of data.names)add('p',name);
  if(data.canIdentify){
   const identify=add('button','Identify faces');identify.type='button';
   identify.onclick=()=>window.identifyFaces(path,()=>{if(ticket===seq)window.photoNames(path)})
  }
  if(data.pending.length){
   window.holdForReview?.();
   add('h4','Possible matches');
   add('small','Web preview paused for review. You can skip any match.');
  }
  for(const hit of data.pending){
   const row=add('p','');add('strong',hit.name,row);add('br','',row);
   for(const [action,label] of [['accept','Confirm'],['dismiss','Not them']]){
    const button=add('button',label,row);button.type='button';
    button.onclick=async()=>{
     if(ticket!==seq)return;
     box.querySelectorAll('button').forEach(b=>b.disabled=true);
     try{
      const r=await fetch('/api/people/automation',{method:'POST',headers:{'X-PhotoView':'people','Content-Type':'application/json'},body:JSON.stringify({action,id:hit.id,path})});
      if(!r.ok)throw Error((await r.json()).detail||'Unable to save.');
      if(ticket===seq)window.photoNames(path)
     }catch(e){if(ticket===seq){note.textContent=e.message;box.querySelectorAll('button').forEach(b=>b.disabled=false)}}
    }
   }
  }
 }catch(e){if(ticket===seq)note.textContent=e.message}
};
})();
</script>
"""
PHOTO_ASIDE='<aside hidden id="photo-names" aria-live="polite"></aside>'
@app.get('/api/playback/people')
def preview_names(path:str,u=Depends(current_user)):
    birthday_access(u)
    with connect() as db:
        names=[r[0] for r in db.execute("SELECT name FROM person_tags WHERE path=? ORDER BY name COLLATE NOCASE",(path,))]
        pending=[]
        if u['role']=='Admin':
            pending=[dict(r) for r in db.execute("""SELECT q.id,r.name FROM scan_queue q JOIN scan_refs r ON q.ref=r.id
                WHERE q.path=? AND q.status='review' AND NOT EXISTS
                (SELECT 1 FROM person_tags t WHERE t.path=q.path AND t.name=r.name COLLATE NOCASE) ORDER BY r.name""",(path,))]
    return dict(names=names,pending=pending,canIdentify=u['role']=='Admin')

TRANSITIONS=(('none','Cut'),('fade','Fade'),('overlap','Crossfade / overlap'),('left','Slide left'),('right','Slide right'),('up','Slide up'),('zoom','Gentle zoom'),('wipe','Wipe across'),('random','Random'))
PHOTO_EFFECTS="""<script>
(()=>{
 let last='';
 window.changePhoto=(a,b,style)=>{
  if(style==='random'){
   const choices=['fade','overlap','left','right','up','zoom','wipe'].filter(x=>x!==last);
   style=choices[Math.floor(Math.random()*choices.length)]
  }
  last=style;
  for(const el of [a,b]){
   el.getAnimations().forEach(animation=>animation.cancel());
   el.style.transition='none'
  }
  a.style.backgroundColor='#080b12';b.style.backgroundColor='#080b12';a.style.opacity='1';b.style.opacity='0';a.style.zIndex='2';b.style.zIndex='1';
  if(style==='none'||!b.naturalWidth)return style;
  const timing={duration:850,easing:'ease-in-out'};
  const delta={left:'translateX(100%)',right:'translateX(-100%)',up:'translateY(100%)'}[style];
  const start=delta?{transform:delta}:style==='zoom'?{transform:'scale(1.12)',opacity:0}:style==='wipe'?{clipPath:'inset(0 100% 0 0)'}:{opacity:0};
  a.animate([start,{transform:'none',clipPath:'inset(0)',opacity:1}],timing);
  b.animate([{opacity:1},{opacity:style==='fade'||style==='zoom'?0:1}],timing);
  return style
 }
})();
</script>"""
duplicate_lock=threading.Lock()
duplicate_cache={}

@app.get('/api/database/duplicates')
def duplicate_images(u=Depends(current_user)):
    import hashlib
    birthday_access(u)
    with duplicate_lock:
        sizes={};groups={};fresh={};errors=0
        for photo in face_photos():
            try:sizes.setdefault(photo.stat().st_size,[]).append(photo)
            except OSError:errors+=1
        for paths in sizes.values():
            if len(paths)<2:continue
            for photo in paths:
                try:
                    stat=photo.stat()
                    key=(stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)
                    digest=duplicate_cache.get(key)
                    if not digest:
                        with photo.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
                        if photo.stat().st_ctime_ns!=stat.st_ctime_ns:
                            errors+=1
                            continue
                    fresh[key]=digest
                    groups.setdefault(digest,[]).append(photo.relative_to(MEDIA).as_posix())
                except OSError:errors+=1
        duplicate_cache.clear()
        duplicate_cache.update(fresh)
        return dict(groups=[g for g in groups.values() if len(g)>1],errors=errors)

DUPLICATES="""
<style>
.media-grid .media-entry.is-copy{border:3px solid #e5a139}
.copy-label{background:#ffe5a9;color:#593809;padding:6px 10px;font-weight:700;font-size:13px}
#copy-report button{display:block;text-align:left;margin:4px 0;overflow-wrap:anywhere;max-width:100%}
</style>
<details id="copy-report"><summary>Checking for duplicate photos…</summary><div></div></details>
<script>
(()=>{
const report=document.querySelector('#copy-report'),summary=report.querySelector('summary'),list=report.querySelector('div');
let request=0;
window.checkCopies=async()=>{
 const seq=++request;
 try{
  const r=await fetch('/api/database/duplicates',{cache:'no-store'});
  if(!r.ok)throw Error();
  const data=await r.json();if(seq!==request)return;
  list.replaceChildren();
  const rows=new Map([...document.querySelectorAll('.media-entry')].map(el=>[el.dataset.mediaPath,el]));
  rows.forEach(row=>{row.classList.remove('is-copy');row.querySelector('.copy-label')?.remove()});
  summary.textContent='Duplicate photo groups · '+data.groups.length+(data.errors?' · '+data.errors+' could not be checked':'');
  data.groups.forEach((group,i)=>{
   const label='Set '+(i+1)+' · '+group.length+' identical copies';
   const heading=document.createElement('h4');heading.textContent=label;list.append(heading);
   for(const path of group){
    const row=rows.get(path);if(!row)continue;
    row.classList.add('is-copy');
    const badge=document.createElement('span');badge.className='copy-label';badge.textContent='Duplicate · Set '+(i+1);row.prepend(badge);
    const btn=document.createElement('button');btn.type='button';btn.textContent=path;
    btn.onclick=()=>{
     for(let parent=row.parentElement;parent;parent=parent.parentElement)if(parent.tagName==='DETAILS')parent.open=true;
     row.dispatchEvent(new Event('mouseenter'));row.scrollIntoView({block:'center'})
    };
    list.append(btn)
   }
  })
 }catch{summary.textContent='Duplicate check unavailable. Reload Images to retry.'}
};
window.checkCopies()
})();
</script>"""
def image_navigation(u):
    return IMAGE_NAV.replace('<script>','<script data-account="'+escape(u['username'],quote=True)+'">',1)

DETAIL_FORM='<dialog id="file-editor" style="width:min(540px,94vw);max-height:92vh;background:var(--surface);border:1px solid var(--line);border-radius:18px;color:var(--text)">\n<form id="details-form" method="post"><h2 id="details-title">Edit details</h2>\n<img id="details-picture" style="width:100%;height:22vh;object-fit:contain;background:#10141d;border-radius:12px" alt="">\n<div id="details-faces" hidden><button type="button" id="details-identify">Identify faces</button> <small>Face confirmations save immediately.</small></div>\n<div id="details-file"><p><label for="details-stem">File name</label></p><div style="display:flex;align-items:center"><input id="details-stem" required style="flex:1;min-width:0"><code id="details-ext"></code></div></div>\n<p><label for="details-name">Who’s in this photo?</label></p>\n<div id="details-tags" style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:10px"></div>\n <div id="details-choices" style="display:flex;gap:5px;flex-wrap:wrap;max-height:15vh;overflow:auto;margin-bottom:10px"></div>\n<input id="details-name" list="known-people" placeholder="Type or select a name" maxlength="100" autocomplete="off"><datalist id="known-people"></datalist>\n<button type="button" id="details-add">Add name</button>\n<p><small>Use the same names as Events for birthday slideshows. Select a name above to remove it from this photo.</small></p>\n<p id="details-error" role="alert" class="status-error"></p>\n<button type="button" id="details-cancel">Cancel</button> <button id="details-save">Save changes</button></form></dialog>\n<script>\n(()=>{\n const dialog=document.getElementById(\'file-editor\'),d=id=>document.getElementById(\'details-\'+id);\n let current,source,names=[],callback,peopleOnly=false;\n function paint(){\n  d(\'tags\').replaceChildren();\n  d(\'choices\').replaceChildren();\n  const used=new Set(names.map(n=>n.toLowerCase()));\n  for(const n of current.names){\n   if(used.has(n.toLowerCase()))continue;\n   used.add(n.toLowerCase());\n   const btn=document.createElement(\'button\');btn.type=\'button\';btn.textContent=\'+ \'+n;\n   btn.style.cssText=\'padding:5px 9px;font-size:14px\';btn.onclick=()=>{names.push(n);paint()};\n   d(\'choices\').append(btn)\n  }\n  for(const name of names){\n   const btn=document.createElement(\'button\');btn.type=\'button\';btn.textContent=name+\' ×\';btn.title=\'Remove name\';\n   btn.onclick=()=>{names=names.filter(x=>x!==name);paint()};d(\'tags\').append(btn);\n  }\n }\n function append(){const n=d(\'name\').value.trim();if(n&&!names.some(x=>x.toLowerCase()===n.toLowerCase()))names.push(n);d(\'name\').value=\'\';paint()}\n d(\'add\').onclick=append;\n d(\'name\').onkeydown=e=>{if(e.key===\'Enter\'){e.preventDefault();append()}};\n d(\'cancel\').onclick=()=>dialog.close();\n window.editPhoto=async(path,done,only=false)=>{\n  peopleOnly=only;\n  d(\'faces\').hidden=true;\n  d(\'title\').textContent=only?\'Add people\':\'Edit details\';\n  d(\'file\').hidden=only;d(\'stem\').disabled=only;\n  d(\'choices\').replaceChildren();d(\'name\').disabled=d(\'add\').disabled=true;\n  source=path;callback=done;d(\'error\').textContent=\'\';d(\'save\').disabled=true;\n  d(\'form\').reset();d(\'tags\').replaceChildren();dialog.showModal();\n  d(\'picture\').src=\'/api/database/thumbnail?path=\'+encodeURIComponent(path);\n  try{\n   const r=await fetch(\'/api/database/details?path=\'+encodeURIComponent(path));const x=await r.json();\n   if(source!==path)return;\n   if(!r.ok)throw Error(x.detail);\n   d(\'faces\').hidden=only||!document.getElementById(\'full-photo\')||x.extension.toLowerCase()===\'.mp4\';\n   current=x;names=[...x.tags];d(\'stem\').value=x.stem;d(\'ext\').textContent=x.extension;paint();\n   document.getElementById(\'known-people\').replaceChildren(...x.names.map(n=>new Option(n,n)));\n   d(\'save\').disabled=d(\'name\').disabled=d(\'add\').disabled=false;\n  }catch(e){d(\'error\').textContent=e.message}\n };\n d(\'identify\').onclick=()=>{\n  if(d(\'save\').disabled)return;\n  const path=source,initial=current;\n  window.identifyFaces(path,tags=>{\n   if(current!==initial||source!==path)return;\n   const before=current.tags;\n   const removed=before.filter(n=>!names.includes(n));\n   const added=names.filter(n=>!before.includes(n));\n   names=tags.filter(n=>!removed.includes(n));\n   for(const n of added)if(!names.some(t=>t.toLowerCase()===n.toLowerCase()))names.push(n);\n   current.tags=tags;\n   current.names=Array.from(new Set([...current.names,...tags]));\n   paint();\n   const row=Array.from(document.querySelectorAll(\'.media-entry\')).find(r=>r.dataset.mediaPath===path);\n   if(row){\n    row.querySelector(\'.tile-info small:last-child\').textContent=tags.join(\', \');\n    row.dispatchEvent(new Event(\'mouseenter\'))\n   }\n  })\n };\n d(\'form\').onsubmit=async e=>{\n  e.preventDefault();append();d(\'save\').disabled=true;\n  try{\n   const r=await fetch(\'/api/database/details\',{method:\'POST\',headers:{\'X-PhotoView\':\'details\',\'Content-Type\':\'application/json\'},body:JSON.stringify({path:source,peopleOnly,stem:d(\'stem\').value,tags:names,previous:current.tags,revision:current.revision})});\n   const x=await r.json();if(!r.ok)throw Error(x.detail);\n   dialog.close();await callback(x);\n  }catch(err){d(\'error\').textContent=err.message}finally{d(\'save\').disabled=false}\n };\n document.addEventListener(\'click\',e=>{\n  const row=e.target.closest(\'.edit-details\')?.closest(\'.media-entry\');if(!row)return;\n  window.editPhoto(row.dataset.mediaPath,async x=>{\n   const key=encodeURIComponent(x.path);\n   row.dataset.mediaPath=x.path;window.checkCopies?.();row.dataset.previewUrl=\'/api/database/preview?path=\'+key;\n   row.querySelectorAll(\'a\').forEach(a=>a.href=\'/database/view?path=\'+key);\n   const title=row.querySelector(\'b\');title.textContent=title.title=x.name;\n   row.querySelector(\'.tile-info small:last-child\').textContent=x.tags.join(\', \');\n   const img=row.querySelector(\'img\');img.alt=x.name;img.src=\'/api/database/thumbnail?path=\'+key;\n   row.querySelector(\'.playlist-item\').value=x.path;\n   row.dispatchEvent(new Event(\'mouseenter\'));await refreshRanks();\n  });\n });\n})();\n</script>'
def people_page():
    def opt(value,label):return f'<option value="{escape(value,quote=True)}">{escape(label)}</option>'
    files=''.join(opt(p.relative_to(MEDIA).as_posix(),p.relative_to(MEDIA).as_posix()) for p in face_photos())
    with connect() as db:events=''.join(opt(str(r['id']),r['name']) for r in db.execute('SELECT id,name FROM birthdays WHERE kind="birthday" AND photo IS NOT NULL ORDER BY name'))
    return PEOPLE_HTML.replace('EVENT_OPTIONS',events).replace('LIBRARY_OPTIONS',files)

ACCOUNT_PERMISSIONS_HTML='''<details class="settings-card"><summary>Account roles and permissions</summary><p>Choose Photo manager for a regular user who manages the photo library and playback. Existing accounts keep their current role until an administrator changes it.</p><div style="overflow:auto"><table><tr><th>Permission</th><th>View only</th><th>Photo manager</th><th>Admin</th></tr><tr><td>Minimum chosen password</td><td>6 characters</td><td>6 characters</td><td>12 characters</td></tr><tr><td>View photos, videos and events</td><td>Yes</td><td>Yes</td><td>Yes</td></tr><tr><td>Submit uploads for approval</td><td>Yes</td><td>Yes</td><td>Yes</td></tr><tr><td>Approve or block submitted photos</td><td>No</td><td>Yes</td><td>Yes</td></tr><tr><td>Create folders; rename, move or delete library files</td><td>No</td><td>Yes</td><td>Yes</td></tr><tr><td>Choose slideshow items, order, timing and music</td><td>No</td><td>Yes</td><td>Yes</td></tr><tr><td>Edit people/events, face scanning and USB imports</td><td>No</td><td>No</td><td>Yes</td></tr><tr><td>Accounts, network, integrations, system logs, updates and display hardware</td><td>No</td><td>No</td><td>Yes</td></tr><tr><td>Change own password in My account</td><td>Yes</td><td>Yes</td><td>Yes</td></tr></table></div><p>Photo managers can delete media and approve other people's submissions. They cannot create users, reset other passwords, change roles or edit system settings. Promoting a regular account to Admin requires a new password of at least 12 characters at the next sign-in.</p></details>'''


def pending_queue(user,revision=''):
    with connect() as db:
        rows=db.execute("SELECT id,sender,filename,received_at FROM submissions WHERE state='pending' ORDER BY id DESC").fetchall()
    count=len(rows)
    stamp=f"{count}-{rows[0]['id'] if rows else 0}"
    result=dict(count=count,revision=stamp)
    if revision==stamp:return result
    def pending_item(x):
        suffix=Path(x['filename']).suffix.lower(); url=f"/api/submissions/{x['id']}/preview"
        if suffix=='.mp4': preview=f'<video controls preload="metadata" style="max-width:min(100%,520px);max-height:360px;background:#080a0e" aria-label="Preview of {escape(x["filename"],quote=True)}"><source src="{url}" type="video/mp4">Your browser cannot play this video.</video>'
        elif suffix in ('.jpg','.jpeg','.png','.bmp','.heic','.heif'): preview=f'<img src="{url}" alt="Preview of {escape(x["filename"],quote=True)}" loading="lazy" style="display:block;max-width:min(100%,520px);max-height:360px;object-fit:contain;background:#080a0e;border-radius:8px">'
        else: preview='<p>Preview unavailable for this file type.</p>'
        return f'<div class="pending-item">{preview}<p><b>{escape(x["sender"])}</b> · {escape(x["filename"])} · {escape(format_timestamp(x["received_at"]))}</p><button data-review-id="{x["id"]}" data-review-state="approved">Approve</button> <button data-review-id="{x["id"]}" data-review-state="blocked">Block</button></div>'
    head='<p>No pending uploads.</p>' if not count else ''
    if count and user['role']=='Admin':
        head=f'<p><button id="approve-all">Approve ALL ({count})</button></p>'
    result['html']=head+''.join(pending_item(row) for row in rows)
    return result

@app.get('/api/submissions/pending-count')
def sidebar_pending_count(u=Depends(require_media_manager)):
    return dict(count=pending_count(),space=pi_space())

@app.get('/api/submissions/pending')
def pending_submissions(revision:str='',u=Depends(require_media_manager)):
    return pending_queue(u,revision)


@app.get('/{section}',response_class=HTMLResponse)
def section(section:str,u=Depends(current_user)):
    if section not in SECTIONS: raise HTTPException(404,'Page not found')
    title,desc=SECTIONS[section]; body=f'<h2>{escape(title)}</h2><p>{escape(desc)}</p>'
    if not u['must_change'] and section not in allowed_sections(u):raise HTTPException(403,'This page is restricted to administrators.')
    if u['must_change'] or section=='profile':
        title='Change password' if u['must_change'] else 'My account'
        username=escape(u['username'],quote=True)
        body=f'''<h2>Set a password for {username}</h2>
<p>Choose a password with at least {minimum_password_length(u)} characters. Temporary passwords must be replaced. After saving, sign in again with the password you saved.</p>
<form id="change-password" method="post">
<input type="text" name="username" autocomplete="username" value="{username}" readonly hidden>
<label>New password<br><input id="pw" type="password" autocomplete="new-password" required minlength="{minimum_password_length(u)}" style="width:320px"></label>
<label style="display:flex;align-items:center;gap:9px;cursor:pointer;margin:12px 0"><input type="checkbox" id="show-change-password" aria-controls="pw" autocomplete="off" style="width:18px;height:18px;margin:0;padding:0;cursor:pointer">Show password</label>
<button type="submit">Save password</button><p role="alert" class="status-error"></p></form>''' + '''<script>
const changePasswordField=document.getElementById('pw'),showChangePassword=document.getElementById('show-change-password');
function hideChangedPassword(){showChangePassword.checked=false;changePasswordField.type='password'}
showChangePassword.onchange=()=>{changePasswordField.type=showChangePassword.checked?'text':'password'};
window.addEventListener('pageshow',hideChangedPassword);
document.getElementById('change-password').onsubmit=async function(e){
 e.preventDefault();
 const btn=this.querySelector('button'),error=this.querySelector('[role=alert]');
 hideChangedPassword();
 btn.disabled=true;error.textContent='';
 try{
  const r=await fetch('/api/password',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({new_password:this.querySelector('#pw').value})});
  if(r.ok||r.status===401){location.replace('/account/login');return}
  error.textContent=(await r.json()).detail||'Could not save the password.';
 }catch{error.textContent='Connection lost. Check your connection and try again.'}
 finally{btn.disabled=false}
};
</script>'''
    elif section=='maintenance':
        if u['role']!='Admin':raise HTTPException(403)
        body=video_limit_panel()+maintenance.panel(VERSION,APPLICATION_RESTART_HTML)
    elif section=='people':
        if u['role']!='Admin':raise HTTPException(403,'Admin access required')
        body=people_page()
    elif section=='events':
        body=events_panel(u)
    elif section=='accounts' and u['role']=='Admin':
        with connect() as db: users=db.execute('SELECT id,username,email,role,alerts,active FROM users ORDER BY id').fetchall()
        rows=''.join(f'<tr><td data-label="Username">{escape(x["username"])}</td><td data-label="Role"><select aria-label="Role for {escape(x["username"],quote=True)}" id="role-{x["id"]}"><option {"selected" if x["role"]=="View only" else ""}>View only</option><option {"selected" if x["role"]=="Photo manager" else ""}>Photo manager</option><option {"selected" if x["role"]=="Admin" else ""}>Admin</option></select></td><td data-label="Alerts"><input aria-label="Email alerts for {escape(x["username"],quote=True)}" id="alert-{x["id"]}" type="checkbox" {"checked" if x["alerts"] else ""}></td><td data-label="Status">{"Active" if x["active"] else "Disabled"}</td><td data-label="Email address"><input aria-label="Email address for {escape(x["username"],quote=True)}" title="{escape(x["email"],quote=True)}" id="email-{x["id"]}" value="{escape(x["email"],quote=True)}"></td><td><button type="button" data-account-save="{x["id"]}" data-account-name="{escape(x["username"],quote=True)}">Save</button> <button type="button" data-account-reset data-account-name="{escape(x["username"],quote=True)}">Reset password</button></td></tr>' for x in users)
        body='<h2>Accounts</h2><style>.settings-card table.accounts,.accounts tbody{display:block;width:100%;overflow:visible}.accounts tr:first-child{display:none}.accounts tr:not(:first-child){display:grid;grid-template-columns:minmax(140px,1.5fr) minmax(130px,.85fr) 44px 82px minmax(220px,5fr);gap:10px 18px;align-items:center;border-bottom:1px solid var(--line);padding:16px 0}.accounts td{border:0;padding:0;min-width:0;overflow-wrap:anywhere}.accounts td[data-label]::before{display:block;content:attr(data-label);font-size:12px;color:var(--sub);margin-bottom:5px;white-space:nowrap}.accounts td:first-child{font-weight:600}.accounts td[data-label="Email address"] input{width:100%;font-size:15px}.accounts td:last-child{grid-column:1/-1;display:flex;gap:8px;flex-wrap:wrap}.accounts td:last-child button+button{background:var(--field);color:var(--text);border:1px solid var(--line)}#newemail{display:block;width:min(100%,640px);margin:12px 0}@media(max-width:1140px){.accounts tr:not(:first-child){grid-template-columns:minmax(100px,1.5fr) minmax(120px,1fr) 40px minmax(70px,1fr)}.accounts td[data-label="Email address"]{grid-column:1/-1}}@media(max-width:540px){.accounts tr:not(:first-child){grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px}.accounts select{width:100%;padding:7px}}</style><table class="accounts"><tr><th>Username</th><th>Role</th><th>Alerts</th><th>Status</th><th>Email address</th><th>Actions</th></tr>'+rows+'</table><h3>Create account</h3><p id="newuser-password-help">New Photo manager and View only accounts use temporary password <code>photos</code> and prompt for a password change at first sign-in. Administrator and reset passwords are generated.</p><input id="newname" placeholder="Username"><input id="newemail" placeholder="Email address"><select id="newrole"><option>Photo manager</option><option>View only</option><option>Admin</option></select><label><input id="newalerts" type="checkbox"> Email alerts</label> <button id="createuser">Create user</button><h3>Change my password</h3><input id="newpw" type="password" autocomplete="new-password" aria-label="New password" minlength="12" placeholder="12+ characters"><label style="display:flex;align-items:center;gap:9px;cursor:pointer;margin:12px 0"><input type="checkbox" id="show-newpw" aria-controls="newpw" autocomplete="off" style="width:18px;height:18px;margin:0;padding:0;cursor:pointer;accent-color:var(--accent)">Show password</label><button id="changepw">Change password</button><div id="result"></div><script>const result=document.querySelector("#result");async function call(url,method,data){let r=await fetch(url,{method,headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});let x=await r.json();if(!r.ok)throw Error(x.detail||"Request failed");return x}function saveUser(id,name){call("/api/users/"+encodeURIComponent(name),"PATCH",{email:document.querySelector("#email-"+id).value,role:document.querySelector("#role-"+id).value,alerts:document.querySelector("#alert-"+id).checked}).then(()=>location.reload()).catch(e=>alert(e.message))}function resetUser(name){if(!confirm("Reset password for "+name+"?"))return;call("/api/users/"+encodeURIComponent(name)+"/reset-password","POST",{}).then(x=>alert("Temporary password for "+name+": "+x.temporary_password)).catch(e=>alert(e.message))}document.querySelector(".accounts").addEventListener("click",e=>{const save=e.target.closest("[data-account-save]"),reset=e.target.closest("[data-account-reset]");if(save)saveUser(Number(save.dataset.accountSave),save.dataset.accountName);if(reset)resetUser(reset.dataset.accountName)});document.querySelector("#createuser").onclick=()=>call("/api/users","POST",{username:document.querySelector("#newname").value,email:document.querySelector("#newemail").value,role:document.querySelector("#newrole").value,alerts:document.querySelector("#newalerts").checked}).then(x=>alert("Temporary password for "+x.username+": "+x.temporary_password)).then(()=>location.reload()).catch(e=>alert(e.message));(()=>{  const field=document.getElementById("newpw"),toggle=document.getElementById("show-newpw"),save=document.getElementById("changepw");  function hide(){toggle.checked=false;field.type="password"}  toggle.onchange=()=>{field.type=toggle.checked?"text":"password"};  window.addEventListener("pageshow",hide);  save.onclick=async()=>{   hide();save.disabled=toggle.disabled=field.disabled=true;   try{await call("/api/password","POST",{new_password:field.value});field.value="";alert("Password changed")}   catch(e){alert(e.message)}   finally{save.disabled=toggle.disabled=field.disabled=false}  }; })();</script>'
        body+=ACCOUNT_PERMISSIONS_HTML
    elif section=='email' and u['role']=='Admin':
        with connect() as db: cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key LIKE 'imap_%'").fetchall()}
        mail_state,mail_message=mailbox_status()
        auto_enabled=cfg.get('imap_auto','0')=='1'; interval=cfg.get('imap_interval','5')
        body='<h2>Email inbox</h2><p>Use a dedicated mailbox. For Gmail, create an app password and enter it here; do not use your main Google password.</p><label>IMAP server <input id="host" value="'+escape(cfg.get('imap_host','imap.gmail.com'),quote=True)+'"></label> <label>Port <input id="port" type="number" value="'+escape(cfg.get('imap_port','993'),quote=True)+'"></label><p><label>Mailbox email <input id="mailuser" type="email" style="width:min(440px,90vw)" value="'+escape(cfg.get('imap_user',''),quote=True)+'"></label></p><label>App password <input id="mailpass" type="password" placeholder="Enter or replace saved password"></label> <button id="saveimap">Save inbox settings</button> <button id="checkmail">Check inbox now</button><p id="mailresult"></p>'
        body=body.replace('<h2>Email inbox</h2>','<h2>Email inbox</h2><p id="mail-status" class="status-'+mail_state+'"><b>'+('✓ Connected' if mail_state=='ok' else '✕ Check failed' if mail_state=='error' else '○ Not checked')+'</b> · '+escape(mail_message)+'</p>')
        body+='<h3>Automatic inbox checks</h3><p>The first check looks at the newest 20 messages, read or unread. Later checks include new messages even if already read, leaving older mail untouched.</p><label><input id="mail-auto" type="checkbox" '+('checked' if auto_enabled else '')+'> Automatically check this inbox</label><p><label><input type="checkbox" id="mail-approve" '+('checked' if cfg.get('imap_auto_approve')=='1' else '')+'> Automatically approve email attachments</label><br><small>Supported media from any sender goes straight to Images. Your slideshow selection still applies.</small></p> <label>Every <input id="mail-interval" type="number" min="1" max="1440" step="1" style="width:90px" value="'+escape(interval,quote=True)+'"> minutes</label> <button id="save-mail-auto">Save automatic checks</button><p id="mail-auto-result">'+('Enabled · every '+escape(interval)+' minutes' if auto_enabled else 'Disabled')+'</p>'
        with connect() as db: mail_events=db.execute("SELECT at,action,detail FROM audit WHERE action LIKE 'mailbox_%' OR action='imap_settings_saved' ORDER BY id DESC LIMIT 10").fetchall()
        body+='<h3>Mailbox activity and errors</h3><label>Show <select id="mail-log-count"><option value="10" selected>Last 10 lines</option><option value="all">All lines</option></select></label><div id="mailboxlog">'+(''.join(f'<p><small>{escape(format_timestamp(x["at"]))}</small> · <b>{escape(x["action"])}</b> · {escape(x["detail"])}</p>' for x in mail_events) or '<p>No mailbox checks recorded yet.</p>')+'</div><script>async function apiJson(r){let t=await r.text(),x;try{x=JSON.parse(t)}catch(e){throw Error("PhotoView returned a non-JSON response (HTTP "+r.status+"). The service may be busy or unavailable.")}if(!r.ok)throw Error(x.detail||"Request failed");return x}async function req(url,data){return apiJson(await fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)}))}async function loadMailLog(){try{let all=document.querySelector("#mail-log-count").value==="all",r=await fetch("/api/email/logs?all="+all),x=await apiJson(r),box=document.querySelector("#mailboxlog");box.replaceChildren();if(!x.length){box.textContent="No mailbox checks recorded yet.";return}for(let a of x){let p=document.createElement("p"),small=document.createElement("small"),b=document.createElement("b");small.textContent=a.at;b.textContent=a.action;p.append(small,document.createTextNode(" · "),b,document.createTextNode(" · "+a.detail));box.append(p)}}catch(e){document.querySelector("#mailboxlog").textContent=e.message}}document.querySelector("#mail-log-count").onchange=loadMailLog;document.querySelector("#saveimap").onclick=()=>req("/api/email/settings",{host:host.value,port:port.value,username:mailuser.value,password:mailpass.value}).then(()=>mailresult.textContent="Inbox settings saved on this Pi").catch(e=>mailresult.textContent=e.message);document.querySelector("#save-mail-auto").onclick=()=>req("/api/email/automation",{enabled:document.querySelector("#mail-auto").checked,auto_approve:document.querySelector("#mail-approve").checked,interval_minutes:document.querySelector("#mail-interval").value}).then(x=>{document.querySelector("#mail-auto-result").textContent=x.enabled?"Enabled · every "+x.interval_minutes+" minutes":"Disabled";loadMailLog()}).catch(e=>document.querySelector("#mail-auto-result").textContent=e.message);document.querySelector("#checkmail").onclick=()=>{mailresult.textContent="Checking inbox…";req("/api/email/check",{}).then(x=>{mailresult.textContent=`Checked inbox. Imported ${x.added} attachment(s).`;location.reload()}).catch(e=>{mailresult.textContent=e.message;let st=document.querySelector("#mail-status");st.className="status-error";st.textContent="✕ "+e.message;loadMailLog()})};</script>'
    elif section=='network' and u['role']=='Admin':
        try:
            info=json.loads(subprocess.run(['/usr/sbin/ip','-j','addr'],capture_output=True,text=True,timeout=3).stdout)
        except Exception: info=[]
        current={x.get('ifname'):','.join(a.get('local','') for a in x.get('addr_info',[]) if a.get('family')=='inet') or 'No IPv4 address' for x in info}
        with connect() as db: cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key LIKE 'net_%'").fetchall()}
        body=WIFI_PANEL_HTML+'<h2>Network interfaces</h2><p>IPv4 profiles below are staged only. Wi-Fi controls above take effect immediately.</p>'
        for dev,label in (('eth0','Ethernet'),('wlan0','Wi-Fi')):
            mode=cfg.get(f'net_{dev}_mode','dhcp'); addr=cfg.get(f'net_{dev}_address',''); gateway=cfg.get(f'net_{dev}_gateway',''); dns=cfg.get(f'net_{dev}_dns','')
            body+=f'<section data-network-device="{dev}" style="border-top:1px solid #445;padding-top:12px"><h3>{label} ({dev})</h3><p>Current IPv4: <code id="ip-{dev}">{escape(current.get(dev,"Not detected"))}</code></p><label>Mode <select id="mode-{dev}"><option value="dhcp" {"selected" if mode=="dhcp" else ""}>DHCP</option><option value="static" {"selected" if mode=="static" else ""}>Static IPv4</option></select></label> <label>Address/prefix <input id="addr-{dev}" placeholder="192.0.2.10/24" value="{escape(addr,quote=True)}"></label> <label>Gateway <input id="gw-{dev}" placeholder="192.0.2.1" value="{escape(gateway,quote=True)}"></label> <label>DNS <input id="dns-{dev}" placeholder="1.1.1.1,8.8.8.8" value="{escape(dns,quote=True)}"></label> <button onclick="saveNet(\'{dev}\')">Save {label} profile</button></section>'
        body+='<p id="netresult"></p><script>async function saveNet(dev){let d={device:dev,mode:document.querySelector("#mode-"+dev).value,address:document.querySelector("#addr-"+dev).value,gateway:document.querySelector("#gw-"+dev).value,dns:document.querySelector("#dns-"+dev).value};let r=await fetch("/api/network/profile",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(d)}),x=await r.json();document.querySelector("#netresult").textContent=r.ok?"Profile saved for review. Live network settings have not changed.":x.detail}</script>'
    elif section=='database':
        body=''
        album_key=album_sorter()
        folders=sorted((p for p in MEDIA.iterdir() if p.is_dir() and not p.is_symlink()),key=album_key)
        config,_,current_items=playback_items(); selected=set(config['items']) if isinstance(config.get('items'),list) else None
        senders={safe_user_folder(x['sender']):x['sender'] for x in connect().execute('SELECT DISTINCT sender FROM submissions').fetchall()}
        user_folders=[name for name in sorted(senders) if (MEDIA/name).is_dir()]
        audio_modes=local_audio_modes()
        body+=AUDIO_CONTROLS_HTML
        ranks={item['path']:i+1 for i,item in enumerate(current_items)}
        face_labels={}
        with connect() as db:
            portraits=[(r['name'],r['id']) for r in db.execute('SELECT name,id FROM birthdays WHERE kind="birthday" AND photo IS NOT NULL ORDER BY name')]
            for tag in db.execute('SELECT path,name FROM person_tags ORDER BY name'):
                face_labels.setdefault(tag['path'],[]).append(tag['name'])
        # Keep provider labels separate from the stored media paths.
        with connect() as db:
            linked=db.execute("SELECT value FROM settings WHERE key='drive_folders'").fetchone()
        sources={}
        for link in (json.loads(linked[0]) if linked else {}).values():
            album='Drive_'+safe_user_folder(link.get('album',link['name']))
            sources[album]=('google-drive','Google Drive',link['name'])
        body+="""<script>
document.addEventListener('DOMContentLoaded',()=>{
 const openAlbum=()=>{
  if(!location.hash.startsWith('#album-'))return;
  const folder=document.getElementById(location.hash.slice(1));
  if(!folder?.matches('.database-folders details'))return;
  folder.open=true;
  folder.querySelector('summary').focus({preventScroll:true});
  folder.scrollIntoView({block:'center'});
 };
 window.addEventListener('hashchange',openAlbum);
 openAlbum();
});
</script>"""
        def folder_listing(label,base,root_only=False,top_name=None):
            paths=list(base.iterdir())
            files=sorted((p for p in paths if p.is_file() and not p.is_symlink() and p.suffix.lower() in USB_TYPES),key=lambda p:str(p).lower())
            children=[] if root_only else sorted((p for p in paths if p.is_dir() and not p.is_symlink()),key=album_key)
            top_name=top_name or (None if root_only else label)
            files.sort(key=lambda p:ranks.get(p.relative_to(MEDIA).as_posix(),len(ranks)+1))
            total=sum(p.stat().st_size for p in files); entries=[]
            for p in files:
                rel=p.relative_to(MEDIA).as_posix(); url='/api/database/preview?path='+quote(rel,safe=''); checked=' checked' if rel in ranks else ''
                playlist_folder='__root__' if root_only else top_name
                picker=f'<input class="playlist-item" data-folder="{escape(playlist_folder,quote=True)}" type="checkbox" value="{escape(rel,quote=True)}"{checked} aria-label="Include {escape(p.name,quote=True)} in slideshow">' if can_manage_media(u) else ''
                viewer='/database/view?path='+quote(rel,safe='')
                stamp=p.stat()
                revision=f'{stamp.st_ino}-{stamp.st_mtime_ns}-{stamp.st_size}'
                delete=f'<button type="button" class="delete-file" data-revision="{revision}" style="margin-left:10px;padding:5px 10px;background:#fff;color:#a51d27;border:1px solid #cf8990">Delete</button>' if can_manage_media(u) else ''
                drag_attrs=f' draggable="true" data-media-path="{escape(rel,quote=True)}"' if can_manage_media(u) else f' data-media-path="{escape(rel,quote=True)}"'
                kind='video' if p.suffix.lower()=='.mp4' else 'image' if p.suffix.lower() in ('.jpg','.jpeg','.png','.bmp','.heic','.heif') else 'other'
                rank=ranks.get(rel,'')
                order_field=f'<label class="slide-order"><span>Position</span><input class="slide-number" type="number" min="1" max="{len(ranks)}" value="{rank}" data-saved="{rank}" placeholder="Off" aria-label="Position of {escape(p.name,quote=True)}" {"" if rank else "disabled"}></label>' if can_manage_media(u) else ''
                thumb='/api/database/thumbnail?path='+quote(rel,safe='')+'&amp;v='+revision
                audio=audio_controls(rel,audio_modes.get(rel,'default'),config['video_muted'],can_manage_media(u)) if kind=='video' else ''
                badge='<span>▶ Video</span>' if kind=='video' else ''
                scan_badge=f'<div class="scan-label" style="font-size:12px;color:var(--sub);padding:5px 9px 0" data-rev="{revision}">Checking scan…</div>' if kind=='image' and u['role']=='Admin' else ''
                label_text=escape(p.name,quote=True)
                entries.append(f'''<li class="media-entry" data-rank="{rank}" data-names="{escape(json.dumps(face_labels.get(rel,[])),quote=True)}" data-bytes="{stamp.st_size}" data-preview-url="{url}" data-preview-kind="{kind}"{drag_attrs}>
<a class="tile-photo" href="{viewer}" draggable="false" target="_blank" rel="noopener" aria-label="Preview {label_text}"><img src="{thumb}" alt="{label_text}" loading="lazy" decoding="async" draggable="false">{badge}</a>
{picker}{audio}{scan_badge}<div class="tile-info"><small>{escape(', '.join(face_labels.get(rel,[])))}</small></div>
<div class="tile-tools">{order_field}{delete}</div></li>''')
            nested=''.join(folder_listing(child.name,child,False,top_name) for child in children)
            drop_path='__root__' if root_only else base.relative_to(MEDIA).as_posix()
            drop_attrs=f' class="folder-drop" data-drop-folder="{escape(drop_path,quote=True)}"' if can_manage_media(u) else ''
            provider=''
            if drop_path in sources:
                drop_attrs+=f' id="album-{escape(drop_path,quote=True)}"'
                source,service,name=sources[drop_path]
                provider=f' data-provider="{source}"'
                label=f'{service} · {name}'
            return f'<details{drop_attrs}><summary{provider}><span>{escape(label)} · {len(files)} file(s) · {total/1024/1024:.2f} MB</span></summary><ul class="media-grid">{"".join(entries) or "<li>No files in this folder.</li>"}</ul>{nested}</details>'
        body+=r'''<style>
#image-people{margin-bottom:18px;min-width:0}
#people-strip{display:flex;gap:6px;overflow:auto;padding:6px 0 10px;scroll-snap-type:x proximity}
#people-strip button{flex:0 0 86px;scroll-snap-align:start;display:grid;justify-items:center;align-content:start;gap:4px;min-width:0;margin:0;padding:7px 3px;border-radius:14px;background:transparent;color:var(--text);font-size:13px;border:1px solid transparent}
#people-strip button[aria-pressed=true]{background:var(--wash);color:var(--accent);border-color:var(--accent)}
#people-strip img,#people-strip .initial{height:58px;width:58px;object-fit:cover;border-radius:50%;display:grid;place-items:center;background:var(--field);font-size:20px}
#people-strip .who{max-width:78px;overflow-wrap:anywhere}
#people-strip small{font-size:11px}
#image-people .filter-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
#image-people .filter-bar strong{margin-right:auto}
#image-people .filter-bar button{padding:6px 10px}
#image-people select{padding:6px 8px;font-size:14px}
.database-folders [hidden]{display:none!important}
</style>
<div id="image-people" data-profiles="EVENT_PORTRAITS">
<div class="filter-bar"><strong>Show by person</strong><label>Media <select id="media-filter" autocomplete="off"><option value="all">Photos and videos</option><option value="photo">Photos only</option><option value="video">Videos only</option></select></label><label>Selection <select id="selection-filter" autocomplete="off"><option value="all">All items</option><option value="ticked">Ticked only</option><option value="unticked">Unticked only</option></select></label><label>Sort by <select id="person-sort"><option value="order">Slideshow position</option><option value="name">Person A–Z</option></select></label>
<button id="strip-prev" aria-label="Previous people">‹</button><button id="strip-next" aria-label="More people">›</button></div>
<div id="people-strip"></div><small role="status" id="filtered-count"></small></div>
'''.replace('EVENT_PORTRAITS',escape(json.dumps(portraits),quote=True))
        body+='<h2>Folders and files</h2><p>Select a thumbnail to open the full preview.</p>'
        if can_manage_media(u):
            body+='''<p><button type="button" id="reshuffle-slides">Reshuffle slideshow</button> <span role="status" id="shuffle-result">Drag within a folder to reorder, or enter a position and press Enter. Moving a slide turns off shuffle.</span></p>
<script>
document.getElementById('reshuffle-slides').onclick=async function(){
 const result=document.getElementById('shuffle-result');
 this.disabled=true;
 try{
  const r=await fetch('/api/playback/reshuffle',{method:'POST'});
  const data=await r.json();
  if(!r.ok)throw Error(data.detail||'Unable to reshuffle.');
  await refreshRanks();result.textContent='Reshuffled '+data.count+' items. The display updates within 5 seconds.';
 }catch(e){result.textContent=e.message}finally{this.disabled=false}
};
</script>'''
            folder_parents=[('', 'Images (top level)')]+[(p.relative_to(MEDIA).as_posix(),p.relative_to(MEDIA).as_posix()) for p in sorted(MEDIA.rglob('*')) if p.is_dir() and not p.is_symlink() and not any((MEDIA/parent).is_symlink() for parent in p.relative_to(MEDIA).parents if parent!=Path('.'))]
            owner_options=''.join(f'<option value="{escape(value,quote=True)}">{escape(label)}</option>' for value,label in folder_parents)
            body+='''<div id="bulk-selection" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:12px 0">
<button id="tick-matches" type="button">Select all</button>
<button id="untick-matches" type="button" style="background:var(--field);color:var(--text);border:1px solid var(--line)">Untick all</button>
<button id="undo-matches" type="button" hidden>Undo</button>
<small>Changes save automatically</small>
<small id="bulk-count"></small><span id="selection-result" role="status"></span>
</div>'''
            body+='<section class="database-tools" id="new-folder-panel"><h3>New folder</h3><p><label>Location <select id="new-folder-owner">'+owner_options+'</select></label> <label>Folder name <input id="new-folder-name" required maxlength="64" placeholder="For example: Holiday 2026"></label> <button id="create-user-folder">Create folder</button> <span id="folder-result" role="status"></span></p></section>'
        online_folder=''
        if can_manage_media(u):
            online_folder=('<details id="online-folder"><summary><svg aria-hidden="true" width="19" height="17" viewBox="0 0 24 20" style="vertical-align:middle;margin-right:7px;flex:none"><rect x="0" y="2" width="24" height="16" rx="5" fill="#ed3038"/><path d="M10 6L17 10L10 14Z" fill="white"/></svg>Online videos · <span id="online-count">Saved links</span></summary>'
                           +online_video_panel()+'</details>')
        body+='<div class="database-layout"><div class="database-folders" data-playlist="'+playlist_id(current_items)+'">'+online_folder+''.join(folder_listing(p.name,p) for p in folders)+'</div><aside id="database-preview" class="database-preview-panel"><h3>Image preview</h3><p>Hover over a thumbnail to see a larger preview.</p></aside></div><p><a href="/maintenance#backup">Create full backup</a></p>'
        if can_manage_media(u):
            body+='''<script>
document.addEventListener('click', async e=>{
 const btn=e.target.closest('.delete-file');
 if(!btn || btn.disabled)return;
 const row=btn.closest('.media-entry'),path=row.dataset.mediaPath;
 btn.disabled=true;
 try{
   const res=await fetch('/api/database/delete',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'delete'},body:JSON.stringify({path,revision:btn.dataset.revision})});
   const data=await res.json();
   if(!res.ok || !data.deleted)throw Error(data.detail||'Delete failed');
   const list=row.parentElement, summary=list.parentElement.querySelector('summary span');
   const nearby=[...list.querySelectorAll('.media-entry:not([hidden])')].find(x=>x!==row);
   const y=window.scrollY;
   const idx=itemBoxes.indexOf(row.querySelector('.playlist-item'));
   if(idx>=0)itemBoxes.splice(idx,1);
   updateSelection();
   row.remove();refreshRanks();window.checkCopies?.();
   const rows=[...list.querySelectorAll('.media-entry')];
   const mb=rows.reduce((n,r)=>n+Number(r.dataset.bytes),0)/1048576;
   summary.textContent=summary.textContent.split(' · ').slice(0,-2).join(' · ')+
     ' · '+rows.length+' file(s) · '+mb.toFixed(2)+' MB';
   if(!rows.length)list.append(Object.assign(document.createElement('li'),{textContent:'No files in this folder.'}));
   const panel=document.querySelector('#database-preview');
   if(panel.dataset.path===path){
     delete panel.dataset.path;
     if(nearby)nearby.dispatchEvent(new Event('mouseenter'));
     else panel.dispatchEvent(new Event('empty-folder'));
   }
   (nearby?.querySelector('.tile-photo')||summary.parentElement).focus({preventScroll:true});
   window.scrollTo(window.scrollX,y);
 }catch(err){btn.disabled=false;alert(err.message)}
});
</script>'''
            body+='''<script>
const itemBoxes=[...document.querySelectorAll('.playlist-item')];
const pickButton=id=>document.getElementById(id),selectionNote=pickButton('selection-result');
let filteredSelection=false,undoChecks=null;
function matchingChecks(){return itemBoxes.filter(box=>!box.closest('.media-entry').hidden)}
function updateSelection(filtered=filteredSelection){
 filteredSelection=filtered;
 const matches=matchingChecks(),count=matches.filter(b=>b.checked).length;
 pickButton('tick-matches').textContent=filtered?'Select all matching':'Select all files';
 pickButton('untick-matches').textContent=filtered?'Untick all matching':'Untick all files';
 pickButton('tick-matches').disabled=count===matches.length;
 pickButton('untick-matches').disabled=!count;
 pickButton('bulk-count').textContent=count+' of '+matches.length+(filtered?' matching files selected':' files selected across all folders')+' · '+itemBoxes.filter(b=>b.checked).length+' total selected';
 pickButton('undo-matches').hidden=!undoChecks;
 for(const group of document.querySelectorAll('.folder-checks')){
  const scope=folderChecks(group.closest('details')),n=scope.filter(b=>b.checked).length;
  group.hidden=!scope.length;
  group.querySelector('.folder-tick').disabled=n===scope.length;
  group.querySelector('.folder-untick').disabled=!n;
  group.querySelector('small').textContent=n+' / '+scope.length+(filtered?' matching':' selected');
 }
}
function folderChecks(folder){
 return [...folder.querySelectorAll(':scope > .media-grid > .media-entry:not([hidden]) .playlist-item')]
}
window.updateSelection=updateSelection;
const pendingChecks=new Map();
let savingChecks=false,clearNotice;
const notice=document.createElement('div'),noticeText=document.createElement('span'),retry=document.createElement('button');
notice.style.cssText='position:fixed;right:16px;bottom:18px;z-index:95;max-width:90vw;border:1px solid var(--line);background:var(--surface);color:var(--text);padding:9px 14px;box-shadow:0 5px 20px #0003;border-radius:12px;pointer-events:none';
retry.textContent='Retry';retry.type='button';retry.style.cssText='margin-left:10px;pointer-events:auto';retry.onclick=()=>saveChecks();
notice.hidden=true;notice.append(noticeText,retry);document.body.append(notice);
function selectionStatus(text,error=false){
 clearTimeout(clearNotice);notice.hidden=false;retry.hidden=!error;
 noticeText.textContent=selectionNote.textContent=text;
 if(!error&&text==='Saved')clearNotice=setTimeout(()=>{notice.hidden=true;selectionNote.textContent=''},1800)
}
function dirtySelection(boxes){
 for(const box of boxes)pendingChecks.set(box,box.checked);
 if(document.getElementById('selection-filter').value!=='all')window.filterImages(false,true);else updateSelection();
 saveChecks()
}
async function saveChecks(){
 if(savingChecks)return;
 savingChecks=true;selectionStatus('Saving…');
 try{
  while(pendingChecks.size){
   const batch=new Map(pendingChecks),changes={};
   for(const [box,on] of batch)if(box.isConnected)changes[box.value]=on;
   const body=JSON.stringify({changes});
   const r=await fetch('/api/playback/selection',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'selection'},body,keepalive:new Blob([body]).size<48000});
   if(r.status===401)throw Error('Sign in again to save.');
   const x=await r.json();
   if(!r.ok)throw Error(x.detail||'Selection was not saved.');
   for(const [box,on] of batch)if(pendingChecks.get(box)===on)pendingChecks.delete(box);
   if(!pendingChecks.size)paintOrder(x.paths,x.playlist,false)
  }
  selectionStatus('Saved')
 }catch(e){selectionStatus('Not saved. '+e.message,true)}
 finally{savingChecks=false}
}
window.addEventListener('beforeunload',e=>{if(pendingChecks.size){e.preventDefault();e.returnValue=''}});

function checkMatches(value,scope=matchingChecks()){
 undoChecks=scope.filter(b=>b.checked!==value);
 for(const b of undoChecks)b.checked=value;
 dirtySelection(undoChecks)
}
pickButton('tick-matches').onclick=()=>checkMatches(true);
pickButton('untick-matches').onclick=()=>checkMatches(false);
pickButton('undo-matches').onclick=()=>{
 for(const b of undoChecks)if(b.isConnected)b.checked=!b.checked;
 const changed=undoChecks;undoChecks=null;dirtySelection(changed)
};
itemBoxes.forEach(x=>x.onchange=()=>{undoChecks=null;dirtySelection([x])});
</script>'''
            body+='<script>(()=>{const button=document.getElementById("create-user-folder"),name=document.getElementById("new-folder-name"),status=document.getElementById("folder-result");if(!button)return;button.onclick=async()=>{if(!name.reportValidity())return;button.disabled=true;status.textContent="Creating folder…";try{const r=await fetch("/api/database/folder",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({parent:document.getElementById("new-folder-owner").value,name:name.value})}),x=await r.json();if(!r.ok)throw Error(x.detail||"Could not create folder");status.textContent="Folder created.";location.reload()}catch(error){status.textContent=error.message}finally{button.disabled=false}};name.onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();button.click()}}})();</script>'
            body+=BULK_MOVE_HTML
            body+=r'''<style>
#move-tray{position:fixed;z-index:90;right:12px;bottom:12px;padding:12px;width:min(290px,42vw);max-height:55vh;overflow:auto;box-shadow:0 6px 26px #0005;background:var(--surface);border:1px solid var(--line);border-radius:14px}
#move-tray div{padding:10px;margin-top:6px;border-radius:8px;overflow-wrap:anywhere;background:var(--field)}
#move-tray div.drag-over,.folder-drop.drag-over>summary{background:var(--wash);outline:2px solid var(--accent);color:var(--accent)}
.folder-drop.drag-over>.media-grid{outline:2px dashed var(--accent);outline-offset:3px}
#move-toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);z-index:92;max-width:88vw;pointer-events:none;background:var(--surface);color:var(--text);border:1px solid var(--accent);border-radius:12px;padding:12px 18px;overflow-wrap:anywhere}
</style>
<p id="move-result">Drag a photo or video to a folder to move it. Drop on a photo in the same folder to change slideshow order.</p>
<aside id="move-tray" hidden></aside><div id="move-toast" role="status" hidden></div>
<script>
let draggedPath='',dragCard=null,moveBusy=false,toastTimer;
const tray=document.getElementById('move-tray'),toast=document.getElementById('move-toast');
function moveMessage(text){
 document.getElementById('move-result').textContent=toast.textContent=text;
 toast.hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>toast.hidden=true,4000)
}
function endMove(){
 dragCard=null;draggedPath='';tray.hidden=true;tray.replaceChildren();
 document.querySelectorAll('.folder-drop.drag-over,.media-entry.order-target').forEach(f=>f.classList.remove('drag-over','order-target'))
}
function updateFolder(folder){
 const list=folder.querySelector(':scope > .media-grid'),head=folder.querySelector(':scope > summary span');
 const rows=[...list.querySelectorAll('.media-entry')];
 const mb=rows.reduce((sum,row)=>sum+Number(row.dataset.bytes),0)/1048576;
 head.textContent=head.textContent.split(' · ').slice(0,-2).join(' · ')+' · '+rows.length+' file(s) · '+mb.toFixed(2)+' MB';
 if(!rows.length)list.replaceChildren(Object.assign(document.createElement('li'),{textContent:'No files in this folder.'}))
}
async function moveTo(folder){
 const row=dragCard,source=draggedPath,origin=row?.closest('.folder-drop');
 endMove();
 if(!row||!folder||folder===origin||moveBusy)return;
 const destination=folder.dataset.dropFolder;
 moveBusy=true;moveMessage('Moving file…');
 try{
  const r=await fetch('/api/database/move',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source,destination,revision:row.querySelector('.delete-file').dataset.revision})});
  const x=await r.json();if(!r.ok)throw Error(x.detail||'Could not move file');
  const list=folder.querySelector(':scope > .media-grid'),key=encodeURIComponent(x.path),name=x.path.split('/').pop();
  if(!list.querySelector('.media-entry'))list.replaceChildren();
  list.append(row);
  row.dataset.mediaPath=x.path;row.dataset.previewUrl='/api/database/preview?path='+key;
  const thumb=row.querySelector('.tile-photo'),image=thumb.querySelector('img'),check=row.querySelector('.playlist-item');
  thumb.href='/database/view?path='+key;thumb.setAttribute('aria-label','Preview '+name);
  image.alt=name;image.src='/api/database/thumbnail?path='+key+'&v='+encodeURIComponent(x.revision);
  check.value=x.path;check.dataset.folder=destination.split('/')[0];check.setAttribute('aria-label','Include '+name+' in slideshow');
  row.querySelector('.slide-number').setAttribute('aria-label','Position of '+name);
  row.querySelector('.delete-file').dataset.revision=x.revision;row.dataset.justMoved='1';
  updateFolder(origin);updateFolder(folder);
  for(let p=folder;p;p=p.parentElement.closest('.folder-drop'))p.open=true;
  row.dispatchEvent(new Event('mouseenter'));
  moveMessage('Moved to '+x.path);
  window.checkCopies?.();await refreshRanks().catch(()=>moveMessage('Moved. Refresh Images for updated positions.'));return x
 }catch(err){moveMessage(err.message);return null}finally{moveBusy=false}
}
function bindDrop(zone,folder){
 zone.addEventListener('dragover',e=>{
  if(!dragCard)return;if(folder===dragCard.closest('.folder-drop')){e.stopPropagation();return}
  e.preventDefault();e.stopPropagation();e.dataTransfer.dropEffect='move';
  zone.classList.add('drag-over');
  if(zone!==folder){
   const rect=tray.getBoundingClientRect();
   if(e.clientY>rect.bottom-35)tray.scrollTop+=24;
   if(e.clientY<rect.top+35)tray.scrollTop-=24
  }
 });
 zone.addEventListener('dragleave',e=>{if(!zone.contains(e.relatedTarget))zone.classList.remove('drag-over')});
 zone.addEventListener('drop',e=>{
  e.stopPropagation();if(!dragCard)return;
  e.preventDefault();moveTo(folder)
 })
}
document.querySelectorAll('.folder-drop').forEach(folder=>bindDrop(folder,folder));
document.querySelectorAll('.media-entry[draggable=true]').forEach(row=>{
 row.addEventListener('dragstart',e=>{
  if(moveBusy||e.target.closest('button,input')){e.preventDefault();return}
  dragCard=row;draggedPath=row.dataset.mediaPath;e.dataTransfer.setData('text/plain',draggedPath);e.dataTransfer.effectAllowed='move';
  tray.replaceChildren();
  for(const folder of document.querySelectorAll('.folder-drop')){
   if(folder===row.closest('.folder-drop'))continue;
   const zone=document.createElement('div');zone.textContent=folder.dataset.dropFolder;bindDrop(zone,folder);tray.append(zone)
  }
  if(tray.children.length){tray.prepend('Move to folder');tray.hidden=false}
 });
 row.addEventListener('dragend',endMove)
});
</script>
'''
            body+='''<style>.media-entry.order-target{outline:3px solid var(--accent)}.settings-card .tile-tools .slide-order{margin:0;display:flex;align-items:center;justify-content:space-between;gap:4px;font-size:12px;color:var(--sub);flex:1;min-width:0}
.tile-tools .slide-number{width:61px;min-width:0;padding:5px 3px;font-size:14px;margin:0}
.tile-tools .delete-file{flex:none;min-height:30px}
@container (max-width:183px){.tile-tools .slide-order span{display:none}.tile-tools .slide-order:before{content:"#";font-weight:700}}
@container (max-width:145px){.tile-tools .slide-order:before{display:none}.tile-tools .slide-number{width:100%}}</style><script>const grids=document.querySelector('.database-folders');
const msg=document.getElementById('shuffle-result');
function orderMessage(text){
 msg.textContent=text;
 document.getElementById('move-result').textContent=text;
}
function paintOrder(paths,version,reorder=true){
 grids.dataset.playlist=version;
 const ranks=new Map(paths.map((p,i)=>[p,i+1]));
 for(const list of grids.querySelectorAll('.media-grid')){
  const rows=[...list.querySelectorAll('.media-entry')];
  for(const row of rows){
   const n=ranks.get(row.dataset.mediaPath),field=row.querySelector('.slide-number');
   if(!field)continue;
   if(row.dataset.justMoved){row.querySelector('.playlist-item').checked=!!n;delete row.dataset.justMoved}
   if(!reorder)row.querySelector('.playlist-item').checked=!!n;
   row.dataset.rank=n||'';field.max=paths.length;field.value=n||'';field.dataset.saved=field.value;
   field.disabled=!n;field.placeholder='Off';
  }
  if(!reorder)continue;
  rows.sort((a,b)=>(ranks.get(a.dataset.mediaPath)||Infinity)-(ranks.get(b.dataset.mediaPath)||Infinity));
  for(const row of rows)list.append(row);
 }
 if(reorder)window.filterImages?.();else if(document.getElementById('selection-filter').value!=='all')window.filterImages(false,true);else updateSelection();
}
async function refreshRanks(){
 const r=await fetch('/api/playback/items',{cache:'no-store'});
 if(r.ok){const x=await r.json();paintOrder(x.items.map(i=>i.path),x.playlist)}
}
let savingOrder=false;
async function moveSlide(source,position){
 if(savingOrder)return;
 savingOrder=true;
 const y=scrollY;
 try{
  const r=await fetch('/api/playback/reorder',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source,position,playlist:grids.dataset.playlist})});
  const x=await r.json();if(!r.ok)throw Error(x.detail||'Order not saved');
  paintOrder(x.paths,x.playlist);

  orderMessage('Saved at position '+position+'. Manual order is on.');
 }catch(e){orderMessage(e.message);await refreshRanks()}finally{savingOrder=false}
}
for(const row of grids.querySelectorAll('.media-entry')){
 const field=row.querySelector('.slide-number');
 field.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();field.blur()}};
 field.onchange=()=>{
  const n=field.valueAsNumber;
  if(!Number.isInteger(n)||n<1||n>Number(field.max)){field.value=field.dataset.saved;return}
  if(field.value!==field.dataset.saved)moveSlide(row.dataset.mediaPath,n);
 };
 row.addEventListener('dragover',e=>{if(!dragCard||dragCard.parentElement!==row.parentElement)return;e.preventDefault();e.stopPropagation();row.classList.add('order-target')});
 row.addEventListener('dragleave',e=>{if(!row.contains(e.relatedTarget))row.classList.remove('order-target')});
 row.addEventListener('drop',e=>{
  if(!dragCard||dragCard.parentElement!==row.parentElement)return;
  e.preventDefault();e.stopPropagation();row.classList.remove('order-target');
  if(!draggedPath||draggedPath===row.dataset.mediaPath)return;
  const src=[...grids.querySelectorAll('.media-entry')].find(x=>x.dataset.mediaPath===draggedPath);
  if(field.disabled||!src||src.querySelector('.slide-number').disabled){orderMessage('Tick both files and wait for them to save first.');return}
  moveSlide(draggedPath,Number(field.dataset.saved));
 });
}
document.addEventListener('dragend',()=>{draggedPath='';grids.querySelectorAll('.order-target').forEach(x=>x.classList.remove('order-target'))});
</script>'''

        if can_manage_media(u):body+=r'''<style>
.folder-drop>summary .remove-folder{float:right;padding:5px 9px;margin:0 0 4px 8px;font-size:13px;color:var(--danger);background:var(--field);border:1px solid var(--line)}
.folder-drop>summary{display:flow-root}
.folder-checks:not([hidden]){display:inline-flex;align-items:center;gap:6px;margin:4px 8px;flex-wrap:wrap;vertical-align:middle}
.folder-checks button{background:var(--field);color:var(--accent);border:1px solid var(--line);font-size:13px;padding:5px 9px;margin:0}
.folder-checks button:disabled{opacity:.45}
.folder-checks small{font-weight:400}
@media(max-width:650px){.folder-checks:not([hidden]){display:flex;margin:8px 0 0;clear:both}}
.folder-drop>summary:before{content:"▸ ";color:var(--accent)}
.folder-drop[open]>summary:before{content:"▾ "}
.folder-check{background:var(--field);border-radius:12px;padding:12px;margin:8px 0}
.folder-check button{margin:6px 6px 0 0}
.folder-check .erase{background:var(--danger);color:var(--surface)}
</style><script>
for(const folder of document.querySelectorAll('.folder-drop')){
 const path=folder.dataset.dropFolder;if(path==='__root__')continue;
 const head=folder.querySelector('summary'),btn=document.createElement('button');
 btn.className='remove-folder';btn.type='button';btn.textContent='Delete folder';
 const text=document.createElement('span');text.textContent=head.textContent;head.replaceChildren(btn,text);
 const group=document.createElement('span');group.className='folder-checks';
 group.setAttribute('role','group');group.setAttribute('aria-label','Slideshow selection for '+path);
 for(const [value,label,cls] of [[true,'Tick all','folder-tick'],[false,'Untick all','folder-untick']]){
  const control=document.createElement('button');control.type='button';control.className=cls;control.textContent=label;
  control.title=label+' matching files directly in '+path;
  control.onclick=e=>{e.preventDefault();e.stopPropagation();checkMatches(value,folderChecks(folder))};
  group.append(control)
 }
 group.append(document.createElement('small'));head.append(group);
 group.addEventListener('click',e=>{e.preventDefault();e.stopPropagation()});
 const ask=async(action,revision)=>{
  const r=await fetch('/api/database/delete-folder',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'delete-folder'},body:JSON.stringify({path,action,revision})});
  const data=await r.json();if(!r.ok)throw Error(data.detail||'Unable to delete folder.');return data
 };
 btn.onclick=async e=>{
  e.preventDefault();e.stopPropagation();btn.disabled=true;folder.open=true;
  const panel=document.createElement('div'),message=document.createElement('div'),cancel=document.createElement('button');
  panel.className='folder-check';head.after(panel);message.textContent='Checking contents…';cancel.textContent='Cancel';
  panel.append(message,cancel);
  const close=()=>{btn.disabled=false;panel.remove()};
  cancel.onclick=close;
  try{
   const info=await ask('inspect');if(!panel.isConnected)return;
   message.textContent='Permanently delete “'+path+'” including '+info.files+' files and '+info.folders+' subfolders? This cannot be undone.';
   const erase=document.createElement('button');erase.className='erase';erase.textContent='Delete permanently';panel.append(erase);
   erase.onclick=async()=>{
    erase.disabled=cancel.disabled=true;
    try{
     await ask('delete',info.revision);
     const selected=folder.querySelector('.is-current');
     const parent=folder.parentElement.closest('.folder-drop');
     for(const box of folder.querySelectorAll('.playlist-item')){const i=itemBoxes.indexOf(box);if(i>=0)itemBoxes.splice(i,1)}
     folder.remove();
     updateSelection();
     if(selected){
      const next=parent?.querySelector('.media-entry')||document.querySelector('.database-folders details[open] .media-entry');
      if(next)next.dispatchEvent(new Event('mouseenter'));
      else document.getElementById('database-preview').dispatchEvent(new Event('empty-folder'))
     }
     window.checkCopies?.();refreshRanks();orderMessage('Deleted '+path);
    }catch(error){message.textContent=error.message;erase.remove();cancel.disabled=false;cancel.textContent='Close'}
   }
  }catch(error){message.textContent=error.message;cancel.textContent='Close'}
 }
}
</script>
'''
        body+=image_navigation(u)+DUPLICATES+'<script>document.querySelector(".database-layout").before(document.getElementById("copy-report"))</script>'
    elif section=='import' and u['role']=='Admin':
        with connect() as db: row=db.execute("SELECT value FROM settings WHERE key='usb_auto'").fetchone(); imports=db.execute('SELECT folder,count(*) AS n,max(imported_at) AS latest FROM usb_imported GROUP BY folder ORDER BY latest DESC LIMIT 15').fetchall()
        auto=bool(row and row['value']=='1')
        body='<h3>USB import</h3><p id="drive-status" role="status">Checking USB…</p><label><input type="checkbox" id="usbauto" '+('checked' if auto else '')+'> Automatically import supported files when a USB drive is mounted</label> <button id="saveusb">Save option</button> <button id="importusb">Import all supported files from all drives</button><p id="usbresult"></p><progress id="usb-import-progress" max="100" value="0" hidden aria-label="USB import progress" style="width:min(100%,34rem);height:20px"></progress><button id="usb-import-cancel" type="button" hidden>Cancel import</button><p id="usb-import-progress-text" role="status"></p><div id="drive-files" hidden style="border:1px solid var(--line);border-radius:14px;padding:clamp(12px,2vw,22px);margin:18px 0;background:var(--field);min-width:0"><h3 style="margin-top:0">Browse USB drives</h3><style>#drive-folders button{background:#f6cf55!important;color:#352700!important;border:1px solid #bd901b!important}#drive-folders button:hover{background:#ffe58c!important}#drive-folders button:focus-visible{outline:3px solid var(--accent);outline-offset:3px}.usb-drive-tabs{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}.usb-drive-tabs button{background:var(--surface);border:1px solid var(--line);color:var(--text);margin:0}.usb-drive-tabs button[aria-selected=true]{background:var(--wash);color:var(--accent);border:2px solid var(--accent);font-weight:700}</style><div id="drive-choice" class="usb-drive-tabs" role="tablist" aria-label="USB drives"></div><div id="drive-browser" role="tabpanel" aria-label="Selected USB drive"><p><small>Choose a drive, then open its folders. Exact duplicates are checked and skipped during import. Imported status shows copies verified during this session. Tick all applies only to the current folder.</small></p><div id="drive-crumbs" role="navigation" aria-label="USB folder path" style="display:flex;gap:6px;flex-wrap:wrap;margin:12px 0"></div><button type="button" id="drive-up" disabled>Up one folder</button><h4 id="drive-folder-title">Folders</h4><div id="drive-folders" style="display:flex;gap:8px;flex-wrap:wrap;margin:10px 0;max-height:240px;overflow:auto"></div><h4>Files in this folder</h4><p><small>To import only selected files, turn off automatic import and save the option before connecting the drive.</small></p> <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin:12px 0"><label>Show <select id="drive-filter" autocomplete="off"><option value="all">All files</option><option value="imported">Already imported</option><option value="new">Not imported</option></select></label><label><input type="checkbox" id="drive-all" disabled> Tick all</label></div><button type="button" id="drive-select" disabled>Import selected (0)</button> <button type="button" id="drive-refresh">Refresh files</button> <span id="drive-count" role="status"></span><div id="drive-list" tabindex="0" style="max-height:320px;overflow:auto;overflow-wrap:anywhere;margin:10px 0"></div><button type="button" id="drive-more" hidden>Show more files</button></div></div><details class="import-history"><summary>USB log</summary><h3>Recent USB imports</h3>'+(''.join(f'<p><b>{escape(x["folder"])}</b> · {x["n"]} file(s) · {escape(format_timestamp(x["latest"]))}</p>' for x in imports) or '<p>No USB imports recorded yet.</p>')
        body+='''<script>
(()=>{
 const get=id=>document.getElementById('drive-'+id),list=get('list'),more=get('more'),refresh=get('refresh'),count=get('count');
 let mounted='',request=0,busy=false,scanStatus='',drive='',folder='';
 const choice=get('choice'),folders=get('folders'),crumbs=get('crumbs'),up=get('up');
 const viewer=document.createElement('dialog'),heading=document.createElement('strong'),closePreview=document.createElement('button'),stage=document.createElement('div'),header=document.createElement('div');
 viewer.style.cssText='width:min(1000px,94vw);max-width:94vw;max-height:94dvh;box-sizing:border-box;background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:16px;padding:14px';
 heading.id='usb-preview-title';heading.style.overflowWrap='anywhere';viewer.setAttribute('aria-labelledby',heading.id);
 header.style.cssText='display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px';
 closePreview.type='button';closePreview.textContent='Close';header.append(heading,closePreview);
 viewer.append(header,stage);document.body.append(viewer);
 closePreview.onclick=()=>viewer.close();
 viewer.onclick=e=>{if(e.target===viewer)viewer.close()};
 viewer.onclose=()=>{
  const video=stage.querySelector('video');
  if(video){video.onerror=null;video.pause();video.removeAttribute('src');video.load()}
  stage.replaceChildren()
 };
 function openPreview(file){
  const video=file.relative.toLowerCase().endsWith('.mp4');
  const media=document.createElement(video?'video':'img'),note=document.createElement('p');
  heading.textContent=file.path;note.textContent='Loading preview…';
  media.style.cssText='display:block;width:100%;height:72dvh;object-fit:contain;background:#090c12;border-radius:10px';
  if(video){media.controls=true;media.playsInline=true;media.preload='metadata';media.poster='/api/usb/thumbnail?'+new URLSearchParams({key:file.key,relative:file.relative,v:2});media.onloadedmetadata=()=>note.remove()}
  else{media.alt=file.path;media.onload=()=>note.remove()}
  media.onerror=()=>{media.remove();note.textContent='Preview unavailable. Check the drive and file format.';stage.append(note)};
  stage.replaceChildren(note,media);viewer.showModal();
  media.src='/api/usb/thumbnail?'+new URLSearchParams({key:file.key,relative:file.relative,large:true});
 }
 const previews=new IntersectionObserver(entries=>{
  for(const entry of entries){
   const img=entry.target;
   if(!entry.isIntersecting||!img.isConnected)continue;
   previews.unobserve(img);img.src=img.dataset.src;
  }
 },{root:list,rootMargin:'120px 0px'});
 const filter=get('filter'),all=get('all'),selected=get('select');
 const eligible=()=>Array.from(list.querySelectorAll('div:not([hidden]) input:not(:disabled)'));
 const checked=()=>eligible().filter(box=>box.checked).map(box=>box.value);
 let incomplete=false,loadingAll=false;
 function applyFilter(){
  let shown=0;
  for(const row of list.children){
   row.hidden=filter.value!=='all'&&filter.value!==row.dataset.status;
   row.style.display=row.hidden?'none':'flex';
   if(!row.hidden)shown++;
  }
  count.textContent=(shown?shown+' files shown':'No matching files')+(incomplete?' · Some files could not be read':'');
  updateButton();
 }
 async function loadRemaining(){
  loadingAll=true;list.inert=true;updateButton();
  try{
   while(!more.hidden){
    const before=list.children.length;
    await files(true);
    if(list.children.length<=before)return false;
   }
   return true
  }finally{loadingAll=false;list.inert=false;updateButton()}
 }
 filter.onchange=async()=>{
  list.scrollTop=0;applyFilter();
  if(filter.value!=='all'&&!more.hidden)await loadRemaining();
 };
 all.onchange=async()=>{
  const on=all.checked,scope=drive+'|'+folder;
  if(on&&!more.hidden&&!(await loadRemaining()))return;
  if(scope!==drive+'|'+folder)return;
  for(const box of eligible())box.checked=on;
  updateButton();
 };
 function updateButton(){
  const n=checked().length,total=eligible().length,locked=busy||loadingAll||refresh.disabled;
  for(const tab of choice.querySelectorAll('button'))tab.disabled=busy||loadingAll;up.disabled=locked||!folder;
  for(const button of [...folders.querySelectorAll('button'),...crumbs.querySelectorAll('button')])button.disabled=locked;
  filter.disabled=locked;all.disabled=locked||filter.value==='imported'||(!total&&more.hidden);
  all.checked=n>0&&n===total&&more.hidden;all.indeterminate=n>0&&!all.checked;
  selected.disabled=locked||!n;selected.textContent='Import selected ('+n+')';
 }
 list.onchange=updateButton;
 selected.onclick=async()=>{
  const keys=checked();if(!keys.length||busy)return;
  busy=true;updateButton();refresh.disabled=more.disabled=true;list.inert=true;
  const result=document.getElementById('usbresult');
  result.textContent='Importing '+keys.length+' selected files…';
  try{
   const data=await usbpost('/api/usb/selected',keys);
   result.textContent=(data.cancelled?'Cancelled · ':'')+data.added+' imported'+(data.folders.length?' to Images / '+data.folders.join(', '):'')+' · '+data.duplicates+' already in Images · '+data.failed+' failed';
   const total=list.children.length,top=list.scrollTop;
   await files();
   while(!more.hidden&&list.children.length<total){
    const before=list.children.length;await files(true);if(list.children.length===before)break
   }
   list.scrollTop=top;
  }catch(e){result.textContent='Check USB log before retrying. '+e.message}
  finally{busy=false;list.inert=false;refresh.disabled=more.disabled=false;updateButton()}
 };
 function navigate(path){
  if(busy||loadingAll)return;
  folder=path;filter.value='all';files();
 }
 function activateDrive(value){
  if(busy||loadingAll)return;
  drive=value;
  for(const tab of choice.querySelectorAll('button')){
   const active=tab.dataset.drive===drive;tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;
   if(active)get('browser').setAttribute('aria-labelledby',tab.id);
  }
  navigate('');
 }
 choice.onkeydown=e=>{
  if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
  const tabs=[...choice.querySelectorAll('button:not(:disabled)')];if(!tabs.length)return;
  const current=tabs.indexOf(document.activeElement);
  const index=e.key==='Home'?0:e.key==='End'?tabs.length-1:(current+(e.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;
  e.preventDefault();tabs[index].focus();tabs[index].click();
 };
 up.onclick=()=>navigate(folder.split('/').slice(0,-1).join('/'));
 function showFolders(data){
  folders.replaceChildren();crumbs.replaceChildren();
  const button=(text,path,parent)=>{
   const b=document.createElement('button');b.type='button';b.textContent=text;b.onclick=()=>navigate(path);parent.append(b);return b;
  };
  const root=button('Drive root','',crumbs);if(!folder)root.setAttribute('aria-current','page');
  const parts=folder?folder.split('/'):[];
  parts.forEach((name,i)=>{
   const b=button(name,parts.slice(0,i+1).join('/'),crumbs);
   if(i===parts.length-1)b.setAttribute('aria-current','page');
  });
  get('folder-title').textContent='Folders ('+data.folders.length+')';
  for(const entry of data.folders){
   const b=button(entry.name,entry.path,folders);b.setAttribute('aria-label','Open folder '+entry.name);
  }
  if(!data.folders.length){const empty=document.createElement('small');empty.textContent='No subfolders';folders.append(empty)}
 }
 async function files(append=false){
  const id=++request;
  if(!drive)return;
  if(!append){previews.disconnect();list.replaceChildren();folders.replaceChildren();more.hidden=true;list.scrollTop=0}
  more.disabled=refresh.disabled=true;updateButton();count.textContent='Checking files against Images…';
  try{
   const query=new URLSearchParams({drive,folder,offset:list.children.length});
   const r=await fetch('/api/usb/browse?'+query,{cache:'no-store',signal:AbortSignal.timeout(20000)});
   if(r.status===401){location.replace('/account/login');return}
   const data=await r.json();if(id!==request)return;
   if(!r.ok)throw Error(data.detail||'Unable to read this folder.');
   if(!append)showFolders(data);
   for(const file of data.files){
    const row=document.createElement('div'),name=document.createElement('span'),size=document.createElement('small');
    row.style.cssText='display:flex;justify-content:space-between;gap:12px;padding:8px 4px;border-bottom:1px solid var(--line)';
    const box=document.createElement('input'),label=document.createElement('label'),status=document.createElement('small');
    box.type='checkbox';box.value=file.key;box.disabled=!file.supported||file.error||!!file.matches.length;
    box.setAttribute('aria-label','Import '+file.path);
    label.style.cssText='display:flex;align-items:center;gap:10px;min-width:0;flex:1';
    status.style.display='block';
    status.textContent=!file.supported?'Unsupported':file.error?'Could not check file':file.matches.length?'Already imported · '+file.matches.map(p=>'Images / '+p).join(' · '):file.check_on_import?'Ready to import · duplicates checked during import':'Not imported';
    const tile=document.createElement('button');tile.type='button';tile.setAttribute('aria-label','Preview '+file.path);
    tile.style.cssText='padding:0;margin:0;color:inherit;display:grid;place-items:center;flex:0 0 64px;height:56px;border:1px solid var(--line);border-radius:8px;background:var(--surface);overflow:hidden;font-size:11px;text-align:center';
    const fallback=()=>{tile.textContent=file.relative.toLowerCase().endsWith('.mp4')?'▶ Play video':'No preview';tile.title='Thumbnail unavailable. Click to open the file.'};
    if(file.supported&&!file.error){
     tile.onclick=()=>openPreview(file);
     const img=document.createElement('img');
     img.alt='';img.width=64;img.height=56;img.decoding='async';
     img.style.cssText='display:block;width:64px;height:56px;object-fit:contain';
     img.onerror=fallback;
     img.dataset.src='/api/usb/thumbnail?'+new URLSearchParams({key:file.key,relative:file.relative,v:2});
     tile.append(img);previews.observe(img);
    }else{tile.disabled=true;fallback()}
    name.append(file.path,status);label.append(name);label.htmlFor=box.id='usb-file-'+file.key;
    row.style.alignItems='center';row.append(box,tile);
    size.style.whiteSpace='nowrap';size.textContent=file.size<1048576?Math.ceil(file.size/1024)+' KB':(file.size/1048576).toFixed(2)+' MB';
    row.dataset.status=file.matches.length?'imported':box.disabled?'other':'new';
    row.append(label,size);list.append(row)
   }
   more.hidden=!data.more;
   incomplete=!!data.errors||(append&&incomplete);applyFilter();
  }catch(error){if(id===request)count.textContent=error.message||'Unable to read folder. Try Refresh files.'}
  finally{if(id===request){more.disabled=refresh.disabled=busy;updateButton()}}
 }
 refresh.onclick=async()=>{await files();if(filter.value!=='all'&&!more.hidden)await loadRemaining()};more.onclick=()=>files(true);
 (async function pollDrives(){
 const el=document.getElementById('drive-status');
 try{
  const r=await fetch('/api/usb/status',{cache:'no-store'});if(!r.ok)throw Error();
  const data=await r.json();
  const log=document.getElementById('usb-log');
  if(log){
   const text=data.log.map(x=>x.at+'  '+x.detail).join('\\n')||'No USB activity recorded yet.';
   if(log.textContent!==text)log.textContent=text;
  }
  const key=JSON.stringify(data.drives.map(d=>[d.path,d.mount]));
  const status=data.drives.map(d=>d.status).join('|');
  const finished=scanStatus!==status&&status.includes('imported')&&!busy&&!loadingAll&&!list.querySelector('input:checked');
  scanStatus=status;
  if((key!==mounted||finished)&&!busy&&!loadingAll){
   const previous=drive;
   mounted=key;request++;previews.disconnect();list.replaceChildren();get('files').hidden=!data.drives.length;
   choice.replaceChildren();
   drive=data.drives.some(d=>d.mount===previous)?previous:(data.drives[0]?.mount||'');
   for(const d of data.drives){
    const tab=document.createElement('button'),active=d.mount===drive;
    tab.type='button';tab.id='usb-drive-tab-'+d.mount;tab.dataset.drive=d.mount;tab.title=d.path;
    tab.setAttribute('role','tab');tab.setAttribute('aria-controls','drive-browser');tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;
    tab.textContent=(d.label||d.path)+(d.size?' · '+(d.size/1e9).toFixed(1)+' GB':'')+' · '+d.path.split('/').pop();
    tab.onclick=()=>activateDrive(d.mount);choice.append(tab);
    if(active)get('browser').setAttribute('aria-labelledby',tab.id);
   }
   if(drive!==previous)folder='';
   filter.value='all';if(drive)files();else{folders.replaceChildren();crumbs.replaceChildren()}
  }
  el.textContent=data.drives.length?data.drives.length+' USB drive'+(data.drives.length===1?'':'s')+' connected · Choose a drive tab below.':'No USB drive connected';
 }catch{el.textContent='USB status unavailable'}
 setTimeout(pollDrives,5000)
})();
})();
</script>'''
        body+='<script>async function usbpost(url,data){\n const r=await fetch(url,{method:\'POST\',headers:{\'Content-Type\':\'application/json\',\'X-PhotoView-Progress\':\'1\'},body:JSON.stringify(data)}),x=await r.json();\n if(!r.ok)throw Error(x.detail||\'Request failed\');\n if(!x.job)return x;\n const bar=document.getElementById(\'usb-import-progress\'),text=document.getElementById(\'usb-import-progress-text\'),all=document.getElementById(\'importusb\');\n const cancel=document.getElementById(\'usb-import-cancel\');let finished=false;\n cancel.hidden=false;cancel.disabled=false;cancel.textContent=\'Cancel import\';\n cancel.onclick=async()=>{cancel.disabled=true;cancel.textContent=\'Stopping…\';try{const r=await fetch(\'/api/usb/import-cancel/\'+encodeURIComponent(x.job),{method:\'POST\',headers:{\'X-PhotoView\':\'usb\'}});if(!r.ok)throw Error();text.textContent=\'Stopping after the current disk operation…\'}catch{cancel.disabled=false;cancel.textContent=\'Retry cancel\'}};\n bar.hidden=false;bar.removeAttribute(\'value\');text.textContent=\'Preparing USB import…\';all.disabled=true;\n try{\n  while(true){\n   const response=await fetch(\'/api/usb/import-progress/\'+encodeURIComponent(x.job),{cache:\'no-store\'});\n   const state=await response.json();if(!response.ok)throw Error(state.detail||\'Could not read import progress. Check USB logs before retrying.\');\n   const fraction=state.bytes_total?Math.min(1,state.bytes_done/state.bytes_total):0;\n   const phase=state.stage===\'Copying\'?.3+.55*fraction:state.stage===\'Verifying\'?.85+.14*fraction:state.stage===\'Checking\'?.3*fraction:0;\n   if(state.total)bar.value=Math.min(99,100*(state.completed+phase)/state.total);else bar.removeAttribute(\'value\');\n   text.textContent=state.stage+\' · \'+state.completed+\' of \'+state.total+\' files\'+(state.file?\' · \'+state.file:\'\')+(state.bytes_total?\' · \'+(state.bytes_done/1048576).toFixed(1)+\' / \'+(state.bytes_total/1048576).toFixed(1)+\' MB\':\'\');\n   if(state.done){\n    finished=true;\n    if(state.error)throw Error(state.error);\n    if(!state.result.cancelled)bar.value=100;text.textContent=(state.result.cancelled?\'Cancelled · \':\'Finished · \')+state.result.added+\' imported · \'+state.result.duplicates+\' already in Images · \'+(state.result.failed||0)+\' failed\';\n    return state.result;\n   }\n   await new Promise(resolve=>setTimeout(resolve,500));\n  }\n }catch(error){text.textContent=error.message;throw error}\n finally{all.disabled=false;if(finished)cancel.hidden=true}\n}document.querySelector("#saveusb").onclick=()=>usbpost("/api/usb/config",{automatic:document.querySelector("#usbauto").checked}).then(x=>usbresult.textContent=x.automatic?"Automatic import enabled":"Automatic import disabled").catch(e=>usbresult.textContent=e.message);document.querySelector("#importusb").onclick=()=>{usbresult.textContent="Scanning mounted drives…";usbpost("/api/usb/import",{}).then(x=>{usbresult.textContent=x.drives.length?(x.cancelled?"Cancelled · ":"")+`Imported ${x.added} file(s) from ${x.drives.join(", ")}`:"No mounted USB drive was found";document.querySelector("#drive-refresh")?.click()}).catch(e=>usbresult.textContent=e.message)};</script>'
        body+='<h3>USB import log</h3><small>Latest 100 entries · Newest first · Updates every 5 seconds</small><div id="usb-log" tabindex="0" style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:330px;overflow:auto;padding:14px;margin-top:10px;background:var(--field);border-radius:10px;font:13px/1.8 monospace">Loading…</div>'
        usb=body+'</details><p><small>FAT and exFAT USB drives mount automatically in read-only mode. Every insertion checks Images for identical copies. Deleted photos can return if they are still on the drive. Supported: JPG, JPEG, PNG, BMP, MP4, HEIC, HEIF.</small></p>'
        body=upload_panel(u)
        body=import_tabs(body,usb,online=True,reviewer=u)
    elif section=='import':
        body=import_tabs(upload_panel(u),online=can_manage_media(u),reviewer=u if can_manage_media(u) else None)
    elif section=='display':
        pins=[(2,3),(3,5),(4,7),(14,8),(15,10),(17,11),(18,12),(27,13),(22,15),(23,16),(24,18),(10,19),(9,21),(25,22),(11,23),(8,24),(7,26),(5,29),(6,31),(12,32),(13,33),(19,35),(16,36),(26,37),(20,38),(21,40)]
        with connect() as db: sensor_cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key LIKE 'sensor_%'").fetchall()}
        pir=int(sensor_cfg.get('sensor_pir_gpio','17')); light=int(sensor_cfg.get('sensor_light_gpio','27'))
        def pin_options(selected): return ''.join(f'<option value="{bcm}" {"selected" if bcm==selected else ""}>GPIO{bcm} (physical pin {physical})</option>' for bcm,physical in pins)
        rows=''
        for i in range(20):
            y=152+i*15
            rows+=f'<circle cx="393" cy="{y}" r="5" fill="{"#3189d5" if next((p for b,p in pins if b==pir),-1)==2*i+1 else "#dfc24a"}"/><circle cx="411" cy="{y}" r="5" fill="{"#e6a52b" if next((p for b,p in pins if b==light),-1)==2*i+2 else "#dfc24a"}"/>'
        body='<h2>Raspberry Pi 5 Model B Rev 1.0</h2><p>GPIO wiring overview. Pin dropdowns use BCM GPIO numbers and show the matching physical header pin.</p>'
        body+='<div style="display:grid;grid-template-columns:minmax(500px,2fr) minmax(300px,1fr);gap:16px;align-items:stretch;max-width:1200px"><section style="background:#f4f5f2;color:#17222a;padding:14px;border-radius:14px;min-height:440px"><svg role="img" aria-label="Raspberry Pi 5 wired to PIR motion and digital light sensors" viewBox="0 0 980 470" style="width:100%;height:auto"><rect x="20" y="20" width="440" height="430" rx="30" fill="#13833d" stroke="#075429" stroke-width="8"/><text x="48" y="57" font-size="23" fill="white" font-weight="bold">Raspberry Pi 5 Model B</text><rect x="65" y="92" width="112" height="75" rx="8" fill="#8c989c"/><text x="77" y="187" fill="white" font-size="14">USB / LAN</text><rect x="205" y="122" width="150" height="142" rx="10" fill="#555e64"/><text x="225" y="193" fill="white" font-size="19">BCM2712</text><rect x="373" y="133" width="55" height="318" rx="5" fill="#15221a"/><text x="350" y="125" fill="white" font-size="13">40-pin</text>'
        body+='<g font-size="8" fill="white" text-anchor="middle">'+rows+'</g>'
        pir_phys=next(p for b,p in pins if b==pir); light_phys=next(p for b,p in pins if b==light)
        pir_y=152+((pir_phys-1)//2)*15; light_y=152+((light_phys-1)//2)*15
        body+=f'<path d="M393 {152} C500 90 605 92 694 98" stroke="#d42e2e" stroke-width="5" fill="none"/><path d="M411 {152+4*15} C515 218 620 205 694 192" stroke="#222" stroke-width="5" fill="none"/><path d="M{"393" if pir_phys%2 else "411"} {pir_y} C525 130 620 135 694 140" stroke="#3189d5" stroke-width="5" fill="none"/><path d="M393 152 C520 305 620 315 694 318" stroke="#d42e2e" stroke-width="5" fill="none"/><path d="M411 {152+4*15} C520 398 620 395 694 403" stroke="#222" stroke-width="5" fill="none"/><path d="M{"393" if light_phys%2 else "411"} {light_y} C540 360 625 360 694 362" stroke="#e6a52b" stroke-width="5" fill="none"/>'
        body+='<rect x="694" y="72" width="245" height="150" rx="12" fill="#edf2f4" stroke="#398ab4" stroke-width="4"/><circle cx="816" cy="130" r="45" fill="#f8fafb" stroke="#777" stroke-width="3"/><circle cx="816" cy="130" r="21" fill="#d9dddc"/><text x="750" y="213" font-size="18" fill="#17222a">PIR motion sensor</text><rect x="694" y="292" width="245" height="145" rx="12" fill="#edf2f4" stroke="#78a548" stroke-width="4"/><circle cx="816" cy="350" r="29" fill="#d7d7d0" stroke="#555" stroke-width="3"/><text x="736" y="429" font-size="18" fill="#17222a">Digital light module</text></svg><p>Wire key: red 3.3 V · black GND · blue PIR OUT · yellow light DO. Follow physical pin numbers printed beside the header.</p></section>'
        body+='<section style="background:#18202c;color:#f2f5f8;border:2px dashed #da3333;padding:16px;border-radius:8px"><h3 style="color:#39b9ff">PIR SENSOR</h3><p>3.3 V = physical pin 1<br>Ground = physical pin 9<br>PIR OUT = selected GPIO below</p><label>GPIO output <select id="pir-pin">'+pin_options(pir)+'</select></label><hr style="margin:24px 0;border-color:#b22"><h3 style="color:#39b9ff">LIGHT SENSOR</h3><p>3.3 V = physical pin 1<br>Ground = physical pin 9<br>Light DO = selected GPIO below</p><label>GPIO output <select id="light-pin">'+pin_options(light)+'</select></label><p><button id="savepins">Save GPIO selections</button></p><p id="pinresult"></p></section></div><p><b>Electrical safety:</b> GPIO inputs are 3.3 V only. Never apply 5 V to a GPIO. A bare photoresistor is analogue and needs an ADC; this diagram assumes a digital-output light sensor module.</p><script>document.querySelector("#savepins").onclick=async()=>{let r=await fetch("/api/sensors/gpio",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pir_gpio:document.querySelector("#pir-pin").value,light_gpio:document.querySelector("#light-pin").value})}),x=await r.json();document.querySelector("#pinresult").textContent=r.ok?"GPIO selections saved":"Could not save: "+x.detail;if(r.ok)location.reload()}</script>'
    elif section=='security' and u['role']=='Admin':
        with connect() as db: cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key LIKE 'web_%'").fetchall()}
        http_on=cfg.get('web_http','1')=='1'; https_on=cfg.get('web_https','0')=='1'; cert=(CERTS/'fullchain.pem').exists(); key=(CERTS/'privkey.pem').exists()
        with connect() as db: events=db.execute("SELECT at,action,detail FROM audit WHERE action LIKE 'web_%' OR action LIKE '%certificate%' OR action='self_signed_certificate_created' ORDER BY id DESC LIMIT 10").fetchall()
        body=timeout_panel(cfg.get('web_timeout_minutes','30'))+'<h2>Web access and TLS</h2><p>HTTP is available for local setup. HTTPS is recommended before using Google OAuth or sending credentials over a shared network.</p><label><input id="httpOn" type="checkbox" '+('checked' if http_on else '')+'> Enable HTTP (port 80)</label><br><label><input id="httpsOn" type="checkbox" '+('checked' if https_on else '')+'> Enable HTTPS (port 443)</label><p>Certificate: '+('Installed' if cert and key else 'Not installed')+'</p><button id="certgen">Generate local self-signed certificate</button> <button id="websave">Save web access settings</button><p id="tlsmsg"></p><h3>Upload certificate and private key</h3><input id="certfile" type="file" accept=".pem,.crt"><input id="keyfile" type="file" accept=".pem,.key"><button id="certupload">Upload certificate</button><p>A self-signed certificate encrypts traffic but browsers show a trust warning. For Google OAuth use a trusted certificate and a DNS hostname, not the Pi IP.</p><h3>HTTP / HTTPS activity and errors</h3><label>Show <select id="web-log-count"><option value="10" selected>Last 10 lines</option><option value="all">All lines</option></select></label><div id="weblog">'+(''.join(f'<p><small>{escape(format_timestamp(x["at"]))}</small> · <b>{escape(x["action"])}</b> · {escape(x["detail"])}</p>' for x in events) or '<p>No web access events recorded yet.</p>')+'</div><script>async function loadWebLog(){let all=document.querySelector("#web-log-count").value==="all",r=await fetch("/api/security/logs?all="+all),x=await r.json(),box=document.querySelector("#weblog");box.replaceChildren();if(!x.length){box.textContent="No web access events recorded yet.";return}for(let a of x){let p=document.createElement("p"),s=document.createElement("small"),b=document.createElement("b");s.textContent=a.at;b.textContent=a.action;p.append(s,document.createTextNode(" · "),b,document.createTextNode(" · "+a.detail));box.append(p)}}document.querySelector("#web-log-count").onchange=loadWebLog;document.querySelector("#certgen").onclick=async()=>{let r=await fetch("/api/security/certificate/self-signed",{method:"POST"}),x=await r.json();tlsmsg.textContent=r.ok?"Self-signed certificate created":"Certificate creation failed: "+x.detail;loadWebLog()};document.querySelector("#websave").onclick=async()=>{let r=await fetch("/api/security/protocols",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({http: httpOn.checked,https:httpsOn.checked})}),x=await r.json();tlsmsg.textContent=r.ok?"Web access settings applied; reload using the selected URL.":x.detail;loadWebLog()};document.querySelector("#certupload").onclick=async()=>{let c=certfile.files[0],k=keyfile.files[0];if(!c||!k){tlsmsg.textContent="Choose both certificate and private key";return}let f=new FormData();f.append("certificate",c);f.append("private_key",k);let r=await fetch("/api/security/certificate",{method:"POST",body:f}),x=await r.json();tlsmsg.textContent=r.ok?"Certificate installed":"Upload failed: "+x.detail;loadWebLog()}</script>'
    elif section=='time' and u['role']=='Admin':
        with connect() as db: cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key LIKE 'time_%'").fetchall()}
        with connect() as db: events=db.execute("SELECT at,action,detail FROM audit WHERE action LIKE 'time_%' ORDER BY id DESC LIMIT 10").fetchall()
        clock=current_time_status(); mode=cfg.get('time_mode','ntp'); servers=cfg.get('time_servers',clock['server'] if clock['server']!='Unknown' else 'pool.ntp.org')
        zone_options=''.join(f'<option value="{escape(z,quote=True)}" {"selected" if z==cfg.get("time_zone",clock["timezone"]) else ""}>{escape(z)}</option>' for z in sorted(available_timezones()) if not z.startswith(('posix/','right/')))
        local_value=clock['local'].strftime('%Y-%m-%dT%H:%M:%S')
        sync_text='NTP enabled and synchronized' if clock['ntp'] and clock['synced'] else 'NTP enabled; waiting for synchronization' if clock['ntp'] else 'NTP disabled; using manual time'
        dst_text='Daylight saving is active' if clock['dst'] else 'Daylight saving is not active'
        body='<h2>Clock status</h2><p><b>Current local time:</b> <time id="clock" data-time="'+escape(clock['local'].isoformat(),quote=True)+'">'+escape(clock['local'].strftime('%Y-%m-%d %H:%M:%S'))+'</time></p><p><b>Timezone:</b> '+escape(clock['timezone'])+' · '+dst_text+'</p><p><b>Synchronization:</b> '+sync_text+'</p><p><b>Current NTP server:</b> '+escape(clock['server'])+'</p><h3>Time settings</h3><p>Select NTP for automatic synchronization or Manual to set the clock yourself. Daylight saving follows the selected timezone automatically.</p><label>Time source <select id="time-mode"><option value="ntp" '+('selected' if mode=='ntp' else '')+'>Network time (NTP)</option><option value="manual" '+('selected' if mode=='manual' else '')+'>Manual</option></select></label><p><label>Timezone <select id="time-zone">'+zone_options+'</select></label></p><p><label>NTP server(s), separated by spaces or commas <input id="time-servers" style="width:min(520px,90vw)" value="'+escape(servers,quote=True)+'"></label><br><small>Leave blank to use the Pi’s configured default NTP sources.</small></p><p><label>Manual local date and time <input id="manual-time" type="datetime-local" step="1" value="'+local_value+'"></label></p><button id="apply-time">Apply time settings</button><p id="time-result"></p><h3>Recent time activity</h3><div id="time-log">'+(''.join(f'<p><small>{escape(format_timestamp(x["at"]))}</small> · <b>{escape(x["action"])}</b> · {escape(x["detail"])}</p>' for x in events) or '<p>No time changes recorded yet.</p>')+'</div><script>const tm=document.querySelector("#time-mode"),ms=document.querySelector("#manual-time"),ns=document.querySelector("#time-servers");function updateTimeInputs(){ms.disabled=tm.value!=="manual";ns.disabled=tm.value!=="ntp"}tm.onchange=updateTimeInputs;updateTimeInputs();document.querySelector("#apply-time").onclick=async()=>{let b=document.querySelector("#apply-time"),out=document.querySelector("#time-result");b.disabled=true;out.textContent="Applying time settings…";try{let r=await fetch("/api/time/apply",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mode:tm.value,timezone:document.querySelector("#time-zone").value,ntp_servers:ns.value,manual_time:ms.value})}),t=await r.text(),x;try{x=JSON.parse(t)}catch(e){throw Error("PhotoView returned a non-JSON response (HTTP "+r.status+").")};if(!r.ok)throw Error(x.detail||"Time settings failed");out.textContent=x.message;setTimeout(()=>location.reload(),1200)}catch(e){out.textContent=e.message}finally{b.disabled=false}};let base=new Date(document.querySelector("#clock").dataset.time),started=Date.now();setInterval(()=>{let d=new Date(base.getTime()+Date.now()-started);document.querySelector("#clock").textContent=d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0")+" "+String(d.getHours()).padStart(2,"0")+":"+String(d.getMinutes()).padStart(2,"0")+":"+String(d.getSeconds()).padStart(2,"0")},1000)</script>'
    elif section=='status':
        usage=shutil.disk_usage(ROOT)
        body='<h2>System health</h2><div style="display:flex;justify-content:space-between;align-items:flex-start;gap:24px;flex-wrap:wrap"><div><p>Health, storage and service status.</p>'+f'<p>Disk free: {usage.free//(1024**3)} GB of {usage.total//(1024**3)} GB</p>'+'</div><div>'+f'<p>App version: {BUILD_VERSION}</p><p>System service: <code>photoview.service</code></p><p>Media path: <code>{escape(str(MEDIA))}</code></p>'+'</div></div><h2>Activity log</h2>'+LOG_OPTIONS_HTML+'<a href="/api/log-download">Download activity log (CSV)</a><h3>Recent activity</h3><label>Show <select id="activity-count"><option value="false">Latest 20</option><option value="true">All entries</option></select></label><div id="activitylog"></div><script>async function loadActivity(){let all=document.querySelector("#activity-count").value==="true",r=await fetch("/api/activity/logs?all="+all+"&category="+encodeURIComponent(document.getElementById("log-filter-category").value)),x=await r.json(),box=document.querySelector("#activitylog");box.replaceChildren();let t=document.createElement("table");for(let a of window.filterPhotoViewLogRows(x)){let tr=document.createElement("tr");for(let v of [a.at,a.actor,a.action,a.detail]){let td=document.createElement("td");td.textContent=v;tr.append(td)}t.append(tr)}box.append(t)}document.querySelector("#activity-count").onchange=loadActivity;loadActivity();setInterval(()=>{if(!document.hidden)loadActivity()},5000);</script>'
        mail_state,mail_message=mailbox_status()
        body=body.replace('<p>Health, storage and service status.</p>','<p>Health, storage and service status.</p><p class="status-'+mail_state+'"><b>'+('✓ Email inbox connected' if mail_state=='ok' else '✕ Email inbox check failed' if mail_state=='error' else '○ Email inbox not checked')+'</b> · '+escape(mail_message)+'</p>')
    elif section=='playback' and not can_manage_media(u):
        config,_,items=playback_items()
        body='<h2>Playback settings</h2><p>Read-only settings for the local slideshow.</p><p>Selected folders: '+escape(', '.join('(Root)' if x=='__root__' else x for x in config['folders']) or 'None')+'</p><p>Order: '+('Shuffle' if config['shuffle'] else 'In order')+' · Slide duration: '+str(config['interval'])+' seconds · Transition: '+escape(config['transition'])+'</p><p>'+str(len(items))+' playable items. Photo managers and administrators can change these settings.</p>'
        body=playback_tabs(body,'<h2>Background music</h2><p>Photo managers and administrators manage background music.</p>')
    elif section=='playback' and can_manage_media(u):
        config,available,_=playback_items()
        folder_rows=''.join('<label style="display:inline-flex;align-items:center;gap:8px;margin:6px 14px 6px 0"><input class="play-folder" type="checkbox" value="'+escape(name,quote=True)+'" '+('checked' if name in config['folders'] else '')+'>'+escape('(Root)' if name=='__root__' else name)+'</label>' for name in available) or '<p>No media folders are available. Approve or upload images in Images first.</p>'
        def size_options(key):
            return ''.join(f'<option value="{size}" {"selected" if config.get(key,"medium")==size else ""}>{label}</option>' for size,label in [('small','Small'),('medium','Medium'),('large','Large'),('xl','Extra large')])
        order_options=''.join(f'<option value="{key}" {"selected" if key==current_order(config) else ""}>{label}</option>' for key,label in ORDER_OPTIONS.items())
        clock_options=''.join(f'<option value="{key}" {"selected" if config.get("clock_format")==key or config.get("clock_format","off")=="off" and key=="24" else ""}>{label}</option>' for key,label in [('12','12-hour (7:05 PM)'),('24','24-hour (19:05)')])
        corners=''.join(f'<label><input type="radio" name="clock-corner" value="{key}" {"checked" if config.get("clock_corner","top-right")==key else ""}>{label}</label>' for key,label in CLOCK_CORNERS.items())
        effects=''.join(f'<option value="{x}" {"selected" if config["transition"]==x else ""}>{label}</option>' for x,label in TRANSITIONS)
        body='''<style>
#play-options{container-type:inline-size}
#play-options .play-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:14px;margin:10px 0}
#play-options label{margin:0;display:flex;gap:7px;align-items:center}
#play-options label:has(select),#play-options label:has(input[type=number]){display:grid;gap:6px;min-width:0}
#play-options select,#play-options input[type=number]{width:100%;min-width:0;box-sizing:border-box}
#play-options .play-checks{display:flex;flex-wrap:wrap;gap:8px 22px;margin:12px 0}
#play-options h3{margin:0 0 10px}
#play-options .play-group{padding:18px 0;border-top:1px solid var(--line);margin-top:16px}
#play-options .time-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(255px,34%);align-items:center;gap:20px}
#play-options .time-grid .play-row{grid-template-columns:1fr 1fr;align-items:end}
#play-options .date-options{display:grid;gap:10px}
#play-options .date-options label{padding:10px 12px;min-height:44px;border:1px solid var(--line);border-radius:9px;background:var(--field);white-space:normal}
#play-options .date-options input{margin:0;width:18px;height:18px;flex:none}
#play-options fieldset{margin:0;padding:0;border:none;min-width:0}
#play-options legend{padding:0;margin-bottom:7px}
#play-options .corners{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:10px;background:var(--field);border:1px solid var(--line);border-radius:14px}
#play-options .corners label{font-size:14px;cursor:pointer;padding:10px 5px;justify-content:center;border-radius:8px;border:1px solid transparent}
#play-options .corners input{accent-color:var(--accent);margin:0}
#play-options .corners label:has(:checked){background:var(--wash);border-color:var(--accent);color:var(--accent);font-weight:600}
#play-options :disabled{opacity:.55}
@container (max-width:720px){#play-options .time-grid{grid-template-columns:1fr;gap:8px}}
@container (max-width:390px){#play-options .time-grid .play-row{grid-template-columns:1fr}#play-options .corners{gap:4px;padding:4px}#play-options .corners label{font-size:12px;padding:9px 2px}}
</style>'''+f'''<div id="play-options"><h2>Playback settings</h2>
<h3>Folders included</h3><div>{folder_rows}</div>
<div class="play-group"><h3>Order and timing</h3>
<div class="play-row">
<label>Slideshow order<select id="slide-order">{order_options}</select></label>
<label>Slide duration (seconds)<input id="interval" type="number" min="3" max="86400" value="{int(config['interval'])}"></label>
<label>Transition<select id="transition">{effects}</select></label></div>
<div class="play-checks"><label><input type="checkbox" id="show-year" {"checked" if config.get("show_year") else ""}> Show year on each slide</label>
<label><input id="include-approved" type="checkbox" {"checked" if config['include_approved'] else ""}> Automatically include newly approved photos and videos in the slideshow</label>
<label><input id="video-muted" type="checkbox" {"checked" if config['video_muted'] else ""}> Mute videos set to Default in preview and playback</label></div>
<small>Photo dates use the camera timestamp, then the filename or file date. Recently added uses the import date when available.</small></div>
<div class="play-group"><h3>Image quality</h3>
<label>Playback and preview <select id="image-quality">
<option value="standard" {"selected" if config["image_quality"]=="standard" else ""}>Standard · 720p · JPEG 85</option>
<option value="high" {"selected" if config["image_quality"]=="high" else ""}>High · 1080p · JPEG 95</option>
<option value="original" {"selected" if config["image_quality"]=="original" else ""}>Original · Full resolution</option>
</select></label></div>
<div class="play-group"><h3>HDMI time and date</h3>
<div class="time-grid"><div><div class="play-row">
<label>Time format<select id="hdmi-clock">{clock_options}</select></label>
<label>Time size<select id="clock-size">{size_options('clock_size')}</select></label></div>
<div class="play-row"><div class="date-options"><label><input type="checkbox" id="show-time" {"checked" if config.get("show_time",config.get("clock_format") in ("12","24")) else ""}> Show time</label>
<label><input type="checkbox" id="show-day" {"checked" if config.get("show_day",config.get("show_date")) else ""}> Show day</label>
<label><input type="checkbox" id="show-date" {"checked" if config.get("show_date") else ""}> Show date</label>
<label><input type="checkbox" id="clock-background" {"checked" if config.get("clock_background",True) else ""}> Show time/date background</label></div>
<label>Date size<select id="date-size">{size_options('date_size')}</select></label></div></div>
<fieldset><legend>Screen corner</legend><div class="corners">{corners}</div></fieldset></div>
<small>Day and date appear below the time. Each option can be shown independently.</small></div></div>'''
        body+='''<script>
(()=>{
 const field=id=>document.getElementById(id);
 function syncSizes(){
  field('clock-size').disabled=!field('show-time').checked;
  field('hdmi-clock').disabled=!field('show-time').checked;
  field('date-size').disabled=!field('show-date').checked&&!field('show-day').checked
 }
 for(const id of ['show-time','hdmi-clock','show-day','show-date'])field(id).onchange=syncSizes;
 syncSizes()
})();
</script>'''
        body+=PLAYBACK_AUTOSAVE_HTML
        body=playback_tabs(body,music_panel())
    elif section=='preview':
        config,_,_=playback_items()
        metadata_labels={'all':'All available metadata','filename':'File name','capture':'Capture date','dimensions':'Dimensions','camera':'Camera','lens':'Lens','exposure':'Exposure details','gps':'GPS location','file_size':'File size','duration':'Video duration','video_codec':'Video codec','frame_rate':'Frame rate'}
        overlay_controls=''.join(f'<label style="display:inline-block;margin:4px 10px 4px 0"><input class="overlay-field" type="checkbox" value="{key}" {"checked" if key in config["overlay_fields"] else ""} {"disabled" if u["role"]!="Admin" else ""}>{label}</label>' for key,label in metadata_labels.items())
        body='<h2>Display preview</h2><p>Follow the Pi display or browse without changing HDMI playback.</p><p><strong class="status-ok" id="live-label">Connecting to HDMI…</strong> <button id="follow-hdmi" hidden>Return to live</button></p><div style="width:min(100%,1000px);aspect-ratio:16/9;background:#080b12;border:1px solid #394456;border-radius:12px;position:relative;overflow:hidden;display:grid;place-items:center"><img id="slide-a" alt="" style="position:absolute;inset:0;width:100%;height:100%;object-fit:contain;opacity:0;transition:opacity .8s"><img id="slide-b" alt="" style="position:absolute;inset:0;width:100%;height:100%;object-fit:contain;opacity:0;transition:opacity .8s"><video id="preview-video" controls playsinline style="display:none;position:absolute;inset:0;z-index:3;width:100%;height:100%;min-width:0;min-height:0;object-fit:contain;object-position:center;background:#080b12"></video><p id="preview-empty" style="position:relative;color:#a7b6cb">Loading the selected media…</p></div><p id="preview-caption"></p><button id="prev-slide">Previous</button> <button id="toggle-play">Pause</button> <button id="next-slide">Next</button> <button id="remove-slide" '+('' if can_manage_media(u) else 'disabled title="Admin access required"')+'>Remove from playlist</button> <button id="reload-playlist">Refresh playlist</button><p id="preview-status" role="status"></p><p><a href="/playback">Open Playback settings</a></p><script>(()=>{let items=[],cfg={},index=-1,playing=true,active=0,timer=null;const a=document.querySelector("#slide-a"),b=document.querySelector("#slide-b"),v=document.querySelector("#preview-video"),empty=document.querySelector("#preview-empty"),caption=document.querySelector("#preview-caption"),status=document.querySelector("#preview-status");const canRemoveNormal=!document.getElementById("remove-slide").disabled;let live=true,slide="",busy=false,playlist="",wantedTime=0; const follow=document.getElementById("follow-hdmi"),indicator=document.getElementById("live-label"); ONLINE_PREVIEW_CODE function mode(on){  if(on)onlinePreview.clear();if(!on)window.celebrate(null);live=on;slide="";stopTimer();  follow.hidden=on;indicator.textContent=on?"Connecting to HDMI…":"Browsing independently";  v.controls=!on;  if(on){playing=true;document.querySelector("#toggle-play").textContent="Pause";syncDisplay()} } for(const id of ["next-slide","prev-slide","toggle-play"])document.getElementById(id).addEventListener("click",()=>mode(false),true); picker.addEventListener("change",()=>mode(false),true); follow.onclick=()=>mode(true); async function syncDisplay(){  if(!live||busy||document.hidden)return;  busy=true;  try{  const start=performance.now(),r=await fetch("/api/playback/now",{cache:"no-store"});  if(r.status===401){location.replace("/account/login");return}  if(!r.ok)throw Error();  const state=await r.json();  if(!live)return;  if(!state.live||!state.online)onlinePreview.clear();if(!state.live){window.celebrate(null);indicator.textContent="Waiting for HDMI…";return}  if(state.birthday){v.pause();window.celebrate(state.birthday,false);caption.textContent=state.birthday.edition?"News · "+state.birthday.edition:(state.birthday.kind==="anniversary"?"Happy Anniversary ":state.birthday.kind==="other"?"Celebrating ":"Happy Birthday ")+state.birthday.name+"!";indicator.textContent="● Live on HDMI";slide="";index=-1;return}window.celebrate(null);if(state.playlist!==playlist){await load();return}  if(!state.path){indicator.textContent="No media on HDMI";return}  if(state.online){slide="";index=items.findIndex(x=>x.path===state.path);picker.value=String(index);onlinePreview.showVideo({...state.online,slide:state.slide},true);indicator.textContent="Online video on HDMI";return}  const n=items.findIndex(x=>x.path===state.path);  if(n<0){indicator.textContent="Updating playlist…";return}  indicator.textContent="● Live on HDMI"+(state.year?" · "+state.year:"");  wantedTime=(state.position||0)+(performance.now()-start)/2000;  if(state.slide!==slide||n!==index){   slide=state.slide;show(n,state.effect);  }else if(state.position!==null&&v.readyState>=1&&Math.abs(v.currentTime-wantedTime)>.65){   v.currentTime=wantedTime;  }  }catch{onlinePreview.clear();indicator.textContent="Reconnecting to HDMI…"}finally{busy=false} } v.addEventListener("loadedmetadata",()=>{if(live&&wantedTime>0)v.currentTime=wantedTime}); document.addEventListener("visibilitychange",syncDisplay); setInterval(syncDisplay,500); function stopTimer(){if(timer){clearTimeout(timer);timer=null}}function url(item){return "/api/playback/media?path="+encodeURIComponent(item.path)+"&quality="+cfg.image_quality}function nextIndex(dir=1){if(cfg.shuffle&&!cfg.order_seed&&dir===1&&items.length>1){let n;do{n=Math.floor(Math.random()*items.length)}while(n===index);return n}return (index+dir+items.length)%items.length}function show(n,effect){onlinePreview.clear();if(!items.length){empty.style.display="block";empty.textContent="No approved media in the selected folders. Add or approve items, then adjust Playback settings.";caption.textContent="";status.textContent="No playable items";return}index=(n+items.length)%items.length;let item=items[index];empty.style.display="none";caption.textContent=(index+1)+" / "+items.length+" · "+item.name+" · "+item.folder;stopTimer();v.onended=null;v.onerror=null;if(item.kind==="youtube"){onlinePreview.showVideo(item,false);return}if(item.kind==="video"){a.style.opacity="0";b.style.opacity="0";v.parentElement.classList.add("has-video");v.style.display="block";v.controls=!live;v.muted=live||(item.muted??cfg.video_muted);v.src=url(item);v.load();if(playing)v.play().catch(()=>status.textContent="Press Play to start this video in the browser.");v.onended=()=>{if(!live&&playing)show(nextIndex())};v.onerror=()=>{status.textContent="Cannot play this MP4. Try H.264 with AAC audio.";if(playing)setTimeout(()=>{if(!live&&playing&&v.error)show(nextIndex())},2500)};status.textContent="Video · plays to end";return}v.pause();v.removeAttribute("src");v.load();v.parentElement.classList.remove("has-video");v.style.display="none";let incoming=active===0?b:a,outgoing=active===0?a:b;incoming.onload=()=>{if(items[index]!==item)return;window.changePhoto(incoming,outgoing,effect||cfg.transition);active=active===0?1:0;status.textContent=cfg.transition==="overlap"?"Image crossfade / overlap":"Image preview"};incoming.onerror=()=>{status.textContent="Could not load "+item.name};incoming.src=url(item);if(!live&&playing)timer=setTimeout(()=>show(nextIndex()),Math.max(3,Number(cfg.interval)||15)*1000)}async function load(){onlinePreview.clear();stopTimer();status.textContent="Loading playlist…";try{let r=await fetch("/api/playback/items"),x=await r.json();if(!r.ok)throw Error(x.detail||"Could not load media");items=x.items;picker.replaceChildren();items.forEach((it,i)=>picker.add(new Option(it.name,String(i))));cfg=x.settings;const seasonal=cfg._seasonal?.mode;document.getElementById("remove-slide").disabled=!canRemoveNormal||(seasonal&&seasonal!=="normal");document.getElementById("remove-slide").title=seasonal&&seasonal!=="normal"?"Edit seasonal selections in Events; normal playback remains saved separately.":"Remove from normal playlist";index=-1;active=0;if(!items.length){playlist=x.playlist;v.pause();v.parentElement.classList.remove("has-video");v.style.display="none";a.style.opacity=b.style.opacity="0";show(0);return}if(live){playlist=x.playlist;slide="";setTimeout(syncDisplay,0);return}show(0);status.textContent=items.length+" playable item(s) · "+(cfg.shuffle?"shuffle":"in order")+" · "+cfg.interval+" second slides"}catch(e){empty.style.display="block";empty.textContent=e.message;status.textContent=e.message}}document.querySelector("#next-slide").onclick=()=>{if(items.length)show(nextIndex())};document.querySelector("#prev-slide").onclick=()=>{if(items.length)show(nextIndex(-1))};document.querySelector("#toggle-play").onclick=()=>{playing=!playing;document.querySelector("#toggle-play").textContent=playing?"Pause":"Play";if(playing){if(v.style.display==="block")v.play().catch(()=>{});else if(items.length)timer=setTimeout(()=>show(nextIndex()),Math.max(3,Number(cfg.interval)||15)*1000)}else{stopTimer();v.pause()}};document.querySelector("#remove-slide").onclick=async()=>{if(index<0||!items[index])return;let removed=items[index],remaining=items.filter((it,i)=>i!==index&&it.kind!=="youtube"),settings={...cfg,items:remaining.map(x=>x.path)};status.textContent="Removing "+removed.name+" from playlist…";try{let r=await fetch("/api/playback/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(settings)}),x=await r.json();if(!r.ok)throw Error(x.detail||"Could not update playlist");status.textContent=removed.name+" removed from the playlist. The database file is unchanged.";await load()}catch(e){status.textContent=e.message}};document.querySelector("#reload-playlist").onclick=load;load()})()</script>'
        body=body.replace('<p id="preview-caption"></p>','<p id="preview-caption"></p><label>Jump to item <select id="pick-item"><option>Loading…</option></select></label>')
        body=body.replace('const a=document.querySelector("#slide-a")','const picker=document.querySelector("#pick-item"),a=document.querySelector("#slide-a")')
        body=body.replace('index=(n+items.length)%items.length;let item=items[index]','index=(n+items.length)%items.length;picker.value=String(index);let item=items[index]')
        body=body.replace('items=x.items;cfg=x.settings;index=-1;active=0;if(!items.length)','items=x.items;cfg=x.settings;index=-1;active=0;picker.replaceChildren();items.forEach((item,i)=>{let o=document.createElement("option");o.value=String(i);o.textContent=(i+1)+" · "+item.name+" · "+item.folder;picker.append(o)});if(!items.length)')
        body=body.replace('document.querySelector("#reload-playlist").onclick=load;load()','picker.onchange=()=>show(Number(picker.value));document.querySelector("#reload-playlist").onclick=load;load()')
        body=body.replace('</video><p id="preview-empty"','</video><div id="metadata-overlay" style="position:absolute;left:2%;bottom:2%;z-index:5;max-width:78%;padding:10px 14px;border-radius:9px;background:#080a0ed9;color:#fff;font-size:clamp(12px,1.4vw,18px);line-height:1.45;white-space:pre-line;pointer-events:none"></div><p id="preview-empty"')
        overlay_html='<details class="database-tools"><summary>Metadata overlay</summary><p><label><input id="overlay-enabled" type="checkbox" '+('checked' if config['overlay_enabled'] else '')+' '+('disabled' if not can_manage_media(u) else '')+'> Show selected metadata on the photo or video</label></p>'+overlay_controls+'<p><button id="save-overlay" '+('disabled' if not can_manage_media(u) else '')+'>Save overlay settings</button> <span id="overlay-result"></span></p></details>'
        body=body.replace('<p id="preview-status" role="status"></p>','<p id="preview-status" role="status"></p>'+overlay_html)
        body=body.replace('let item=items[index];empty.style','let item=items[index];window.renderPhotoMetadata?.(item.path);empty.style')
        body+='<script>(()=>{let sequence=0,currentPath="";window.renderPhotoMetadata=async path=>{currentPath=path;let box=document.querySelector("#metadata-overlay"),enabled=document.querySelector("#overlay-enabled").checked,selected=[...document.querySelectorAll(".overlay-field:checked")].map(x=>x.value),token=++sequence;if(!enabled||!selected.length){box.hidden=true;return}box.hidden=false;box.textContent="Loading metadata…";try{let r=await fetch("/api/database/metadata?path="+encodeURIComponent(path)),data=await r.json();if(!r.ok)throw Error(data.detail||"Could not read metadata");if(token!==sequence)return;let values={filename:data.filename,capture:data.DateTimeOriginal||data.DateTimeDigitized||data.creation_time,dimensions:data.dimensions,camera:[data.Make,data.Model].filter(Boolean).join(" "),lens:data.LensModel,exposure:[data.ExposureTime&&("Exposure "+data.ExposureTime),data.FNumber&&("F-number "+data.FNumber),data.ISOSpeedRatings&&("ISO "+data.ISOSpeedRatings),data.FocalLength&&("Focal length "+data.FocalLength)].filter(Boolean).join(" · "),gps:data["GPS coordinates"],file_size:data.size_bytes?((data.size_bytes/1048576).toFixed(2)+" MB"):null,duration:data.duration,video_codec:data.video_codec,frame_rate:data.frame_rate};let lines=[];if(selected.includes("all"))lines=Object.entries(data).filter(([k])=>k!=="metadata_note").map(([k,v])=>k+": "+v);else for(let field of selected)if(values[field])lines.push(values[field]);box.textContent=lines.join(" · ")||"No selected metadata is available for this file."}catch(e){if(token===sequence)box.textContent=e.message}};let button=document.querySelector("#save-overlay");if(button)button.onclick=async()=>{let r=await fetch("/api/preview/overlay",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:document.querySelector("#overlay-enabled").checked,fields:[...document.querySelectorAll(".overlay-field:checked")].map(x=>x.value)})}),x=await r.json();document.querySelector("#overlay-result").textContent=r.ok?"Overlay settings saved.":(x.detail||"Could not save overlay settings");if(r.ok&&currentPath)window.renderPhotoMetadata(currentPath)}})()</script>'
    else: body+='<p>This feature is planned and not implemented yet.</p>'
    if section=='preview' and not u['must_change']:
        body=body.replace('ONLINE_PREVIEW_CODE',ONLINE_PREVIEW_JS)
        body=PHOTO_EFFECTS+PHOTO_NAMES+body.replace('<div style="width:min(100%,1000px);aspect-ratio:16/9;', '<div class="people-layout"><div id="preview-stage" style="width:min(100%,1000px);aspect-ratio:16/9;',1)
        body=body.replace('<p id="preview-caption">',PHOTO_ASIDE+'</div><p id="preview-caption">',1)
        body=body.replace('function mode(on){','window.holdForReview=()=>{mode(false);stopTimer();playing=false;document.querySelector("#toggle-play").textContent="Play"};function mode(on){',1)
        body=body.replace('window.renderPhotoMetadata?.(item.path);','window.photoNames(item.kind==="image"?item.path:null);if(item.kind!=="youtube")window.renderPhotoMetadata?.(item.path);')
        body=body.replace('window.celebrate(state.birthday,false);','window.photoNames(null);window.celebrate(state.birthday,false);').replace('if(!items.length){empty.style','if(!items.length){window.photoNames(null);empty.style')
        body=body.replace('<img id="slide-a"',BIRTHDAY_VIEW+'<img id="slide-a"',1)
    if section=='people' and u['role']=='Admin' and not u['must_change']:
        body+=DETAIL_FORM
    if section=='status':body=body.replace('<div id="activitylog">',ACTIVITY_FILTER_HTML+'<div id="activitylog">')
    if section in ('display','status') and u['role']=='Admin':body=DISPLAY_HEALTH_PANEL+body
    if section in ('people','preview') and u['role']=='Admin' and not u['must_change']:body+=FACE_UI
    return HTMLResponse(page(title,body,u))

hdmi_state={}

@app.post('/api/display/now')
async def hdmi_report(request:Request):
    if request.client.host not in ('127.0.0.1','::1') or request.headers.get('x-photoview-player')!='1':
        raise HTTPException(403)
    data=await request.json()
    global hdmi_state
    hdmi_state=dict(online=data.get('online'),effect=data.get('effect'),path=data.get('path'),slide=data.get('slide'),position=data.get('position'),playlist=data.get('playlist'),year=data.get('year'),birthday=data.get('birthday'),seen=time.monotonic())
    if 'display_health_report' in globals():
        try:display_health_report(data)
        except Exception:health.exception('Could not record player heartbeat')
    return {'ok':True}

@app.get('/api/playback/now')
def hdmi_current(u=Depends(current_user)):
    state=hdmi_state
    age=time.monotonic()-state.get('seen',0)
    if not state or age>5: return {'live':False}
    return dict(live=True,online=state.get('online'),effect=state.get('effect'),path=state['path'],slide=state['slide'],playlist=state['playlist'],year=state.get('year'),birthday=state.get('birthday'),
                position=None if state['position'] is None else state['position']+age)

def playlist_id(items):
    return sha256(json.dumps([x['path'] for x in items]).encode()).hexdigest()[:16]

def live_playlist_id(items,config):
    ident=playlist_id(items)+'-'+config.get('image_quality','standard')
    seasonal=config.get('_seasonal',{})
    if seasonal.get('mode') in ('mix','takeover'):
        ident+='-'+sha256(json.dumps(seasonal,sort_keys=True).encode()).hexdigest()[:10]
    online=[x for x in items if x.get('kind')=='youtube']
    if online:ident+='-'+sha256(json.dumps(online,sort_keys=True).encode()).hexdigest()[:12]
    return ident


@app.get('/api/display/startup')
def display_startup(request:Request):
    import socket
    if request.client.host not in ('127.0.0.1','::1'):
        raise HTTPException(403)
    addresses={}
    for name,values in interface_ips().items():
        for value in values.split(', '):
            try:ip=ipaddress.IPv4Address(value)
            except ValueError:continue
            if not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast):
                addresses[name]=str(ip)
                break
    try:boot=sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()[:16]
    except OSError:boot=PLAYER_BOOT
    return dict(boot=boot,hostname=socket.gethostname(),version=BUILD_VERSION,addresses=addresses)


@app.get('/api/display/player',response_class=HTMLResponse)
def display_player():
    return HTMLResponse('''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>PhotoView display</title><style>*{box-sizing:border-box;cursor:none!important}html,body{margin:0;width:100%;height:100%;background:#000;color:#fff;overflow:hidden;font:16px system-ui}.stage{width:100vw;height:100vh;display:grid;place-items:center;position:relative}.stage img,.stage video{width:100%;height:100%;object-fit:contain;position:absolute;inset:0}.stage img{opacity:0;transition:opacity .8s}.message{position:relative;padding:18px;background:#111c;border-radius:12px}</style></head><body><div id="clock-panel" hidden style="position:fixed;right:3vw;top:4vh;z-index:19;background:#080f19bf;color:white;padding:.18em .52em;border-radius:.3em;font:600 clamp(18px,2.6vw,68px)/1.3 system-ui;font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right"><time id="clock-badge" hidden></time><div id="date-line" hidden style="font-weight:500"></div></div><div id="year-badge" hidden style="position:fixed;right:3vw;bottom:4vh;z-index:12;background:#080f19bf;color:white;padding:.18em .52em;border-radius:.3em;font:600 clamp(22px,3vw,72px)/1.3 system-ui"></div><aside id="startup-ip" hidden style="position:fixed;z-index:200;top:4vh;left:3vw;max-width:92vw;overflow-wrap:anywhere;background:#08111df2;border:1px solid #ffffff30;border-radius:16px;padding:1em 1.25em;color:#fff;font:500 clamp(16px,1.6vw,44px)/1.6 system-ui;box-shadow:0 8px 32px #0005;pointer-events:none"><b id="startup-build" style="color:#81e6d5"></b><div id="startup-host"></div><div id="startup-addresses"></div></aside>''' + PHOTO_EFFECTS + BIRTHDAY_VIEW + '''<main class="stage"><img id="first" alt=""><img id="second" alt=""><video id="movie" playsinline></video><div id="message" class="message">Waiting for PhotoView media…</div></main><script>(()=>{let items=[],normalItems=[],cfg={},at=-1,layer=0,timer=null;const imgs=[document.querySelector('#first'),document.querySelector('#second')],movie=document.querySelector('#movie'),message=document.querySelector('#message');const song=new Audio();
''' + DISPLAY_DIAGNOSTICS_JS + '''
let music={},remaining=[],current='',signature='',blocked=false,retrySong;
function localVideoSound(){
 if(movie.paused||movie.style.display==='none')return;
 const noTrack=movie.audioTracks?movie.audioTracks.length===0:movie.currentTime>0.8&&movie.webkitAudioDecodedByteCount===0;
 const audible=!movie.muted&&movie.volume>0&&!noTrack;
 if(audible!==blocked){blocked=audible;syncSong()}
}
movie.addEventListener('timeupdate',localVideoSound);
movie.addEventListener('volumechange',localVideoSound);
function syncSong(){
 if(blocked||!music.enabled||(!items.length&&!onlineVideo.snapshot())||!music.tracks.length){song.pause();return}
 if(!current){advanceSong();return}
 if(song.paused&&!song.ended&&!song.error)song.play().catch(()=>{});
}
function advanceSong(){
 clearTimeout(retrySong);
 if(!music.enabled||!music.tracks.length){current='';return}
 if(!remaining.length){
  remaining=music.tracks.map(t=>t.id);
  if(music.shuffle){
   for(let i=remaining.length-1;i>0;i--){
    const j=Math.floor(Math.random()*(i+1));
    [remaining[i],remaining[j]]=[remaining[j],remaining[i]];
   }
   if(remaining.length>1&&remaining[0]===current)remaining.push(remaining.shift());
  }
 }
 current=remaining.shift();
 song.src='/api/display/music/'+current;
 song.load();
 syncSong();
}
song.onended=advanceSong;
song.onerror=()=>{clearTimeout(retrySong);retrySong=setTimeout(advanceSong,3000)};
function setMusic(m){
 if(!m)return;
 const key=JSON.stringify([m.shuffle,m.tracks]);
 if(signature!==key){
  signature=key;remaining=[];
  if(!m.tracks.some(t=>t.id===current)){clearTimeout(retrySong);song.pause();current=''}
 }
 music=m;song.volume=m.volume/100;syncSong();
}
let playerBoot=null;let visible=null,serial=0,listId='',session=Date.now()+'-';
function report(){
 const position=visible?.kind==='video'?movie.currentTime:null;
 fetch('/api/display/now',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView-Player':'1'},body:JSON.stringify({online:visible?.kind==="youtube"?onlineVideo.snapshot():null,path:visible?.path,effect:visible?.effect,slide:session+serial,position,year:visible?.year,birthday:visible?.birthday,playlist:listId,health:displayHealthSnapshot()})}).catch(()=>{});
}
// Start independently of the slideshow, including an empty playlist.
(async function startupAddress(){
 const card=document.getElementById('startup-ip');
 let data;
 try{
  const response=await fetch('/api/display/startup',{cache:'no-store',signal:AbortSignal.timeout(5000)});
  if(response.ok)data=await response.json();
 }catch{}
 if(!data||!Object.keys(data.addresses).length){setTimeout(startupAddress,2000);return}
 const key='photoview-startup-'+data.boot;
 let until=0;
 try{until=Number(sessionStorage.getItem(key))}catch{}
 if(!until){
  until=Date.now()+15000;
  try{sessionStorage.setItem(key,String(until))}catch{}
 }
 if(until<=Date.now())return;
 document.getElementById('startup-build').textContent='PhotoView v'+data.version;
 document.getElementById('startup-host').textContent='Hostname: '+data.hostname;
 const lines=document.getElementById('startup-addresses');
 for(const [name,address] of Object.entries(data.addresses)){
  const line=document.createElement('div');
  line.textContent=(name==='eth0'?'Ethernet':'Wi-Fi')+' · '+address;
  lines.append(line);
 }
 card.hidden=false;
 setTimeout(()=>card.hidden=true,Math.min(15000,until-Date.now()));
})();
const clockBadge=document.getElementById('clock-badge');
const clockPanel=document.getElementById('clock-panel'),dateLine=document.getElementById('date-line');
const dateFormat=new Intl.DateTimeFormat('en-AU',{weekday:'long',day:'numeric',month:'long',year:'numeric'});
const dateOnlyFormat=new Intl.DateTimeFormat('en-AU',{day:'numeric',month:'long',year:'numeric'});
const dayOnlyFormat=new Intl.DateTimeFormat('en-AU',{weekday:'long'});
function clockDateText(config,now){
 const day=config.show_day??config.show_date,date=config.show_date;
 return date?(day?dateFormat:dateOnlyFormat).format(now):day?dayOnlyFormat.format(now):'';
}
function updateClock(){
 const format=cfg?.show_time===false?'off':cfg?.clock_format;
 clockBadge.hidden=format!=='12'&&format!=='24';
 dateLine.hidden=!(cfg?.show_day??cfg?.show_date)&&!cfg?.show_date;
 clockPanel.hidden=clockBadge.hidden&&dateLine.hidden;
 const boxed=cfg?.clock_background!==false;
 clockPanel.style.background=boxed?'#080f19bf':'transparent';
 clockPanel.style.textShadow=boxed?'none':'0 1px 4px #000,0 0 2px #000';
 const corner=clockPanel.hidden?'top-right':(cfg.clock_corner||'top-right');
 if(clockPanel.dataset.corner!==corner){
  clockPanel.dataset.corner=corner;
  const left=corner.endsWith('left'),bottom=corner.startsWith('bottom');
  Object.assign(clockPanel.style,{left:left?'3vw':'auto',right:left?'auto':'3vw',top:bottom?'auto':'4vh',bottom:bottom?'4vh':'auto',textAlign:left?'left':'right'});
  const year=document.getElementById('year-badge'),ip=document.getElementById('startup-ip');
  const flipYear=corner==='bottom-right',flipIP=corner==='top-left';
  year.style.left=flipYear?'3vw':'auto';year.style.right=flipYear?'auto':'3vw';
  ip.style.left=flipIP?'auto':'3vw';ip.style.right=flipIP?'3vw':'auto';
  note.style.top=bottom?'6%':'auto';note.style.bottom=bottom?'auto':'6%'
 }
 if(clockPanel.hidden)return;
 const now=new Date();
 clockPanel.style.fontSize=({small:'1.9vw',medium:'clamp(18px,2.6vw,68px)',large:'3.5vw',xl:'4.5vw'})[cfg.clock_size]||'2.6vw';
 dateLine.style.fontSize=({small:'1.15vw',medium:'1.55vw',large:'2vw',xl:'2.45vw'})[cfg.date_size]||'1.55vw';
 if(!dateLine.hidden){
  const dateText=clockDateText(cfg,now);
  if(dateLine.textContent!==dateText)dateLine.textContent=dateText
 }
 if(clockBadge.hidden)return;
 const hour=now.getHours(),minutes=String(now.getMinutes()).padStart(2,'0');
 const label=format==='12'?(hour%12||12)+':'+minutes+(hour<12?' AM':' PM'):String(hour).padStart(2,'0')+':'+minutes;
 if(clockBadge.textContent!==label)clockBadge.textContent=label
}
setInterval(updateClock,1000);
function showYear(item){
 const badge=document.getElementById('year-badge');
 badge.textContent=item?.year||'';badge.hidden=!badge.textContent;
}
function present(item){
 diagEvent('media_started',item.kind==='video'?'Video started':item.kind==='greeting'?'Greeting shown':'Photo shown',item.path||'');
 showYear(item);
 visible=item;showReminder();serial++;report()}
setInterval(report,1000);
let birthday=null,step=-1;
const note=document.createElement('aside');
note.style.cssText='position:fixed;bottom:6%;left:50%;transform:translateX(-50%);z-index:24;background:#10172eef;border:1px solid #ffda94;border-radius:1em;padding:.65em 1.25em;font:600 2.3vw system-ui;color:#fff5dc;max-width:85%;text-align:center;overflow-wrap:anywhere';
note.hidden=true;document.body.append(note);
let reminderPhotos=new Map(),fallback=[],lastNotice=0,noticeIndex=0,until=0,fallbackName='';
function showReminder(){
 const matches=visible?.kind==='image'?reminderPhotos.get(visible.path):null;
 const today=visible?.kind==='image'?birthday?.greetings?.[visible.path]:null;
 const label=matches?.join(', ')||(!today&&Date.now()<until?fallbackName:'');
 const lines=today?.map(name=>'🎉 Happy Birthday, '+name+'!')||[];
 if(label)lines.push('🎂 Birthday tomorrow · '+label);
 note.hidden=!visible||visible.kind==='greeting'||!lines.length;
 note.style.whiteSpace='pre-line';note.textContent=lines.join(String.fromCharCode(10));
}
function updateReminder(names,photos){
 reminderPhotos=new Map(Object.entries(photos||{}));
 const tagged=new Set([...reminderPhotos.values()].flat());
 const missing=(names||[]).filter(name=>!tagged.has(name));
 if(JSON.stringify(missing)!==JSON.stringify(fallback)){
  fallback=missing;lastNotice=noticeIndex=until=0;
 }
 showReminder();
}
setInterval(()=>{
 if(!fallback.length||Date.now()-lastNotice<900000||!visible||visible.kind==='greeting'||birthday?.greetings?.[visible.path]||reminderPhotos.has(visible.path))return;
 lastNotice=Date.now();until=lastNotice+12000;
 fallbackName=fallback[noticeIndex++%fallback.length];
 showReminder();setTimeout(showReminder,12010);
},15000);
''' + ONLINE_VIDEO_JS + '''
// Watch currentTime rather than browser waiting events: a decoder can hang silently.
function createVideoRecovery(now,onSkip,timeout=30000){
 let current=null;
 return {
  start(path){const token={path,position:0,advanced:now()};current=token;return token},
  stop(){current=null},
  isCurrent(token){return current===token},
  tick(video){
   const token=current;if(!token)return;
   const position=Number(video.currentTime),time=now();
   if(Number.isFinite(position)&&Math.abs(position-token.position)>.1){token.position=position;token.advanced=time}
   if(video.ended)return;
   if(time-token.advanced<timeout)return;
   current=null;onSkip(token.path,position,video.readyState);
  }
 }
}
const videoRecovery=createVideoRecovery(()=>performance.now(),(path,position,ready)=>{
 diagEvent('video_stalled_skipped','No video progress for 30 seconds; skipping · position='+position+' · ready='+ready,path);
 message.textContent='Video stopped responding. Skipping…';message.style.display='block';
 next();
});
setInterval(()=>videoRecovery.tick(movie),1000);
function next(){
 videoRecovery.stop();
 if(visible&&visible.kind!=='video')diagEvent('media_ended','Advancing from '+visible.kind,visible.path||'');
 if(timer){clearTimeout(timer);timer=null}
 if(onlineVideo.intercept())return;
 if(birthday){
  step=(step+1)%birthday.order.length;
  const slot=birthday.order[step];
  if(typeof slot==='object'||slot<0){
   const person=typeof slot==='object'?slot:birthday.people[-slot-1];
   movie.onplaying=movie.onended=movie.onerror=null;movie.pause();
   blocked=false;syncSong();message.style.display='none';
   note.hidden=true;window.celebrate(person,true);present({kind:'greeting',birthday:person});
   timer=setTimeout(next,person.clip?18000:person.edition?11000:8000);return
  }
  at=slot;
 }
 window.celebrate(null);
 if(!items.length){message.textContent='No approved media in selected Playback folders';message.style.display='block';return}if(!birthday)at=cfg.shuffle&&!cfg.order_seed&&items.length>1?Math.floor(Math.random()*items.length):(at+1)%items.length;let item=items[at],url='/api/display/media?path='+encodeURIComponent(item.path)+'&quality='+cfg.image_quality;message.style.display='none';if(timer){clearTimeout(timer);timer=null}movie.onplaying=null;movie.onerror=null;movie.onended=null;blocked=(item.kind==='video'||item.kind==='youtube')&&!(item.muted??cfg.video_muted);syncSong();if(item.kind==='youtube'){onlineVideo.playItem(item);return}if(item.kind==='video'){imgs.forEach(x=>x.style.opacity='0');movie.style.display='block';movie.muted=item.muted??cfg.video_muted;const attempt=videoRecovery.start(item.path);movie.onplaying=()=>{if(!videoRecovery.isCurrent(attempt))return;movie.onplaying=null;present(item)};movie.src=url;movie.load();movie.play().catch(e=>{if(!videoRecovery.isCurrent(attempt))return;diagEvent('video_play_rejected',e.name+': '+e.message,item.path);message.textContent='Waiting for video playback…';message.style.display='block'});movie.onended=()=>{if(videoRecovery.isCurrent(attempt))next()};movie.onerror=()=>{if(!videoRecovery.isCurrent(attempt))return;videoRecovery.stop();movie.onerror=null;blocked=false;syncSong();message.textContent='Cannot play this video. Skipping…';message.style.display='block';timer=setTimeout(next,2500)};return}movie.pause();movie.removeAttribute('src');movie.load();movie.style.display='none';let incoming=imgs[layer],outgoing=imgs[1-layer];incoming.onload=()=>{if(items[at]!==item||(birthday&&birthday.order[step]<0))return;present({...item,effect:window.changePhoto(incoming,outgoing,cfg.transition)});layer=1-layer};incoming.src=url;if(cfg.interval)timer=setTimeout(next,Math.max(3,Number(cfg.interval)||15)*1000)}async function start(){try{let r=await fetch('/api/display/items'),x=effectiveDisplay(await r.json());if(!r.ok)throw Error(x.detail||'Unable to load playback settings');diagEvent('playlist_recovered','Playback settings loaded');playerBoot=x.boot;items=x.items;listId=x.playlist;cfg=x.settings;onlineVideo.configure(x.online);updateClock();birthday=x.birthday;updateReminder(x.reminder,x.reminderPhotos);next();setMusic(x.music)}catch(e){diagEvent('playlist_error',e.message);message.textContent=e.message;message.style.display='block';setTimeout(start,10000)}}start();setInterval(async()=>{
 if(!cfg)return;
 try{
  const r=await fetch('/api/display/items',{cache:'no-store'});
  if(!r.ok){diagEvent('playlist_error','Settings poll HTTP '+r.status);return}
  const updated=effectiveDisplay(await r.json()),previousSeed=cfg.order_seed;
  if(playerBoot&&updated.boot!==playerBoot){location.reload();return}
  updateReminder(updated.reminder,updated.reminderPhotos);cfg=updated.settings;updateClock();setMusic(updated.music);
  if(onlineVideo.configure(updated.online)){birthday=updated.birthday;at=step=-1;items=updated.items;listId=updated.playlist;next();return}
  if(JSON.stringify(updated.birthday)!==JSON.stringify(birthday)){
    birthday=updated.birthday;step=-1;at=-1;items=updated.items;listId=updated.playlist;
    if(!items.length&&!birthday){location.reload();return}
    next();return
  }
  if(updated.playlist===listId){
   for(let i=0;i<items.length;i++){
    items[i].year=updated.items[i]?.year;
    if(items[i].kind==='video')items[i].muted=updated.items[i]?.muted??cfg.video_muted;
   }
   if(items[at]?.kind==='video'&&!movie.paused&&movie.style.display!=='none'){
    movie.muted=items[at].muted;localVideoSound()
   }
   showYear(visible)
  }
  if((cfg.order_seed&&cfg.order_seed!==previousSeed)||(updated.items.length&&updated.playlist!==listId)){
    items=updated.items;listId=updated.playlist;at=-1;step=-1;next();return
  }
  if(JSON.stringify(updated.items.map(x=>x.path))!==JSON.stringify(items.map(x=>x.path)))location.reload()
 }catch(e){diagEvent('playlist_error',e.message)}
},5000)})()</script></body></html>''')

@app.get('/database/view',response_class=HTMLResponse)
def database_view(path:str,u=Depends(current_user)):
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file() or target.suffix.lower() not in USB_TYPES:
        raise HTTPException(404,'Media file not found')
    media_url='/api/database/preview?path='+quote(target.relative_to(MEDIA.resolve()).as_posix(),safe='')
    title=escape(target.name)
    if target.suffix.lower()=='.mp4':
        viewer=f'<video class="media-viewer" controls playsinline preload="metadata"><source src="{media_url}" type="video/mp4">Your browser cannot play this video.</video>'
    elif target.suffix.lower() in ('.jpg','.jpeg','.png','.bmp','.heic','.heif'):
        viewer=f'<img class="media-viewer" src="{media_url}" alt="{escape(target.name,quote=True)}">'
    else:
        viewer='<p>This file type cannot be previewed by the browser. You can still open it from a compatible media app.</p>'
    metadata=media_metadata(target)
    details=''.join(f'<tr><th>{escape(str(key))}</th><td>{escape(str(value))}</td></tr>' for key,value in metadata.items())
    ranks={item['path']:i for i,item in enumerate(playback_items()[2])}
    files=[p.relative_to(MEDIA.resolve()).as_posix() for p in target.parent.iterdir()
           if p.is_file() and not p.is_symlink() and p.suffix.lower() in USB_TYPES]
    files.sort(key=lambda p:(ranks.get(p,len(ranks)),p.lower()))
    current=target.relative_to(MEDIA.resolve()).as_posix()
    i=files.index(current)
    prev=escape(files[i-1]) if i else ''
    following=escape(files[i+1]) if i+1<len(files) else ''
    body=f'<div id="full-photo" data-path="{escape(current)}" data-index="{i}" data-count="{len(files)}" data-prev="{prev}" data-next="{following}"><h2>{title}</h2>{viewer}</div><h3>Metadata</h3><table>{details}</table><p><a href="/database">Back to Images</a></p>'
    if target.suffix.lower()!='.mp4':
        body=PHOTO_NAMES+'<div class="people-layout">'+body.replace('</div><h3>Metadata','</div>'+PHOTO_ASIDE+'</div><h3>Metadata',1)+'<script>window.photoNames(document.getElementById("full-photo").dataset.path)</script>'
    if can_manage_media(u):
        body+=(FACE_UI if u['role']=='Admin' and target.suffix.lower()!='.mp4' else '')+(DETAIL_FORM if u['role']=='Admin' else DETAIL_FORM.replace("d('faces').hidden=only||","d('faces').hidden=true||"))+'''<script>
 const fullPhoto=document.getElementById('full-photo'),editDetails=document.createElement('button');
 editDetails.type='button';editDetails.textContent='Edit details';editDetails.id='preview-edit';
 fullPhoto.querySelector('h2').append(' ',editDetails);
 editDetails.onclick=()=>window.editPhoto(fullPhoto.dataset.path,x=>{
  window.publishPhotoEdit?.(x);
  if(x.path!==fullPhoto.dataset.path)location.replace('/database/view?path='+encodeURIComponent(x.path));
  else window.photoNames?.(x.path)
 });
 </script>'''
    return HTMLResponse(page('Images',body+image_navigation(u),u))

@app.get('/api/database/media')
def database_media(path:str,u=Depends(current_user)):
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file() or target.suffix.lower() not in USB_TYPES:
        raise HTTPException(404,'Media file not found')
    return FileResponse(target,media_type=mimetypes.guess_type(target.name)[0] or 'application/octet-stream',headers={'Cache-Control':'private, max-age=300','X-Content-Type-Options':'nosniff','Content-Disposition':'inline'})

from functools import lru_cache
thumbnail_slots=threading.BoundedSemaphore(1 if LOW_MEMORY else 2)

@lru_cache(maxsize=32 if LOW_MEMORY else 128)
def grid_thumbnail(target,revision):
    from PIL import Image, ImageOps
    from io import BytesIO
    with thumbnail_slots:
        if target.suffix.lower()=='.mp4':
            result=subprocess.run(['ffmpeg','-nostdin','-v','error','-protocol_whitelist','file','-threads','1','-i',str(target),'-frames:v','1','-vf','scale=480:480:force_original_aspect_ratio=decrease','-f','image2pipe','-vcodec','mjpeg','pipe:1'],capture_output=True,timeout=15)
            if not result.stdout: raise HTTPException(415,'No video preview available')
            return result.stdout
        source=browser_media(target).path if target.suffix.lower() in ('.heic','.heif') else target
        with Image.open(source) as image:
            image.draft('RGB',(480,480))
            image.thumbnail((480,480))
            out=BytesIO()
            ImageOps.exif_transpose(image).convert('RGB').save(out,'JPEG',quality=83)
            return out.getvalue()

def lightweight_photo(target,quality="standard"):
    """Bound browser decode memory; preserve the uploaded original."""
    from PIL import Image, ImageOps
    high=quality=='high'
    bounds=(1920,1080) if high else (1280,720)
    cache=ROOT/'display-cache'; cache.mkdir(exist_ok=True)
    stamp=target.stat()
    key=sha256(f'{target}:{stamp.st_mtime_ns}:{stamp.st_size}:{quality}-v2'.encode()).hexdigest()
    output=cache/(key+'.jpg')
    with thumbnail_slots:
        if not output.exists():
            if target.suffix.lower() in ('.heic','.heif'):
                raise HTTPException(415,'Use JPEG photos in Pi 3 mode.')
            temporary=cache/(key+'-'+token_urlsafe(6)+'.tmp')
            try:
                with Image.open(target) as image:
                    image.draft('RGB',bounds)
                    if image.width*image.height>20_000_000:
                        raise HTTPException(415,'Export this photo as a smaller JPEG for Pi 3 playback.')
                    profile=image.info.get('icc_profile') if image.mode=='RGB' else None
                    box=bounds[::-1] if image.getexif().get(274,1) in (5,6,7,8) else bounds
                    image.thumbnail(box,Image.Resampling.LANCZOS)
                    image=ImageOps.exif_transpose(image)
                    image.convert('RGB').save(temporary,'JPEG',quality=95 if high else 85,
                        subsampling=0 if high else 2,icc_profile=profile)
                os.replace(temporary,output)
                # Bound the derived cache on disk as photos change.
                old=sorted(cache.glob('*.jpg'),key=lambda p:p.stat().st_mtime,reverse=True)
                for stale in old[256:]:stale.unlink(missing_ok=True)
            except (OSError,Image.DecompressionBombError):
                raise HTTPException(415,'Unable to prepare this photo for Pi 3 playback.')
            finally:temporary.unlink(missing_ok=True)
    return FileResponse(output,media_type='image/jpeg',headers={'Cache-Control':'private, max-age=300'})

@app.get('/api/database/thumbnail')
def database_thumbnail(path:str,u=Depends(current_user)):
    from fastapi.responses import Response
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file() or target.suffix.lower() not in USB_TYPES:
        raise HTTPException(404,'Media file not found')
    stamp=target.stat()
    try:
        data=grid_thumbnail(target,(stamp.st_ino,stamp.st_mtime_ns,stamp.st_size))
    except (OSError,subprocess.TimeoutExpired):
        raise HTTPException(415,'No thumbnail available')
    return Response(data,media_type='image/jpeg',headers={'Cache-Control':'private, no-cache'})

@app.get('/api/database/preview')
def database_preview(path:str,u=Depends(current_user)):
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file() or target.suffix.lower() not in USB_TYPES:
        raise HTTPException(404,'Media file not found')
    return browser_media(target)

_heic_lock=threading.Lock()
def browser_media(target):
    if target.suffix.lower() in ('.heic','.heif'):
        converter=shutil.which('heif-convert')
        if not converter: raise HTTPException(415,'HEIC preview needs heif-convert on this Pi')
        cache=ROOT/'preview-cache'; cache.mkdir(exist_ok=True)
        rel=target.relative_to(MEDIA.resolve()).as_posix()
        key=sha256(f'{rel}:{target.stat().st_size}:{target.stat().st_mtime_ns}'.encode()).hexdigest()
        converted=cache/(f'database-{key}.png' if LOW_MEMORY else f'database-{key}.jpg')
        if LOW_MEMORY and not converted.is_file():
            import tempfile
            with _heic_lock:
                if not converted.is_file():
                    with tempfile.TemporaryDirectory(dir=cache) as tmp:
                        out=Path(tmp)/'photo.png'
                        try:
                            subprocess.run(['nice','-n','15','prlimit','--as=402653184','--fsize=67108864','--',converter,'--codec-threads','1','--tile-threads','1',str(target),str(out)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=60)
                        except subprocess.TimeoutExpired:raise HTTPException(504,'HEIC preview timed out')
                        if not out.exists():out=next(iter(sorted(Path(tmp).glob('photo-*.png'))),out)
                        if not out.exists() or not out.stat().st_size:raise HTTPException(415,'HEIC preview conversion failed')
                        os.replace(out,converted)
        if not converted.is_file():
            temporary=cache/f'database-{key}-{token_urlsafe(6)}.jpg'
            try:
                result=subprocess.run([converter,str(target),str(temporary)],capture_output=True,text=True,timeout=45)
                if result.returncode or not temporary.is_file(): raise HTTPException(415,'HEIC preview conversion failed')
                os.replace(temporary,converted)
            except subprocess.TimeoutExpired: raise HTTPException(504,'HEIC preview conversion took too long')
            finally:
                try: temporary.unlink(missing_ok=True)
                except Exception: pass
        return FileResponse(converted,media_type='image/png' if converted.suffix=='.png' else 'image/jpeg',headers={'Cache-Control':'private, max-age=300','X-Content-Type-Options':'nosniff','Content-Disposition':'inline'})
    return FileResponse(target,media_type=mimetypes.guess_type(target.name)[0] or 'application/octet-stream',headers={'Cache-Control':'private, max-age=300','X-Content-Type-Options':'nosniff','Content-Disposition':'inline'})

@app.get('/api/database/metadata')
def database_metadata(path:str,u=Depends(current_user)):
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file() or target.suffix.lower() not in USB_TYPES:
        raise HTTPException(404,'Media file not found')
    return media_metadata(target)

@app.post('/api/database/folder')
async def create_database_folder(req:Request,u=Depends(require_media_manager)):
    data=await req.json();name=str(data.get('name','')).strip()
    if not name or name in ('.','..') or len(name)>64 or any(ch in name for ch in '/\\') or any(ord(ch)<32 for ch in name):
        raise HTTPException(400,'Folder name must be 1–64 characters and cannot contain a path separator')
    if 'parent' in data:
        parent=str(data['parent']);relative=Path(parent)
        if relative.is_absolute() or '..' in relative.parts or chr(0) in parent or '\\' in parent:raise HTTPException(400,'Choose a valid folder location')
        base=MEDIA.resolve()
        for part in relative.parts:
            base=base/part
            if base.is_symlink() or not base.is_dir():raise HTTPException(400,'Choose an existing folder location')
        if not base.resolve().is_relative_to(MEDIA.resolve()):raise HTTPException(400,'Invalid folder location')
    else:
        owner=str(data.get('owner',''))
        if not re.fullmatch(r'[A-Za-z0-9._+-]{1,254}',owner):raise HTTPException(400,'Choose a valid user folder')
        with connect() as db:senders=[row['sender'] for row in db.execute('SELECT DISTINCT sender FROM submissions').fetchall()]
        if owner not in {safe_user_folder(sender) for sender in senders}:raise HTTPException(400,'Choose a folder belonging to a known user')
        base=(MEDIA/owner).resolve()
        if base.parent!=MEDIA.resolve():raise HTTPException(400,'Invalid user folder')
        base.mkdir(exist_ok=True)
    target=(base/name).resolve()
    if target.parent!=base: raise HTTPException(400,'Invalid folder name')
    try: target.mkdir()
    except FileExistsError: raise HTTPException(409,'That folder already exists')
    with connect() as db:album_created(target,db)
    audit(u['username'],'media_folder_created',target.relative_to(MEDIA.resolve()).as_posix())
    return {'ok':True,'path':target.relative_to(MEDIA.resolve()).as_posix()}


def folder_snapshot(folder):
    entries=[];files=[];dirs=[]
    def walk(base):
        if base.is_symlink() or base.is_mount() or not base.is_dir():raise HTTPException(409,'Cannot delete links or mounted drives.')
        dirs.append(base)
        entries.append((str(base.relative_to(folder)),face_revision(base)))
        for child in sorted(base.iterdir()):
            if child.is_symlink():raise HTTPException(409,'Folder contains a symbolic link.')
            if child.is_dir():walk(child)
            elif child.is_file() and child.suffix.lower() in USB_TYPES:
                files.append(child)
                entries.append((str(child.relative_to(folder)),face_revision(child)))
            else:raise HTTPException(409,'Folder contains non-media files. Nothing was deleted.')
    walk(folder)
    return sha256(json.dumps(entries).encode()).hexdigest(),files,dirs

@app.post('/api/database/delete-folder')
async def delete_folder(req:Request,u=Depends(require_media_manager)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='delete-folder':raise HTTPException(403)
    data=await req.json()
    path=data.get('path') if isinstance(data,dict) else None
    if not isinstance(path,str) or path=='__root__' or any(k in ('','.','..') for k in path.split('/')) or chr(92) in path or chr(0) in path:
        raise HTTPException(400,'Choose a folder inside Images.')
    folder=MEDIA
    for part in path.split('/'):
        folder=folder/part
        if folder.is_symlink() or folder.is_mount():raise HTTPException(400,'Invalid folder.')
    if not folder.is_dir() or not folder.resolve().is_relative_to(MEDIA.resolve()):raise HTTPException(404,'Folder not found.')
    if not usb_lock.acquire(False):raise HTTPException(409,'USB import is running. Try again after it finishes.')
    try:
        revision,files,dirs=folder_snapshot(folder)
        if data.get('action')=='inspect':return dict(revision=revision,files=len(files),folders=len(dirs)-1)
        if data.get('action')!='delete' or data.get('revision')!=revision:raise HTTPException(409,'Folder changed. Please review it again.')
        stage=ROOT/('.folder-delete-'+token_urlsafe(20))
        prefix=path+'/'
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            folder.rename(stage)
            try:
                check,staged_files,staged_dirs=folder_snapshot(stage)
                if check!=revision:raise HTTPException(409,'Folder changed. Please review it again.')
                db.execute('DELETE FROM album_priority WHERE path=? OR instr(path,?)=1',(path,prefix))
                for table in ('person_tags','face_boxes','scan_queue'):
                    db.execute(f'DELETE FROM {table} WHERE instr(path,?)=1',(prefix,))
                db.execute("DELETE FROM settings WHERE instr(key,?)=1",('video_audio:'+prefix,))
                db.execute("DELETE FROM submissions WHERE state='approved' AND instr(stored_name,?)=1",(prefix,))
                row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
                if row:
                    cfg=json.loads(row[0])
                    for key in ('manual_order','items','folders','new_albums'):
                        if isinstance(cfg.get(key),list):cfg[key]=[p for p in cfg[key] if p!=path and not p.startswith(prefix)]
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(cfg),))
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",(datetime.now(timezone.utc).isoformat(),u['username'],'folder_deleted',f'{path} · {len(files)} files'))
                db.commit()
            except Exception:
                stage.rename(folder)
                raise
        for f in staged_files:
            stamp=f.stat()
            raw=prefix+f.relative_to(stage).as_posix()
            cache_key=sha256(f'{raw}:{stamp.st_size}:{stamp.st_mtime_ns}'.encode()).hexdigest()
            f.unlink()
            (ROOT/'preview-cache'/f'database-{cache_key}.jpg').unlink(missing_ok=True)
        for directory in reversed(staged_dirs):directory.rmdir()
        return dict(deleted=path)
    finally:usb_lock.release()


@app.post('/api/database/delete')
async def delete_database_media(req:Request,u=Depends(require_media_manager)):
    if req.headers.get('x-photoview')!='delete':
        raise HTTPException(403,'Use the Images delete button')
    data=await req.json()
    raw=data.get('path') if isinstance(data,dict) else None
    if not isinstance(raw,str) or not raw or '\\' in raw or '\x00' in raw or any(x in ('','.','..') for x in raw.split('/')):
        raise HTTPException(400,'Invalid media path')
    target=MEDIA
    for part in raw.split('/'):
        target=target/part
        if target.is_symlink(): raise HTTPException(400,'Cannot delete symbolic links')
    if not target.is_file() or target.suffix.lower() not in USB_TYPES or not target.resolve().is_relative_to(MEDIA.resolve()):
        raise HTTPException(404,'File not found. Refresh Images.')
    stamp=target.stat()
    if data.get('revision')!=f'{stamp.st_ino}-{stamp.st_mtime_ns}-{stamp.st_size}':
        raise HTTPException(409,'File has changed. Refresh Images and check the file again.')
    key=sha256(f'{raw}:{stamp.st_size}:{stamp.st_mtime_ns}'.encode()).hexdigest()
    staged=target.with_name('.delete-'+token_urlsafe(18))
    target.rename(staged)
    try:
        with connect() as db:
            db.execute('DELETE FROM person_tags WHERE path=?',(raw,))
            db.execute('DELETE FROM face_boxes WHERE path=?',(raw,));db.execute('DELETE FROM photo_scans WHERE path=?',(raw,))
            db.execute('DELETE FROM scan_queue WHERE path=?',(raw,))
            db.execute("DELETE FROM settings WHERE key=?",('video_audio:'+raw,))
            db.execute("DELETE FROM submissions WHERE stored_name=? AND state='approved'",(raw,))
            row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
            if row:
                cfg=json.loads(row['value'])
                if raw in cfg.get('manual_order',[]):
                    cfg['manual_order'].remove(raw)
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(cfg),))
                if isinstance(cfg.get('items'),list) and raw in cfg['items']:
                    cfg['items']=[v for v in cfg['items'] if v!=raw]
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(cfg),))
    except Exception:
        staged.rename(target)
        raise
    staged.unlink()
    (ROOT/'preview-cache'/f'database-{key}.jpg').unlink(missing_ok=True)
    return {'deleted':raw}

@app.post('/api/database/move')
async def move_database_media(req:Request,u=Depends(require_media_manager)):
    data=await req.json(); raw_source=data.get('source'); raw_destination=data.get('destination')
    def safe_relative(value):
        if not isinstance(value,str) or not value or '\\' in value or '\x00' in value: return None
        rel=Path(value)
        if rel.is_absolute() or any(part in ('','.','..') for part in rel.parts): return None
        return rel
    source_rel=safe_relative(raw_source)
    if source_rel is None: raise HTTPException(400,'Choose a valid media file')
    source=MEDIA/source_rel
    cursor=MEDIA
    for part in source_rel.parts:
        cursor=cursor/part
        if cursor.is_symlink(): raise HTTPException(400,'Symbolic links cannot be moved')
    source=source.resolve()
    if not source.is_relative_to(MEDIA.resolve()) or not source.is_file() or source.suffix.lower() not in USB_TYPES:
        raise HTTPException(404,'Media file not found')
    if raw_destination=='__root__': raise HTTPException(400,'Choose a named folder')
    else:
        destination_rel=safe_relative(raw_destination)
        if destination_rel is None: raise HTTPException(400,'Choose a valid destination folder')
        destination=MEDIA/destination_rel
        cursor=MEDIA
        for part in destination_rel.parts:
            cursor=cursor/part
            if cursor.is_symlink(): raise HTTPException(400,'Symbolic link folders cannot be used as a destination')
        destination=destination.resolve()
    if not destination.is_relative_to(MEDIA.resolve()) or not destination.is_dir(): raise HTTPException(404,'Destination folder not found')
    if source.parent==destination: raise HTTPException(409,'That file is already in this folder')
    if data.get('revision')!=face_revision(source):raise HTTPException(409,'File changed. Refresh Images before moving.')
    target=unique_media_path(destination,source.name)
    old_rel=source.relative_to(MEDIA.resolve()).as_posix(); new_rel=target.relative_to(MEDIA.resolve()).as_posix()
    selected_before=[item['path'] for item in playback_items()[2]]
    shutil.move(str(source),str(target))
    try:
        with connect() as db:
            db.execute("UPDATE OR REPLACE settings SET key=? WHERE key=?",('video_audio:'+new_rel,'video_audio:'+old_rel))
            db.execute('UPDATE person_tags SET path=? WHERE path=?',(new_rel,old_rel))
            if 'seasonal_media_moved' in globals():seasonal_media_moved(db,old_rel,new_rel)
            db.execute('UPDATE face_boxes SET path=? WHERE path=?',(new_rel,old_rel));db.execute('UPDATE photo_scans SET path=? WHERE path=?',(new_rel,old_rel))
            db.execute('UPDATE scan_queue SET path=? WHERE path=?',(new_rel,old_rel))
            db.execute('UPDATE submissions SET stored_name=? WHERE stored_name=?',(new_rel,old_rel))
            row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
            if row:
                try: config=json.loads(row['value'])
                except Exception: config={}
                destination_top=new_rel.split('/')[0] if '/' in new_rel else '__root__'
                if old_rel in selected_before and destination_top not in config.get('folders',[]):
                    config['folders']=list(config.get('folders',[]))+[destination_top]
                    config['items']=[new_rel if item==old_rel else item for item in selected_before]
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(config),))
                elif old_rel not in selected_before and config.get('items') is None and destination_top in config.get('folders',[]):
                    config['items']=selected_before
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(config),))
                if old_rel in config.get('manual_order',[]):
                    config['manual_order']=[new_rel if x==old_rel else x for x in config['manual_order']]
                    db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(config),))
                if isinstance(config.get('items'),list) and old_rel in config['items']:
                    config['items']=[new_rel if item==old_rel else item for item in config['items']]
                    db.execute('UPDATE settings SET value=? WHERE key=?',(json.dumps(config),'playback_config'))
    except Exception:
        try: shutil.move(str(target),str(source))
        except Exception: pass
        raise HTTPException(500,'File was moved on disk but the database update failed; check system status logs')
    shown_destination=target.parent.relative_to(MEDIA.resolve()).as_posix() or '(Root)'
    audit(u['username'],'media_file_moved',f'{old_rel} → {new_rel}')
    return {'ok':True,'source':old_rel,'path':new_rel,'revision':face_revision(target),'destination':shown_destination}

@app.get('/api/playback/items')
def playback_playlist(u=Depends(current_user)):
    config,folders,items=playback_items(include_seasonal=True)
    return {'settings':config,'folders':folders,'items':items,'playlist':live_playlist_id(items,config)}

@app.get('/api/playback/media')
def playback_file(path:str,u=Depends(current_user)):
    config,folders,items=playback_items(include_seasonal=True)
    if any(item.get('kind')=='youtube' for item in items):items=items+playback_items()[2]
    if not any(item['path']==path for item in items): raise HTTPException(404,'Media is not in the selected playback folders')
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file(): raise HTTPException(404,'Media file not found')
    if config['image_quality']!='original' and target.suffix.lower() not in ('.mp4','.heic','.heif'):
        return lightweight_photo(target,config['image_quality'])
    if target.suffix.lower() in ('.heic','.heif'):
        return browser_media(target)
    return FileResponse(target,media_type=mimetypes.guess_type(target.name)[0] or 'application/octet-stream',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

def music_config():
    with connect() as db:
        row=db.execute("SELECT value FROM settings WHERE key='music'").fetchone()
    return json.loads(row['value']) if row else {'enabled':False,'shuffle':True,'volume':25,'tracks':[]}

AUTO_SAVE_SCRIPT=r'''<script>
window.photoViewAutoSave=function({controls,read,write,status,retry}){
 let timer=null,running=false,dirty=false,revision=0,last=JSON.stringify(read());
 const valid=()=>controls.every(control=>control.disabled||control.checkValidity());
 function message(text,error=false){status.textContent=text;status.classList.toggle('status-error',error)}
 async function flush(){
  clearTimeout(timer);timer=null;
  if(running||!dirty)return;
  if(!valid()){message('Enter a valid value to save your changes.',true);retry.hidden=true;return}
  const value=read(),body=JSON.stringify(value);
  if(body===last){dirty=false;message('Saved');retry.hidden=true;return}
  const sent=revision;let failed=false;
  running=true;dirty=false;retry.hidden=true;message('Saving…');
  try{
   await write(value);
   last=body;
   if(sent===revision&&!dirty)message('Saved');
  }catch(error){
   dirty=true;failed=sent===revision;
   message('Not saved · '+(error.message||'Check your connection.'),true);retry.hidden=false;
  }finally{
   running=false;
   if(dirty&&!failed)flush();
  }
 }
 function changed(){
  revision++;dirty=true;retry.hidden=true;message('Saving…');
  clearTimeout(timer);timer=setTimeout(flush,350);
 }
 for(const control of controls){control.addEventListener('input',changed);control.addEventListener('change',changed)}
 retry.onclick=()=>{dirty=true;return flush()};
 document.addEventListener('visibilitychange',()=>{if(document.hidden)flush()});
 window.addEventListener('pagehide',()=>{if(!running)flush()});
 window.addEventListener('beforeunload',event=>{
  if(dirty||running){event.preventDefault();event.returnValue=''}
 });
 return {flush};
};
</script>'''
SETTINGS_AUTO_SAVE_SCRIPT=r'''<script>
(()=>{
 const el=id=>document.getElementById(id),value=id=>el(id).value,checked=id=>el(id).checked;
 function bind(buttonId,ids,url,read,headers={},after=null){
  const button=el(buttonId),fields=ids.map(el);if(!button||fields.some(x=>!x)||button.disabled)return;
  const status=document.createElement('span');status.setAttribute('role','status');status.textContent='Changes save automatically.';
  button.before(status,document.createTextNode(' '));button.hidden=true;button.textContent='Retry saving';button.onclick=null;
  const controls=fields.map(field=>({get disabled(){return field.disabled},checkValidity:()=>field.checkValidity(),
   addEventListener:(event,callback)=>{
    const typing=field.tagName==='TEXTAREA'||field.tagName==='INPUT'&&!['checkbox','radio','range'].includes(field.type);
    if(event==='input'&&typing)return;field.addEventListener(event,callback);
   }}));
  window.photoViewAutoSave({controls,status,retry:button,read,write:async data=>{
   const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json',...headers},body:JSON.stringify(data),keepalive:true,signal:AbortSignal.timeout(20000)});
   const x=await r.json();if(!r.ok)throw Error(r.status===401?'Sign in again.':typeof x.detail==='string'?x.detail:'Could not save settings.');
   if(after)after(x);
  }});
 }
 bind('saveimap',['host','port','mailuser','mailpass'],'/api/email/settings',()=>({host:value('host'),port:value('port'),username:value('mailuser'),password:value('mailpass')}));
 bind('save-mail-auto',['mail-auto','mail-approve','mail-interval'],'/api/email/automation',()=>({enabled:checked('mail-auto'),auto_approve:checked('mail-approve'),interval_minutes:value('mail-interval')}));
 bind('saveusb',['usbauto'],'/api/usb/config',()=>({automatic:checked('usbauto')}));
 bind('birthday-save',['birthday-mode','birthday-reminder'],'/api/events/display',()=>({mode:value('birthday-mode'),reminder:checked('birthday-reminder')}),{'X-PhotoView':'events'});
 bind('savepins',['pir-pin','light-pin'],'/api/sensors/gpio',()=>({pir_gpio:value('pir-pin'),light_gpio:value('light-pin')}));
 const overlays=[...document.querySelectorAll('.overlay-field')];
 bind('save-overlay',['overlay-enabled',...overlays.map((x,i)=>{if(!x.id)x.id='overlay-field-'+i;return x.id})],'/api/preview/overlay',()=>({enabled:checked('overlay-enabled'),fields:overlays.filter(x=>x.checked).map(x=>x.value)}));
 bind('auto-save',['auto-manual','auto-auto','auto-threshold'],'/api/people/automation',()=>({action:'settings',threshold:Number(value('auto-threshold')),manual:checked('auto-manual'),auto:checked('auto-auto')}));
 if(el('auto-default'))el('auto-default').addEventListener('click',()=>el('auto-threshold').dispatchEvent(new Event('change')));
 for(const dev of ['eth0','wlan0']){
  const field=el('mode-'+dev);if(!field)continue;
  const section=field.closest('section'),button=[...section.querySelectorAll('button')].find(b=>b.getAttribute('onclick')?.startsWith('saveNet('));
  if(!button)continue;button.id='save-profile-'+dev;button.removeAttribute('onclick');
  bind(button.id,['mode-'+dev,'addr-'+dev,'gw-'+dev,'dns-'+dev],'/api/network/profile',()=>({device:dev,mode:value('mode-'+dev),address:value('addr-'+dev),gateway:value('gw-'+dev),dns:value('dns-'+dev)}));
 }
})();

</script>'''
PLAYBACK_AUTOSAVE_HTML=AUTO_SAVE_SCRIPT+r'''<p id="playback-feedback"><span id="playback-result" role="status"></span> <button type="button" id="playback-retry" hidden>Retry saving</button></p><p>Image Preview uses these saved folder, order, duration and transition settings. MP4 videos play to the end before the next item.</p><script>
(()=>{
 const root=document.getElementById('play-options'),get=id=>document.getElementById(id);
 const status=get('playback-result');root.querySelector('h2').after(status.parentElement);
 window.photoViewAutoSave({
  controls:[...root.querySelectorAll('input,select')],status,retry:get('playback-retry'),
  read:()=>({folders:[...root.querySelectorAll('.play-folder:checked')].map(x=>x.value),order:get('slide-order').value,
   show_year:get('show-year').checked,clock_corner:root.querySelector('input[name=clock-corner]:checked').value,
   clock_background:get('clock-background').checked,show_time:get('show-time').checked,clock_format:get('hdmi-clock').value,clock_size:get('clock-size').value,date_size:get('date-size').value,
   show_day:get('show-day').checked,show_date:get('show-date').checked,interval:Number(get('interval').value),transition:get('transition').value,
   include_approved:get('include-approved').checked,image_quality:get('image-quality').value,video_muted:get('video-muted').checked}),
  write:async value=>{
   const r=await fetch('/api/playback/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(value),keepalive:true,signal:AbortSignal.timeout(20000)});
   const data=await r.json();if(!r.ok)throw Error(r.status===401?'Sign in again.':typeof data.detail==='string'?data.detail:'Could not save playback settings.');
  }
 });
})();
</script>'''


def music_panel():
    cfg=music_config()
    return f"""<h3>Background music</h3>
<p>Play MP3s on the HDMI display. Music pauses while a video plays with sound.</p>
<label><input type="checkbox" id="music-on" {'checked' if cfg['enabled'] else ''}> Play music</label>
<label ><input type="checkbox" id="music-shuffle" {'checked' if cfg['shuffle'] else ''}> Shuffle songs</label>
<p><label>Volume <input type="range" min="0" max="100" value="{cfg['volume']}" id="music-volume"> <output id="music-level">{cfg['volume']}%</output></label>
<span id="music-save-status" role="status"></span> <button type="button" id="music-retry" hidden>Retry saving music</button></p>
<label>Add MP3 files (25 MB each) <input style="max-width:100%" type="file" accept=".mp3,audio/mpeg" multiple id="music-files"></label>
<p id="music-status" role="status"></p><ol id="music-list"></ol>""" + """<script>
(()=>{
const el=id=>document.getElementById('music-'+id),status=el('status');
async function request(url,opts){
 const r=await fetch('/api/music'+url,opts);
 if(r.status===401)throw Error('Sign in again.');
 if(r.status===413)throw Error('Each MP3 must be 25 MB or smaller.');
 const x=await r.json();if(!r.ok)throw Error(x.detail||'Music update failed');
 const list=el('list');list.replaceChildren();
 for(const t of x.tracks){
   const li=document.createElement('li'),btn=document.createElement('button');
   li.style.marginBottom='8px';li.style.overflowWrap='anywhere';
   li.append(t.name+' ');btn.textContent='Remove';btn.type='button';
   btn.onclick=()=>request('/'+t.id,{method:'DELETE'}).catch(e=>status.textContent=e.message);
   li.append(btn);list.append(li);
 }
 if(!x.tracks.length)list.textContent='No songs added yet.';
}
el('volume').oninput=()=>el('level').textContent=el('volume').value+'%';
window.photoViewAutoSave({controls:[el('on'),el('shuffle'),el('volume')],status:el('save-status'),retry:el('retry'),
 read:()=>({enabled:el('on').checked,shuffle:el('shuffle').checked,volume:Number(el('volume').value)}),
 write:value=>request('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(value),keepalive:true,signal:AbortSignal.timeout(20000)})
});
el('files').onchange=async()=>{
 const picker=el('files');picker.disabled=true;
 try{for(const f of picker.files){
 status.textContent='Adding '+f.name+'…';
 const data=new FormData();data.append('file',f);await request('/upload',{method:'POST',body:data});
 }status.textContent='Songs added. Turn on Play music to start.';
 }catch(e){status.textContent=e.message}finally{picker.value='';picker.disabled=false}
};
request('').catch(e=>status.textContent=e.message);
})();
</script>"""

def update_music(change):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        cfg=music_config()
        change(cfg)
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('music',?)",(json.dumps(cfg),))
    return cfg

@app.get('/api/music')
def music_list(u=Depends(require_media_manager)):
    return music_config()

@app.post('/api/music')
async def music_settings(req:Request,u=Depends(require_media_manager)):
    data=await req.json()
    if not isinstance(data,dict) or type(data.get('volume')) is not int or not 0<=data['volume']<=100:
        raise HTTPException(400,'Choose a volume from 0 to 100')
    return update_music(lambda c:c.update(volume=data['volume'],enabled=data.get('enabled') is True,shuffle=data.get('shuffle') is True))

@app.post('/api/music/upload')
def upload_music(file:UploadFile=File(...),u=Depends(require_media_manager)):
    name=safe_media_filename(file.filename or '')
    if not name.lower().endswith('.mp3'): raise HTTPException(415,'Select an MP3 file')
    folder=ROOT/'music';folder.mkdir(exist_ok=True)
    ident=token_urlsafe(18);target=folder/(ident+'.mp3')
    try:
        with target.open('xb') as out:
            while block:=file.file.read(1024*1024):
                if out.tell()+len(block)>25*1024*1024: raise HTTPException(413,'Maximum size is 25 MB')
                out.write(block)
        result=subprocess.run(['ffprobe','-v','error','-protocol_whitelist','file','-f','mp3','-select_streams','a:0','-show_entries','stream=codec_name','-of','csv=p=0',str(target)],capture_output=True,timeout=15)
        if result.returncode or result.stdout.strip()!=b'mp3': raise HTTPException(415,'Cannot read this MP3')
        return update_music(lambda c:c['tracks'].append({'id':ident,'name':name}))
    except Exception:
        target.unlink(missing_ok=True)
        raise

@app.delete('/api/music/{ident}')
def remove_music(ident:str,u=Depends(require_media_manager)):
    if not re.fullmatch('[a-zA-Z0-9_-]{24}',ident):raise HTTPException(404)
    def remove(cfg):
        cfg['tracks']=[t for t in cfg['tracks'] if t['id']!=ident]
    cfg=update_music(remove)
    (ROOT/'music'/(ident+'.mp3')).unlink(missing_ok=True)
    return cfg

@app.get('/api/display/music/{ident}')
def play_music(ident:str):
    if not re.fullmatch('[a-zA-Z0-9_-]{24}',ident):raise HTTPException(404)
    target=ROOT/'music'/(ident+'.mp3')
    if not target.is_file() or target.is_symlink():raise HTTPException(404)
    return FileResponse(target,media_type='audio/mpeg',headers={'Cache-Control':'no-store'})

PLAYER_BOOT=token_urlsafe(12)
@app.get('/api/display/items')
def display_playlist():
    names=birthday_reminder()
    config,folders,items=playback_items(include_seasonal=True)
    takeover=config.get('_seasonal',{}).get('mode')=='takeover'
    return {'build':VERSION,'boot':PLAYER_BOOT,'online':online_video_config(resolve_title=True),'fallback_items':playback_items()[2],'settings':config,'items':items,'music':music_config(),'reminder':[] if takeover else names,'reminderPhotos':{} if takeover else reminder_photos(items,names),'birthday':None if takeover else birthday_plan(items),'playlist':live_playlist_id(items,config)}

@app.get('/api/display/media')
def display_file(path:str):
    config,_,items=playback_items(include_seasonal=True)
    if any(item.get('kind')=='youtube' for item in items):items=items+playback_items()[2]
    if not any(item['path']==path for item in items): raise HTTPException(404,'Media is not in the selected playback folders')
    target=(MEDIA/path).resolve()
    if not target.is_relative_to(MEDIA.resolve()) or not target.is_file(): raise HTTPException(404,'Media file not found')
    if config['image_quality']!='original' and target.suffix.lower() not in ('.mp4','.heic','.heif'):
        return lightweight_photo(target,config['image_quality'])
    if target.suffix.lower() in ('.heic','.heif'):
        return browser_media(target)
    return FileResponse(target,media_type=mimetypes.guess_type(target.name)[0] or 'application/octet-stream',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

@app.post('/api/playback/selection')
async def save_photo_selection(req:Request,u=Depends(require_media_manager)):
    birthday_access(u)
    if req.headers.get('x-photoview')!='selection':raise HTTPException(403)
    payload=await req.json()
    changes=payload.get('changes') if isinstance(payload,dict) else None
    if not isinstance(changes,dict) or not all(isinstance(v,bool) for v in changes.values()):
        raise HTTPException(400,'Invalid photo selection.')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        cfg,available,items=playback_items()
        library={i['path'] for i in media_items_in_folders(available)}
        if not changes.keys()<=library:raise HTTPException(409,'A file moved or was deleted. Refresh Images.')
        selected={i['path'] for i in items}
        for path,enabled in changes.items():
            if enabled:selected.add(path)
            else:selected.discard(path)
        if changes:
            all_files=selected==library
            folders={p.split('/')[0] for p in selected}
            cfg['folders']=available if all_files else [f for f in available if f in folders]
            cfg['items']=None if all_files else sorted(selected)
            if cfg.get('new_albums'):
                cfg['new_albums']=[a for a in cfg['new_albums'] if not any(not enabled and path.startswith(a+'/') for path,enabled in changes.items())]
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('playback_config',?)",(json.dumps(cfg),))
    current=playback_items()[2]
    return dict(paths=[item['path'] for item in current],playlist=playlist_id(current))

@app.post('/api/playback/settings')
async def save_playback_settings(req:Request,u=Depends(require_media_manager)):
    data=await req.json()
    if isinstance(data.get('_seasonal'),dict) and data['_seasonal'].get('mode') in ('mix','takeover'):
        raise HTTPException(409,'Edit seasonal selections in Events. Use Playback to edit the normal slideshow.')
    folders=data.get('folders',[])
    if not isinstance(folders,list) or not all(isinstance(name,str) for name in folders): raise HTTPException(400,'Choose valid media folders')
    try: interval=int(data.get('interval',15))
    except (TypeError,ValueError): raise HTTPException(400,'Slide duration must be between 3 and 86400 seconds')
    transition=data.get('transition','fade')
    if not 3<=interval<=86400 or transition not in dict(TRANSITIONS): raise HTTPException(400,'Choose valid playback settings')
    _,available=playback_state()
    if len(set(folders))!=len(folders) or any(name not in available for name in folders): raise HTTPException(400,'One or more selected folders are unavailable')
    old_config,_=playback_state(); chosen_items=data.get('items',old_config.get('items'))
    if chosen_items is not None:
        if not isinstance(chosen_items,list) or not all(isinstance(path,str) for path in chosen_items): raise HTTPException(400,'Choose valid media items')
        available_items={item['path'] for item in media_items_in_folders(folders)}
        if 'items' not in data:chosen_items=[path for path in chosen_items if path in available_items]
        if len(set(chosen_items))!=len(chosen_items) or any(path not in available_items for path in chosen_items): raise HTTPException(400,'One or more selected media files are unavailable')
    overlay_fields=data.get('overlay_fields',old_config.get('overlay_fields',['filename','capture','dimensions']))
    if not isinstance(overlay_fields,list) or not all(isinstance(field,str) and field in METADATA_OVERLAY_FIELDS for field in overlay_fields): raise HTTPException(400,'Choose valid metadata fields')
    config={'folders':folders,'items':chosen_items,'shuffle':bool(data.get('shuffle')),'interval':interval,'transition':transition,'video_muted':bool(data.get('video_muted',True)),'overlay_enabled':bool(data.get('overlay_enabled',old_config.get('overlay_enabled',False))),'overlay_fields':list(dict.fromkeys(overlay_fields))}
    quality=data.get('image_quality',old_config['image_quality'])
    if quality not in ('standard','high','original'):raise HTTPException(400,'Choose a valid image quality.')
    config['image_quality']=quality
    config['include_approved']=data.get('include_approved',old_config['include_approved']) is True
    if not config['include_approved'] and config['items'] is None:
        config['items']=[item['path'] for item in media_items_in_folders(folders)]
    order=data.get('order',current_order(old_config))
    if not isinstance(order,str) or order not in ORDER_OPTIONS:raise HTTPException(400,'Choose a slideshow order')
    clock=data.get('clock_format',old_config.get('clock_format','off'))
    if clock not in ('off','12','24'):raise HTTPException(400,'Choose a valid HDMI clock format.')
    corner=data.get('clock_corner',old_config.get('clock_corner','top-right'))
    if not isinstance(corner,str) or corner not in CLOCK_CORNERS:raise HTTPException(400,'Choose a screen corner.')
    config['clock_corner']=corner
    config['clock_background']=data.get('clock_background',old_config.get('clock_background',True)) is True
    config['show_time']=data.get('show_time',clock in ('12','24') if 'clock_format' in data else old_config.get('show_time',old_config.get('clock_format','off') in ('12','24'))) is True
    if clock=='off':config['show_time']=False
    config['clock_format']=clock
    config['show_day']=data.get('show_day',old_config.get('show_day',old_config.get('show_date',False))) is True
    config['show_date']=data.get('show_date',old_config.get('show_date',False)) is True
    for key in ('clock_size','date_size'):
        value=data.get(key,old_config.get(key,'medium'))
        if value not in ('small','medium','large','xl'):raise HTTPException(400,'Choose a valid time or date size.')
        config[key]=value
    config.update(order=order,shuffle=order=='shuffle',show_year=bool(data.get('show_year',old_config.get('show_year',False))))
    if old_config.get('manual_order'): config['manual_order']=old_config['manual_order']
    if old_config.get('new_albums'):
        if 'items' not in data and config['include_approved']:
            config['new_albums']=[a for a in old_config['new_albums'] if a.split('/')[0] in folders]
        elif order=='manual':
            config['manual_order']=[i['path'] for i in playback_items()[2]]
    if config['shuffle']:config['order_seed']=old_config.get('order_seed') or token_urlsafe(16)
    with connect() as db: db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('playback_config',json.dumps(config)))
    audit(u['username'],'playback_settings_saved',f'{len(folders)} folder(s) · {"shuffle" if config["shuffle"] else "in order"} · {interval}s · {transition}')
    return {'ok':True,'settings':config}

@app.post('/api/preview/overlay')
async def save_preview_overlay(req:Request,u=Depends(require_media_manager)):
    data=await req.json(); fields=data.get('fields',[]); enabled=bool(data.get('enabled'))
    if not isinstance(fields,list) or not all(isinstance(field,str) and field in METADATA_OVERLAY_FIELDS for field in fields):
        raise HTTPException(400,'Choose valid metadata fields')
    config,_=playback_state(); config['overlay_enabled']=enabled; config['overlay_fields']=list(dict.fromkeys(fields))
    with connect() as db: db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('playback_config',json.dumps(config)))
    audit(u['username'],'metadata_overlay_saved',('enabled' if enabled else 'disabled')+' · '+', '.join(config['overlay_fields']))
    return {'ok':True,'enabled':enabled,'fields':config['overlay_fields']}

@app.post('/api/time/apply')
async def apply_time_settings(req:Request,u=Depends(require_admin)):
    data=await req.json(); mode=data.get('mode'); timezone_name=str(data.get('timezone','')).strip(); raw_servers=data.get('ntp_servers','')
    if mode not in ('ntp','manual'): raise HTTPException(400,'Choose NTP or Manual time')
    if timezone_name not in available_timezones(): raise HTTPException(400,'Choose a valid timezone')
    try: ZoneInfo(timezone_name)
    except Exception: raise HTTPException(400,'Choose a valid timezone')
    if not isinstance(raw_servers,str): raise HTTPException(400,'Enter NTP servers as hostnames or IP addresses')
    servers=[x for x in re.split(r'[\s,]+',raw_servers.strip()) if x]
    def valid_server(value):
        if len(value)>253: return False
        try: ipaddress.ip_address(value); return True
        except ValueError: return all(1<=len(label)<=63 and re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?',label) for label in value.rstrip('.').split('.'))
    if len(servers)>8 or not all(valid_server(x) for x in servers): raise HTTPException(400,'NTP servers must be valid hostnames or IP addresses (up to 8)')
    manual=str(data.get('manual_time','')).strip()
    if mode=='manual':
        try:
            parsed=datetime.fromisoformat(manual)
            if parsed.tzinfo is not None: raise ValueError()
            manual=parsed.isoformat(timespec='seconds')
        except ValueError: raise HTTPException(400,'Enter a valid local date and time')
    request_id=token_urlsafe(18)
    request_data={'id':request_id,'mode':mode,'timezone':timezone_name,'servers':servers,'manual_time':manual}
    temp=ROOT/f'.time-request-{request_id}.tmp'
    temp.write_text(json.dumps(request_data),encoding='utf-8'); os.chmod(temp,0o600); os.replace(temp,TIME_REQUEST)
    deadline=time.monotonic()+30
    while time.monotonic()<deadline:
        try:
            result=json.loads(TIME_RESULT.read_text(encoding='utf-8'))
            if result.get('id')==request_id:
                if not result.get('ok'):
                    detail=str(result.get('message','Time helper failed'))[:450]; audit(u['username'],'time_apply_failed',detail); raise HTTPException(500,detail)
                with connect() as db:
                    for key,value in (('time_mode',mode),('time_zone',timezone_name),('time_servers',' '.join(servers))):
                        db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
                detail=f'{mode.upper()} · {timezone_name}'+(f' · {", ".join(servers)}' if servers else '')
                audit(u['username'],'time_config_applied',detail)
                return {'ok':True,'message':result.get('message','Time settings applied')}
        except HTTPException: raise
        except Exception: pass
        await asyncio.sleep(0.2)
    audit(u['username'],'time_apply_failed','Time helper did not return within 30 seconds')
    raise HTTPException(504,'The time helper did not respond. Check that photoview-time-apply.path is active.')

@app.post('/api/sensors/gpio')
async def set_sensor_gpios(req:Request,u=Depends(require_admin)):
    data=await req.json()
    try:
        pir=int(data.get('pir_gpio')); light=int(data.get('light_gpio'))
    except (TypeError,ValueError):
        raise HTTPException(400,'Choose valid GPIO numbers for both sensors')
    allowed={2,3,4,14,15,17,18,27,22,23,24,10,9,25,11,8,7,5,6,12,13,19,16,26,20,21}
    if pir not in allowed or light not in allowed: raise HTTPException(400,'Choose GPIOs from the available dropdowns')
    if pir==light: raise HTTPException(400,'PIR and light sensor must use different GPIO pins')
    with connect() as db:
        for name,value in (('sensor_pir_gpio',pir),('sensor_light_gpio',light)):
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(name,str(value)))
    audit(u['username'],'sensor_gpio_changed',f'PIR GPIO{pir}, light GPIO{light}')
    return {'ok':True,'pir_gpio':pir,'light_gpio':light}

@app.get('/api/backup')
def backup(u=Depends(require_admin)):
    BACKUPS.mkdir(exist_ok=True); target=BACKUPS/f'photoview-{datetime.now().strftime("%Y%m%d-%H%M%S")}.zip'
    with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED) as z:
        if DB.exists(): z.write(DB,'photoview.db')
        if (ROOT/'music').is_dir():
            for f in (ROOT/'music').glob('*.mp3'):
                if f.is_file() and not f.is_symlink(): z.write(f,str(f.relative_to(ROOT)))
        if MEDIA.exists():
            for f in MEDIA.rglob('*'):
                if f.is_file(): z.write(f,str(f.relative_to(ROOT)))
    audit(u['username'],'backup_created',target.name)
    return FileResponse(target,filename=target.name)

@app.post('/api/submissions')
async def receive_submission(req:Request):
    data=await req.json(); sender=str(data.get('sender','')).strip().lower(); name=Path(str(data.get('filename','image'))).name
    if not sender or len(sender)>254 or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',sender): raise HTTPException(400,'Valid sender email required')
    if Path(name).suffix.lower() not in ('.jpg','.jpeg','.png','.bmp','.mp4','.heic','.heif'): raise HTTPException(415,'Unsupported media type')
    try: raw=base64.b64decode(data.get('content_base64',''),validate=True)
    except Exception: raise HTTPException(400,'Invalid base64 content')
    if not raw or len(raw)>25*1024*1024: raise HTTPException(413,'File must be under 25 MB')
    stored=token_urlsafe(18)+Path(name).suffix.lower(); (PENDING/stored).write_bytes(raw)
    with connect() as db: cur=db.execute('INSERT INTO submissions(sender,filename,stored_name,received_at) VALUES(?,?,?,?)',(sender,name,stored,datetime.now(timezone.utc).isoformat())); ident=cur.lastrowid
    return {'id':ident,'state':'pending'}

def stage_video(stream,target,limit):
    if isinstance(stream,Path):
        if stream.stat().st_size>limit:raise HTTPException(413,'Video exceeds '+video_limit_label(limit//1048576))
        stream.replace(target)
        return
    with target.open('xb') as out:
        while block:=stream.read(1024*1024):
            if out.tell()+len(block)>limit:raise HTTPException(413,'Video exceeds '+video_limit_label(limit//1048576))
            out.write(block)

def convert_mov(stream,sender,name,actor,state=None):
    if LOW_MEMORY:raise HTTPException(415,"Please convert MOV videos to H.264 MP4 before uploading in Pi 3 mode.")
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(dir=PENDING) as tmp:
        source=Path(tmp)/'input.mov'
        output=Path(tmp)/'converted.mp4'
        limit=video_limit_mb()*1048576
        stage_video(stream,source,limit)
        args=['-v','error','-protocol_whitelist','file','-f','mov']
        try:
            probe=subprocess.run(['ffprobe',*args,'-select_streams','V:0','-show_entries','stream=codec_name,pix_fmt:format=duration','-of','json',str(source)],capture_output=True,timeout=20)
            tracks=json.loads(probe.stdout or b'{}').get('streams',[])
            if probe.returncode or not tracks:raise HTTPException(415,'MOV has no readable video track.')
            progress_path=Path(tmp)/'progress.txt'
            duration=json.loads(probe.stdout).get('format',{}).get('duration','')
            if state is not None:state.update(duration=float(duration) if re.fullmatch('[0-9]+[.]?[0-9]*',duration) else 0,path=progress_path)
            track=tracks[0]
            copy=track.get('codec_name')=='h264' and track.get('pix_fmt')=='yuv420p'
            video=['-c:v','copy'] if copy else ['-vf','scale=trunc(iw/2)*2:trunc(ih/2)*2','-c:v','libx264','-threads','2','-preset','veryfast','-crf','22','-pix_fmt','yuv420p']
            run=subprocess.run(['ffmpeg','-nostdin','-stats_period','0.25','-progress',str(progress_path),'-xerror',*args,'-threads','2','-i',str(source),'-map','0:V:0','-map','0:a:0?',*video,'-c:a','aac','-ac','2','-fs',str(limit+1048576),str(output)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=3600)
            if run.returncode or not output.is_file():raise HTTPException(415,'MOV conversion failed. Export as H.264 MP4 with AAC audio.')
            if output.stat().st_size>limit:raise HTTPException(413,'Converted MP4 exceeds '+video_limit_label(limit//1048576))
        except FileNotFoundError:raise HTTPException(503,'MOV conversion requires FFmpeg.')
        except subprocess.TimeoutExpired:raise HTTPException(415,'MOV conversion timed out.')
        if state is not None:state['saving']=True
        return store_mp4(output,sender,Path(name).stem+'.mp4',actor,name+' — converted to MP4 ('+track.get('codec_name','unknown')+')')

def store_mp4(stream,sender,name,actor,description=None):
    stored=token_urlsafe(18)+'.mp4'
    target=PENDING/stored
    try:
        stage_video(stream,target,video_limit_mb()*1048576)
        with target.open('rb') as inp:
            if inp.read(12)[4:8]!=b'ftyp':
                raise HTTPException(415,'Invalid MP4 header')
        try:
            probe=subprocess.run(['ffprobe','-v','error','-protocol_whitelist','file','-f','mov','-select_streams','V:0','-show_entries','stream=codec_name','-of','csv=p=0',str(target)],capture_output=True,timeout=20)
        except FileNotFoundError:
            raise HTTPException(503,'Install FFmpeg to enable MP4 uploads')
        except subprocess.TimeoutExpired:
            raise HTTPException(415,'Video inspection timed out')
        if probe.returncode or not probe.stdout.strip():
            raise HTTPException(415,'No readable video track. Export as H.264 MP4 with AAC audio.')
        with connect() as db:
            cur=db.execute('INSERT INTO submissions(sender,filename,stored_name,received_at) VALUES(?,?,?,?)',(sender,name,stored,datetime.now(timezone.utc).isoformat()))
            ident=cur.lastrowid
    except Exception:
        target.unlink(missing_ok=True)
        raise
    audit(actor,'upload_received',f'{description or name} from {sender}')
    return {'id':ident,'state':'pending'}

@app.post('/api/upload')
async def upload_media(file:UploadFile=File(...),save_as:str=Form(''),u=Depends(current_user),stream_result:bool=Form(False),progress_events:bool=Form(False)):
    sender=(u.get('email') or '').strip().lower()
    if len(sender)>254 or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',sender):
        sender=f"account-{u['id']}-{u['username']}"
    if stream_result is True and (file.filename or '').lower().endswith('.mov'):
        import asyncio
        from fastapi.responses import StreamingResponse
        async def progress():
            state={}
            task=asyncio.create_task(logged_upload(sender,file,save_as,u,state))
            percent=None
            while not task.done():
                if progress_events is True:
                    stage='Preparing MOV'
                    if 'path' in state:
                        stage='Converting MOV to MP4'
                        if state['duration']>0:
                            percent=percent or 0
                            try:
                                with state['path'].open('rb') as f:
                                    f.seek(max(0,f.seek(0,2)-4096))
                                    times=re.findall(rb'out_time_us=([0-9]+)',f.read())
                                if times:percent=max(percent,min(99,int(int(times[-1])/state['duration']/10000)))
                            except OSError:pass
                    if state.get('saving'):stage='Saving MP4';percent=99
                    yield json.dumps(dict(stage=stage,percent=percent))+chr(10)
                else:yield ' '
                await asyncio.wait([task],timeout=0.5 if progress_events is True else 15)
            try:result=task.result()
            except HTTPException as exc:result={'detail':exc.detail}
            except Exception:result={'detail':'Conversion error. Check Pending before retrying.'}
            yield json.dumps(result)+chr(10)
        return StreamingResponse(progress(),media_type='application/x-ndjson' if progress_events is True else 'application/json',headers={'X-Accel-Buffering':'no'})
    return await logged_upload(sender,file,save_as,u)

async def logged_upload(sender,file,save_as,u,state=None):
    try:
        automatic=web_auto_approval()
        result=await receive_web_upload(sender,file,save_as,u,state)
        if automatic:
            try:
                review_stored_submission(result['id'],'approved','web-auto')
                result['state']='approved'
            except Exception:
                result['warning']=True
                audit(u['username'],'web_approval_error',str(result['id']))
        return result
    except HTTPException as exc:
        audit(u['username'],'upload_failed',f'{(file.filename or "upload")[:150]} — {exc.detail}')
        raise
    except Exception:
        audit(u['username'],'upload_failed',f'{(file.filename or "upload")[:150]} — Server error. Check Pending before retrying.')
        raise
    finally:
        if isinstance(file.file,Path):file.file.unlink(missing_ok=True)

async def receive_web_upload(sender,file,save_as,u,state=None):
    original=safe_media_filename(file.filename or 'upload'); suffix=Path(original).suffix.lower()
    requested=save_as.strip() or original
    if '/' in requested or '\\' in requested: raise HTTPException(400,'File name cannot contain a folder path')
    name=safe_media_filename(requested)
    if not Path(name).suffix: name+=suffix
    if Path(name).suffix.lower()!=suffix: raise HTTPException(400,'Keep the selected file type extension when renaming')
    if 'id' not in u:
        sender=sender.strip().lower()
        if len(sender)>254 or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',sender):
            raise HTTPException(400,'Enter a valid sender email')
    if suffix not in ('.jpg','.jpeg','.png','.bmp','.mp4','.heic','.heif','.mov'): raise HTTPException(415,'Supported types: JPG, JPEG, PNG, BMP, MP4, MOV, HEIC, HEIF')
    if suffix=='.mov':
        import asyncio
        return await asyncio.to_thread(convert_mov,file.file,sender,name,u['username'],state)
    if suffix=='.mp4':
        import asyncio
        return await asyncio.to_thread(store_mp4,file.file,sender,name,u['username'])
    raw=await file.read(25*1024*1024+1)
    if not raw or len(raw)>25*1024*1024: raise HTTPException(413,'File must be between 1 byte and 25 MB')
    valid=(suffix in ('.jpg','.jpeg') and raw.startswith(b'\xff\xd8\xff')) or (suffix=='.png' and raw.startswith(b'\x89PNG\r\n\x1a\n')) or (suffix=='.bmp' and raw.startswith(b'BM')) or (suffix in ('.mp4','.heic','.heif') and len(raw)>12 and raw[4:8]==b'ftyp' and (suffix=='.mp4' or raw[8:12] in (b'heic',b'heix',b'hevc',b'mif1',b'msf1')))
    if not valid: raise HTTPException(415,'File contents do not match the selected media type')
    stored=token_urlsafe(18)+suffix; (PENDING/stored).write_bytes(raw)
    with connect() as db: cur=db.execute('INSERT INTO submissions(sender,filename,stored_name,received_at) VALUES(?,?,?,?)',(sender,name,stored,datetime.now(timezone.utc).isoformat())); ident=cur.lastrowid
    audit(u['username'],'upload_received',f'{name} from {sender}')
    return {'id':ident,'state':'pending'}

@app.get('/api/submissions/{ident}/preview')
def preview_submission(ident:int,u=Depends(require_media_manager)):
    with connect() as db: row=db.execute('SELECT filename,stored_name FROM submissions WHERE id=? AND state="pending"',(ident,)).fetchone()
    if not row: raise HTTPException(404,'Pending image not found')
    source=(PENDING/row['stored_name']).resolve()
    if source.parent!=PENDING.resolve() or not source.is_file(): raise HTTPException(404,'Pending media file is missing')
    suffix=source.suffix.lower()
    if suffix in ('.heic','.heif'):
        converter=shutil.which('heif-convert')
        if not converter: raise HTTPException(415,'This Pi cannot preview HEIC files yet')
        preview_dir=ROOT/'preview-cache'; preview_dir.mkdir(exist_ok=True)
        target=preview_dir/f'submission-{ident}.jpg'
        result=subprocess.run([converter,str(source),str(target)],capture_output=True,text=True,timeout=30)
        if result.returncode or not target.is_file(): raise HTTPException(415,'HEIC preview conversion failed')
        source=target; media_type='image/jpeg'
    else:
        media_type=mimetypes.guess_type(row['filename'])[0] or 'application/octet-stream'
    return FileResponse(source,media_type=media_type,headers={'Content-Disposition':'inline','X-Content-Type-Options':'nosniff','Cache-Control':'no-store'})

class USBVideoResponse(FileResponse):
    def __init__(self,stream):
        self.handle=os.dup(stream.fileno())
        super().__init__(f'/proc/self/fd/{self.handle}',media_type='video/mp4',headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
    async def __call__(self,scope,receive,send):
        try:await super().__call__(scope,receive,send)
        finally:os.close(self.handle)

usb_thumbnail_cache={}
usb_thumbnail_cache_lock=threading.Lock()


def usb_video_poster(stream,side=144):
    """Prefer a visible frame after opening fades; retain dark but valid footage."""
    from PIL import Image,ImageStat
    from io import BytesIO
    fd=stream.fileno()
    best=None;brightness=-1
    for seconds in (3,15,0):
        try:
            result=subprocess.run(['ffmpeg','-nostdin','-v','error','-protocol_whitelist','file','-threads','1',
                *(['-skip_frame','nokey'] if seconds else []),'-ss',str(seconds),'-f','mov','-i',f'/proc/self/fd/{fd}','-map','0:v:0','-an','-sn',
                '-frames:v','1','-vf',f'scale={side}:{side}:force_original_aspect_ratio=decrease',
                '-f','image2pipe','-vcodec','mjpeg','pipe:1'],pass_fds=(fd,),capture_output=True,timeout=12,check=True)
            with Image.open(BytesIO(result.stdout)) as image:
                level=ImageStat.Stat(image.convert('L')).mean[0]
            if level>brightness:best=result.stdout;brightness=level
            if level>=12:return result.stdout
        except (OSError,ValueError,subprocess.SubprocessError):continue
    if best:return best
    raise ValueError('Could not decode a video thumbnail')


@app.get('/api/usb/thumbnail')
def usb_thumbnail(key:str,relative:str,u=Depends(require_admin),large:bool=False):
    import stat
    from fastapi.responses import Response
    path=Path(relative)
    if path.is_absolute() or '..' in path.parts or path.suffix.lower() not in USB_TYPES or chr(0) in relative:
        raise HTTPException(404,'Invalid USB file')
    ids=usb_mounted_ids()
    flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_DIRECTORY
    for root in mounted_usb_roots():
        fd=None
        try:
            fd=os.open(root,flags)
            device=os.fstat(fd).st_dev
            for part in path.parts[:-1]:
                child=os.open(part,flags,dir_fd=fd)
                os.close(fd);fd=child
                if os.fstat(fd).st_dev!=device:raise OSError()
            info=os.stat(path.name,dir_fd=fd,follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_dev!=device:continue
            if usb_file_key(ids.get(str(root)),root/path,info)!=key:continue
            with os.fdopen(os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd),'rb') as stream:
                if not os.path.samestat(info,os.fstat(stream.fileno())):continue
                if large and path.suffix.lower()=='.mp4':return USBVideoResponse(stream)
                data=None
                if not large:
                    with usb_thumbnail_cache_lock:data=usb_thumbnail_cache.get(key)
                if data is None:
                    try:data=usb_preview_bytes(stream,path.suffix.lower(),1920 if large else 144)
                    except (OSError,ValueError,subprocess.SubprocessError):raise HTTPException(415,'Preview unavailable')
                    if not large:
                        with usb_thumbnail_cache_lock:
                            if len(usb_thumbnail_cache)>=128:usb_thumbnail_cache.pop(next(iter(usb_thumbnail_cache)))
                            usb_thumbnail_cache[key]=data
                return Response(data,media_type='image/jpeg',headers={'Cache-Control':'private, max-age=300'})
        except OSError:continue
        finally:
            if fd is not None:os.close(fd)
    raise HTTPException(404,'USB file changed or removed')

def usb_preview_bytes(stream,suffix,side=144):
    from PIL import Image,ImageOps
    from io import BytesIO
    from tempfile import TemporaryDirectory
    def small(source):
        with Image.open(source) as image:
            image.draft('RGB',(side,side))
            image.thumbnail((side,side))
            out=BytesIO()
            ImageOps.exif_transpose(image).convert('RGB').save(out,'JPEG',quality=82)
            return out.getvalue()
    with thumbnail_slots:
        fd=stream.fileno()
        source=f'/proc/self/fd/{fd}'
        if suffix=='.mp4':
            return usb_video_poster(stream,side)
        if suffix in ('.heic','.heif'):
            with TemporaryDirectory() as tmp:
                jpg=Path(tmp)/'preview.jpg'
                subprocess.run(['heif-convert',source,str(jpg)],pass_fds=(fd,),capture_output=True,timeout=30,check=True)
                return small(jpg)
        return small(stream)

def usb_drive_details():
    """Use volume labels and hardware names for the drive chooser."""
    details={}
    try:
        result=subprocess.run(['/usr/bin/lsblk','-J','-b','-o','NAME,LABEL,MODEL,SIZE,MOUNTPOINTS'],capture_output=True,text=True,timeout=2,check=True)
        def visit(device,model=''):
            model=(device.get('model') or model).strip()
            for mount in device.get('mountpoints') or []:
                if mount:details[mount]=dict(label=(device.get('label') or model or Path(mount).name).strip(),size=int(device.get('size') or 0))
            for child in device.get('children') or []:visit(child,model)
        for device in json.loads(result.stdout).get('blockdevices',[]):visit(device)
    except (OSError,ValueError,subprocess.SubprocessError):pass
    return details


@app.get('/api/usb/browse')
def usb_browse(drive:str,folder:str='',offset:int=0,u=Depends(require_admin)):
    """List one directory, retaining mount identity and descriptor-based access."""
    import stat
    if offset<0:raise HTTPException(400,'Invalid offset')
    path=Path(folder)
    if path.is_absolute() or '..' in path.parts or chr(0) in folder:
        raise HTTPException(400,'Choose a folder on this USB drive.')
    ids=usb_mounted_ids()
    root=next((p for p in mounted_usb_roots() if ids.get(str(p))==drive),None)
    if root is None:raise HTTPException(404,'This USB drive is no longer connected. Choose a connected drive.')
    flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_DIRECTORY
    fd=None
    try:
        fd=os.open(root,flags)
        device=os.fstat(fd).st_dev
        for part in path.parts:
            child=os.open(part,flags,dir_fd=fd)
            os.close(fd);fd=child
            if os.fstat(fd).st_dev!=device:raise OSError('Different filesystem')
        directories=[];candidates=[];errors=False
        for name in sorted(os.listdir(fd),key=str.casefold):
            try:name.encode('utf-8')
            except UnicodeError:
                errors=True
                continue
            try:info=os.stat(name,dir_fd=fd,follow_symlinks=False)
            except OSError:
                errors=True
                continue
            if info.st_dev!=device:continue
            relative=path/name
            if stat.S_ISDIR(info.st_mode):
                directories.append(dict(name=name,path=relative.as_posix()))
            elif stat.S_ISREG(info.st_mode):candidates.append((name,relative,info))
        rows=[]
        for name,relative,info in candidates[offset:offset+200]:
            supported=relative.suffix.lower() in USB_TYPES
            key=usb_file_key(drive,root/relative,info);matches=[]
            for saved,stamp in usb_verified_matches.get(key,[]):
                try:
                    current=(MEDIA/saved).stat()
                    if (current.st_ino,current.st_size,current.st_mtime_ns)==stamp:matches.append(saved)
                except OSError:continue
            rows.append(dict(path=name,size=info.st_size,supported=supported,relative=relative.as_posix(),
                             key=key,matches=matches,error=False,check_on_import=not bool(matches)))
        # A disconnected or replaced mount must not return actionable old keys.
        if usb_mounted_ids().get(str(root))!=drive:raise HTTPException(409,'USB drive changed. Choose the drive again.')
        return dict(drive=drive,folder=path.as_posix() if path.parts else '',folders=directories,
                    files=rows,more=offset+len(rows)<len(candidates),errors=errors,total=len(candidates))
    except OSError:
        raise HTTPException(404,'Cannot read this folder. The drive may have disconnected; choose the drive root or refresh.')
    finally:
        if fd is not None:os.close(fd)


@app.get('/api/usb/files')
def usb_files(offset:int=0,u=Depends(require_admin)):
    import stat
    if offset<0:raise HTTPException(400,'Invalid offset')
    roots=mounted_usb_roots()
    rows=[];seen=0;errors=[]
    ids=usb_mounted_ids()
    lookup,_=usb_library_index()
    # A byte-identical file must have the same size. Avoid reading entire large
    # USB videos when there is no possible duplicate in Images.
    library_sizes=set()
    for folder,dirs,files in os.walk(MEDIA,followlinks=False):
        for name in files:
            candidate=Path(folder)/name
            if candidate.suffix.lower() not in USB_TYPES or candidate.is_symlink():continue
            try:
                if candidate.is_file():library_sizes.add(candidate.stat().st_size)
            except OSError:continue
    for root in roots:
        try:
            device=root.stat().st_dev
            for folder,dirs,files,fd in os.fwalk(root,follow_symlinks=False,onerror=errors.append):
                if os.fstat(fd).st_dev!=device:
                    dirs.clear()
                    continue
                dirs.sort(key=str.casefold)
                for name in sorted(files,key=str.casefold):
                    try:info=os.stat(name,dir_fd=fd,follow_symlinks=False)
                    except OSError as exc:
                        errors.append(exc)
                        continue
                    if not stat.S_ISREG(info.st_mode):continue
                    seen+=1
                    if seen<=offset:continue
                    if len(rows)>=200:return dict(files=rows,more=True,errors=bool(errors))
                    path=(Path(folder)/name).relative_to(root)
                    label=(str(root)+' / ' if len(roots)>1 else '')+str(path)
                    supported=path.suffix.lower() in USB_TYPES
                    matches=[];error=False
                    if supported and info.st_size in library_sizes:
                        try:
                            with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd),'rb') as stream:
                                digest=hashlib.file_digest(stream,'sha256').hexdigest()
                            matches=sorted(lookup(digest,info.st_size) or [])
                        except OSError:error=True
                    rows.append(dict(path=label.encode('utf-8','replace').decode(),size=info.st_size,supported=supported,
                                     relative=str(path).encode('utf-8','replace').decode(),
                                     key=usb_file_key(ids.get(str(root)),root/path,info),matches=matches,error=error))
        except OSError as exc:errors.append(exc)
    return dict(files=rows,more=False,errors=bool(errors))

@app.get('/api/usb/status')
def usb_status(u=Depends(require_admin)):
    roots=mounted_usb_roots();ids=usb_mounted_ids()
    with connect() as db:
        log=[dict(at=format_timestamp(r['at']),detail=r['detail']) for r in db.execute("SELECT at,detail FROM audit WHERE action GLOB 'usb_*' AND action NOT IN ('usb_imported','usb_scan') ORDER BY rowid DESC LIMIT 100")]
    details=usb_drive_details()
    return dict(log=log,drives=[dict(path=str(p),mount=ids.get(str(p)),status=usb_results.get(ids.get(str(p)),'Connected'),**details.get(str(p),dict(label=p.name,size=0))) for p in roots])

@app.post('/api/usb/config')
async def usb_config(req:Request,u=Depends(require_admin)):
    data=await req.json(); automatic=bool(data.get('automatic'))
    with connect() as db: db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('usb_auto','1' if automatic else '0'))
    audit(u['username'],'usb_auto_changed','enabled' if automatic else 'disabled')
    return {'ok':True,'automatic':automatic}

@app.post('/api/usb/import-cancel/{ident}')
def cancel_usb_import(ident:str,req:Request,u=Depends(require_admin)):
    if req.headers.get('x-photoview')!='usb':raise HTTPException(403,'Use the USB import page.')
    with usb_import_jobs_lock:
        job=usb_import_jobs.get(ident)
        if job is None:raise HTTPException(404,'Import status unavailable. Check USB logs.')
        if not job['done']:job.update(cancel_requested=True,stage='Cancelling')
        return {'done':job['done'],'cancel_requested':job.get('cancel_requested',False)}


@app.get('/api/usb/import-progress/{ident}')
def usb_import_progress(ident:str,u=Depends(require_admin)):
    from fastapi.responses import JSONResponse
    with usb_import_jobs_lock:
        job=usb_import_jobs.get(ident)
        if job is None:raise HTTPException(404,'Import status unavailable. Check USB logs; PhotoView may have restarted.')
        return JSONResponse(dict(job),headers={'Cache-Control':'no-store'})


@app.post('/api/usb/selected')
def import_selected(keys:list[str],req:Request,u=Depends(require_admin)):
    if not keys or any(not re.fullmatch('[0-9a-f]{64}',key) for key in keys):
        raise HTTPException(400,'Select files from the USB list.')
    if req.headers.get('x-photoview-progress')=='1':return start_usb_import_job(u['username'],set(keys))
    result=import_usb_files(u['username'],set(keys))
    result['failed']=len(set(keys))-result['added']-result['duplicates']
    return result

@app.post('/api/usb/import')
def usb_import(req:Request,u=Depends(require_admin)):
    if req.headers.get('x-photoview-progress')=='1':return start_usb_import_job(u['username'])
    result=import_usb_files(u['username']); audit(u['username'],'usb_scan',f"{result['added']} imported from {len(result['drives'])} mounted drive(s)"); return result

@app.post('/api/submissions/approve-all')
def approve_all_submissions(u=Depends(require_media_manager)):
    with connect() as db: rows=db.execute('SELECT * FROM submissions WHERE state="pending" ORDER BY id').fetchall()
    moved=[];new_albums=set()
    try:
        for row in rows:
            source=(PENDING/row['stored_name']).resolve()
            if source.parent!=PENDING.resolve() or not source.is_file():
                raise HTTPException(404,f'Pending media file is missing for item {row["id"]}')
            folder=MEDIA/safe_user_folder(row['sender'])
            if not folder.exists():new_albums.add(folder)
            folder.mkdir(exist_ok=True)
            target=unique_media_path(folder,row['filename'])
            shutil.move(str(source),str(target)); moved.append((source,target,row))
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for album in sorted(new_albums):approval_album(album,db)
            for source,target,row in moved:
                cur=db.execute('UPDATE submissions SET state="approved",reviewed_by=?,stored_name=? WHERE id=? AND state="pending"',(u['username'],target.relative_to(MEDIA).as_posix(),row['id']))
                select_approved(db,target.relative_to(MEDIA).as_posix())
                if cur.rowcount!=1: raise RuntimeError('A pending item changed while approval was in progress')
    except Exception as exc:
        for source,target,_ in reversed(moved):
            try:
                if target.exists() and not source.exists(): shutil.move(str(target),str(source))
            except Exception: pass
        if isinstance(exc,HTTPException): raise
        raise HTTPException(500,'Bulk approval failed; any moved files were returned to Pending approval')
    audit(u['username'],'images_approved_all',f'{len(moved)} pending item(s)')
    return {'ok':True,'approved':len(moved)}

@app.post('/api/submissions/{ident}/review')
async def review_submission(ident:int,req:Request,u=Depends(require_media_manager)):
    data=await req.json(); state=data.get('state')
    return review_stored_submission(ident,state,u['username'])

def review_stored_submission(ident,state,actor):
    if state not in ('approved','blocked'): raise HTTPException(400,'State must be approved or blocked')
    with connect() as db: row=db.execute('SELECT * FROM submissions WHERE id=? AND state="pending"',(ident,)).fetchone()
    if not row: raise HTTPException(404,'Pending image not found')
    source=PENDING/row['stored_name']
    if state=='approved':
        folder=MEDIA/safe_user_folder(row['sender']);is_new=not folder.exists();folder.mkdir(exist_ok=True); target=unique_media_path(folder,row['filename'])
        if source.exists():
            shutil.move(str(source),str(target))
        else:
            raise HTTPException(404,'Pending media file is missing')
    else:
        if source.exists(): source.unlink()
    stored_name=target.relative_to(MEDIA).as_posix() if state=='approved' else row['stored_name']
    with connect() as db:
        if state=='approved' and is_new:approval_album(folder,db)
        if state=='approved':select_approved(db,stored_name)
        db.execute('UPDATE submissions SET state=?,reviewed_by=?,stored_name=? WHERE id=?',(state,actor,stored_name,ident))
    audit(actor,f'image_{state}',row['filename']+' from '+row['sender'])
    return {'ok':True,'state':state}

@app.post('/api/log-level')
def set_log_level(data:dict,u=Depends(require_admin)):
    cfg=log_policy()
    level=data.get('level',cfg['level'])
    if level not in ('INFO','DEBUG','TRACE'):raise HTTPException(400,'Invalid level')
    changes={}
    for key,choices in [('minutes',(15,30,60)),('http',(0,1,7,14,30,90,365)),('days',(0,1,7,14,30,90,365))]:
        if key in data:
            if type(data[key])!=int or data[key] not in choices:raise HTTPException(400,'Invalid duration')
            if key!='minutes' and data[key] and data.get('confirm') is not True:raise HTTPException(400,'Confirm retention first')
            changes['log_'+key]=str(data[key])
    if 'exclude' in data:
        if type(data['exclude'])!=bool:raise HTTPException(400,'Invalid filter')
        changes['log_exclude']=str(int(data['exclude']))
    if 'level' in data or ('minutes' in data and level=='TRACE'):
        changes.update(log_level=level,log_until=str(time.time()+60*data.get('minutes',cfg['minutes']) if level=='TRACE' else 0))
    with connect() as db:
        db.executemany('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',changes.items())
    audit(u['username'],'log_level_changed' if 'level' in data else 'log_settings_changed',level if 'level' in data else str(changes))
    return log_policy()

@app.post('/api/ui-event')
async def record_ui_event(req:Request,u=Depends(current_user)):
    if configured_log_level()!='TRACE': return {'ok':True,'recorded':False}
    try: data=await req.json()
    except Exception: raise HTTPException(400,'Invalid UI event')
    page_name=re.sub(r'[\x00-\x1f\x7f]','',str(data.get('page','Page'))).strip()[:60] or 'Page'
    button=re.sub(r'[\x00-\x1f\x7f]','',str(data.get('button','Control'))).strip()[:80] or 'Control'
    audit(u['username'],'ui_button_pressed',f'{page_name} · {button}')
    return {'ok':True,'recorded':True}

WIFI_PANEL_HTML=r'''<h2>Wi-Fi</h2>
<p id="wifi-state" role="status">Checking Wi-Fi hardware…</p>
<p><button type="button" id="wifi-refresh">Refresh Wi-Fi status</button> <button type="button" id="wifi-toggle" disabled>Turn Wi-Fi on</button> <button type="button" id="wifi-scan" disabled>Scan again</button></p>
<p id="wifi-setup" hidden>Wi-Fi controls need a one-time setup update. <a href="https://github.com/Wilhelm-Integration/PhotoView-Updates#wifi-control" target="_blank" rel="noopener noreferrer">Setup instructions</a></p>
<p id="wifi-result" role="status"></p><div id="wifi-list"></div>
<form id="wifi-join" hidden method="post"><h3 id="wifi-name"></h3>
<p>Switching networks may disconnect this page. Ethernet will stay available if connected.</p>
<label id="wifi-label">Wi-Fi password<br><input type="password" id="wifi-key" autocomplete="off" maxlength="64"></label>
<button id="wifi-connect" type="submit">Connect</button> <button id="wifi-cancel" type="button">Cancel</button></form>
<style>
#wifi-list{display:grid;gap:7px;max-height:390px;overflow:auto;margin-bottom:12px}
#wifi-list button{display:grid;grid-template-columns:minmax(0,1fr) auto auto;align-items:center;text-align:left;gap:14px;margin:0;background:var(--field);color:var(--text);border:1px solid var(--line);padding:13px}
#wifi-list button[aria-pressed=true],#wifi-list button:hover{border-color:var(--accent);background:var(--wash)}
#wifi-list strong{overflow-wrap:anywhere;white-space:pre-wrap}#wifi-list small{font-weight:400}#wifi-list span{color:var(--accent);font-variant-numeric:tabular-nums}
#wifi-join{border-top:1px solid var(--line);padding-top:14px}
#wifi-label[hidden],#wifi-join[hidden],#wifi-toggle[hidden],#wifi-setup[hidden]{display:none}
@media(max-width:560px){#wifi-list button{grid-template-columns:1fr auto;gap:4px}#wifi-list small{grid-row:2}#wifi-list span{grid-row:1;grid-column:2}}
</style><script>
(()=>{
const el=id=>document.getElementById('wifi-'+id),form=el('join'),key=el('key'),result=el('result'),list=el('list');
let selected=null,busy=false,current=null;
function reset(){form.hidden=true;key.value='';selected=null;list.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed','false'))}
function lock(value){
 busy=value;el('refresh').disabled=value;el('scan').disabled=value||current?.state!=='enabled';
 el('toggle').disabled=value||!current?.supported||!current?.control_available||current?.state==='hardware-blocked';
 for(const id of ['connect','cancel'])el(id).disabled=value;
}
function paint(value){
 current=value;el('toggle').hidden=!value.supported;el('toggle').textContent=value.enabled?'Turn Wi-Fi off':'Turn Wi-Fi on';
 el('setup').hidden=!value.supported||value.control_available;
 el('state').textContent=!value.supported?'No Wi-Fi adapter detected on this Pi. Ethernet can still be used.':
  !value.control_available?'Wi-Fi adapter detected. '+(value.message||'Wi-Fi controls need a setup update.'):
  value.state==='hardware-blocked'?'Wi-Fi is blocked by hardware. Release the hardware switch to enable it.':
  value.enabled?'Wi-Fi is on'+(value.wifi_connected?' and connected.':'. Choose a network below.'):'Wi-Fi is turned off. Turn it on to scan or connect.';
 const profile=document.querySelector('[data-network-device="wlan0"]');if(profile)profile.hidden=!value.supported;
 lock(busy);
}
async function request(action,data={}){
 const r=await fetch('/api/network/wifi/'+action,{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'wifi'},body:JSON.stringify(data)});
 if(r.status===401)throw Error('Sign in again.');
 if(r.status===504)throw Error('Connection timed out. Refresh Wi-Fi status.');
 const x=await r.json();if(!r.ok)throw Error(x.detail||'Wi-Fi request failed.');return x;
}
async function scan(){
 if(busy||current?.state!=='enabled')return;reset();lock(true);list.replaceChildren();result.textContent='Scanning…';
 try{
  const x=await request('scan');
  for(const n of x.networks){
   const b=document.createElement('button');b.type='button';b.setAttribute('aria-pressed','false');
   for(const [tag,text] of [['strong',n.name],['small',n.security],['span',(n.active?'Connected · ':'')+n.signal+'%']]){const part=document.createElement(tag);part.textContent=text;b.append(part)}
   b.onclick=()=>select(n,b);list.append(b);
  }
  result.textContent=x.networks.length?x.networks.length+' networks found':'No visible networks found.';
 }catch(e){result.textContent=e.message}finally{lock(false)}
}
async function refresh(scanAfter=false){
 if(busy)return;reset();list.replaceChildren();lock(true);result.textContent='';
 try{paint(await request('status'))}catch(e){current=null;el('state').textContent='Wi-Fi status unavailable.';result.textContent=e.message}finally{lock(false)}
 if(scanAfter&&current?.state==='enabled')await scan();
}
function select(n,b){
 if(busy)return;reset();selected=n;b.setAttribute('aria-pressed','true');
 if(n.active){result.textContent='Already connected to '+n.name;return}
 if(n.kind==='other'){result.textContent='This security type requires setup on the Pi.';return}
 if(location.protocol!=='https:'){result.textContent='Open the Network page over HTTPS to enter a password.';return}
 form.hidden=false;el('name').textContent='Connect to '+n.name;key.required=n.kind==='personal';el('label').hidden=!key.required;
 result.textContent=key.required?'Enter the password below.':'Open network. Traffic may be visible to others.';
 if(key.required)key.focus();else el('connect').focus();
}
el('refresh').onclick=()=>refresh(true);el('scan').onclick=scan;el('cancel').onclick=reset;
el('toggle').onclick=async()=>{
 if(busy||!current?.supported||!current.control_available)return;
 const enabled=!current.enabled;
 if(!enabled&&!confirm('Turn Wi-Fi off? Wi-Fi connections will close. Use Ethernet or local access to turn it back on if this page disconnects.'))return;
 reset();list.replaceChildren();lock(true);result.textContent=enabled?'Turning Wi-Fi on…':'Turning Wi-Fi off…';
 try{paint(await request('radio',{enabled,confirm_disconnect:!enabled}));result.textContent=enabled?'Wi-Fi enabled.':'Wi-Fi disabled.'}
 catch(e){result.textContent=e.message||'Connection lost. Reconnect over Ethernet and refresh Wi-Fi status.'}
 finally{lock(false)}
 if(current?.state==='enabled')await scan();
};
form.onsubmit=async e=>{
 e.preventDefault();if(busy||!selected)return;lock(true);result.textContent='Connecting to '+selected.name+'…';
 try{const pending=request('connect',{name:selected.name,mac:selected.mac,security:selected.security,password:key.value});key.value='';await pending;lock(false);await refresh(true)}
 catch(e){result.textContent=e.message||'Reconnect to the Pi and check Network.'}finally{lock(false)}
};
refresh(true);
})();
</script>
'''

def wifi_command(payload):
    import socket
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(55)
            sock.connect('/run/photoview-wifi.sock')
            sock.sendall(json.dumps(payload).encode()+b'\n')
            with sock.makefile('rb') as reader:
                result=json.loads(reader.readline(262144))
    except (OSError,ValueError):
        raise HTTPException(503,'Wi-Fi service unavailable. Try scanning again.')
    if result.get('error'): raise HTTPException(400,result['error'])
    return result

@app.post('/api/network/wifi/{action}')
async def wifi_request(action:str,req:Request,u=Depends(require_admin)):
    if action not in ('status','radio','scan','connect') or req.headers.get('x-photoview')!='wifi':
        raise HTTPException(400,'Use the Network page')
    data=await req.json()
    if not isinstance(data,dict):raise HTTPException(400,'Invalid Wi-Fi request')
    if action in ('connect','radio') and req.url.scheme!='https':
        raise HTTPException(400,'Open the Network page over HTTPS to change Wi-Fi.')
    payload={k:data.get(k,'') for k in ('name','mac','security','password')}
    payload['action']=action
    if action=='radio':
        if type(data.get('enabled')) is not bool:raise HTTPException(400,'Choose Wi-Fi on or off.')
        if data['enabled'] is False and data.get('confirm_disconnect') is not True:
            raise HTTPException(400,'Confirm before turning Wi-Fi off; wireless connections will close.')
        payload.update(enabled=data['enabled'],confirm_disconnect=data.get('confirm_disconnect') is True)
    try:result=await asyncio.to_thread(wifi_command,payload)
    except HTTPException as exc:
        if action!='status':raise
        devices=sorted(p.parent.name for p in Path('/sys/class/net').glob('*/wireless'))
        result=dict(supported=bool(devices),devices=devices,enabled=None,state='unavailable' if devices else 'absent',
                    control_available=False,message='Wi-Fi controls need a setup update.' if exc.detail=='Unknown action.' else str(exc.detail))
    if action=='connect':audit(u['username'],'wifi_connected',result.get('interface','Wi-Fi'))
    if action=='radio':audit(u['username'],'wifi_radio_enabled' if result.get('enabled') else 'wifi_radio_disabled','Wi-Fi radio')
    return result


def interface_ips():
    try:
        info=json.loads(subprocess.run(['/usr/sbin/ip','-j','-4','addr'],capture_output=True,text=True,timeout=3).stdout)
        return {dev:', '.join(a['local'] for x in info if x.get('ifname')==dev for a in x.get('addr_info',[]) if a.get('scope')=='global') or 'Not connected' for dev in ('eth0','wlan0')}
    except (OSError,ValueError,subprocess.SubprocessError):
        return {'eth0':'Unavailable','wlan0':'Unavailable'}

@app.post('/api/network/profile')
async def save_network_profile(req:Request,u=Depends(require_admin)):
    data=await req.json(); dev=data.get('device'); mode=data.get('mode')
    if dev not in ('eth0','wlan0') or mode not in ('dhcp','static'): raise HTTPException(400,'Choose Ethernet or Wi-Fi and DHCP or Static')
    address=str(data.get('address','')).strip(); gateway=str(data.get('gateway','')).strip(); dns=str(data.get('dns','')).strip()
    if mode=='static':
        try:
            if ipaddress.ip_interface(address).version!=4 or ipaddress.ip_address(gateway).version!=4: raise ValueError()
            if dns and any(ipaddress.ip_address(item.strip()).version!=4 for item in dns.split(',')): raise ValueError()
        except ValueError: raise HTTPException(400,'Enter valid IPv4 address/prefix, gateway, and comma-separated DNS addresses')
    with connect() as db:
        for key,value in ((f'net_{dev}_mode',mode),(f'net_{dev}_address',address),(f'net_{dev}_gateway',gateway),(f'net_{dev}_dns',dns)):
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
    audit(u['username'],'network_profile_staged',f'{dev} {mode}')
    return {'ok':True,'applied':False}

def mailbox_secret(password=None):
    from cryptography.fernet import Fernet
    keyfile=ROOT/'mailbox.key'
    if keyfile.exists(): key=keyfile.read_bytes()
    else:
        key=Fernet.generate_key(); keyfile.write_bytes(key); os.chmod(keyfile,0o600)
    box=Fernet(key)
    if password is not None: return box.encrypt(password.encode()).decode()
    with connect() as db: row=db.execute("SELECT value FROM settings WHERE key='imap_password_enc'").fetchone()
    if not row: raise HTTPException(400,'Save inbox settings first')
    return box.decrypt(row['value'].encode()).decode()

def mailbox_status():
    with connect() as db:
        row=db.execute("SELECT at,action,detail FROM audit WHERE action IN ('mailbox_checked','mailbox_check_failed') ORDER BY id DESC LIMIT 1").fetchone()
    if not row: return ('unknown','Not checked yet')
    if row['action']=='mailbox_checked': return ('ok',f"Connected · last successful check {format_timestamp(row['at'])}")
    return ('error',f"Last check failed · {row['detail']} · {format_timestamp(row['at'])}")

def current_time_status():
    values={}
    try:
        result=subprocess.run(['/usr/bin/timedatectl','show','--property=Timezone','--property=NTPSynchronized','--property=NTP'],capture_output=True,text=True,timeout=4)
        if result.returncode==0:
            values=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    except Exception: pass
    zone=values.get('Timezone') or getattr(datetime.now().astimezone().tzinfo,'key','UTC')
    try: local=datetime.now(ZoneInfo(zone))
    except Exception:
        zone='UTC'; local=datetime.now(ZoneInfo('UTC'))
    server='Unknown'
    try:
        result=subprocess.run(['/usr/bin/timedatectl','show-timesync','--property=ServerName','--value'],capture_output=True,text=True,timeout=4)
        if result.returncode==0 and result.stdout.strip(): server=result.stdout.strip()
    except Exception: pass
    return {'timezone':zone,'local':local,'ntp':values.get('NTP','no')=='yes','synced':values.get('NTPSynchronized','no')=='yes','server':server,'dst':bool(local.dst() and local.dst().total_seconds())}

@app.post('/api/email/settings')
async def save_email_settings(req:Request,u=Depends(require_admin)):
    data=await req.json(); host=str(data.get('host','')).strip(); username=str(data.get('username','')).strip(); port=str(data.get('port','993')).strip(); password=''.join(str(data.get('password','')).split())
    if not host or len(host)>253 or not username or '@' not in username or not port.isdigit() or not 1<=int(port)<=65535: raise HTTPException(400,'Enter a valid IMAP host, port, and mailbox address')
    with connect() as db:
        previous={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key IN ('imap_host','imap_user')").fetchall()}
        for key,value in (('imap_host',host),('imap_port',port),('imap_user',username)):
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
        if password: db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('imap_password_enc',mailbox_secret(password)))
        if previous.get('imap_host') not in (None,host) or previous.get('imap_user') not in (None,username): db.execute("DELETE FROM settings WHERE key='imap_uid_cursor'")
    audit(u['username'],'imap_settings_saved',username); return {'ok':True}

def approval_album(folder,db):
    row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
    if not row or json.loads(row[0]).get('include_approved',True):
        album_created(folder,db)
    else:
        db.execute("INSERT OR REPLACE INTO album_priority(path) VALUES(?)",(folder.relative_to(MEDIA).as_posix(),))

def select_approved(db,stored):
    row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
    cfg=json.loads(row[0]) if row else {}
    if not cfg.get('include_approved',True):return
    top=stored.split('/')[0]
    if isinstance(cfg.get('folders'),list) and top not in cfg['folders']:
        if cfg.get('items') is None:
            cfg['items']=[i['path'] for i in media_items_in_folders(cfg['folders'])]
        cfg['folders'].append(top)
    if isinstance(cfg.get('items'),list) and stored not in cfg['items']:cfg['items'].append(stored)
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('playback_config',?)",(json.dumps(cfg),))

def save_mail_attachments(sender,msgid,files,approve,drive=False,drive_since=""):
    received=datetime.now(timezone.utc).isoformat()
    created=[]
    try:
        with connect() as db:
            if drive and drive_since:
                db.execute('DELETE FROM mail_seen WHERE message_id=? AND received_at<?',(msgid,drive_since))
            if not db.execute('INSERT OR IGNORE INTO mail_seen(message_id,received_at) VALUES(?,?)',(msgid,received)).rowcount:
                return 0
            for name,suffix,content in files:
                name=safe_media_filename(name)
                if Path(name).suffix.lower()!=suffix: name+=suffix
                if approve:
                    folder=MEDIA/safe_user_folder(sender)
                    if folder.is_symlink() or folder.resolve().parent!=MEDIA.resolve():
                        raise ValueError('Invalid sender folder')
                    if not folder.exists():approval_album(folder,db)
                    folder.mkdir(exist_ok=True)
                    target=unique_media_path(folder,name)
                    stored=target.relative_to(MEDIA).as_posix()
                else:
                    stored=token_urlsafe(18)+suffix
                    target=PENDING/stored
                if drive and isinstance(content,Path):
                    # Publish the finished MP4 without a second copy or overwriting another file.
                    target.hardlink_to(content)
                    created.append(target)
                else:
                    with target.open('xb') as out:
                        created.append(target)
                        out.write(content)
                db.execute('INSERT INTO submissions(sender,filename,stored_name,received_at,state,reviewed_by) VALUES(?,?,?,?,?,?)',
                           (sender,name,stored,received,'approved' if approve else 'pending',('drive-auto' if drive else 'email-auto') if approve else ''))
                if drive:
                    db.execute("INSERT INTO settings(key,value) VALUES(?,1) ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1",('drive_total_'+drive,))
                if approve:select_approved(db,stored)
    except Exception:
        for target in created: target.unlink(missing_ok=True)
        raise
    return len(created)

def check_mailbox_sync(cfg,password,actor,after_uid=None):
    added=0; stage='connect'; started=time.monotonic(); deadline=started+120
    audit(actor,'mailbox_check_started',cfg['imap_host']+':'+str(cfg['imap_port']))
    try:
        client=imaplib.IMAP4_SSL(cfg['imap_host'],int(cfg['imap_port']),timeout=8)
        def prepare(next_stage):
            nonlocal stage
            stage=next_stage
            remaining=deadline-time.monotonic()
            if remaining<=0: raise TimeoutError(f'{stage} exceeded the 120 second mailbox check limit')
            if client.sock: client.sock.settimeout(min(8,max(1,remaining)))
        prepare('login'); client.login(cfg['imap_user'],password)
        prepare('open inbox'); client.select('INBOX')
        prepare('search new message UIDs')
        if after_uid:
            status,ids=client.uid('search',None,'UID',f'{after_uid+1}:*')
        else:
            status,ids=client.uid('search',None,'ALL')
            after_uid=None
        if status!='OK': raise RuntimeError('Inbox search failed')
        all_uids=[int(value) for value in ids[0].split() if value.isdigit()]
        if after_uid is None:
            selected=all_uids[-20:]; cursor=max(all_uids,default=0)
        else:
            new_uids=[value for value in all_uids if value>after_uid]
            selected=new_uids[:20]; cursor=max(selected,default=after_uid)
        for uid in selected:
            mid=str(uid).encode()
            prepare('download new message'); _, chunks=client.uid('fetch',mid,'(BODY.PEEK[])'); raw=chunks[0][1]; msg=BytesParser(policy=policy.default).parsebytes(raw)
            msgid=str(msg.get('Message-ID') or str(uid))
            with connect() as db:
                already_seen=db.execute('SELECT 1 FROM mail_seen WHERE message_id=?',(msgid,)).fetchone()
            if already_seen:
                continue
            sender=parseaddr(str(msg.get('From','')))[1].lower()
            if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',sender): continue
            files=[]
            for part in msg.iter_attachments():
                name=Path(part.get_filename() or '').name; suffix=Path(name).suffix.lower(); rawpart=part.get_payload(decode=True) or b''
                if suffix=='.mov' and 0<len(rawpart)<=25*1024*1024:
                    import tempfile
                    try:
                        with tempfile.TemporaryDirectory() as temp:
                            source=Path(temp)/'clip.mov'; dest=Path(temp)/'clip.mp4'
                            source.write_bytes(rawpart)
                            result=subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-protocol_whitelist','file','-f','mov','-i',str(source),'-map','0:V:0','-map','0:a:0?','-c','copy','-movflags','+faststart',str(dest)],capture_output=True,timeout=12)
                            if result.returncode: raise ValueError()
                            rawpart=dest.read_bytes()
                        suffix='.mp4'; name=Path(name).stem+suffix
                    except (ValueError,OSError,subprocess.TimeoutExpired):
                        audit(actor,'mailbox_video_skipped','Could not convert MOV to MP4')
                        continue
                if suffix not in ('.jpg','.jpeg','.png','.bmp','.mp4','.heic','.heif') or not rawpart or len(rawpart)>25*1024*1024: continue
                valid=(suffix in ('.jpg','.jpeg') and rawpart.startswith(b'\xff\xd8\xff')) or (suffix=='.png' and rawpart.startswith(b'\x89PNG\r\n\x1a\n')) or (suffix=='.bmp' and rawpart.startswith(b'BM')) or (suffix in ('.mp4','.heic','.heif') and len(rawpart)>12 and rawpart[4:8]==b'ftyp')
                if not valid: continue
                files.append((name,suffix,rawpart))
            accepted=save_mail_attachments(sender,msgid,files,cfg.get('imap_auto_approve')=='1')
            added+=accepted
            if accepted:
                prepare('mark message read'); client.uid('store',mid,'+FLAGS','\\Seen')
        if len(all_uids)>20 and after_uid is None: audit(actor,'mailbox_batch_limited',f'{len(all_uids)} messages; checked newest 20 and skipped older history')
        elif len(selected)==20 and after_uid is not None: audit(actor,'mailbox_batch_limited',f'20 new messages checked; additional new UIDs will be checked next time')
        prepare('disconnect'); client.logout()
    except Exception as exc:
        reason=f'{stage} after {time.monotonic()-started:.1f}s: {type(exc).__name__}'
        if isinstance(exc,imaplib.IMAP4.error): reason+=': '+str(exc)[:120]
        audit(actor,'mailbox_check_failed',reason)
        raise HTTPException(502,'Mailbox check failed during '+stage+': '+type(exc).__name__+'. Check the Email activity log for details.') from exc
    outcome='auto-approved' if cfg.get('imap_auto_approve')=='1' else 'queued'
    audit(actor,'mailbox_checked',f'{added} attachments {outcome} from {len(selected)} message(s) · {time.monotonic()-started:.1f}s')
    return {'ok':True,'added':added,'cursor':cursor}

@app.post('/api/email/check')
async def check_email(u=Depends(require_admin)):
    return await asyncio.to_thread(run_mailbox_check,u['username'])

def run_mailbox_check(actor):
    now=time.time()
    with connect() as db: cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key LIKE 'imap_%'").fetchall()}
    if not all(k in cfg for k in ('imap_host','imap_port','imap_user','imap_password_enc')): raise HTTPException(400,'Save complete inbox settings first')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("SELECT value FROM settings WHERE key='imap_check_until'").fetchone()
        if row and float(row['value'] or 0)>now: raise HTTPException(409,'An inbox check is already running; try again when it finishes')
        db.execute("INSERT INTO settings(key,value) VALUES('imap_check_until',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(now+150),))
    try:
        try: after_uid=int(cfg['imap_uid_cursor']) if cfg.get('imap_uid_cursor') is not None else None
        except ValueError: after_uid=None
        result=check_mailbox_sync(cfg,mailbox_secret(),actor,after_uid)
        with connect() as db:
            db.execute("INSERT INTO settings(key,value) VALUES('imap_uid_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(result['cursor']),))
        return {'ok':True,'added':result['added']}
    finally:
        with connect() as db: db.execute("INSERT INTO settings(key,value) VALUES('imap_check_until','0') ON CONFLICT(key) DO UPDATE SET value='0'")

@app.post('/api/email/automation')
async def configure_email_automation(req:Request,u=Depends(require_admin)):
    data=await req.json(); enabled=bool(data.get('enabled'))
    try: interval=int(data.get('interval_minutes',5))
    except (TypeError,ValueError): raise HTTPException(400,'Enter a whole number of minutes from 1 to 1440')
    if not 1<=interval<=1440: raise HTTPException(400,'Choose an interval from 1 to 1440 minutes')
    if enabled:
        with connect() as db:
            ready=db.execute("SELECT count(*) FROM settings WHERE key IN ('imap_host','imap_port','imap_user','imap_password_enc')").fetchone()[0]==4
        if not ready: raise HTTPException(400,'Save the mailbox address and app password before enabling automatic checks')
    with connect() as db:
        if 'auto_approve' in data:
            db.execute("INSERT INTO settings(key,value) VALUES('imap_auto_approve',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",('1' if data['auto_approve'] is True else '0',))
        for key,value in (('imap_auto','1' if enabled else '0'),('imap_interval',str(interval)),('imap_next_check','0')):
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
    audit(u['username'],'mailbox_automation_changed',f'{"enabled" if enabled else "disabled"} · every {interval} minute(s)')
    return {'ok':True,'enabled':enabled,'interval_minutes':interval}

def email_auto_loop():
    while True:
        try:
            due=False
            with connect() as db:
                db.execute('BEGIN IMMEDIATE')
                cfg={x['key']:x['value'] for x in db.execute("SELECT key,value FROM settings WHERE key IN ('imap_auto','imap_interval','imap_next_check')").fetchall()}
                interval=max(1,min(1440,int(cfg.get('imap_interval','5'))))
                if cfg.get('imap_auto','0')=='1' and time.time()>=float(cfg.get('imap_next_check','0') or 0):
                    db.execute("INSERT INTO settings(key,value) VALUES('imap_next_check',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(time.time()+interval*60),)); due=True
            if due:
                try: run_mailbox_check('email-auto')
                except HTTPException as exc:
                    if exc.status_code!=502: audit('email-auto','mailbox_auto_check_failed',f'HTTP {exc.status_code}: {exc.detail}')
                except Exception as exc: audit('email-auto','mailbox_auto_check_failed',type(exc).__name__)
        except Exception as exc: audit('email-auto','mailbox_scheduler_failed',type(exc).__name__)
        time.sleep(10)

threading.Thread(target=email_auto_loop,daemon=True,name='photoview-email-checker').start()

@app.get('/api/log-download')
def download_log(u=Depends(require_admin)):
    out=io.StringIO(); writer=csv.writer(out); writer.writerow(['at','actor','action','detail'])
    with connect() as db: rows=db.execute('SELECT at,actor,action,detail FROM audit ORDER BY id').fetchall()
    writer.writerows([(format_timestamp(row['at']),row['actor'],row['action'],row['detail']) for row in rows])
    from fastapi.responses import Response
    audit(u['username'],'log_downloaded')
    return Response(out.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="photoview-activity.csv"'})

@app.get('/api/activity/logs')
def activity_logs(all:bool=False,category:str='all',u=Depends(require_admin)):
    events=filtered_activity_logs(all,category)
    try:
        with open('/var/log/nginx/error.log','rb') as stream:
            stream.seek(0,os.SEEK_END); size=stream.tell(); stream.seek(max(0,size-262144)); lines=stream.read().decode('utf-8','replace').splitlines()
        pattern=re.compile(r'^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}).*?client intended to send too large body: ([^,]+), client: ([^,]+),.*?request: "([A-Z]+) ([^ ]+)')
        for line in lines:
            match=pattern.search(line)
            if match:
                stamp=datetime.strptime(match.group(1),'%Y/%m/%d %H:%M:%S').isoformat(sep=' ')
                path=match.group(5).split('?',1)[0]
                events.append({'at':stamp,'actor':'nginx','action':'upload_rejected_413','detail':f'{match.group(4)} {path} · {match.group(2)} · client {match.group(3)}'})
    except (OSError,ValueError): pass
    chosen=set(category.split(','))
    if 'all' not in chosen:events=[row for row in events if classify_activity_log(row['action']) in chosen]
    events.sort(key=lambda row:row['at'],reverse=True)
    return events if all else events[:20]

@app.get('/api/email/logs')
def email_logs(all:bool=False,u=Depends(require_admin)):
    sql="SELECT at,action,detail FROM audit WHERE action LIKE 'mailbox_%' OR action='imap_settings_saved' ORDER BY id DESC"
    if not all: sql+=' LIMIT 10'
    with connect() as db: rows=db.execute(sql).fetchall()
    result=[dict(row) for row in rows]
    for row in result: row['at']=format_timestamp(row['at'])
    return result

def write_nginx_config(http_on,https_on):
    lines=[]
    if http_on: lines.append('server { listen 80; server_name _; client_max_body_size 32m; location ^~ /api/display/ { return 404; } location = /api/upload { client_max_body_size 502m; proxy_read_timeout 180s; proxy_pass http://127.0.0.1:8000; proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto $scheme; proxy_set_header X-Real-IP $remote_addr; } location / { proxy_pass http://127.0.0.1:8000; proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto $scheme; proxy_set_header X-Real-IP $remote_addr; } }')
    if https_on:
        if not (CERTS/'fullchain.pem').exists() and not (CERTS/'cert.pem').exists(): raise HTTPException(400,'Install a certificate before enabling HTTPS')
        if not (CERTS/'privkey.pem').exists(): raise HTTPException(400,'Private key is missing; upload a matching certificate and key')
        cert_path=CERTS/'fullchain.pem' if (CERTS/'fullchain.pem').exists() else CERTS/'cert.pem'
        lines.append(f'server {{ listen 443 ssl; server_name _; client_max_body_size 32m; ssl_certificate {cert_path}; ssl_certificate_key {CERTS/"privkey.pem"}; ssl_protocols TLSv1.2 TLSv1.3; location ^~ /api/display/ {{ return 404; }} location = /api/upload {{ client_max_body_size 502m; proxy_read_timeout 180s; proxy_pass http://127.0.0.1:8000; proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto $scheme; proxy_set_header X-Real-IP $remote_addr; }} location / {{ proxy_pass http://127.0.0.1:8000; proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto $scheme; proxy_set_header X-Real-IP $remote_addr; }} }}')
    if not lines: raise HTTPException(400,'Enable HTTP or HTTPS')
    conf=ROOT/'nginx-generated.conf'; old=conf.read_bytes() if conf.exists() else b''; conf.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    check=subprocess.run(['sudo','-n','/usr/sbin/nginx','-t'],capture_output=True,text=True,timeout=10)
    if check.returncode:
        conf.write_bytes(old)
        detail=(check.stdout+'\n'+check.stderr).strip() or f'nginx -t exited with status {check.returncode}'
        raise HTTPException(500,'Nginx configuration test failed: '+detail[-1200:])
    reload_result=subprocess.run(['sudo','-n','/usr/bin/systemctl','reload','nginx'],capture_output=True,text=True,timeout=15)
    if reload_result.returncode:
        conf.write_bytes(old)
        detail=(reload_result.stdout+'\n'+reload_result.stderr).strip() or f'systemctl reload nginx exited with status {reload_result.returncode}'
        raise HTTPException(500,'Nginx reload failed: '+detail[-1200:])

@app.post('/api/security/protocols')
async def set_protocols(req:Request,u=Depends(require_admin)):
    data=await req.json(); http_on=bool(data.get('http')); https_on=bool(data.get('https'))
    try:
        write_nginx_config(http_on,https_on)
    except Exception as exc:
        detail=exc.detail if isinstance(exc,HTTPException) else str(exc)
        audit(u['username'],'web_protocol_apply_failed',detail)
        if isinstance(exc,HTTPException): raise
        raise HTTPException(500,'Web server update failed: '+detail)
    with connect() as db:
        for key,val in (('web_http','1' if http_on else '0'),('web_https','1' if https_on else '0')):
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,val))
    audit(u['username'],'web_protocols_changed',f'HTTP={http_on}, HTTPS={https_on}')
    return {'ok':True,'http':http_on,'https':https_on}

@app.get('/api/security/logs')
def security_logs(all:bool=False,u=Depends(require_admin)):
    sql="SELECT at,action,detail FROM audit WHERE action LIKE 'web_%' OR action LIKE '%certificate%' OR action='self_signed_certificate_created' ORDER BY id DESC"
    if not all: sql+=' LIMIT 10'
    with connect() as db: rows=db.execute(sql).fetchall()
    result=[dict(row) for row in rows]
    for row in result: row['at']=format_timestamp(row['at'])
    return result

@app.post('/api/security/certificate/self-signed')
def generate_certificate(u=Depends(require_admin)):
    CERTS.mkdir(exist_ok=True); cert=CERTS/'fullchain.pem'; key=CERTS/'privkey.pem'
    result=subprocess.run(['/usr/bin/openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','397','-keyout',str(key),'-out',str(cert),'-subj','/CN=PhotoView','-addext','subjectAltName=DNS:PhotoView'+''.join(',IP:'+ip for addresses in interface_ips().values() for ip in addresses.split(', ') if ip.replace('.','').isdigit() and ip.count('.')==3)],capture_output=True,text=True,timeout=30)
    if result.returncode: raise HTTPException(500,'Certificate generation failed')
    os.chmod(key,0o600); os.chmod(cert,0o644); audit(u['username'],'self_signed_certificate_created')
    return {'ok':True,'trusted':False}

@app.post('/api/security/certificate')
async def upload_certificate(certificate:UploadFile=File(...),private_key:UploadFile=File(...),u=Depends(require_admin)):
    CERTS.mkdir(exist_ok=True); cert_data=await certificate.read(1024*1024+1); key_data=await private_key.read(1024*1024+1)
    if len(cert_data)>1024*1024 or len(key_data)>1024*1024: raise HTTPException(413,'Certificate and key must each be under 1 MB')
    cert_tmp=CERTS/'cert-upload.tmp'; key_tmp=CERTS/'key-upload.tmp'; cert_tmp.write_bytes(cert_data); key_tmp.write_bytes(key_data)
    valid_cert=subprocess.run(['/usr/bin/openssl','x509','-in',str(cert_tmp),'-noout'],capture_output=True).returncode==0
    valid_key=subprocess.run(['/usr/bin/openssl','pkey','-in',str(key_tmp),'-noout'],capture_output=True).returncode==0
    cert_pub=subprocess.run(['/usr/bin/openssl','x509','-in',str(cert_tmp),'-pubkey','-noout'],capture_output=True).stdout
    key_pub=subprocess.run(['/usr/bin/openssl','pkey','-in',str(key_tmp),'-pubout'],capture_output=True).stdout
    if not valid_cert or not valid_key or cert_pub!=key_pub:
        cert_tmp.unlink(missing_ok=True); key_tmp.unlink(missing_ok=True); raise HTTPException(400,'Certificate and private key are invalid or do not match')
    cert_tmp.replace(CERTS/'fullchain.pem'); key_tmp.replace(CERTS/'privkey.pem'); os.chmod(CERTS/'privkey.pem',0o600); os.chmod(CERTS/'fullchain.pem',0o644)
    audit(u['username'],'certificate_uploaded',certificate.filename or 'certificate'); return {'ok':True}




if Path('/proc/meminfo').exists():threading.Thread(target=health_loop,daemon=True).start()
threading.Thread(target=auto_face_loop,daemon=True,name='photoview-auto-faces').start()

import maintenance
maintenance.register(app,require_admin,mounted_usb_roots,VERSION,audit_event=audit)

import display_health
display_health.register(globals())
import video_decoder
video_decoder.register(globals())

import seasonal_events
seasonal_events.register(globals())

import online_video
online_video.register(globals())

import log_categories
log_categories.register(globals())

import group_sharing
group_sharing.register(globals())

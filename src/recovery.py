"""PhotoView service hooks. Run as the PhotoView user, never as root."""
import json, os, shutil, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = ROOT/'.maintenance'
CODE = ('photoview.py','maintenance.py','release.pvu')
DATA = ('photoview.db','photoview.db-wal','photoview.db-shm','photoview.db-journal','media','pending','music','mailbox.key','preview-cache')
JOB = WORK/'job.json'
ACTIVE = WORK/'active.json'
OLD = WORK/'previous'
NEW = WORK/'staged'
RESULT = WORK/'result.json'

def write(path, data):
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    os.replace(tmp,path)

def finish(message):
    write(RESULT,{'message':message,'at':time.strftime('%Y-%m-%d %H:%M')})
    ACTIVE.unlink(missing_ok=True)

def rollback():
    job=json.loads(ACTIVE.read_text())
    for name in job['paths']:
        path=ROOT/name
        if (OLD/name).exists():
            if path.exists():path.rename(NEW/('failed-'+name))
            (OLD/name).rename(path)
        elif name in job['absent'] and path.exists():
            path.rename(NEW/('failed-'+name))
    finish('Startup failed. Previous installation restored.')
    shutil.rmtree(NEW,ignore_errors=True)

def before():
    if ACTIVE.exists():rollback()
    if not JOB.exists():return
    job=json.loads(JOB.read_text())
    paths=list(CODE) if job['code'] else []
    if job['restore']:paths.extend(DATA)
    else:
        # A code update can migrate SQLite on first launch. Preserve the old DB too.
        for name in DATA[:4]:
            if (ROOT/name).exists():shutil.copy2(ROOT/name,NEW/name)
        paths.extend(DATA[:4])
    if OLD.exists():shutil.rmtree(OLD)
    OLD.mkdir(mode=0o700)
    job.update(paths=paths,absent=[name for name in paths if not (ROOT/name).exists()])
    write(JOB,job)
    JOB.rename(ACTIVE)
    try:
        for name in paths:
            if (ROOT/name).exists():(ROOT/name).rename(OLD/name)
            if (NEW/name).exists():(NEW/name).rename(ROOT/name)
        for name in ('photoview','maintenance'):
            for cache in (ROOT/'__pycache__').glob(name+'.*.pyc'):cache.unlink(missing_ok=True)
    except Exception:
        rollback()

def after():
    if not ACTIVE.exists():return
    job=json.loads(ACTIVE.read_text())
    for i in range(40):
        try:
            with urllib.request.urlopen('http://127.0.0.1:8000/api/display/items',timeout=4) as r:
                if json.load(r).get('build')==job['version']:
                    finish(('Restore' if job['restore'] else 'Update')+' completed. Version '+job['version'])
                    shutil.rmtree(NEW,ignore_errors=True)
                    return
        except Exception:pass
        time.sleep(1)
    raise SystemExit(1) # systemd stops uvicorn, then the next ExecStartPre rolls back

if __name__=='__main__':
    {'before':before,'after':after}[sys.argv[1]]()

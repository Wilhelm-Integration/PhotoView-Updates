"""One-time, explicit trust migration for PhotoView versions before 0.9.33.95."""
import argparse
import ast
import base64
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

PUBLIC_KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB7/YEbiUsz86wWklYDQT6VZkhDajreIf4jc/uu0Fzrg'
FINGERPRINT = 'SHA256:XGKss6k6fVvDkYj9OwJvy4ZV5cMGMnqMzB3WoEjxFfU'
LEGACY_KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFcor8ZzMlYIw9RGGKP3uKMSBYDqYkD4ea+FAU7MogGs'


def migrate(app, accept_fingerprint, check_service=True):
    fingerprint = 'SHA256:' + base64.b64encode(hashlib.sha256(base64.b64decode(PUBLIC_KEY.split()[1])).digest()).decode().rstrip('=')
    if fingerprint != FINGERPRINT or accept_fingerprint != FINGERPRINT:
        raise ValueError('Fingerprint confirmation does not match the published PhotoView public key.')
    target = app/'maintenance.py'
    if target.is_symlink() or not target.is_file() or target.stat().st_uid != os.getuid():
        raise ValueError('Run this as the PhotoView service user against its regular maintenance.py file.')
    if check_service and subprocess.run(['systemctl','is-active','--quiet','photoview'],check=False).returncode == 0:
        raise ValueError('Stop PhotoView first: sudo systemctl stop photoview. Restart it after migration.')
    work = app/'.maintenance'
    if any((work/name).exists() for name in ('job.json','active.json')):
        raise ValueError('Finish the pending maintenance or recovery operation first.')
    source = target.read_text(encoding='utf-8')
    tree = ast.parse(source)
    node = next((n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='SIGNER' for t in n.targets)),None)
    if node is None:
        raise ValueError('Unsupported maintenance module: trusted signing keys were not found.')
    signer = ast.literal_eval(node.value)
    if not isinstance(signer,str):
        raise ValueError('Unsupported signing-key configuration.')
    known = {' '.join(line.split()[1:3]) for line in signer.splitlines() if line.strip()}
    if PUBLIC_KEY in known:
        print('This PhotoView installation already trusts the new public key.')
        return
    if LEGACY_KEY not in known:
        raise ValueError('The installed release key is unexpected. Stop and review this installation.')
    lines = source.splitlines(keepends=True)
    before = ''.join(lines[:node.lineno-1])
    after = ''.join(lines[node.end_lineno:])
    updated = before + 'SIGNER=' + repr(signer.rstrip()+'\nrelease '+PUBLIC_KEY) + '\n' + after
    compile(updated,str(target),'exec')
    backup = work/('before-key-rotation-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'.py')
    work.mkdir(mode=0o700,exist_ok=True)
    shutil.copy2(target,backup)
    temporary = target.with_suffix('.py.key-rotation')
    with temporary.open('x',encoding='utf-8') as handle:
        handle.write(updated)
    temporary.chmod(target.stat().st_mode & 0o777)
    temporary.replace(target)
    print('Added public verification key:',FINGERPRINT)
    print('Retained the old verification key and signature checks. Backup:',backup)
    print('Next: sudo systemctl start photoview, then install the signed update from Maintenance.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app',type=Path,required=True,help='PhotoView application directory')
    parser.add_argument('--accept-fingerprint',required=True)
    args = parser.parse_args()
    try:
        migrate(args.app.resolve(),args.accept_fingerprint)
    except (ValueError,OSError,SyntaxError,StopIteration) as exc:
        raise SystemExit(str(exc))

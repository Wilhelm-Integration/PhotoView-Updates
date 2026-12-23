#!/usr/bin/env python3
"""PhotoView clean installer for Raspberry Pi OS."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

REPO = 'Wilhelm-Integration/PhotoView-Updates'


def choose(model, ram, mode):
    if not model.startswith('Raspberry Pi '):
        raise SystemExit('Use a Raspberry Pi.')
    if ram < 1500:
        raise SystemExit('At least 2 GB nominal RAM required for the HDMI browser.')
    if mode != 'auto':
        return mode
    return 'standard' if model.startswith('Raspberry Pi 5 ') and ram >= 3500 else 'lite'


def latest():
    candidates = []
    for page in range(1, 11):
        with urlopen(f'https://api.github.com/repos/{REPO}/releases?per_page=100&page={page}', timeout=30) as r:
            releases = json.load(r)
        for rel in releases:
            tag = rel['tag_name']
            if rel['draft'] or rel['prerelease'] or not re.fullmatch(r'v\d+(\.\d+){2,3}', tag):
                continue
            for a in rel['assets']:
                if a['name'] == 'PhotoView-clean-' + tag[1:] + '.zip':
                    candidates.append((tuple(map(int,tag[1:].split('.'))), tag, a))
        if len(releases) < 100:
            break
    if not candidates:
        raise SystemExit('No stable clean installer found.')
    _, tag, asset = max(candidates, key=lambda c:c[0])
    return tag, asset


def fetch(folder):
    tag, a = latest()
    digest = a.get('digest') or ''
    if not re.fullmatch('sha256:[a-f0-9]{64}', digest):
        raise SystemExit('Missing release checksum.')
    print('Downloading', tag, flush=True)
    archive = folder/'installer.zip'
    check = hashlib.sha256()
    with urlopen(f"https://github.com/{REPO}/releases/download/{tag}/{a['name']}", timeout=90) as r, archive.open('xb') as out:
        while chunk := r.read(1024*1024):
            check.update(chunk)
            out.write(chunk)
            print(f"\r{out.tell()*100//a['size']}%", end='', flush=True)
    if archive.stat().st_size != a['size'] or digest != 'sha256:'+check.hexdigest():
        raise SystemExit('Download verification failed.')
    print(' verified')
    with zipfile.ZipFile(archive) as z:
        z.extractall(folder/'setup')
    return folder/'setup'


def configure(folder, mode):
    if mode != 'lite':
        return
    kiosk = folder/'kit/kiosk.conf'
    text = kiosk.read_text()
    if '--kiosk ' not in text:
        raise SystemExit('Unexpected HDMI configuration.')
    kiosk.write_text(text.replace('--kiosk ', '--kiosk --renderer-process-limit=2 --disable-extensions --disk-cache-size=33554432 --enable-low-end-device-mode '))
    with (folder/'kit/first_run.py').open('a') as f:
        f.write('''
# Lightweight defaults for new installations only
with p.connect() as db:
    db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                   [('scan_auto','0'),('scan_manual','0'),('playback_config','{"transition":"none","interval":30}')])
''')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['standard','lite','auto'], default='auto')
    parser.add_argument('--check', action='store_true', help='Show hardware and release without installing')
    args = parser.parse_args()
    model = Path('/proc/device-tree/model').read_text().strip('\0\n')
    ram = int(Path('/proc/meminfo').read_text().split('MemTotal:')[1].split()[0])//1024
    print(f'{model} | {ram} MiB usable RAM | {platform.machine()}')
    mode = choose(model, ram, args.mode)
    print('Mode:', mode)
    if platform.machine() != 'aarch64' or sys.version_info[:2] != (3,13) or platform.freedesktop_os_release().get('VERSION_CODENAME') != 'trixie':
        raise SystemExit('Requires Raspberry Pi OS Trixie 64-bit with Python 3.13.')
    if args.check:
        print('Newest clean installer:', latest()[0])
        return
    if os.getuid() != 1000 or Path.home() != Path('/home/raspberry') or platform.system() != 'Linux':
        raise SystemExit('Sign in as the first user raspberry and run without sudo.')
    if Path.home().joinpath('photoview').exists() or Path('/etc/systemd/system/photoview.service').exists():
        raise SystemExit('PhotoView already exists. Use Maintenance for updates.')
    if shutil.disk_usage(Path.home()).free < 4*1024**3:
        raise SystemExit('Free at least 4 GiB first.')
    with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
        folder = fetch(Path(tmp))
        configure(folder, mode)
        subprocess.run(['bash','kit/install.sh'], cwd=folder, check=True)
    print('Save the temporary password above, then run sudo reboot.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        sys.exit(f'Installation stopped: {exc}')

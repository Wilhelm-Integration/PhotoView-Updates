"""Software video decoding defaults and explicit existing-install migration.

The setup CLI changes only PhotoView's systemd display launcher. The web app
never elevates privileges or executes this setup automatically.
"""
import argparse
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

FLAG = '--disable-accelerated-video-decode'
UNIT = 'photoview-display.service'
DROPIN = Path('/etc/systemd/system/photoview-display.service.d/zzzz-photoview-video-decoder.conf')


def launch_command(unit_text):
    """Resolve ExecStart resets in systemctl cat output, retaining all flags."""
    section = ''; commands = []; pending = ''
    for raw in unit_text.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith(('#', ';'))):
            continue
        pending += line
        if pending.endswith('\\'):
            pending = pending[:-1] + ' '
            continue
        line, pending = pending, ''
        if line.startswith('['):
            section = line
        elif section == '[Service]' and line.startswith('ExecStart='):
            command = line.split('=', 1)[1].strip()
            if not command:
                commands = []
            else:
                commands.append(command)
    if pending or len(commands) != 1:
        raise ValueError('Expected one PhotoView display launcher; no settings changed.')
    command = commands[0]
    if not command.startswith('/usr/bin/cage -- /usr/bin/chromium ') or any(ord(c) < 32 for c in command):
        raise ValueError('Unrecognized display launcher; no settings changed.')
    if '--kiosk' not in shlex.split(command) or 'http://127.0.0.1:8000/api/display/player' not in shlex.split(command):
        raise ValueError('Expected the local PhotoView kiosk; no settings changed.')
    return command


def software_command(command):
    if FLAG in shlex.split(command):
        return command
    return command.replace('/usr/bin/chromium ', '/usr/bin/chromium ' + FLAG + ' ', 1)


def write_override(command, destination=DROPIN):
    """Write atomically; leave already configured and unrelated files alone."""
    updated = software_command(command)
    if updated == command:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError('Refusing a symbolic-link setup file.')
    content = '[Service]\nExecStart=\nExecStart=' + updated + '\n'
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                     dir=destination.parent, prefix='.video-setup-', delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        temporary.chmod(0o644)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def read_launcher():
    result = subprocess.run(['/usr/bin/systemctl', 'cat', UNIT], capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('PhotoView display service is unavailable.')
    return launch_command(result.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Show the proposed launcher without making changes.')
    args = parser.parse_args(argv)
    if not args.check and os.geteuid() != 0:
        raise SystemExit('Run this one-time setup with sudo. The PhotoView web app must remain unprivileged.')
    try:
        command = read_launcher()
        if args.check:
            print(software_command(command))
            return
        changed = write_override(command)
        subprocess.run(['/usr/bin/systemctl', 'daemon-reload'], check=True, timeout=20)
        subprocess.run(['/usr/bin/systemctl', 'restart', '--no-block', UNIT], check=True, timeout=10)
        print('Software video decoding configured. PhotoView display restart requested.')
        print('If the decoder driver has already crashed, reboot the Pi once with: sudo reboot')
        print('Photos, accounts, slideshow selection and other kiosk settings were kept.')
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit('Video setup could not finish: ' + str(error))


def player_decoding(raw):
    args = [x for x in raw.decode(errors='replace').split('\0') if x]
    # Chromium can rewrite argv[0] into a space-separated process title.
    if len(args) == 1:
        try:
            args = shlex.split(args[0])
        except ValueError:
            return None
    if (args and Path(args[0]).name == 'chromium' and '--kiosk' in args
            and 'http://127.0.0.1:8000/api/display/player' in args):
        return FLAG in args
    return None


def decoder_status():
    configured = None; running = None
    try:
        configured = FLAG in shlex.split(read_launcher())
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    # Read only this service user's actual Chromium command line, not a cage
    # wrapper or another desktop browser. No process is stopped by this check.
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            state = player_decoding((entry/'cmdline').read_bytes())
            if state is not None:
                running = state
                break
        except (OSError, IndexError):
            continue
    return dict(configured=configured, running=running)


def register(ns):
    from fastapi import Depends
    from html import escape
    root = ns['ROOT']; helper = root/'kit/photoview-video-setup.py'
    # Bundled signed updates carry this exact script in SETUP_SCRIPT. This
    # writes only inside the service user's app directory, never /etc.
    source = globals().get('SETUP_SCRIPT')
    if source is None:
        source = Path(__file__).read_text(encoding='utf-8')
    helper_ok = False
    try:
        if helper.parent.is_symlink() or helper.is_symlink():
            raise ValueError('Setup helper must be a regular local file.')
        helper.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                         dir=helper.parent, prefix='.video-setup-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(source)
        try:
            temporary.chmod(0o644)
            os.replace(temporary, helper)
        finally:
            temporary.unlink(missing_ok=True)
        helper_ok = True
    except (OSError, ValueError):
        ns['health'].exception('Could not prepare the video decoder setup helper')
    command = 'sudo python3 ' + shlex.quote(str(helper))

    @ns['app'].get('/api/display/video-decoder')
    def status(user=Depends(ns['require_admin'])):
        return dict(**decoder_status(), helper_ready=helper_ok, command=command if helper_ok else None)

    panel = '''<section class="settings-card"><h3>Video decoder reliability</h3>
<p id="video-decoder-status" role="status">Checking video decoder settings…</p>
<details><summary>Read me — video playback setup</summary>
<p>New standard and light installers use software video decoding to avoid the Raspberry Pi hardware-decoder crash observed on .36. GPU display compositing remains enabled. The 30-second stalled-video recovery also remains active.</p>
<p>Existing installations need this one-time command in PuTTY because the app updater cannot change protected system service settings. Run it as your usual Pi login:</p><pre><code>''' + escape(command) + '''</code></pre>
<p>The command preserves your existing kiosk flags and restarts the display. If the driver has already crashed, reboot once afterward. This setup survives app updates and reboots. Use 720p H.264 videos on 1 GB Pis; high-resolution software decoding can stutter or increase CPU use. Long-running Pi 3 performance is not yet verified.</p>
<p>After setup, this status should report software decoding configured and active. Photos and slideshow settings are kept.</p></details>
</section><script>(()=>{async function refreshVideoDecoder(){try{const r=await fetch('/api/display/video-decoder',{cache:'no-store'}),x=await r.json();if(!r.ok)throw Error('Could not read decoder settings');let text=x.configured===true?'Software video decoding is configured. ':x.configured===false?'One-time video playback setup is needed. ':'Display configuration could not be read. ';text+=x.running===true?'Active in the running player.':x.running===false?'The running player still uses hardware decoding; restart the display after setup.':'No running local Chromium player detected.';if(!x.helper_ready)text+=' Setup helper unavailable; check system logs.';document.getElementById('video-decoder-status').textContent=text}catch(e){document.getElementById('video-decoder-status').textContent=e.message}}refreshVideoDecoder();setInterval(()=>{if(!document.hidden)refreshVideoDecoder()},15000)})()</script>'''
    ns['DISPLAY_HEALTH_PANEL'] += panel


if __name__ == '__main__':
    main()

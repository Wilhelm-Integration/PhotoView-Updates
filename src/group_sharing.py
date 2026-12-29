"""User-directed sharing and revocable, approval-only guest photo uploads."""
import io
import json
import secrets
import shutil
import threading
import time
from html import escape
from pathlib import Path

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, FileResponse
from PIL import Image

KEY = 'group_upload_link'
LIMIT = 25 * 1024 * 1024


def register(ns):
    app, connect = ns['app'], ns['connect']
    admin, current = ns['require_admin'], ns['current_user']
    lock = threading.Lock()

    def config():
        with connect() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def valid(token):
        cfg = config()
        if not cfg.get('token') or not secrets.compare_digest(token, cfg['token']) or cfg.get('expires', 0) <= time.time():
            raise HTTPException(404, 'This upload link has expired or been disabled. Ask the PhotoView owner for a new link.')
        return cfg

    def check_admin(req, user):
        if user.get('must_change') or req.headers.get('x-photoview') != 'sharing':
            raise HTTPException(403, 'Use the group sharing controls as an administrator.')

    @app.get('/api/group-sharing/config')
    def get_config(u=Depends(admin)):
        cfg = config()
        active = cfg.get('expires', 0) > time.time()
        return {'path': '/contribute/' + cfg['token'] if active and cfg.get('token') else '', 'expires': cfg.get('expires', 0)}

    @app.post('/api/group-sharing/link')
    async def create_link(req: Request, u=Depends(admin)):
        check_admin(req, u)
        with lock:
            cfg = {'token': secrets.token_urlsafe(32), 'expires': time.time() + 30*86400}
            with connect() as db:
                db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (KEY, json.dumps(cfg)))
        ns['audit'](u['username'], 'group_link_created', 'Previous link revoked; expires in 30 days')
        return {'path': '/contribute/' + cfg['token'], 'expires': cfg['expires']}

    @app.post('/api/group-sharing/revoke')
    def revoke(req: Request, u=Depends(admin)):
        check_admin(req, u)
        with lock:
            with connect() as db:
                db.execute('DELETE FROM settings WHERE key=?', (KEY,))
        ns['audit'](u['username'], 'group_link_revoked')
        return {'ok': True}

    @app.get('/contribute/{token}', response_class=HTMLResponse)
    def guest_page(token: str):
        valid(token)
        return HTMLResponse(GUEST_HTML, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Robots-Tag': 'noindex, nofollow'})

    @app.post('/api/group-upload/{token}')
    async def guest_upload(token: str, req: Request, sender: str=Form(...), file: UploadFile=File(...)):
        valid(token)
        if req.headers.get('x-photoview') != 'guest-upload':
            raise HTTPException(403, 'Use the photo upload page.')
        if Path(file.filename or '').suffix.lower() not in ('.jpg', '.jpeg', '.png', '.bmp', '.heic', '.heif'):
            raise HTTPException(415, 'Choose a JPG, PNG, BMP or HEIC photo.')
        raw = await file.read(LIMIT + 1)
        if not raw or len(raw) > LIMIT:
            raise HTTPException(413, 'Each photo must be between 1 byte and 25 MB.')
        suffix = Path(file.filename).suffix.lower()
        if suffix not in ('.heic', '.heif'):
            try:
                with Image.open(io.BytesIO(raw)) as image:
                    if image.width * image.height > 60_000_000:
                        raise ValueError()
                    image.verify()
            except Exception:
                raise HTTPException(415, 'This photo could not be read. Please export it as JPG or PNG.')
        # Serialize quotas with link revocation and storage. Never call the
        # normal web-auto-approval wrapper, even when it is enabled globally.
        with lock:
            cfg = valid(token)
            day = int(time.time() // 86400)
            if cfg.get('day') != day:
                cfg.update(day=day, count=0)
            if cfg.get('count', 0) >= 100:
                raise HTTPException(429, 'The daily limit of 100 photos has been reached. Try tomorrow.')
            if shutil.disk_usage(ns['PENDING']).free < len(raw) + 512*1024*1024:
                raise HTTPException(507, 'PhotoView needs more free storage before accepting photos.')
            pending_size = sum(p.stat().st_size for p in ns['PENDING'].iterdir() if p.is_file())
            if pending_size + len(raw) > 500*1024*1024:
                raise HTTPException(429, 'The approval queue is full. Please ask the owner to review it.')
            file.file = io.BytesIO(raw)
            result = await ns['receive_web_upload'](sender, file, '', {'role': 'Admin', 'username': 'group-upload'})
            cfg['count'] = cfg.get('count', 0) + 1
            with connect() as db:
                db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (KEY, json.dumps(cfg)))
        return result

    @app.get('/api/group-sharing/photo')
    def share_photo(path: str, u=Depends(admin)):
        root = ns['MEDIA'].resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file() or target.suffix.lower() not in ('.jpg', '.jpeg', '.png', '.bmp', '.heic', '.heif'):
            raise HTTPException(404, 'Photo not found')
        if target.stat().st_size > LIMIT:
            raise HTTPException(413, 'Download this photo to share it; browser sharing supports up to 25 MB.')
        return FileResponse(target, filename=target.name, headers={'Cache-Control': 'no-store'})

    original_page = ns['page']
    def page(title, content, user):
        if user.get('role') == 'Admin' and not user.get('must_change'):
            if title == 'Integration':
                content = content.replace('<h2>Email inbox</h2>', '<h2>Email inbox</h2>' + EMAIL_HELP, 1)
                content = INTEGRATION_TABS_START + content + '</section><section id="integration-whatsapp" role="tabpanel" aria-labelledby="integration-tab-whatsapp" hidden>' + ADMIN_HTML.replace('</h2>', '</h2>' + WHATSAPP_HELP, 1) + '</section></div>' + INTEGRATION_TABS_SCRIPT
            if title == 'Images':
                content += SHARE_HTML
        return original_page(title, content, user)
    ns['page'] = page


EMAIL_HELP = '''<button id="email-readme" type="button" aria-haspopup="dialog" aria-controls="email-guide">Read me</button>
<dialog id="email-guide" aria-labelledby="email-guide-title" style="width:min(760px,94vw);max-height:85vh;overflow:auto;background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:16px;padding:24px;line-height:1.65">
<form method="dialog" style="float:right"><button aria-label="Close email instructions">Close</button></form>
<h2 id="email-guide-title">Email photo uploads — Read me</h2>
<p>PhotoView checks an email inbox and imports supported attachments. People can send photos to that mailbox from anywhere; the Pi only needs an internet connection. No public upload link or router port forwarding is needed for email.</p>
<h3>Before you start</h3>
<p>Use a dedicated mailbox for PhotoView rather than your personal inbox. Open PhotoView over HTTPS before entering mailbox credentials. This connection uses IMAP over SSL with a mailbox password or provider-issued app password; it does not offer an OAuth sign-in flow.</p>
<h3>Gmail setup</h3>
<ol><li>Sign in to the Google account for your PhotoView mailbox and enable <strong>2-Step Verification</strong>.</li><li>Open <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noopener noreferrer">Google App passwords ↗</a>. Create an app password named <strong>PhotoView</strong>. Keep it private.</li><li>Under <strong>Integration → Email</strong>, enter:
<ul><li><strong>IMAP server:</strong> <code>imap.gmail.com</code></li><li><strong>Port:</strong> <code>993</code> (SSL)</li><li><strong>Mailbox email:</strong> the full Gmail address</li><li><strong>App password:</strong> the generated app password, not your normal Google password</li></ul></li><li>Click outside each field after editing and wait for <strong>Saved</strong>. Settings save automatically. Then click <strong>Check inbox now</strong> and check the connection status.</li></ol>
<p>If Google does not show App passwords, your account policy, Advanced Protection or sign-in configuration may prevent them. Check <a href="https://support.google.com/accounts/answer/185833" target="_blank" rel="noopener noreferrer">Google’s app-password guidance ↗</a> or ask your account administrator. Personal Gmail accounts already have IMAP enabled.</p>
<h3>Other email providers</h3>
<p>Use your provider’s incoming <strong>IMAP over SSL</strong> server, port, full mailbox username and permitted password or app password. Do not enter an SMTP or POP server. Providers requiring OAuth-only authentication will not work with this connection; check their current IMAP requirements.</p>
<h3>Test with a photo</h3>
<ol><li>Send a new email to the configured mailbox, attaching a small JPG or PNG as a file. Use an attachment rather than a cloud-storage link or an image pasted into the message body.</li><li>Leave the message in the mailbox’s <strong>Inbox</strong> and click <strong>Check inbox now</strong>.</li><li>With automatic approval off, open <a href="/import#tab-upload">Import → Upload → Pending approval</a> and approve the photo. Approved items appear in <a href="/database">Images</a>.</li></ol>
<h3>Automatic checks and approval</h3>
<ul><li>Turn on <strong>Automatically check this inbox</strong> and set the interval in minutes. Changes save automatically. The Pi must remain powered on and connected.</li><li>Leave <strong>Automatically approve email attachments</strong> off to review submissions first.</li><li>If you turn automatic approval on, supported attachments from <strong>any sender</strong> go straight to Images. Use a dedicated mailbox and share its address with your intended contributors.</li><li>Slideshow ticks and Playback folder selection still control what appears on screen. Email approval settings do not change Local URL upload approval.</li></ul>
<h3>What PhotoView checks</h3>
<p>The first check scans the newest <strong>20 Inbox messages</strong>, including messages already read, and skips older history. Later checks process new messages in batches of up to 20. Reading a message elsewhere does not stop PhotoView checking it. Processed messages are tracked to avoid importing the same message again; messages with imported attachments are marked read.</p>
<p>Supported attachments: JPG/JPEG, PNG, BMP, HEIC/HEIF and MP4, up to <strong>25 MB per attachment</strong>. Compatible MOV attachments are converted to MP4 when possible. Your email provider may impose a lower message-size limit. Cloud links, unsupported files and attachments outside the size limit are skipped.</p>
<h3>Troubleshooting</h3>
<ul><li><strong>Settings not saved:</strong> finish editing each field, click elsewhere and wait for Saved. Use Retry saving if shown. A blank password field keeps the saved password.</li><li><strong>Login failed:</strong> check the full mailbox address and app password. Google revokes app passwords after a Google account password change; create a replacement and update PhotoView.</li><li><strong>Connection failed:</strong> check the IMAP server and SSL port, Pi internet access, date/time and provider IMAP permissions.</li><li><strong>No photos imported:</strong> check Inbox rather than Spam or Sent, attachment type and size, and whether the message was already processed or predates the first scan. Send a fresh test message.</li><li><strong>Already checking:</strong> wait for the current check to finish, then try again.</li><li>Review <strong>Mailbox activity and errors</strong> on the Email tab for details. Turn off automatic inbox checks if you want to pause scheduled imports.</li></ul>
<p><a href="https://support.google.com/accounts/answer/185833" target="_blank" rel="noopener noreferrer">Google app-password help ↗</a> · <a href="https://support.google.com/mail/answer/7126229" target="_blank" rel="noopener noreferrer">Gmail connection help ↗</a> · <a href="/import#tab-upload">Open Pending approval</a> · <a href="/database">Open Images</a></p>
<form method="dialog"><button>Close email instructions</button></form></dialog>
<script>(()=>{const dialog=document.getElementById('email-guide'),button=document.getElementById('email-readme');button.onclick=()=>dialog.showModal();dialog.addEventListener('close',()=>button.focus())})();</script>'''


WHATSAPP_HELP = """<button id="whatsapp-readme" type="button">Read me</button><dialog id="whatsapp-guide" style="width:min(720px,94vw);background:var(--surface);color:var(--text);padding:24px;border:1px solid var(--line);border-radius:16px"><h2>Local URL uploads — Read me</h2><ol><li>Click Create / replace upload link.</li><li>Copy the link and send it to people on the same network or connected through your VPN.</li><li>They open the link in a browser, enter an email address and send photos.</li><li>Review every submission under Import → Upload → Pending approval.</li></ol><p>This is a local browser upload link. It is not connected to WhatsApp and does not import WhatsApp messages. WhatsApp integration and Cloudflare/public access are parked for later.</p><p>Links expire after 30 days. Replacing or disabling the link stops the old link working. Photos already submitted remain available. Limits: 25 MB per photo and 100 photos per day; JPG/PNG/BMP/HEIC subject to device support. Keep the Pi powered on and share links only with intended contributors.</p><form method="dialog"><button>Close</button></form></dialog><script>(()=>{const d=document.getElementById('whatsapp-guide'),b=document.getElementById('whatsapp-readme');b.onclick=()=>d.showModal();d.addEventListener('close',()=>b.focus())})();</script>"""


INTEGRATION_TABS_START = '''<div id="integration-settings"><style>
#integration-settings{min-width:0}
.integration-tabs{display:flex;gap:6px;border-bottom:1px solid var(--line);margin-bottom:22px}
.integration-tabs button{display:inline-flex;align-items:center;justify-content:center;gap:9px;min-width:150px;margin:0;padding:12px 18px;border:1px solid var(--line);border-bottom:0;border-radius:10px 10px 0 0;background:var(--field);color:var(--text);font-weight:600}
.integration-tabs button[aria-selected=true]{background:var(--wash);color:var(--accent);box-shadow:inset 0 -3px var(--accent)}
.integration-tabs button:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.integration-tabs svg{width:25px;height:25px;flex:none}
#integration-settings [role=tabpanel][hidden]{display:none!important}
#integration-settings [role=tabpanel]{min-width:0}
#integration-settings [role=tabpanel]>h2{margin-top:0}
#integration-settings [role=tabpanel]>h3{border-top:1px solid var(--line);padding-top:20px;margin-top:24px}
@media(max-width:450px){.integration-tabs button{min-width:0;flex:1;padding:12px 10px}}
</style><div class="integration-tabs" role="tablist" aria-label="Integration services">
<button id="integration-tab-email" type="button" role="tab" aria-controls="integration-email" aria-selected="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="2" y="4" width="20" height="16" rx="3"/><path d="m3 6 9 7 9-7"/></svg>Email</button>
<button id="integration-tab-whatsapp" type="button" role="tab" aria-controls="integration-whatsapp" aria-selected="false" tabindex="-1">Local URL</button>
</div><section id="integration-email" role="tabpanel" aria-labelledby="integration-tab-email">'''

INTEGRATION_TABS_SCRIPT = '''<script>(()=>{
const root=document.getElementById('integration-settings'),tabs=[...root.querySelectorAll('[role=tab]')];
function select(name,focus=false){if(!['email','whatsapp'].includes(name))name='email';for(const tab of tabs){const active=tab.id==='integration-tab-'+name;tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;document.getElementById(tab.getAttribute('aria-controls')).hidden=!active;if(active&&focus)tab.focus()}try{sessionStorage.setItem('photoview.integration.tab',name)}catch{}}
for(const [index,tab] of tabs.entries()){tab.onclick=()=>select(tab.id.replace('integration-tab-',''));tab.onkeydown=e=>{let next;if(e.key==='ArrowRight')next=(index+1)%tabs.length;else if(e.key==='ArrowLeft')next=(index+tabs.length-1)%tabs.length;else if(e.key==='Home')next=0;else if(e.key==='End')next=tabs.length-1;else return;e.preventDefault();select(tabs[next].id.replace('integration-tab-',''),true)}}
let saved='email';try{saved=sessionStorage.getItem('photoview.integration.tab')||'email'}catch{}select(saved);
})();</script>'''


GUEST_HTML = '''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>Send photos to PhotoView</title><style>body{font:17px system-ui;background:#101a26;color:#edf4ff;max-width:620px;margin:40px auto;padding:20px}input,button{font:inherit;padding:12px;max-width:100%;box-sizing:border-box}label{display:block;margin:20px 0}input[type=email]{width:100%}button{background:#76dace;border:0;border-radius:8px}progress{width:100%}</style></head><body><h1>Send photos to PhotoView</h1><p>Your photos will wait for the owner’s approval before appearing on the display. No PhotoView account is needed.</p><form id="upload"><label>Your email<input name="sender" type="email" required maxlength="254" autocomplete="email"></label><label>Choose photos<input name="photos" type="file" accept=".jpg,.jpeg,.png,.bmp,.heic,.heif" multiple required></label><p>Up to 25 MB per photo. Only upload photos you have permission to share. Your email is visible to the owner.</p><button>Send for approval</button></form><progress id="progress" max="100" value="0" hidden></progress><p id="status" role="status"></p><ul id="results"></ul><script>
const form=document.getElementById('upload'),status=document.getElementById('status'),bar=document.getElementById('progress'),results=document.getElementById('results');
form.onsubmit=async e=>{e.preventDefault();const files=[...form.elements.photos.files],button=form.querySelector('button');if(!files.length)return;button.disabled=true;bar.hidden=false;results.replaceChildren();let sent=0;
for(let i=0;i<files.length;i++){const file=files[i],row=document.createElement('li');results.append(row);status.textContent='Sending '+(i+1)+' of '+files.length;try{if(file.size>25*1024*1024)throw Error('Photo exceeds 25 MB');await new Promise((resolve,reject)=>{const data=new FormData();data.append('sender',form.elements.sender.value);data.append('file',file);const xhr=new XMLHttpRequest();xhr.open('POST','/api/group-upload/'+encodeURIComponent(location.pathname.split('/').pop()));xhr.setRequestHeader('X-PhotoView','guest-upload');xhr.upload.onprogress=e=>{if(e.lengthComputable)bar.value=100*(i+e.loaded/e.total)/files.length};xhr.onerror=()=>reject(Error('Connection lost. Ask the owner to check Pending approval before retrying.'));xhr.onload=()=>{let x;try{x=JSON.parse(xhr.responseText)}catch{return reject(Error('Upload failed'))}xhr.status>=200&&xhr.status<300?resolve(x):reject(Error(x.detail||'Upload failed'))};xhr.send(data)});row.textContent=file.name+' — waiting for approval';sent++}catch(error){row.textContent=file.name+' — '+error.message}}
bar.value=100;status.textContent=sent+' of '+files.length+' photos sent for approval.';if(sent===files.length)form.reset();button.disabled=false};
</script></body></html>'''

ADMIN_HTML = '''<section class="database-tools"><h2>Local URL uploads</h2><p>Create a local upload link, then copy it to share with people on the same network or VPN. Anyone with the link can submit photos; every photo waits in Pending approval, even when normal uploads are auto-approved. Links expire after 30 days.</p><p>People must be able to reach this PhotoView address: the Pi’s private address works on the same network or VPN.</p><button id="group-create">Create / replace upload link</button> <button id="group-revoke">Disable link</button><p><input id="group-link" readonly aria-label="Group upload link" style="width:100%"></p><button id="group-copy" disabled>Copy link</button> <a id="group-whatsapp" target="_blank" rel="noopener noreferrer" hidden></a><p id="group-result" role="status"></p></section><script>
(()=>{const field=document.getElementById('group-link'),message=document.getElementById('group-result'),copy=document.getElementById('group-copy'),wa=document.getElementById('group-whatsapp');function render(x){field.value=x.path?location.origin+x.path:'';copy.disabled=!x.path;wa.hidden=true;wa.href=x.path?'https://wa.me/?text='+encodeURIComponent('Send photos to our PhotoView display: '+field.value+' — photos are reviewed before appearing.'):'';message.textContent=x.path?'Active until '+new Date(x.expires*1000).toLocaleDateString():'No active upload link.'}async function change(action){try{const r=await fetch('/api/group-sharing/'+action,{method:'POST',headers:{'X-PhotoView':'sharing'}}),x=await r.json();if(!r.ok)throw Error(x.detail);render(action==='revoke'?{}:x)}catch(e){message.textContent=e.message}}document.getElementById('group-create').onclick=()=>{if(field.value&&!confirm('Replace the upload link? The old link will stop working.'))return;change('link')};document.getElementById('group-revoke').onclick=()=>change('revoke');copy.onclick=async()=>{try{await navigator.clipboard.writeText(field.value);message.textContent='Local upload link copied. Share it with someone on your network or VPN.'}catch{field.select();message.textContent='Select and copy the link above.'}};fetch('/api/group-sharing/config').then(async r=>{if(!r.ok)throw Error('Could not load the upload link');render(await r.json())}).catch(e=>message.textContent=e.message)})();
</script>'''

SHARE_HTML = '''<section class="database-tools" id="photo-share"><h3>Share a photo</h3><p>Open or preview a photo, then prepare it for sharing. On your phone, choose WhatsApp and your group from the share menu.</p><button id="share-prepare">Prepare selected photo</button> <button id="share-send" hidden>Share photo…</button> <a id="share-download" hidden>Download photo</a><p id="share-result" role="status"></p></section><script>
(()=>{let prepared=null,objectURL=null;const message=document.getElementById('share-result'),send=document.getElementById('share-send'),download=document.getElementById('share-download'),prepare=document.getElementById('share-prepare');prepare.onclick=async()=>{const path=(document.getElementById('full-photo')||document.getElementById('database-preview'))?.dataset.path;if(!path){message.textContent='Preview a photo first.';return}prepare.disabled=true;send.hidden=download.hidden=true;prepared=null;message.textContent='Preparing photo…';try{const r=await fetch('/api/group-sharing/photo?path='+encodeURIComponent(path));if(!r.ok){const x=await r.json();throw Error(x.detail||'Could not prepare photo')}const blob=await r.blob();prepared=new File([blob],path.split('/').pop(),{type:blob.type});if(objectURL)URL.revokeObjectURL(objectURL);objectURL=URL.createObjectURL(prepared);download.href=objectURL;download.download=prepared.name;download.hidden=false;send.hidden=!(navigator.share&&navigator.canShare?.({files:[prepared]}));message.textContent=prepared.name+(send.hidden?' — download this photo, then attach it in WhatsApp.':' — ready. Choose Share photo, then WhatsApp.')}catch(e){message.textContent=e.message}finally{prepare.disabled=false}};send.onclick=async()=>{if(!prepared)return;try{await navigator.share({files:[prepared]});message.textContent='Share menu opened. Choose WhatsApp and the group to finish.'}catch(e){message.textContent=e.name==='AbortError'?'Sharing cancelled.':'Could not share. Download the photo and attach it in WhatsApp.'}};addEventListener('pagehide',()=>{if(objectURL)URL.revokeObjectURL(objectURL)})})();
</script>'''

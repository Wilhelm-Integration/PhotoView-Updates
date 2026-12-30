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
# Google Drive uses a dedicated service account shared as Viewer on each folder.
import base64
import re
import http.client
import tempfile,subprocess
from urllib.parse import urlencode
from datetime import datetime, timezone

DRIVE_LIMIT = 25 * 1024 * 1024

class DriveError(Exception):
    pass

def google_request(path, token=None, body=None, photo=False, output=None):
    host = 'www.googleapis.com' if token else 'oauth2.googleapis.com'
    conn = http.client.HTTPSConnection(host, timeout=20)
    headers = {'Authorization':'Bearer '+token} if token else {'Content-Type':'application/x-www-form-urlencoded'}
    try:
        conn.request('POST' if body else 'GET',path,body,headers)
        response=conn.getresponse()
        if response.status!=200:
            if response.status==403 and token:
                try:
                    error=json.loads(response.read(32768))['error']
                    reasons=[d.get('reason','') for d in error.get('details',[])+error.get('errors',[])]
                except (ValueError,KeyError,TypeError,AttributeError):
                    reasons=[]
                if 'SERVICE_DISABLED' in reasons or 'accessNotConfigured' in reasons:
                    raise DriveError('Google Drive API is disabled or not yet active. Enable it in this project, wait a few minutes and retry.')
                reason=next((r for r in reasons if isinstance(r,str) and re.fullmatch('[A-Za-z0-9_]{1,80}',r)), 'forbidden')
                raise DriveError('Access denied by Google Drive (403, '+reason+').')
            raise DriveError({
                400:'Google rejected the request. Check the key and Pi clock.',
                401:'Google authentication expired. Try again.',
                403:'Access denied. Check Drive API, sharing and download permissions.',
                404:'Folder or photo unavailable. Check the link and Viewer access.',
                429:'Google request limit reached. Try again later.'
            }.get(response.status,'Google request failed (HTTP %s)'%response.status))
        if output:return drive_download(response,*output)
        limit=DRIVE_LIMIT if photo else 2*1024*1024
        data=response.read(limit+1)
        if len(data)>limit: raise DriveError('Download exceeds the size limit.')
        return data if photo else json.loads(data)
    finally:
        conn.close()

def drive_token(key):
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import padding,rsa
    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b'=')
    def part(obj):
        return encode(json.dumps(obj).encode())
    try:
        email=key['client_email']
        if key['type']!='service_account' or not re.fullmatch(r'[\w.-]+@[\w.-]+\.gserviceaccount\.com',email):raise ValueError()
        signer=serialization.load_pem_private_key(key['private_key'].encode(),password=None)
        if not isinstance(signer,rsa.RSAPrivateKey):raise ValueError()
    except Exception:
        raise DriveError('Choose a Google service account JSON key.')
    now=int(time.time())
    claims=dict(iss=email,scope='https://www.googleapis.com/auth/drive.readonly',
                aud='https://oauth2.googleapis.com/token',iat=now,exp=now+3600)
    msg=part(dict(alg='RS256',typ='JWT'))+b'.'+part(claims)
    jwt=msg+b'.'+encode(signer.sign(msg,padding.PKCS1v15(),hashes.SHA256()))
    return google_request('/token',body=urlencode(dict(grant_type='urn:ietf:params:oauth:grant-type:jwt-bearer',assertion=jwt)))['access_token']

def drive_api(token,ident='',photo=False,output=None,**params):
    if ident and not re.fullmatch('[A-Za-z0-9_-]+',ident):raise DriveError('Invalid Drive ID.')
    path='/drive/v3/files'+('/'+ident if ident else '')
    return google_request(path+'?'+urlencode(dict(supportsAllDrives='true',**params)),token,photo=photo,output=output)

def drive_folder(token,fid):
    info=drive_api(token,fid,fields='name,mimeType,trashed,capabilities(canListChildren)')
    if info.get('trashed') or info.get('mimeType')!='application/vnd.google-apps.folder' or not info.get('capabilities',{}).get('canListChildren'):
        raise DriveError('Choose a readable Google Drive folder.')

    return info['name']

def drive_files(token,fid):
    drive_folder(token,fid)
    page=''
    while True:
        result=drive_api(token,q="'%s' in parents and trashed = false"%fid,
            fields='nextPageToken,files(id,name,size,mimeType)',pageSize=100,
            includeItemsFromAllDrives='true',**({'pageToken':page} if page else {}))
        yield from result.get('files',[])
        page=result.get('nextPageToken')
        if not page:return

def drive_download(response,target,size):
    remaining=size
    with target.open('xb') as out:
        while remaining:
            chunk=response.read(min(1024*1024,remaining))
            if not chunk:raise DriveError('Incomplete video download. Will retry.')
            if shutil.disk_usage(target.parent).free<512*1024**2+len(chunk):
                raise DriveError('Not enough free space for the video.')
            out.write(chunk)
            remaining-=len(chunk)
        if response.read(1):raise DriveError('Video changed during download. Will retry.')

def drive_video(token,item,tmp,limit):
    import subprocess
    source=tmp/'source.mov'
    output=tmp/'video.mp4'
    size=int(item['size'])
    if size>limit:raise DriveError('Video exceeds the Maintenance limit.')
    drive_api(token,item['id'],output=(source,size),alt='media')
    common=['-v','error','-protocol_whitelist','file','-f','mov']
    def probe(path):
        result=subprocess.run(['ffprobe',*common,'-show_entries','stream=codec_type,codec_name,pix_fmt,width,height:stream_disposition=attached_pic:format=duration','-of','json',str(path)],capture_output=True,timeout=30)
        if result.returncode:raise DriveError('Unreadable MP4 or MOV.')
        meta=json.loads(result.stdout)
        video=next((t for t in meta['streams'] if t['codec_type']=='video' and not t.get('disposition',{}).get('attached_pic')),None)
        if not video:raise DriveError('No video track found.')
        audio=next((t for t in meta['streams'] if t['codec_type']=='audio'),{})
        return video,audio,float(meta.get('format',{}).get('duration') or 0)
    video,audio,duration=probe(source)
    width,height=video.get('width',0),video.get('height',0)
    if not 0<width*height<=4096*2160:raise DriveError('Unsupported video dimensions.')
    copy=video.get('codec_name')=='h264' and video.get('pix_fmt')=='yuv420p'
    sound=audio.get('codec_name') in (None,'aac')
    if copy and sound and item['name'].lower().endswith('.mp4'):
        with source.open('rb') as inp:
            if inp.read(12)[4:8]==b'ftyp':return source
    budget=min(limit,shutil.disk_usage(tmp).free-512*1024**2)
    if budget<1048576:raise DriveError('Not enough space for MP4 conversion.')
    codec=['-c:v','copy'] if copy else ['-vf','scale=min(1280\\,iw):min(720\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2','-c:v','libx264','-preset','veryfast','-threads','1','-pix_fmt','yuv420p','-crf','22']
    ac=['-c:a','copy'] if sound else ['-c:a','aac','-ac','2']
    result=subprocess.run(['nice','-n','15','ffmpeg','-nostdin','-xerror',*common,'-threads','1','-filter_threads','1','-i',str(source),'-map','0:V:0','-map','0:a:0?',*codec,*ac,'-fs',str(budget+1048576),str(output)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=3600)
    if result.returncode:raise DriveError('MP4 conversion failed.')
    if output.stat().st_size>budget:raise DriveError('Converted MP4 exceeds the size or free space limit.')
    if probe(output)[2]+1<duration:raise DriveError('Incomplete MP4 conversion.')
    return output

def drive_heif(tmp,data):
    source=tmp/'input.heic'
    output=tmp/'photo.jpg'
    source.write_bytes(data)
    try:
        proc=subprocess.run(['nice','-n','15','prlimit','--as=402653184','--fsize=26214401','--',
            'heif-convert','--codec-threads','1','--tile-threads','1','-q','92',str(source),str(output)],
            cwd=tmp,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=60)
    except FileNotFoundError:
        raise DriveError('HEIC converter unavailable on this Pi.')
    except subprocess.TimeoutExpired:
        raise DriveError('HEIC to JPEG conversion timed out.')
    if not output.exists():
        output=next(iter(sorted(tmp.glob('photo-*.jpg'))),output)
    if output.exists() and output.stat().st_size>DRIVE_LIMIT:
        raise DriveError('Converted JPEG exceeds 25 MB.')
    if proc.returncode or not output.is_file():
        raise DriveError('HEIC/HEIF conversion failed. Try exporting as JPEG.')
    return output.read_bytes()

def drive_image(data,suffix):
    expected={'.jpg':'JPEG','.jpeg':'JPEG','.png':'PNG','.bmp':'BMP'}
    if suffix not in expected:return False
    try:
        with Image.open(io.BytesIO(data),formats=[expected[suffix]]) as im:
            if im.width*im.height>50000000:return False
            im.verify()
        return True
    except Exception:return False

def register_drive(ns):
    import os
    app,admin,connect=ns['app'],ns['require_admin'],ns['connect']
    secret=ns['ROOT']/'.maintenance'/'drive-service.json'
    guard=threading.RLock()
    running=threading.Lock()
    activity={}
    wake=threading.Event()
    def folders():
        with connect() as db:
            row=db.execute("SELECT value FROM settings WHERE key='drive_folders'").fetchone()
        return json.loads(row[0]) if row else {}
    def key():
        return json.loads(secret.read_bytes()) if secret.exists() else {}
    def totals(links):
        with connect() as db:
            counts=dict(db.execute("SELECT key,value FROM settings WHERE key GLOB 'drive_total_*'"))
            for fid,info in links.items():
                k='drive_total_'+fid
                if k not in counts:
                    sender='Drive_'+info.get('album',info['name'])
                    db.execute("INSERT OR IGNORE INTO settings(key,value) SELECT ?,count(*) FROM submissions WHERE sender=?",(k,sender))
                    counts[k]=db.execute('SELECT value FROM settings WHERE key=?',(k,)).fetchone()[0]
                info['total']=int(counts[k])
    def remove_local(db,info,staged):
        sender='Drive_'+info.get('album',info['name'])
        album=ns['safe_user_folder'](sender)
        folder=ns['MEDIA']/album
        if folder.is_symlink() or folder.is_mount():raise DriveError('Cannot remove a linked or mounted album.')
        removed=set()
        rows=db.execute("SELECT id,state,stored_name FROM submissions WHERE sender=? AND state IN ('approved','pending')",(sender,)).fetchall()
        for row in rows:
            raw=row['stored_name']
            pending=row['state']=='pending'
            base=ns['PENDING'] if pending else folder
            name=Path(raw).name
            if not name or name in ('.','..') or raw!=(name if pending else album+'/'+name):continue
            target=base/name
            if base.is_symlink() or target.is_symlink():raise DriveError('Cannot remove symbolic links.')
            if target.exists():
                if not target.is_file():raise DriveError('Unexpected file type.')
                temp=ns['ROOT']/('.drive-remove-'+secrets.token_hex(18))
                target.rename(temp)
                staged.append((temp,target))
            db.execute('DELETE FROM submissions WHERE id=?',(row['id'],))
            if not pending:
                removed.add(raw)
                db.execute('DELETE FROM settings WHERE key=?',('video_audio:'+raw,))
                for table in ('person_tags','face_boxes','scan_queue'):
                    db.execute(f'DELETE FROM {table} WHERE path=?',(raw,))
        if removed and folder.is_dir() and not any(folder.iterdir()):
            removed.add(album)
            db.execute('DELETE FROM album_priority WHERE path=?',(album,))
        row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
        if row and removed:
            cfg=json.loads(row[0])
            for field in ('manual_order','items','folders','new_albums'):
                if isinstance(cfg.get(field),list):cfg[field]=[v for v in cfg[field] if v not in removed]
            db.execute("UPDATE settings SET value=? WHERE key='playback_config'",(json.dumps(cfg),))
        return folder if album in removed else None

    def status():
        with guard:
            links=folders()
            totals(links)
            with connect() as db:
                pending=dict(db.execute("SELECT sender,count(*) FROM submissions WHERE state='pending' GROUP BY sender"))
            for info in links.values():
                sender='Drive_'+info.get('album',info['name'])
                album=ns['safe_user_folder'](sender)
                folder=ns['MEDIA']/album
                info.update(pending=pending.get(sender,0),local=album if folder.is_dir() and not folder.is_symlink() else '')
            return dict(videoLimit=ns['video_limit_label'](ns['video_limit_mb']()),account=key().get('client_email',''),folders=links,busy=running.locked(),activity=activity.copy())
    def sync():
        if not running.acquire(False):return
        try:
            with guard:
                credentials=key()
                links=folders()
                totals({fid:info.copy() for fid,info in links.items()})
            if not credentials:return
            for fid,info in links.items():
                if not info['enabled']:continue
                added=already=0
                reasons=[]
                with connect() as db:
                    reset=db.execute('SELECT value FROM settings WHERE key=?',('drive_reset_'+fid,)).fetchone()
                    since=reset[0] if reset else ''
                message=''
                try:
                    token=drive_token(credentials)
                    for item in drive_files(token,fid):
                        suffix=Path(item['name']).suffix.lower()
                        is_video=suffix in ('.mp4','.mov')
                        size=int(item.get('size',0))
                        limit=ns['video_limit_mb']()*1048576 if is_video else DRIVE_LIMIT
                        def skip(reason):
                            reasons.append(dict(name=item['name'],reason=reason))
                        if item.get('mimeType')=='application/vnd.google-apps.folder':
                            skip('Subfolder. Link it separately to import its files.')
                            continue
                        if not is_video and suffix not in ('.jpg','.jpeg','.png','.bmp','.heic','.heif'):
                            skip('Unsupported file format.')
                            continue
                        if size<=0:
                            skip('File is empty or size unavailable.')
                            continue
                        if size>limit:
                            skip('File exceeds '+ns['video_limit_label'](limit//1048576)+' limit.')
                            continue
                        mid='drive:'+item['id']
                        with connect() as db:
                            if db.execute('SELECT 1 FROM mail_seen WHERE message_id=? AND received_at>=?',(mid,since)).fetchone():
                                already+=1
                                continue
                        if shutil.disk_usage(ns['MEDIA']).free<512*1024**2+size:
                            skip('Insufficient space. PhotoView reserves 512 MB.')
                            continue
                        try:
                            with tempfile.TemporaryDirectory(dir=ns['PENDING'],prefix='.drive-') as tmp:
                                if is_video:
                                    data=drive_video(token,item,Path(tmp),limit)
                                    suffix='.mp4'
                                else:
                                    data=drive_api(token,item['id'],photo=True,alt='media')
                                    if len(data)!=size:
                                        skip('Download size changed. Will retry.')
                                        continue
                                    if suffix in ('.heic','.heif'):
                                        data=drive_heif(Path(tmp),data)
                                        suffix='.jpg'
                                    if not drive_image(data,suffix):
                                        skip('Invalid image, mismatched format or over 50 megapixels.')
                                        continue
                                with guard:
                                    if key()!=credentials or folders().get(fid)!=info:break
                                    if is_video and max(size,data.stat().st_size)>ns['video_limit_mb']()*1048576:
                                        raise DriveError('Video exceeds the new Maintenance limit.')
                                    added+=ns['save_mail_attachments']('Drive_'+info.get('album',info['name']),mid,
                                        [(Path(item['name']).stem.encode()[:200].decode('utf8','ignore')+suffix,suffix,data)],info['direct'],drive=fid,drive_since=since)
                        except DriveError as exc:
                            skip(str(exc))
                            continue
                        except (subprocess.TimeoutExpired,ValueError,OSError,http.client.HTTPException) as exc:
                            skip('Processing failed ('+type(exc).__name__+'). Will retry.')
                            continue
                        if added>=25:
                            message='Batch complete. Remaining photos checked next cycle.'
                            break
                except DriveError as e:message=str(e)
                except Exception as e:message='Check failed ('+type(e).__name__+'). Will retry.'
                with guard:
                    activity[fid]=dict(at=int(time.time()),added=added,already=already,skipped=len(reasons),reasons=reasons,message=message)
                if added or message:ns['audit']('google-drive','drive_sync',info['name']+' '+str(added)+' imported. '+message)
        finally:running.release()
    def loop():
        wake.wait(30)
        while True:
            wake.clear()
            try:
                if secret.exists():sync()
            except Exception:pass
            wake.wait(300)
    @app.get('/api/drive')
    def get_drive(u=Depends(admin)):
        return status()
    @app.post('/api/drive')
    def change(req:Request,data:dict,u=Depends(admin)):
        if req.headers.get('x-photoview')!='drive' or u.get('must_change'):raise HTTPException(403,'Admin access required')
        action=data.get('action')
        purge=action=='remove' and data.get('purge') is True
        reset=False
        empty=None
        staged=[]
        fid=str(data.get('id',''))
        try:
            if action=='connect':
                candidate=data.get('key')
                if len(json.dumps(candidate))>16384:raise DriveError('Key file too large.')
                token=drive_token(candidate)
                try:
                    drive_api(token,pageSize=1,fields='files(id)')
                except DriveError as exc:
                    project=candidate['client_email'].split('@')[1].split('.')[0]
                    raise DriveError('Service account project '+project+' — '+str(exc)) from None
            if action=='add':
                match=re.fullmatch(r'(?:https://drive\.google\.com/drive/(?:u/\d+/)?folders/)?([\w-]{10,150})/?(?:[?#].*)?',fid.strip(),re.ASCII)
                if not match:raise DriveError('Paste a Google Drive folder link or ID.')
                fid=match[1]
                credentials=key()
                if not credentials:raise DriveError('Connect a service account first.')
                name=drive_folder(drive_token(credentials),fid)
                album=ns['safe_user_folder'](name)[:96]
                if not album.strip('_.-'):album='Folder_'+fid[-10:]
            with guard:
                links=folders()
                if action=='connect':
                    secret.parent.mkdir(exist_ok=True)
                    tmp=secret.with_suffix('.'+secrets.token_hex(8))
                    with os.fdopen(os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w') as out:
                        json.dump({k:candidate[k] for k in ('type','client_email','private_key')},out)
                    tmp.replace(secret)
                elif action=='disconnect':
                    secret.unlink(missing_ok=True)
                    activity.clear()
                elif action=='add':
                    if key()!=credentials:raise DriveError('Account changed. Try again.')
                    if fid in links:raise DriveError('That Google Drive folder is already linked.')
                    if any(ns['safe_user_folder'](i.get('album',i['name'])).lower()==album.lower() for i in links.values()):
                        raise DriveError('That album name is already linked. Rename the folder in Google Drive and try again.')
                    links[fid]=dict(name=name,album=album,direct=data.get('direct') is True,enabled=True)
                elif action in ('direct','enabled','remove','reimport') and fid in links:
                    reset=action=='reimport' or (action=='remove' and data.get('reset') is True)
                    if reset or purge:
                        if purge and data.get('confirm_local') is not True:raise DriveError('Confirm local photo removal.')
                        if reset and data.get('confirmed') is not True:raise DriveError('Confirm the history reset first.')
                        if running.locked():raise DriveError('A check is running. Please retry when it finishes.')
                        if action=='reimport' and (not key() or not links[fid]['enabled']):
                            raise DriveError('Connect Google Drive and enable this folder first.')
                        activity.pop(fid,None)
                    if action=='remove':
                        removed_info=links.pop(fid)
                        activity.pop(fid,None)
                    elif action!='reimport':links[fid][action]=data.get('value') is True
                elif action!='sync':raise DriveError('Unknown folder or command.')
                if action in ('add','remove','direct','enabled','reimport'):
                    try:
                        with connect() as db:
                            db.execute('BEGIN IMMEDIATE')
                            if purge:empty=remove_local(db,removed_info,staged)
                            if reset:
                                # Limit the reset to this folder, including imports made before folder tracking.
                                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",('drive_reset_'+fid,datetime.now(timezone.utc).isoformat()))
                                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,0)",('drive_total_'+fid,))
                            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('drive_folders',?)",(json.dumps(links),))
                    except Exception:
                        for temp,target in reversed(staged):temp.rename(target)
                        raise
                    for temp,target in staged:temp.unlink()
                    if empty:
                        try:empty.rmdir()
                        except OSError:pass
                    if purge:ns['audit'](u['username'],'drive_local_removed',removed_info['name']+' '+str(len(staged))+' files')
                wake.set()
            ns['audit'](u['username'],'drive_settings','unlink_reset' if action=='remove' and reset else action)
            return status()
        except DriveError as e:raise HTTPException(400,str(e))
        except Exception:raise HTTPException(502,'Could not complete the request. Check Google access and the Pi connection.')
    threading.Thread(target=loop,name='drive-import',daemon=True).start()
    ns['drive_sync']=sync


DRIVE_HTML = r"""<section id="integration-drive" role="tabpanel" aria-labelledby="integration-tab-drive" hidden>
<style>
#gd-history .gd-skipped{list-style:none;padding:0 14px;border-left:3px solid #e5ac37;max-height:260px;overflow:auto}
#gd-history .gd-skipped li{display:flex;flex-wrap:wrap;gap:4px 16px;overflow-wrap:anywhere;font-size:14px}
#gd-history .gd-skipped strong{flex:1 1 220px;min-width:0}
#gd-history .gd-skipped span{flex:2 1 260px;color:var(--sub)}
#gd-nav{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:18px}
#gd-nav button[aria-pressed=false]{background:transparent;color:var(--text);border:1px solid var(--line)}
#integration-drive [hidden]{display:none!important}
.gd-row{display:flex;flex-wrap:wrap;align-items:center;gap:14px;padding:15px 0;border-top:1px solid var(--line)}
.gd-row strong{flex:1;min-width:140px;overflow-wrap:anywhere}
#integration-drive input{max-width:100%;box-sizing:border-box}
#integration-drive p{overflow-wrap:anywhere}
#integration-drive li{margin-bottom:10px}
#integration-settings>.integration-tabs{flex-wrap:wrap}
</style>
<dialog id="gd-confirm" style="background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:14px;max-width:min(440px,85vw)">
<h3 id="gd-title"></h3><p id="gd-explain"></p>
<label id="gd-choice"><input type="checkbox" id="gd-reset"> Reset import history for this folder</label>
<p id="gd-local"><label><input id="gd-purge" type="checkbox"> Remove imported photos, videos and pending copies from this Pi</label></p>
<p id="gd-warning">This resets the folder total. Files still in Drive can import again, including previously blocked files. Keeping local copies may result in duplicates.</p>
<p><button type="button" id="gd-cancel" autofocus>Cancel</button> <button type="button" id="gd-accept"></button></p></dialog>
<div id="gd-nav"><button type="button">Connection</button><button type="button">Folders</button><button type="button">Activity</button></div>
<p id="gd-msg" role="status"></p>
<div id="gd-connect">
<h2>Google Drive</h2><p id="gd-account"></p>
<div id="gd-setup"><ol>
<li>In <a href="https://console.cloud.google.com/apis/library/drive.googleapis.com" target="_blank" rel="noopener">Google Cloud</a>, choose or create a project and enable Google Drive API.</li>
<li>Create a dedicated <a href="https://console.cloud.google.com/iam-admin/serviceaccounts" target="_blank" rel="noopener">service account</a> without project roles. Open it and choose Keys → Add key → Create new key → JSON.</li>
<li>On a trusted HTTPS connection, select that private JSON file below. Keep it private. PhotoView stores it on this Pi for unattended read-only imports.</li>
</ol><input type="file" accept=".json" id="gd-key"> <button id="gd-link" type="button">Connect</button></div>
<button id="gd-disconnect" type="button" hidden>Disconnect</button>
<p>Share each family folder with the service account as Viewer. Give family members Editor access only to their own folders. Then open Folders to paste each folder link.</p>
</div>
<div id="gd-family" hidden><h2>Folders</h2>
<p id="gd-share"></p>
<div id="gd-list"></div>
<form id="gd-form" class="gd-row">
<label>Google Drive folder link<br><input required id="gd-url" placeholder="https://drive.google.com/…" size="48"></label>
<label>New files<br><select id="gd-mode"><option value="review">Needs approval</option><option value="direct">Straight to slideshow</option></select></label>
<button>Link folder</button></form>
<p>PhotoView uses the folder name from Google Drive when you link it. Existing files are included on the first check. Changes apply to future imports. Review files in Import → Pending approval.</p>
<p>Only files directly inside the folder are checked. JPG, PNG, BMP, HEIC and HEIF up to 25 MB each. HEIC and HEIF are saved as JPEG. MP4 and MOV up to <strong id="gd-limit">the Maintenance limit</strong> each. MOV files are saved as MP4. Removing a link or deleting a Drive file keeps local copies.</p></div>
<div id="gd-activity" hidden><h2>Sync activity</h2><p>Checks every five minutes, up to 25 new files per folder per check. Totals include files sent for approval and remain after a restart.</p>
<button type="button" id="gd-sync">Check now</button><div id="gd-history"></div></div>
<script>(()=>{
const el=id=>document.getElementById('gd-'+id),nav=[...el('nav').children],panels=['connect','family','activity'];
let selected=false,working=false;
function show(i){selected=true;nav.forEach((b,j)=>{b.setAttribute('aria-pressed',String(i===j));el(panels[j]).hidden=i!==j})}
nav.forEach((b,i)=>b.onclick=()=>{show(i);request()});
function node(tag,text,parent){let n=document.createElement(tag);n.textContent=text;parent.append(n);return n}
function confirmFolder(id,f,action){
 const unlink=action==='remove',dialog=el('confirm'),box=el('reset');
 el('title').textContent=(unlink?'Unlink ':'Re-import files from ')+f.name+'?';
 el('explain').textContent=unlink?'Local files and pending approvals will stay on this Pi.':'Reset import history and check this folder again. Files will '+(f.direct?'go straight into the slideshow.':'go to Pending approval.');
 el('choice').hidden=!unlink;box.checked=!unlink;
 const purge=el('purge');purge.checked=false;el('local').hidden=!unlink;
 purge.onchange=()=>{el('explain').textContent=purge.checked?'Permanently delete this folder’s imported files in its local album and its pending copies. Other files, moved files and Google Drive originals stay intact.':'Local files and pending approvals will stay on this Pi.';
 box.onchange()};
 box.onchange=()=>{el('warning').hidden=!box.checked;el('accept').textContent=unlink?(purge.checked?'Unlink and delete local files':box.checked?'Unlink and reset':'Unlink'):'Reset and re-import'};
 box.onchange();
 el('cancel').onclick=()=>dialog.close();
 el('accept').onclick=()=>{if(working)return;dialog.close();request({action,id,reset:box.checked,confirmed:box.checked,purge:purge.checked,confirm_local:purge.checked})};
 dialog.showModal()
}
function render(x){
 el('limit').textContent=x.videoLimit;
 if(!selected)show(x.account?1:0);
 el('account').textContent=x.account?'Connected as '+x.account:'No account connected';
 el('setup').hidden=!!x.account;el('disconnect').hidden=!x.account;
 el('share').textContent=x.account?'Share each folder as Viewer with '+x.account:'Connect a Google service account first.';
 el('form').hidden=!x.account;el('sync').disabled=!x.account||x.busy;
 el('sync').textContent=x.busy?'Checking…':'Check now';
 el('list').replaceChildren();el('history').replaceChildren();
 if(!Object.keys(x.folders).length)el('history').textContent='No folders linked yet.';
 for(const [id,f] of Object.entries(x.folders)){
  let row=node('div','',el('list'));row.className='gd-row';
  let a=node('a',f.name,node('strong','',row));a.href='https://drive.google.com/drive/folders/'+encodeURIComponent(id);a.target='_blank';a.rel='noopener';
  a.className='gd-drive';a.title='Open in Google Drive';
  if(f.local)node('a','Images',row).href='/database#album-'+encodeURIComponent(f.local);
  if(!f.direct||f.pending){
   const queue=node('a','Pending approval'+(f.pending?' ('+f.pending+')':''),row);
   queue.href='/import#tab-pending';queue.title='Open the approval queue for all folders';
  }
  let mode=node('select','',row);mode.setAttribute('aria-label',f.name+' approval');
  mode.add(new Option('Needs approval','review'));mode.add(new Option('Straight to slideshow','direct'));mode.selectedIndex=f.direct?1:0;
  mode.onchange=()=>request({action:'direct',id,value:mode.value==='direct'});
  let label=node('label',' Enabled',row),cb=document.createElement('input');cb.type='checkbox';cb.checked=f.enabled;label.prepend(cb);
  cb.onchange=()=>request({action:'enabled',id,value:cb.checked});
  let retry=node('button','Re-import files',row);retry.type='button';retry.disabled=!x.account||!f.enabled;
  retry.onclick=()=>confirmFolder(id,f,'reimport');
  let del=node('button','Unlink',row);del.type='button';del.onclick=()=>confirmFolder(id,f,'remove');
  let s=x.activity[id];node('p',f.name+' · '+(!x.account?'Disconnected':!f.enabled?'Paused':s?new Date(s.at*1000).toLocaleString()+' · '+s.added+' imported · '+s.already+' already imported · '+s.skipped+' skipped '+s.message:'Waiting for first check'),el('history'));
  node('strong',' · Total imported: '+f.total,el('history').lastElementChild);
  if(x.account&&f.enabled&&s?.reasons?.length){
   const list=node('ul','',el('history'));list.className='gd-skipped';
   for(const detail of s.reasons){
    const line=node('li','',list);
    node('strong',detail.name,line);node('span',detail.reason,line);
   }
  }
 }
}
async function request(data){
 if(working)return;working=true;
 const controls=[...document.querySelectorAll('#integration-drive button,#integration-drive input,#integration-drive select')];
 const disabled=controls.map(c=>c.disabled);
 if(data){controls.forEach(c=>c.disabled=true);el('msg').textContent='Please wait…'}
 let x;
 try{
 const r=await fetch('/api/drive',data?{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView':'drive'},body:JSON.stringify(data)}:{cache:'no-store'});
 const result=await r.json();if(!r.ok)throw Error(result.detail||'Request failed');x=result;
 if(data){el('msg').textContent=data.action==='reimport'?'Re-import requested. See Activity for results.':data.action==='sync'?'Check requested.':'Saved.';if(data.action==='add')el('form').reset();if(data.action==='connect')show(1);if(data.action==='reimport')show(2);if(['sync','add','reimport'].includes(data.action))setTimeout(()=>request(),1500)}
 }catch(e){el('msg').textContent=e.message;if(data)setTimeout(()=>request(),500)}
 finally{working=false;if(data)controls.forEach((c,i)=>c.disabled=disabled[i]);if(x)render(x)}
}
el('form').onsubmit=e=>{e.preventDefault();request({action:'add',id:el('url').value,direct:el('mode').value==='direct'})};
el('link').onclick=async()=>{if(location.protocol!=='https:'){el('msg').textContent='Open PhotoView over HTTPS before connecting.';return}try{const file=el('key').files[0];if(!file||file.size>16384)throw Error();const key=JSON.parse(await file.text());el('key').value='';request({action:'connect',key})}catch{el('msg').textContent='Select a valid service account JSON key.'}};
el('disconnect').onclick=()=>{if(confirm('Remove the saved key and stop imports? Folder links and local files will stay.'))request({action:'disconnect'})};
el('sync').onclick=()=>request({action:'sync'});
setInterval(()=>{if(!document.hidden&&!el('activity').hidden&&!document.getElementById('integration-drive').hidden)request()},5000);
request()
})()</script></section>"""


def register(ns):
    register_drive(ns)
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
                content = INTEGRATION_TABS_START + content + '</section><section id="integration-whatsapp" role="tabpanel" aria-labelledby="integration-tab-whatsapp" hidden>' + ADMIN_HTML.replace('</h2>', '</h2>' + WHATSAPP_HELP, 1) + '</section>' + DRIVE_HTML + '</div>' + INTEGRATION_TABS_SCRIPT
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
<button id="integration-tab-drive" type="button" role="tab" aria-controls="integration-drive" aria-selected="false" tabindex="-1">Google Drive</button>
</div><section id="integration-email" role="tabpanel" aria-labelledby="integration-tab-email">'''

INTEGRATION_TABS_SCRIPT = '''<script>(()=>{
const root=document.getElementById('integration-settings'),tabs=[...root.querySelectorAll('[role=tab]')];
function select(name,focus=false){if(!['email','whatsapp','drive'].includes(name))name='email';for(const tab of tabs){const active=tab.id==='integration-tab-'+name;tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;document.getElementById(tab.getAttribute('aria-controls')).hidden=!active;if(active&&focus)tab.focus()}try{sessionStorage.setItem('photoview.integration.tab',name)}catch{}}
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

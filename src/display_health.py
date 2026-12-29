"""Bounded local-player diagnostics and optional HDMI mirroring."""
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path


def clean(value, limit=240):
    return re.sub(r'[\x00-\x1f\x7f]', ' ', str(value or '').split('?')[0])[:limit]


def hdmi_outputs(root=Path('/sys/class/drm')):
    rows=[]
    for port in sorted(root.glob('card*-HDMI-A-*')):
        try:
            row=dict(name=port.name.split('-',1)[1],connected=(port/'status').read_text().strip()=='connected')
            for key in ('enabled','dpms'):
                row[key]=(port/key).read_text().strip() if (port/key).exists() else 'unknown'
            rows.append(row)
        except OSError:continue
    return rows


def mode_hz(mode):
    refresh=mode.get('refresh',60)
    return refresh/1000 if refresh>1000 else refresh


def restore_layout(outputs):
    args=[]
    for output in outputs:
        args+=['--output',output['name']]
        if not output.get('enabled'):
            args+=['--off'];continue
        mode=next((m for m in output.get('modes',[]) if m.get('current')),None)
        if not mode:raise ValueError('Cannot preserve the current HDMI mode.')
        pos=output.get('position',{'x':0,'y':0})
        args+=['--on','--mode',f"{mode['width']}x{mode['height']}@{mode_hz(mode):.3f}Hz",'--scale',str(output.get('scale',1)),'--transform',output.get('transform','normal'),'--pos',f"{pos['x']},{pos['y']}"]
    return args


def mirror_plan(outputs, enabled, low_memory=False):
    """Use only advertised modes; overlap equal logical outputs, never stretch."""
    outputs=sorted(outputs,key=lambda o:o.get('name',''))
    if not outputs or enabled and len(outputs)<2:raise ValueError('Connect a second HDMI screen to mirror the display.')
    if any(not re.fullmatch(r'HDMI-A-[0-9]+', o.get('name','')) for o in outputs):
        raise ValueError('Unsupported HDMI output name.')
    common=None
    for output in outputs:
        sizes={(m['width'],m['height']) for m in output.get('modes',[]) if m.get('width',0)>0 and m.get('height',0)>0}
        common=sizes if common is None else common & sizes
    maximum=(1280,720) if low_memory else (1920,1080)
    allowed=[s for s in common or [] if s[0]<=maximum[0] and s[1]<=maximum[1]]
    if enabled and not allowed:raise ValueError('The screens have no shared supported mode at or below '+str(maximum[0])+' × '+str(maximum[1])+'.')
    size=max(allowed,key=lambda s:s[0]*s[1]) if enabled else None
    args=[]
    for i,output in enumerate(outputs):
        args+=['--output',output['name']]
        if not enabled and i:
            args+=['--off'];continue
        modes=output.get('modes',[])
        matches=[m for m in modes if (m['width'],m['height'])==size] if enabled else [m for m in modes if m.get('preferred')]
        if not matches:matches=[m for m in modes if m.get('current')]
        if not matches:raise ValueError('No usable mode reported for '+output['name']+'.')
        mode=min(matches,key=lambda m:abs(mode_hz(m)-60))
        args+=['--on','--mode',f"{mode['width']}x{mode['height']}@{mode_hz(mode):.3f}Hz",'--scale','1','--transform','normal','--pos','0,0']
    return args,size


def layout_matches(outputs, enabled, size):
    outputs=sorted(outputs,key=lambda o:o.get('name',''))
    if not outputs:return False
    for i,output in enumerate(outputs):
        if not enabled and i:
            if output.get('enabled'):return False
            continue
        if not output.get('enabled') or output.get('position')!={'x':0,'y':0} or output.get('scale',1)!=1 or output.get('transform','normal')!='normal':return False
        if enabled and not any(m.get('current') and (m['width'],m['height'])==size for m in output.get('modes',[])):return False
    return True


class DisplayDiagnostics:
    EVENTS={'player_started','media_started','media_ended','media_error','video_play_rejected','video_waiting','video_stalled','video_stalled_skipped','video_resumed','browser_error','browser_unhandled_rejection','player_page_hidden','player_page_visible','playlist_error','playlist_recovered'}
    FAULTS={'media_error','video_play_rejected','video_stalled','video_stalled_skipped','browser_error','browser_unhandled_rejection','playlist_error'}

    def __init__(self, ns):
        self.ns=ns;self.root=ns['ROOT'];self.lock=threading.Lock();self.started=time.monotonic()
        self.last_seen=0;self.last_summary=-60;self.last_hdmi=None;self.last_service=None;self.last_service_check=-60
        self.heartbeat_lost=False;self.stalled=False;self.last_slide=None;self.last_position=None;self.last_advance=self.started
        self.recent={};self.requests=deque();self.last_event='No player events yet.';self.telemetry={}
        self.mirror=dict(message='Single-display output. Mirroring is off.',active=False)
        self.last_mirror_attempt=-60;self.last_mirror_signature=None
        self.logger=logging.getLogger('photoview.playback.'+str(self.root))
        self.logger.setLevel(logging.INFO);self.logger.propagate=False
        if not self.logger.handlers:
            handler=RotatingFileHandler(self.root/'playback.log',maxBytes=1024*1024,backupCount=3)
            formatter=logging.Formatter('%(asctime)sZ %(message)s');formatter.converter=time.gmtime
            handler.setFormatter(formatter);self.logger.addHandler(handler)
        try:self.boot=(Path('/proc/sys/kernel/random/boot_id').read_text().strip())[:12]
        except OSError:self.boot='unknown'
        self.log('display_monitor_started','build='+ns['BUILD_VERSION'])

    def log(self, event, detail='', routine=False):
        text=clean(detail,600)
        self.logger.info('boot=%s uptime=%.1fs %s | %s',self.boot,time.monotonic()-self.started,event,text)
        self.last_event=event+' · '+text
        if not routine:
            try:self.ns['audit']('display',event,text[:300])
            except Exception:self.logger.warning('audit_write_failed | event=%s',event)

    def event(self, data):
        event=data.get('event')
        if event not in self.EVENTS:raise ValueError('Unknown player event.')
        detail=clean(data.get('path'))+' · '+clean(data.get('detail'))
        now=time.monotonic()
        with self.lock:
            while self.requests and now-self.requests[0]>=60:self.requests.popleft()
            if len(self.requests)>=90:return False
            self.requests.append(now)
            if event=='player_started':self.last_mirror_signature=None;self.last_mirror_attempt=-60
            key=(event,detail)
            if event not in ('media_started','media_ended') and now-self.recent.get(key,-60)<30:return False
            self.recent[key]=now
            if len(self.recent)>128:self.recent={k:v for k,v in self.recent.items() if now-v<60}
            self.log(event,detail,routine=event not in self.FAULTS)
        return True

    def report(self, data):
        now=time.monotonic();health=data.get('health')
        if not isinstance(health,dict):health={}
        with self.lock:
            self.last_seen=now
            if self.heartbeat_lost:
                self.log('player_heartbeat_restored','Local browser is reporting again.');self.heartbeat_lost=False
            kind=health.get('kind') if health.get('kind') in ('video','image','greeting') else 'loading'
            position=health.get('position')
            if not isinstance(position,(int,float)) or not math.isfinite(position):position=None
            slide=clean(health.get('path') or data.get('path'))
            self.telemetry=dict(kind=kind,path=slide,position=position,paused=health.get('paused') is True,ended=health.get('ended') is True,ready=health.get('ready'),visibility=clean(health.get('visibility'),20))
            if slide!=self.last_slide or kind!='video' or position is not None and (self.last_position is None or abs(position-self.last_position)>.1):
                self.last_advance=now
                if self.stalled:self.log('playback_resumed',slide);self.stalled=False
            self.last_slide=slide;self.last_position=position
            if kind=='video' and not self.telemetry['ended'] and now-self.last_advance>30 and not self.stalled:
                self.log('playback_not_advancing',slide+' · position='+str(position)+' · paused='+str(self.telemetry['paused']));self.stalled=True
            if now-self.last_summary>=60:
                self.log('player_heartbeat',json.dumps(self.telemetry,separators=(',',':')),routine=False);self.last_summary=now

    def preference(self):
        with self.ns['connect']() as db:row=db.execute("SELECT value FROM settings WHERE key='display_mirror'").fetchone()
        return None if row is None else row[0]=='1'

    def wlr(self, args):
        tool=shutil.which('wlr-randr')
        if not tool:raise ValueError('Mirroring needs the wlr-randr package. See the Display Read me.')
        runtime=Path('/run/user')/str(os.getuid())
        sockets=[p for p in sorted(runtime.glob('wayland-*')) if p.is_socket() and p.stat().st_uid==os.getuid()]
        if not sockets:raise ValueError('The local Wayland display session is not running.')
        env=dict(os.environ,XDG_RUNTIME_DIR=str(runtime),WAYLAND_DISPLAY=sockets[0].name)
        result=subprocess.run([tool]+args,env=env,capture_output=True,text=True,timeout=4)
        if result.returncode:raise ValueError('The display compositor could not apply the layout: '+clean(result.stderr,180))
        return json.loads(result.stdout) if args==['--json'] else None

    def configure_mirror(self, ports, now):
        enabled=self.preference()
        connected=[p['name'] for p in ports if p['connected']]
        signature=(enabled,tuple(connected))
        if enabled is None:return
        if len(ports)<2:
            self.mirror=dict(active=False,message='This Pi exposes only one HDMI output.');return
        if not connected:
            self.mirror=dict(active=False,message='No HDMI screen is connected.')
            self.last_mirror_signature=None;return
        if signature==self.last_mirror_signature:return
        if now-self.last_mirror_attempt<30:return
        self.last_mirror_attempt=now
        changed=False;rollback=[]
        try:
            outputs=[o for o in self.wlr(['--json']) if o['name'] in connected]
            if len(outputs)!=len(connected):raise ValueError('Waiting for the compositor to detect both HDMI screens.')
            applying_mirror=enabled and len(outputs)>=2
            args,size=mirror_plan(outputs,applying_mirror,self.ns['LOW_MEMORY'])
            if not layout_matches(outputs,applying_mirror,size):
                rollback=restore_layout(outputs);self.wlr(args);changed=True
            verified=[o for o in self.wlr(['--json']) if o['name'] in connected]
            if not layout_matches(verified,applying_mirror,size):raise ValueError('The compositor did not confirm matching outputs.')
            message='Mirroring both screens at '+str(size[0])+' × '+str(size[1])+'.' if applying_mirror else 'Mirroring saved; connect a second HDMI screen.' if enabled else 'Single-display output; the second output is disabled when both screens are connected.'
            self.mirror=dict(active=bool(applying_mirror),message=message);self.last_mirror_signature=signature
            self.log('display_mirror_applied',message)
        except (OSError,ValueError,KeyError,TypeError,subprocess.TimeoutExpired) as exc:
            message=clean(exc)
            if changed:
                try:self.wlr(rollback);message+=' Previous layout restored.'
                except (OSError,ValueError,subprocess.TimeoutExpired):message+=' Could not restore the previous layout.'
            if self.mirror.get('message')!=message:self.log('display_mirror_failed',message)
            self.mirror=dict(active=False,message=message)

    def tick(self):
        now=time.monotonic()
        with self.lock:
            if now-self.started>45 and now-(self.last_seen or self.started)>30 and not self.heartbeat_lost:
                self.log('player_heartbeat_lost','No local player report for over 30 seconds; browser may be closed or unresponsive.');self.heartbeat_lost=True
        ports=hdmi_outputs()
        if ports!=self.last_hdmi:
            self.log('hdmi_outputs_changed',json.dumps(ports,separators=(',',':')));self.last_hdmi=ports;self.last_mirror_signature=None
        if now-self.last_service_check>=60:
            self.last_service_check=now
            try:
                result=subprocess.run(['systemctl','show','photoview-display','-p','MainPID','-p','NRestarts','-p','ActiveState','-p','SubState','-p','Result'],capture_output=True,text=True,timeout=3)
                if result.returncode==0:
                    state=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
                    if state!=self.last_service:
                        self.log('display_service_state',json.dumps(state,separators=(',',':')));self.last_service=state;self.last_mirror_signature=None
            except (OSError,subprocess.TimeoutExpired):pass
        self.configure_mirror(ports,now)


def register(ns):
    from fastapi import Depends,HTTPException,Request
    from fastapi.responses import PlainTextResponse,HTMLResponse
    monitor=DisplayDiagnostics(ns);ns['display_monitor']=monitor
    ns['display_health_tick']=monitor.tick;ns['display_health_report']=monitor.report
    ns['DISPLAY_DIAGNOSTICS_JS']=PLAYER_JS
    ns['DISPLAY_HEALTH_PANEL']=PANEL_HTML
    ns['ACTIVITY_FILTER_HTML']=FILTER_HTML
    app=ns['app'];admin=ns['require_admin']

    @app.post('/api/display/event')
    async def player_event(request:Request):
        if request.client.host not in ('127.0.0.1','::1') or request.headers.get('x-photoview-player')!='1':raise HTTPException(403)
        raw=b''
        async for chunk in request.stream():
            raw+=chunk
            if len(raw)>4096:raise HTTPException(413,'Player event too large.')
        try:
            data=json.loads(raw)
            if not isinstance(data,dict):raise ValueError()
            recorded=monitor.event(data)
        except (ValueError,TypeError):raise HTTPException(400,'Invalid player event.')
        return dict(ok=True,recorded=recorded)

    @app.get('/api/display/diagnostics')
    def diagnostics(user=Depends(admin)):
        age=time.monotonic()-(monitor.last_seen or monitor.started)
        return dict(outputs=hdmi_outputs(),mirror=monitor.preference() is True,mirror_supported=len(hdmi_outputs())>=2,mirror_status=monitor.mirror,mirror_tool=bool(shutil.which('wlr-randr')),player_live=bool(monitor.last_seen and age<30),last_report_seconds=round(age),telemetry=monitor.telemetry,last_event=monitor.last_event)

    @app.post('/api/display/mirror')
    def set_mirror(data:dict,user=Depends(admin)):
        if type(data.get('enabled')) is not bool:raise HTTPException(400,'Choose mirror on or off.')
        if len(hdmi_outputs())<2:raise HTTPException(409,'This Pi exposes only one HDMI output.')
        if not shutil.which('wlr-randr'):raise HTTPException(409,'Install wlr-randr on this Pi first. See the Display Read me.')
        with ns['connect']() as db:db.execute("INSERT INTO settings(key,value) VALUES('display_mirror',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",('1' if data['enabled'] else '0',))
        monitor.last_mirror_signature=None;monitor.last_mirror_attempt=-60
        ns['audit'](user['username'],'display_mirror_saved','enabled' if data['enabled'] else 'disabled')
        return diagnostics(user)

    @app.get('/api/display/diagnostics/log',response_class=PlainTextResponse)
    def diagnostic_log(user=Depends(admin)):
        return PlainTextResponse((ns['ROOT']/'playback.log').read_text(errors='replace')[-64000:],headers={'Cache-Control':'no-store'})

    @app.get('/api/display/diagnostics/entries')
    def diagnostic_entries(user=Depends(admin)):
        path=ns['ROOT']/'playback.log'
        with path.open('rb') as stream:
            stream.seek(0,2);size=stream.tell();stream.seek(max(0,size-256000))
            lines=stream.read().decode('utf-8','replace').splitlines()[-500:]
        rows=[]
        for line in reversed(lines):
            match=re.match(r'^(\S+ \S+) (boot=\S+ uptime=\S+) ([a-z_]+) \| (.*)$',line)
            if match:rows.append(dict(at=match[1],actor=match[2],action=match[3],detail=match[4]))
        return rows

    @app.get('/api/display/diagnostics/view',response_class=HTMLResponse)
    def diagnostic_view(user=Depends(admin)):
        body='<h2>Playback, HDMI and browser logs</h2><p>Latest 500 entries from the rotating playback log. Times are UTC; boot and elapsed-time markers distinguish restarts and clock changes.</p>'+ns.get('ACTIVITY_FILTER_HTML',FILTER_HTML)+'''<p id="display-log-count" role="status"></p><div id="display-log-rows" style="overflow:auto"></div><p><a href="/api/display/diagnostics/log">Open raw log</a></p><script>
async function loadActivity(){try{const r=await fetch('/api/display/diagnostics/entries',{cache:'no-store'}),x=await r.json();if(!r.ok)throw Error(x.detail||'Could not load playback log');const rows=window.filterPhotoViewLogRows(x),table=document.createElement('table');for(const row of rows){const tr=document.createElement('tr');for(const field of ['at','actor','action','detail']){const td=document.createElement('td');td.textContent=row[field];tr.append(td)}table.append(tr)}document.getElementById('display-log-rows').replaceChildren(table);document.getElementById('display-log-count').textContent=rows.length+' matching entries out of '+x.length}catch(e){document.getElementById('display-log-count').textContent=e.message}}
loadActivity();setInterval(()=>{if(!document.hidden)loadActivity()},5000);</script>'''
        return HTMLResponse(ns['page']('System Status',body,user),headers={'Cache-Control':'no-store'})


PLAYER_JS=r'''
function diagEvent(event,detail='',path){
 const selected=items[at];
 fetch('/api/display/event',{method:'POST',headers:{'Content-Type':'application/json','X-PhotoView-Player':'1'},keepalive:true,body:JSON.stringify({event,path:path??selected?.path??'',detail:String(detail).slice(0,240)})}).catch(()=>{});
}
function displayHealthSnapshot(){
 const video=movie.style.display==='block';
 return {kind:video?'video':visible?.kind||'loading',path:video?items[at]?.path:visible?.path,position:video?movie.currentTime:null,paused:video?movie.paused:false,ended:video?movie.ended:false,ready:movie.readyState,visibility:document.visibilityState};
}
window.addEventListener('error',e=>diagEvent('browser_error',e.message||'Script/resource error'));
window.addEventListener('unhandledrejection',e=>diagEvent('browser_unhandled_rejection',e.reason?.message||String(e.reason)));
document.addEventListener('visibilitychange',()=>diagEvent(document.hidden?'player_page_hidden':'player_page_visible'));
movie.addEventListener('ended',()=>diagEvent('media_ended','Video finished'));
movie.addEventListener('waiting',()=>diagEvent('video_waiting','Waiting for video data'));
movie.addEventListener('stalled',()=>diagEvent('video_stalled','Browser reports video stalled'));
movie.addEventListener('playing',()=>diagEvent('video_resumed','Video playing'));
movie.addEventListener('error',()=>diagEvent('media_error','Video decoder/load error code '+(movie.error?.code||'unknown')));
for(const image of imgs)image.addEventListener('error',()=>diagEvent('media_error','Image could not be loaded'));
diagEvent('player_started','Local browser display page opened');
'''

PANEL_HTML=r'''<section class="settings-card"><h2>HDMI output and playback diagnostics</h2>
<p id="display-health-summary" role="status">Reading display status…</p><ul id="display-output-list"></ul>
<label style="display:flex;align-items:center;gap:10px"><input id="display-mirror" type="checkbox" disabled> Mirror the same image and video on a second HDMI screen</label>
<p id="display-mirror-status" role="status"></p><p><small>Changes save automatically. Both screens use the same supported resolution, up to 1080p (720p in lightweight mode). A second physical HDMI output and wlr-randr are required. USB display adapters are not supported.</small></p>
<details><summary>Read me — screens and diagnostic logs</summary><p>Connect the second screen and turn on mirroring. Both HDMI outputs show the same player, including videos, clock and transitions. Turning mirroring off disables the secondary output when both screens are connected. A Pi with one HDMI output cannot use this option.</p><p>Existing installations may need the system package once: <code>sudo apt-get update &amp;&amp; sudo apt-get install -y wlr-randr</code>. New installers include it.</p><p>Playback starts/ends, browser errors, HDMI changes and a once-per-minute heartbeat are written to a rotating playback log (up to about 4 MB). Important failures also appear in System logs. A missing heartbeat indicates an unresponsive or closed browser, not proof of a crash. HDMI detection reports the cable/display connection, not whether a TV is visibly showing the image. Log timestamps are UTC, with boot and elapsed-time markers.</p></details>
<p><a href="/api/display/diagnostics/view" target="_blank" rel="noopener">View and filter playback / HDMI / browser logs</a></p>
</section><script>(()=>{const toggle=document.getElementById('display-mirror'),status=document.getElementById('display-mirror-status');let saving=false;
async function refresh(){if(saving||document.hidden)return;try{const r=await fetch('/api/display/diagnostics',{cache:'no-store'}),s=await r.json();if(!r.ok)throw Error(s.detail||'Could not read display status');document.getElementById('display-health-summary').textContent=s.player_live?'Local player is reporting normally.':'No recent local-player heartbeat ('+s.last_report_seconds+' seconds).';const list=document.getElementById('display-output-list');list.replaceChildren();for(const o of s.outputs){const li=document.createElement('li');li.textContent=o.name+' · '+(o.connected?'Connected':'Disconnected')+' · '+o.enabled;list.append(li)}toggle.checked=s.mirror;toggle.disabled=!s.mirror_supported||!s.mirror_tool;status.textContent=!s.mirror_supported?'This Pi has only one detected HDMI output.':!s.mirror_tool?'Install wlr-randr to enable mirrored output.':s.mirror_status.message}catch(e){status.textContent=e.message}}
toggle.onchange=async()=>{const enabled=toggle.checked;saving=true;toggle.disabled=true;status.textContent='Saving display setting…';try{const r=await fetch('/api/display/mirror',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled})}),s=await r.json();if(!r.ok)throw Error(s.detail||'Could not save display setting');status.textContent='Saved. Display layout will update within 15 seconds.'}catch(e){toggle.checked=!enabled;status.textContent=e.message}finally{saving=false;toggle.disabled=false}};
refresh();setInterval(refresh,15000)})();</script>'''

FILTER_HTML=r'''<div style="display:flex;gap:12px;align-items:end;flex-wrap:wrap;margin:16px 0"><label>Log category<select id="log-filter-category"><option value="all">All categories</option><option value="playback">Playback</option><option value="heartbeat">Heartbeat</option><option value="hdmi">HDMI and displays</option><option value="browser">Browser</option><option value="updates">Updates and restarts</option><option value="network">Network</option><option value="uploads">Uploads and USB</option><option value="email">Email</option><option value="security">Accounts and security</option><option value="system">Other system events</option></select></label><label>Search logs<input id="log-filter-search" type="search" placeholder="Filename, error or event" style="min-width:220px"></label><label style="display:flex;align-items:center;gap:8px"><input id="log-filter-problems" type="checkbox"> Problems only</label></div><script>
function photoViewLogCategory(action){
 if(action.startsWith('player_heartbeat'))return 'heartbeat';
 if(action.startsWith('browser_')||action==='display_service_state')return 'browser';
 if(action.startsWith('hdmi_')||action.startsWith('display_mirror'))return 'hdmi';
 if(/^(media_|video_|playback_|playlist_|player_|display_monitor)/.test(action))return 'playback';
 if(/^(update_|version_|restore_|application_restart)/.test(action))return 'updates';
 if(/^(wifi_|network_)/.test(action))return 'network';
 if(/^(group_|usb_|image_|web_upload)/.test(action))return 'uploads';
 if(/^(mailbox_|imap_)/.test(action))return 'email';
 if(/^(user_|password_|login|logout|certificate|self_signed|web_protocol)/.test(action))return 'security';
 return 'system';
}
window.filterPhotoViewLogRows=rows=>{
 const category=document.getElementById('log-filter-category').value,search=document.getElementById('log-filter-search').value.trim().toLowerCase(),problems=document.getElementById('log-filter-problems').checked;
 return rows.filter(row=>{const text=[row.at,row.actor,row.action,row.detail].join(' ').toLowerCase();return (category==='all'||photoViewLogCategory(row.action)===category)&&(!search||text.includes(search))&&(!problems||/failed|failure|error|lost|stalled|not_advancing|rolled_back|http 5\d\d/.test(text))});
};
for(const id of ['log-filter-category','log-filter-search','log-filter-problems'])document.getElementById(id).addEventListener('input',()=>{if(typeof loadActivity==='function')loadActivity()});
</script>'''

"""Actual activity categories, multi-select filtering and bounded network checks."""
import json
import re
import subprocess
import threading
import time

SPECS=[
 ('http','HTTP requests',r'^http_'),('ui','Interface actions',r'^ui_'),
 ('heartbeat','Heartbeat',r'^player_heartbeat'),
 ('network','Network',r'^(wifi_|network_)'),
 ('hdmi','HDMI and displays',r'^(hdmi_|display_mirror|display_decoder)'),
 ('browser','Browser',r'^(browser_|display_service_state)'),
 ('updates','Updates and restarts',r'^(update_|version_|restore_|application_restart|local_update)'),
 ('uploads','Uploads and USB',r'^(group_|usb_|image_|images_|upload_|web_upload|media_import|folder_|album_)'),
 ('email','Email',r'^(mailbox_|imap_)'),
 ('security','Accounts and security',r'^(user_|password_|login|logout|certificate|self_signed|web_protocol|security_)'),
 ('events','Events and people',r'^(seasonal_|birthday_|event_|person_|people_|face_|auto_face)'),
 ('playback','Playback and online video',r'^(media_|video_|online_|playback_|playlist_|player_|display_monitor)'),
 ('system','Other system events',r'.*')]


def category(action):
    return next(key for key,_,pattern in SPECS if re.search(pattern,action))


def register(ns):
    from fastapi import Depends,HTTPException
    with ns['connect']() as db:db.execute('CREATE INDEX IF NOT EXISTS audit_action_id ON audit(action,id)')
    cache={};lock=threading.Lock()
    from datetime import datetime,timezone,timedelta
    stats={}
    @ns['app'].get('/api/activity/options')
    def options(user=Depends(ns['require_admin'])):
        if time.monotonic()-stats.get('at',-120)>60:
            with ns['connect']() as db:
                try:size=db.execute("SELECT sum(pgsize) FROM dbstat WHERE name IN ('audit','audit_action_id')").fetchone()[0]
                except Exception:size=None
            stats.update(at=time.monotonic(),size=size)
        return dict(ns['log_policy'](),size=stats['size'],database=ns['DB'].stat().st_size)

    def purge(where,args,actor,label):
        total=0
        with ns['connect']() as db:
            last=db.execute('SELECT max(id) FROM audit').fetchone()[0] or 0
            while True:
                n=db.execute('DELETE FROM audit WHERE id IN (SELECT id FROM audit WHERE id<=? AND '+where+' LIMIT 2000)',(last,*args)).rowcount
                db.commit()
                total+=n
                if n<2000:break
                time.sleep(.02)
        if total:
            ns['audit'](actor,'log_cleanup',f'{label} · {total} entries removed')
            with lock:cache.clear()
            stats.clear()
        return total

    @ns['app'].post('/api/activity/clear')
    def clear(data:dict,user=Depends(ns['require_admin'])):
        key=data.get('category')
        if key not in [s[0] for s in SPECS] or data.get('confirm') is not True:raise HTTPException(400,'Confirm one category')
        with ns['connect']() as db:
            actions=[r[0] for r in db.execute('SELECT DISTINCT action FROM audit') if category(r[0])==key]
        return dict(removed=purge('action IN ('+','.join('?' for _ in actions)+')',actions,user['username'],key) if actions else 0)

    previous=[]
    def cleanup():
        cfg=ns['log_policy']()
        marker=(cfg['days'],cfg['http'],int(time.time()//3600))
        if previous==[marker]:return
        for name,condition in [('days',"action NOT GLOB 'http_*'"),('http',"action GLOB 'http_*'")]:
            if cfg[name]:
                cutoff=(datetime.now(timezone.utc)-timedelta(days=cfg[name])).isoformat()
                purge(condition+' AND at<?',[cutoff],'system','Retention '+name)
        previous[:]=[marker]
    ns['log_cleanup_tick']=cleanup
    ns['LOG_OPTIONS_HTML']=LOG_OPTIONS_HTML
    def overview():
        with lock:
            if time.monotonic()-cache.get('at',-100)<25:return cache['data']
            with ns['connect']() as db:groups=db.execute('SELECT action,count(*) AS n FROM audit GROUP BY action').fetchall()
            counts={key:0 for key,_,_ in SPECS};types={key:[] for key,_,_ in SPECS}
            for row in groups:
                key=category(row['action']);counts[key]+=row['n'];types[key].append(row['action'])
            data=[dict(key=key,label=label,count=counts[key],types=types[key]) for key,label,_ in SPECS]
            cache.update(at=time.monotonic(),data=data);return data

    @ns['app'].get('/api/activity/categories')
    def categories(user=Depends(ns['require_admin'])):return overview()

    def read(all=False,chosen='all'):
        selected=set(chosen.split(','))
        if not selected or not selected<={'all',*[x[0] for x in SPECS]}:raise HTTPException(400,'Choose valid log categories.')
        with ns['connect']() as db:
            sql='SELECT at,actor,action,detail FROM audit';args=[]
            if 'all' not in selected:
                actions=[row['action'] for row in db.execute('SELECT DISTINCT action FROM audit') if category(row['action']) in selected]
                if not actions:return []
                sql+=' WHERE action IN ('+','.join('?' for _ in actions)+')';args=actions
            rows=db.execute(sql+' ORDER BY id DESC LIMIT '+('5000' if all else '20'),args).fetchall()
        return [dict(at=ns['format_timestamp'](row['at']),actor=row['actor'],action=row['action'],detail=row['detail']) for row in rows]
    ns['filtered_activity_logs']=read;ns['classify_activity_log']=category;ns['ACTIVITY_FILTER_HTML']=FILTER_HTML

    old_tick=ns.get('display_health_tick',lambda:None);network=dict(at=-100,last=None,summary=-1000)
    def network_check():
        now=time.monotonic()
        if now-network['at']<60:return
        network['at']=now
        try:
            result=subprocess.run(['/usr/sbin/ip','-j','address','show'],capture_output=True,text=True,timeout=3,check=True)
            snapshot=[dict(interface=x['ifname'],state=x.get('operstate','unknown'),addresses=sorted(a['local'] for a in x.get('addr_info',[]) if a.get('family')=='inet')) for x in json.loads(result.stdout) if x.get('ifname')!='lo']
            snapshot.sort(key=lambda x:x['interface'])
            if snapshot!=network['last'] or now-network['summary']>=900:
                ns['audit']('system','network_status' if network['last'] is None or snapshot==network['last'] else 'network_changed',json.dumps(snapshot,separators=(',',':')))
                network.update(last=snapshot,summary=now)
        except (OSError,ValueError,subprocess.SubprocessError):
            if network['last']!='failed':ns['audit']('system','network_check_failed','Could not read interface status.');network['last']='failed'
    def tick():old_tick();network_check();cleanup()
    ns['display_health_tick']=tick
    network_check()


FILTER_HTML=r'''<div style="margin:16px 0"><p><b>Log categories</b> — select one or more; counts refresh every 30 seconds.</p>
<input id="log-filter-category" type="hidden" value="all"><div id="log-category-buttons" role="group" aria-label="Log categories" style="display:flex;gap:6px;flex-wrap:wrap">CATEGORY_BUTTONS</div>
<p id="log-category-summary" role="status"></p><div style="display:flex;gap:16px;align-items:end;flex-wrap:wrap"><label>Search logs<input id="log-filter-search" type="search" placeholder="Filename, error or event"></label><label><input id="log-filter-problems" type="checkbox"> Problems only</label></div>
<details><summary>What do these categories contain?</summary><p>Trace adds HTTP requests and interface actions. Heartbeat summaries are recorded about once a minute while the HDMI player is running. Network records the initial interface/IP state, changes and a summary every 15 minutes. A zero count means no stored entry in that category; PhotoView does not invent events. Counts in System Status cover stored activity. The separate playback viewer counts its recent rotating-log entries.</p></details></div>
<style>#log-category-buttons button{background:var(--field);color:var(--text);border:1px solid var(--line);margin:0;padding:7px 10px}#log-category-buttons button[aria-pressed=true]{background:var(--wash);color:var(--accent);border-color:var(--accent)}</style><script>
const photoViewLogRules=CATEGORY_RULES;
function photoViewLogCategory(action){return photoViewLogRules.find(x=>new RegExp(x[2]).test(action))[0]}
function photoViewSelectedLogCategories(){return document.getElementById('log-filter-category').value.split(',')}
let photoViewLogCounts=null;
function photoViewPaintLogCategories(){const selected=photoViewSelectedLogCategories();for(const button of document.querySelectorAll('#log-category-buttons button')){const key=button.dataset.category;button.setAttribute('aria-pressed',String(selected.includes(key)));const row=photoViewLogCounts?.find(x=>x.key===key);button.textContent=button.dataset.label+(row?' ('+row.count+')':'')}
const summary=document.getElementById('log-category-summary');if(!photoViewLogCounts){summary.textContent='';return}const shown=photoViewLogCounts.filter(x=>selected.includes('all')||selected.includes(x.key));summary.textContent=shown.reduce((n,x)=>n+x.count,0)+' entries in '+(document.getElementById('activitylog')?'stored activity':'the recent playback log')+'. '+(selected.includes('all')?'Select categories to separate HTTP traffic from other activity.':shown.map(x=>x.label+': '+(x.types?.join(', ')||(x.count?'recorded events':'no entries yet'))).join(' · '))}
for(const button of document.querySelectorAll('#log-category-buttons button'))button.onclick=()=>{let values=photoViewSelectedLogCategories(),key=button.dataset.category;if(key==='all')values=['all'];else{values=values.filter(x=>x!=='all');values=values.includes(key)?values.filter(x=>x!==key):[...values,key];if(!values.length)values=['all']}document.getElementById('log-filter-category').value=values.join(',');photoViewPaintLogCategories();document.getElementById('log-filter-category').dispatchEvent(new Event('input'))};
window.filterPhotoViewLogRows=rows=>{if(!document.getElementById('activitylog')){photoViewLogCounts=photoViewLogRules.map(([key,label])=>({key,label,count:rows.filter(x=>photoViewLogCategory(x.action)===key).length}));photoViewPaintLogCategories()}const selected=photoViewSelectedLogCategories(),search=document.getElementById('log-filter-search').value.trim().toLowerCase(),problems=document.getElementById('log-filter-problems').checked;return rows.filter(row=>{const text=[row.at,row.actor,row.action,row.detail].join(' ').toLowerCase();return (selected.includes('all')||selected.includes(photoViewLogCategory(row.action)))&&(!search||text.includes(search))&&(!problems||/failed|failure|error|lost|stalled|not_advancing|rolled_back|disconnected|rejected|http [45]\d\d/.test(text))})};
for(const id of ['log-filter-category','log-filter-search','log-filter-problems'])document.getElementById(id).addEventListener('input',()=>{if(typeof loadActivity==='function')loadActivity()});
async function photoViewLoadLogCounts(){if(!document.getElementById('activitylog'))return;try{const r=await fetch('/api/activity/categories',{cache:'no-store'});if(!r.ok)return;photoViewLogCounts=await r.json();photoViewPaintLogCategories()}catch{}}
setTimeout(photoViewLoadLogCounts,0);setInterval(()=>{if(!document.hidden)photoViewLoadLogCounts()},30000);photoViewPaintLogCategories();
</script>'''.replace('CATEGORY_RULES',json.dumps(SPECS)).replace('CATEGORY_BUTTONS','<button type="button" data-category="all" data-label="All categories" aria-pressed="true">All categories</button>'+''.join('<button type="button" data-category="'+key+'" data-label="'+label+'" aria-pressed="false">'+label+'</button>' for key,label,_ in SPECS))

LOG_OPTIONS_HTML=r'''<div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap"><label>Log level <select id="loglevel" disabled><option>INFO</option><option>DEBUG</option><option>TRACE</option></select></label>
<label>Return TRACE to INFO after <select id="logminutes" disabled><option>15</option><option>30</option><option>60</option></select> minutes</label><strong id="traceleft"></strong></div>
<p><label><input id="logexclude" type="checkbox" disabled> Exclude routine successful requests</label></p>
<p>INFO records important changes and HTTP errors. DEBUG adds web requests. TRACE also records interface actions. Changing the timer while tracing restarts it.</p>
<details><summary>Storage and retention</summary><p id="logsize"></p>
<div style="display:flex;gap:14px;flex-wrap:wrap"><label>HTTP requests and errors <select id="loghttp" disabled></select></label><label>Other activity <select id="logdays" disabled></select></label></div>
<p>Expired entries are permanently deleted. SQLite can reuse the space.</p>
<label>Category <select id="logtarget"></select></label> <button type="button" id="logclear">Clear category</button></details>
<p role="status" id="logfeedback"></p>
<script>
(()=>{
const el=id=>document.getElementById(id),msg=el('logfeedback'),keys=['level','minutes','exclude','http','days'];
let busy=false,serial=0;
for(const key of ['days','http'])for(const n of [0,1,7,14,30,90,365])el('log'+key).add(new Option(n?n+' day'+(n===1?'':'s'):'Keep forever',n));
async function sync(change=null,clear=false){
 if(busy)return;
 const id=++serial;
 if(change){busy=true;msg.textContent='Saving…';for(const k of keys)el('log'+k).disabled=true;el('logclear').disabled=true}
 try{
 if(change){
 const r=await fetch(clear?'/api/activity/clear':'/api/log-level',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(change),keepalive:true});
 const x=await r.json();if(!r.ok)throw Error(x.detail||'Save failed');
 msg.textContent=clear?x.removed+' entries removed.':'Saved';
 if(clear){photoViewLoadLogCounts();loadActivity()}
 }
 const r=await fetch('/api/activity/options',{cache:'no-store'});if(!r.ok)throw Error('Cannot load logging settings');
 const x=await r.json();if(id!==serial)return;
 for(const k of keys){const field=el('log'+k);field[k==='exclude'?'checked':'value']=x[k];field.disabled=false}
 el('traceleft').textContent=x.level==='TRACE'?'INFO in '+Math.ceil(x.remaining/60)+' min':'';
 const mb=n=>(n/1048576).toFixed(2)+' MB';
 el('logsize').textContent=(x.size?'Activity log including index '+mb(x.size)+' · ':'')+'Shared database '+mb(x.database);
 }catch(e){msg.textContent=e.message;if(change)setTimeout(()=>sync(),500)}
 finally{if(change){busy=false;el('logclear').disabled=false}}
}
for(const k of keys)el('log'+k).onchange=e=>{
 const f=e.target,v=k==='exclude'?f.checked:k==='level'?f.value:Number(f.value);
 if(['days','http'].includes(k)&&v&&!confirm('Permanently remove '+(k==='http'?'HTTP entries including errors':'non-HTTP activity')+' older than '+v+' days and continue automatically?'))return sync();
 sync({[k]:v,confirm:true})
};
document.addEventListener('DOMContentLoaded',()=>{
 for(const [key,label] of photoViewLogRules)el('logtarget').add(new Option(label,key));
 el('logclear').onclick=()=>{const f=el('logtarget');if(confirm('Permanently delete all stored entries in '+f.selectedOptions[0].text+' regardless of search filters?'))sync({category:f.value,confirm:true},true)};
 sync();setInterval(()=>{if(!document.hidden)sync()},15000)
});
})();
</script>'''

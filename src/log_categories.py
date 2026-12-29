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
    def tick():old_tick();network_check()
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

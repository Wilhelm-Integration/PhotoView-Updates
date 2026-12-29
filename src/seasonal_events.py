"""Date-range media collections; normal playback settings are never overwritten."""
import calendar
import json
import re
import threading
from datetime import date
from pathlib import Path


def active_on(event, today):
    if not event.get('enabled'):return False
    start=date.fromisoformat(event['start_date']);end=date.fromisoformat(event['end_date'])
    if not event.get('annual'):return start<=today<=end
    if today<start:return False
    def stamp(value,year):
        return date(year,value.month,min(value.day,calendar.monthrange(year,value.month)[1]))
    cross=(end.month,end.day)<(start.month,start.day)
    for year in (today.year-1,today.year):
        if stamp(start,year)<=today<=stamp(end,year+int(cross)):return True
    return False


def choose_media(normal, events, resolve, today):
    active=sorted((e for e in events if active_on(e,today)),key=lambda e:(-e['priority'],e['id']))
    resolved=[(e,resolve(e)) for e in active]
    takeover=next(((e,items) for e,items in resolved if e['mode']=='takeover' and items),None)
    if takeover:
        event,items=takeover
        return items,dict(mode='takeover',events=[dict(id=event['id'],name=event['name'])])
    result={i['path']:i for i in normal}
    mixed=[]
    for event,items in resolved:
        if event['mode']=='mix' and items:
            mixed.append(dict(id=event['id'],name=event['name']))
            for item in items:result.setdefault(item['path'],item)
    return list(result.values()),dict(mode='mix' if mixed else 'normal',events=mixed)


def register(ns):
    from fastapi import Depends,HTTPException,Request
    app=ns['app'];admin=ns['require_admin'];current=ns['current_user'];root=ns['MEDIA'].resolve()
    with ns['connect']() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS seasonal_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,start_date TEXT NOT NULL,end_date TEXT NOT NULL,
            mode TEXT NOT NULL,annual INTEGER NOT NULL DEFAULT 0,enabled INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 0,folders TEXT NOT NULL,items TEXT NOT NULL)''')

    def safe_path(value,folder=False):
        if not isinstance(value,str) or not value or len(value)>1024 or '\\' in value or any(ord(c)<32 for c in value):raise ValueError('Choose valid library media.')
        if folder and value=='__root__':return root
        relative=Path(value)
        if relative.is_absolute() or any(p in ('','.','..') for p in value.split('/')):raise ValueError('Choose a path within Images.')
        path=root
        for part in relative.parts:
            path=path/part
            if path.is_symlink():raise ValueError('Symbolic links are not supported.')
        if not path.resolve().is_relative_to(root):raise ValueError('Choose a path within Images.')
        if folder and not path.is_dir() or not folder and (not path.is_file() or path.suffix.lower() not in ns['USB_TYPES']):raise ValueError('One selected folder or file is no longer available.')
        return path

    def rows():
        with ns['connect']() as db:raw=db.execute('SELECT * FROM seasonal_events ORDER BY priority DESC,id').fetchall()
        result=[]
        for row in raw:
            event=dict(row)
            for key in ('folders','items'):event[key]=json.loads(event[key])
            for key in ('annual','enabled'):event[key]=bool(event[key])
            result.append(event)
        return result

    def resolve(event):
        found={}
        online={x['path']:x for x in ns.get('online_video_items',lambda:[])()}
        for folder in event['folders']:
            try:safe_path(folder,True)
            except (OSError,ValueError):continue
            for item in ns['media_items_in_folders']([folder]):found[item['path']]=item
        for value in event['items']:
            if value.startswith('youtube:'):
                if value in online:found[value]=online[value]
                continue
            try:path=safe_path(value)
            except (OSError,ValueError):continue
            found.setdefault(value,dict(path=value,name=path.name,folder=path.parent.relative_to(root).as_posix() if path.parent!=root else '(Root)',kind='video' if path.suffix.lower()=='.mp4' else 'image'))
        return list(found.values())

    last_schedule=None;state_lock=threading.Lock()
    def apply(normal):
        nonlocal last_schedule
        items,state=choose_media(normal,rows(),resolve,date.today())
        key=(state['mode'],tuple((e['id'],e['name']) for e in state['events']))
        with state_lock:
            if key!=last_schedule:
                try:ns['audit']('system','seasonal_playback_changed',state['mode']+' · '+', '.join(e['name'] for e in state['events']))
                except Exception:pass
                last_schedule=key
        return items,state
    ns['seasonal_playback']=apply

    def moved(db,old,new):
        for row in db.execute('SELECT id,items FROM seasonal_events').fetchall():
            items=json.loads(row['items'])
            if old in items:db.execute('UPDATE seasonal_events SET items=? WHERE id=?',(json.dumps(list(dict.fromkeys(new if p==old else p for p in items))),row['id']))
    ns['seasonal_media_moved']=moved

    def validate(data):
        name=data.get('name','')
        if not isinstance(name,str) or not 1<=len(name.strip())<=100:raise ValueError('Enter an event name of 1–100 characters.')
        try:start=date.fromisoformat(data.get('start_date',''));end=date.fromisoformat(data.get('end_date',''))
        except (ValueError,TypeError):raise ValueError('Choose a valid start and end date.')
        if end<start:raise ValueError('End date must be on or after the start date. For New Year, choose an end date in the following year.')
        annual=data.get('annual',False);enabled=data.get('enabled',True)
        if type(annual) is not bool or type(enabled) is not bool:raise ValueError('Choose valid repeat and enabled settings.')
        if annual and ((end-start).days>365 or end>start and (end.month,end.day)==(start.month,start.day)):raise ValueError('A repeating event must last no more than one year.')
        mode=data.get('mode')
        if mode not in ('mix','takeover'):raise ValueError('Choose Mix or Take over.')
        priority=data.get('priority',0)
        if type(priority) is not int or not 0<=priority<=100:raise ValueError('Priority must be 0–100.')
        selected={}
        for key in ('folders','items'):
            values=data.get(key,[])
            if not isinstance(values,list) or len(values)>2000 or any(not isinstance(v,str) for v in values):raise ValueError('Choose valid media selections (maximum 2000).')
            selected[key]=list(dict.fromkeys(values))
            for value in selected[key]:
                if key=='items' and value.startswith('youtube:'):
                    if value not in {x['path'] for x in ns.get('online_video_items',lambda:[])()}:raise ValueError('Choose an existing saved online video.')
                else:safe_path(value,key=='folders')
        if enabled and not selected['folders'] and not selected['items']:raise ValueError('Choose at least one folder, photo or video.')
        return dict(name=name.strip(),start_date=start.isoformat(),end_date=end.isoformat(),mode=mode,annual=int(annual),enabled=int(enabled),priority=priority,folders=json.dumps(selected['folders']),items=json.dumps(selected['items']))

    @app.get('/api/seasonal-events')
    def events(user=Depends(current)):
        today=date.today();result=[]
        for event in rows():
            event['active']=active_on(event,today)
            event['status']='Disabled' if not event['enabled'] else 'Active' if event['active'] else 'Upcoming / yearly' if event['annual'] else 'Upcoming' if event['start_date']>today.isoformat() else 'Finished'
            event['available_count']=len(resolve(event));result.append(event)
        _,state=choose_media([],result,resolve,today)
        return dict(events=result,today=today.isoformat(),playback=state)

    @app.get('/api/seasonal-events/catalog')
    def catalog(user=Depends(admin)):
        folders=['__root__'];items=[]
        for path in sorted(root.rglob('*')):
            if path.is_symlink():continue
            value=path.relative_to(root).as_posix()
            try:safe_path(value,path.is_dir())
            except (OSError,ValueError):continue
            if path.is_dir():folders.append(value)
            elif path.suffix.lower() in ns['USB_TYPES']:items.append(dict(path=value,kind='video' if path.suffix.lower()=='.mp4' else 'image'))
        items.extend(ns.get('online_video_items',lambda:[])())
        return dict(folders=folders,items=items)

    @app.post('/api/seasonal-events')
    def save(data:dict,user=Depends(admin)):
        try:record=validate(data)
        except (OSError,ValueError) as exc:raise HTTPException(400,str(exc))
        ident=data.get('id')
        if ident is not None and (type(ident) is not int or ident<1):raise HTTPException(400,'Invalid event.')
        with ns['connect']() as db:
            if ident is None:
                ident=db.execute('INSERT INTO seasonal_events(name,start_date,end_date,mode,annual,enabled,priority,folders,items) VALUES(:name,:start_date,:end_date,:mode,:annual,:enabled,:priority,:folders,:items)',record).lastrowid
            elif db.execute('UPDATE seasonal_events SET name=:name,start_date=:start_date,end_date=:end_date,mode=:mode,annual=:annual,enabled=:enabled,priority=:priority,folders=:folders,items=:items WHERE id=:id',dict(record,id=ident)).rowcount!=1:raise HTTPException(404,'Event not found.')
        ns['audit'](user['username'],'seasonal_event_saved',record['name']+' · '+record['start_date']+' to '+record['end_date']+' · '+record['mode'])
        return dict(ok=True,id=ident)

    @app.delete('/api/seasonal-events/{ident}')
    def remove(ident:int,user=Depends(admin)):
        with ns['connect']() as db:
            if db.execute('DELETE FROM seasonal_events WHERE id=?',(ident,)).rowcount!=1:raise HTTPException(404,'Event not found.')
        ns['audit'](user['username'],'seasonal_event_deleted',str(ident))
        return dict(ok=True)

    def panel(user):
        return TABS_START+ns['birthday_panel'](user['role']=='Admin')+TABS_MIDDLE+SEASONAL_HTML.replace('ADMIN_BOOL','true' if user['role']=='Admin' else 'false')+TABS_END
    ns['events_panel']=panel


TABS_START='''<style>.events-tabs{display:flex;flex-wrap:wrap;gap:6px;border-bottom:1px solid var(--line);margin-bottom:20px}.events-tabs button{border-radius:10px 10px 0 0;margin-bottom:-1px;border:1px solid var(--line)}.events-tabs [aria-selected=false]{background:var(--field);color:var(--text)}#event-seasonal[hidden],#event-occasions[hidden]{display:none!important}</style><div class="events-tabs" role="tablist" aria-label="Event types"><button role="tab" id="event-tab-occasions" aria-selected="true" aria-controls="event-occasions">Birthdays &amp; occasions</button><button role="tab" id="event-tab-seasonal" aria-selected="false" aria-controls="event-seasonal" tabindex="-1">Seasonal events</button></div><div id="event-occasions" role="tabpanel" aria-labelledby="event-tab-occasions">'''
TABS_MIDDLE='''</div><div id="event-seasonal" role="tabpanel" aria-labelledby="event-tab-seasonal" hidden>'''
TABS_END='''</div><script>(()=>{const names=['occasions','seasonal'];function show(name){for(const value of names){const selected=value===name,b=document.getElementById('event-tab-'+value);b.setAttribute('aria-selected',String(selected));b.tabIndex=selected?0:-1;document.getElementById('event-'+value).hidden=!selected}history.replaceState(null,'',name==='seasonal'?'#seasonal':'#occasions')}for(const [i,name] of names.entries()){const b=document.getElementById('event-tab-'+name);b.onclick=()=>show(name);b.onkeydown=e=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(e.key)){e.preventDefault();const next=e.key==='Home'?0:e.key==='End'?1:1-i;show(names[next]);document.getElementById('event-tab-'+names[next]).focus()}}}show(location.hash==='#seasonal'?'seasonal':'occasions')})();</script>'''

SEASONAL_HTML=r'''<h2>Seasonal events</h2><p>Schedule photos, videos or folders for Christmas, New Year, Easter or any multi-day occasion. Media stays in Images and can belong to more than one event.</p><p><strong>Seasonal-only media:</strong> leave those files or folders unticked in normal Playback. This schedule can still show them during the event. Media already selected for normal playback can also appear outside the event dates.</p><details><summary>Read me — dates, mixing and takeovers</summary><p>Start and end dates are inclusive, using the Pi's local date. New Year can cross into the next year. Repeat yearly uses the same month/day range; 29 February becomes 28 February in non-leap years. For Easter, select the correct dates each year.</p><p>Mix adds event media to the normal slideshow without duplicates. Take over temporarily replaces normal media and birthday/anniversary greetings. Normal playback returns automatically afterward. Overlapping takeovers use the highest priority, then the oldest event if tied. Empty or missing event media never deliberately blanks the normal slideshow. Selected folders include their subfolders and new media added later.</p><p>Events use the saved slideshow timing, transitions, order and music. Schedule changes are picked up automatically; an ongoing video may be interrupted when the playlist changes.</p></details>
<p id="seasonal-active" role="status"></p><div id="seasonal-list" style="margin-top:18px"></div><p id="seasonal-result" role="status"></p>
<form id="seasonal-form" class="settings-card" hidden><h3 id="seasonal-form-title">Add seasonal event</h3><input id="seasonal-id" type="hidden"><label>Name<input id="seasonal-name" required maxlength="100" placeholder="Christmas"></label><div style="display:flex;gap:16px;flex-wrap:wrap"><label>Start date<input id="seasonal-start" type="date" required></label><label>End date<input id="seasonal-end" type="date" required></label></div><label>Playback<select id="seasonal-mode"><option value="mix">Mix with normal slideshow</option><option value="takeover">Take over the display</option></select></label><label><input id="seasonal-annual" type="checkbox"> Repeat yearly</label><label><input id="seasonal-enabled" type="checkbox" checked> Enabled</label><label>Priority (higher wins when takeovers overlap)<input id="seasonal-priority" type="number" min="0" max="100" value="0"></label><h3>Choose media</h3><p>Select folders, individual photos/videos or saved YouTube links. Manage links in <a href="/import#tab-online">Import → Online video</a>, then reload this page. YouTube links need internet and embedding permission; manual online playback must be stopped to use event schedules.</p><label>Search media<input id="seasonal-search" type="search" placeholder="Folder or filename"></label><div id="seasonal-media" style="max-height:340px;overflow:auto;border:1px solid var(--line);padding:12px;border-radius:10px"></div><p id="seasonal-selection" role="status"></p><button type="submit">Save event</button> <button id="seasonal-clear" type="button">New event / clear form</button></form>
<script>(()=>{const admin=ADMIN_BOOL,el=id=>document.getElementById('seasonal-'+id),form=el('form');let events=[],catalog=null,busy=false;
async function api(path='',data,method){const r=await fetch('/api/seasonal-events'+path,{method:method||(data?'POST':'GET'),headers:{'Content-Type':'application/json'},cache:'no-store',body:data?JSON.stringify(data):undefined}),x=await r.json();if(!r.ok)throw Error(x.detail||'Could not load seasonal events');return x}
function selected(key){return [...el('media').querySelectorAll('input[data-kind="'+key+'"]:checked')].map(x=>x.value)}
function count(){el('selection').textContent=selected('folder').length+' folder(s), '+selected('file').length+' individual file(s) / link(s) selected.'}
function media(event={folders:[],items:[]}){el('media').replaceChildren();for(const [kind,values] of [['folder',catalog.folders],['file',catalog.items]]){for(const row of values){const path=kind==='folder'?row:row.path,label=document.createElement('label'),box=document.createElement('input');box.type='checkbox';box.dataset.kind=kind;box.value=path;box.checked=(kind==='folder'?event.folders:event.items).includes(path);box.onchange=count;label.style.cssText='display:block;padding:5px;overflow-wrap:anywhere';label.dataset.search=(path+' '+(row.name||'')).toLowerCase();label.append(box,' '+(kind==='folder'?'📁 '+(path==='__root__'?'Files at Images root':path):row.kind==='youtube'?'▶ YouTube · '+row.name:row.kind==='video'?'🎞 '+path:'🖼 '+path));el('media').append(label)}}count();el('search').value=''}
function edit(event){el('id').value=event?.id||'';el('form-title').textContent=event?'Edit seasonal event':'Add seasonal event';el('name').value=event?.name||'';el('start').value=event?.start_date||'';el('end').value=event?.end_date||'';el('mode').value=event?.mode||'mix';el('annual').checked=!!event?.annual;el('enabled').checked=event?event.enabled:true;el('priority').value=event?.priority||0;media(event||undefined)}
async function load(){const x=await api();events=x.events;el('active').textContent=x.playback.mode==='takeover'?'Currently taking over: '+x.playback.events.map(e=>e.name).join(', '):x.playback.mode==='mix'?'Currently mixing: '+x.playback.events.map(e=>e.name).join(', '):'Normal slideshow — no active seasonal media.';el('list').replaceChildren();if(!events.length)el('list').textContent='No seasonal events yet.';for(const event of events){const card=document.createElement('article');card.className='settings-card';const title=document.createElement('h3'),text=document.createElement('p');title.textContent=event.name;text.textContent=event.status+' · '+event.start_date+' to '+event.end_date+(event.annual?' · Repeats yearly':'')+' · '+(event.mode==='mix'?'Mix with normal slideshow':'Take over')+' · Priority '+event.priority+' · '+event.available_count+' available files';card.append(title,text);if(!event.available_count){const warning=document.createElement('p');warning.textContent='No selected media is currently available; this event will not change playback.';card.append(warning)}if(admin){const change=document.createElement('button'),remove=document.createElement('button');change.type=remove.type='button';change.textContent='Edit';remove.textContent='Delete event';change.onclick=()=>{edit(event);form.scrollIntoView({behavior:'smooth',block:'start'})};remove.onclick=async()=>{if(!confirm('Delete '+event.name+'? Photos and videos will remain in Images.'))return;try{await api('/'+event.id,undefined,'DELETE');await load();if(el('id').value==String(event.id))edit();el('result').textContent='Event deleted. Media kept.'}catch(e){el('result').textContent=e.message}};card.append(change,remove)}el('list').append(card)}}
el('search').oninput=()=>{const text=el('search').value.toLowerCase();for(const label of el('media').children)label.hidden=!label.dataset.search.includes(text)};
el('clear').onclick=()=>edit();form.onsubmit=async e=>{e.preventDefault();if(busy)return;busy=true;const button=form.querySelector('[type=submit]');button.disabled=true;try{await api('',{id:el('id').value?Number(el('id').value):null,name:el('name').value,start_date:el('start').value,end_date:el('end').value,mode:el('mode').value,annual:el('annual').checked,enabled:el('enabled').checked,priority:Number(el('priority').value),folders:selected('folder'),items:selected('file')});await load();edit();el('result').textContent='Seasonal event saved. Playback updates automatically.'}catch(error){el('result').textContent=error.message}finally{busy=false;button.disabled=false}};
(async()=>{try{await load();if(admin){catalog=await api('/catalog');form.hidden=false;edit()}}catch(error){el('result').textContent=error.message}})();})();</script>'''

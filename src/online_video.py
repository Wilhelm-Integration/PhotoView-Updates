"""YouTube's official embedded player; no downloading or stream extraction."""
import json
import re
from time import time_ns
from urllib.parse import urlsplit, parse_qs


def youtube_id(value):
    if not isinstance(value,str) or len(value)>2048:raise ValueError('Paste a YouTube video or live stream link.')
    value=value.strip()
    if '://' not in value:value='https://'+value
    url=urlsplit(value)
    if url.scheme not in ('http','https') or url.username or url.password or url.port not in (None,80,443):raise ValueError('Use a YouTube link.')
    host=(url.hostname or '').lower();parts=url.path.strip('/').split('/')
    if host in ('youtu.be','www.youtu.be') and len(parts)==1:ident=parts[0]
    elif host in ('youtube.com','www.youtube.com','m.youtube.com','youtube-nocookie.com','www.youtube-nocookie.com'):
        if parts==['watch']:
            values=parse_qs(url.query).get('v',[]);ident=values[0] if len(values)==1 else ''
        elif len(parts)==2 and parts[0] in ('live','embed','shorts'):ident=parts[1]
        else:ident=''
    else:ident=''
    if not re.fullmatch(r'[A-Za-z0-9_-]{11}',ident):raise ValueError('Paste a direct YouTube video or live stream link, not a channel or playlist.')
    return ident


def register(ns):
    from fastapi import Depends,HTTPException,Request
    from fastapi.responses import Response
    import io,os,subprocess,threading,time
    from PIL import Image
    frame_lock=threading.Lock()
    recent={}

    @ns['app'].get('/api/playback/online-frame')
    def online_frame(slide:str,user=Depends(ns['current_user'])):
        def active():
            state=ns['hdmi_state']
            return (slide and state.get('slide')==slide and state.get('online')
                    and time.monotonic()-state.get('seen',0)<3)
        with frame_lock:
            if not active():raise HTTPException(404,'Online playback changed.')
            now=time.monotonic()
            if recent.get('slide')!=slide or now-recent['at']>=4.8:
                recent.clear()
                recent.update(slide=slide,at=now)
                try:
                    env=dict(os.environ,XDG_RUNTIME_DIR=f'/run/user/{os.getuid()}',WAYLAND_DISPLAY='wayland-0')
                    raw=subprocess.run(['/usr/bin/grim','-s','0.5','-t','ppm','-'],env=env,
                                       capture_output=True,timeout=2,check=True).stdout
                    with Image.open(io.BytesIO(raw)) as picture:
                        buf=io.BytesIO()
                        picture.save(buf,'JPEG',quality=82)
                        recent['jpeg']=buf.getvalue()
                except (OSError,subprocess.SubprocessError,ValueError):
                    pass
            if not active() or not recent.get('jpeg'):raise HTTPException(503,'Frame unavailable.')
            return Response(recent['jpeg'],media_type='image/jpeg',headers={'Cache-Control':'private, no-store'})

    def default_mute():
        with ns['connect']() as db:row=db.execute("SELECT value FROM settings WHERE key='playback_config'").fetchone()
        return json.loads(row[0]).get('video_muted',True) if row else True
    def config(resolve_title=False):
        with ns['connect']() as db:row=db.execute("SELECT value FROM settings WHERE key='online_video'").fetchone()
        result=json.loads(row['value']) if row else dict(enabled=False,url='',video_id='',kind='video',muted=True)
        if resolve_title and result.get('enabled'):
            with ns['connect']() as db:
                title=db.execute('SELECT title,muted FROM online_videos WHERE id=? AND video_id=?',(result.get('entry_id'),result['video_id'])).fetchone()
            if title:result['muted']=default_mute() if title[1]==2 else bool(title[1])
            result['name']=title[0] if title else 'YouTube video'
        return result
    with ns['connect']() as db:
        db.execute("CREATE TABLE IF NOT EXISTS online_videos(id TEXT PRIMARY KEY,title TEXT NOT NULL,video_id TEXT NOT NULL,kind TEXT NOT NULL,muted INTEGER NOT NULL,duration INTEGER NOT NULL)")
        if not db.execute("SELECT 1 FROM settings WHERE key='online_library_migrated'").fetchone():
            old=config()
            if re.fullmatch(r'[A-Za-z0-9_-]{11}',old.get('video_id','')):
                db.execute('INSERT INTO online_videos VALUES(?,?,?,?,?,?)',(ns['token_urlsafe'](9),'Saved YouTube video',old['video_id'],old.get('kind','video'),int(old.get('muted',True)),10))
            db.execute("INSERT INTO settings(key,value) VALUES('online_library_migrated','1')")
    def library():
        with ns['connect']() as db:rows=db.execute("SELECT *, EXISTS(SELECT 1 FROM settings WHERE key='online_slide:'||online_videos.id) AS selected FROM online_videos ORDER BY rowid").fetchall()
        default=default_mute()
        return [dict(dict(row),audio_mode=('play','mute','default')[row['muted']],default_muted=default,muted=default if row['muted']==2 else bool(row['muted']),url='https://www.youtube.com/watch?v='+row['video_id']) for row in rows]
    def items(selected_only=False):
        return [dict(path='youtube:'+x['id'],name=x['title'],folder='Online videos',kind='youtube',video_id=x['video_id'],muted=x['muted'],online_kind=x['kind'],duration_seconds=x['duration']*60) for x in library() if not selected_only or x['selected']]
    def error(ident):
        if not ident:return ''
        with ns['connect']() as db:row=db.execute("SELECT detail FROM audit WHERE action='playlist_error' AND detail LIKE ? ORDER BY id DESC LIMIT 1",('youtube:'+ident+' · YouTube:%',)).fetchone()
        return row['detail'] if row else ''
    ns['online_video_config']=config;ns['online_video_items']=items;ns['ONLINE_VIDEO_JS']=PLAYER_JS;ns['ONLINE_PREVIEW_JS']=PREVIEW_JS
    ns['online_video_panel']=lambda:PANEL

    @ns['app'].get('/api/online-videos')
    def list_videos(user=Depends(ns['require_media_manager'])):
        return [dict(x,last_error=error(x['video_id'])) for x in library()]

    @ns['app'].post('/api/online-videos')
    async def save_video(request:Request,user=Depends(ns['require_media_manager'])):
        data=await request.json()
        if not isinstance(data,dict):raise HTTPException(400,'Enter video details.')
        try:ident=youtube_id(data.get('url'))
        except (ValueError,TypeError):raise HTTPException(400,'Paste a valid direct YouTube link.')
        title=data.get('title','');kind=data.get('kind');duration=data.get('duration',10)
        if not isinstance(title,str) or not 1<=len(title.strip())<=100 or kind not in ('video','live') or type(data.get('muted')) is not bool or type(duration) is not int or not 1<=duration<=1440:raise HTTPException(400,'Enter a name, Video/Live stream and live time of 1–1440 minutes.')
        key=data.get('id') or ns['token_urlsafe'](9)
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,32}',key):raise HTTPException(400,'Invalid saved video.')
        with ns['connect']() as db:
            if data.get('id') and not db.execute('SELECT 1 FROM online_videos WHERE id=?',(key,)).fetchone():raise HTTPException(404,'Saved video not found.')
            if not data.get('id') and db.execute('SELECT count(*) FROM online_videos').fetchone()[0]>=100:raise HTTPException(400,'Maximum 100 saved online videos.')
            db.execute('INSERT INTO online_videos VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,video_id=excluded.video_id,kind=excluded.kind,muted=excluded.muted,duration=excluded.duration',(key,title.strip(),ident,kind,2 if data.get('audio_mode')=='default' else int(data['muted']),duration))
        ns['audit'](user['username'],'online_video_saved',title.strip())
        return dict(ok=True,id=key)

    @ns['app'].post('/api/online-videos/{key}/slideshow')
    async def select_slide(key:str,request:Request,user=Depends(ns['require_media_manager'])):
        data=await request.json()
        if not isinstance(data,dict) or type(data.get('selected')) is not bool:
            raise HTTPException(400,'Choose whether to include this link.')
        selected=data['selected']
        with ns['connect']() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM online_videos WHERE id=?',(key,)).fetchone():
                raise HTTPException(404,'Saved video not found.')
            if selected:
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?, '1')",('online_slide:'+key,))
            else:
                db.execute('DELETE FROM settings WHERE key=?',('online_slide:'+key,))
            current=config()
            if current.get('enabled') and (selected or current.get('entry_id')==key):
                current.update(enabled=False,revision=str(time_ns()))
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('online_video',?)",(json.dumps(current),))
        ns['audit'](user['username'],'online_video_selection',('Included ' if selected else 'Removed ')+key)
        return dict(selected=selected,manual=current.get('enabled',False))

    @ns['app'].delete('/api/online-videos/{key}')
    def delete_video(key:str,user=Depends(ns['require_media_manager'])):
        with ns['connect']() as db:
            for row in db.execute('SELECT name,items FROM seasonal_events'):
                if 'youtube:'+key in json.loads(row['items']):raise HTTPException(409,'Remove this video from event '+row['name']+' before deleting it.')
            row=db.execute('SELECT video_id FROM online_videos WHERE id=?',(key,)).fetchone()
            if not row:raise HTTPException(404,'Saved video not found.')
            db.execute('DELETE FROM settings WHERE key=?',('online_slide:'+key,))
            db.execute('DELETE FROM online_videos WHERE id=?',(key,))
            current=config()
            if current.get('entry_id')==key:
                current.update(enabled=False,revision=str(time_ns()));db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('online_video',?)",(json.dumps(current),))
        ns['audit'](user['username'],'online_video_deleted',key)
        return dict(ok=True)

    @ns['app'].get('/api/online-video')
    def get_config(user=Depends(ns['require_media_manager'])):
        saved=config();return dict(saved,last_error=error(saved.get('video_id')))

    @ns['app'].post('/api/online-video')
    async def save(request:Request,user=Depends(ns['require_media_manager'])):
        data=await request.json()
        if not isinstance(data,dict) or type(data.get('enabled')) is not bool:raise HTTPException(400,'Choose Play or Stop.')
        if not data['enabled']:
            saved=config();saved['enabled']=False
        else:
            if data.get('entry_id'):
                entry=next((x for x in library() if x['id']==data['entry_id']),None)
                if not entry:raise HTTPException(404,'Saved video not found.')
                data=dict(entry,enabled=True,entry_id=entry['id'])
            try:ident=youtube_id(data.get('url'))
            except (ValueError,TypeError):raise HTTPException(400,'Paste a valid direct YouTube video or live stream link.')
            if data.get('kind') not in ('video','live') or type(data.get('muted')) is not bool:raise HTTPException(400,'Choose Video or Live stream and a mute option.')
            saved=dict(enabled=True,url='https://www.youtube.com/watch?v='+ident,video_id=ident,kind=data['kind'],muted=data['muted'],entry_id=data.get('entry_id',''))
        saved['revision']=str(time_ns())
        with ns['connect']() as db:db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('online_video',?)",(json.dumps(saved),))
        ns['audit'](user['username'],'online_video_changed',('Play '+saved['kind']+' '+saved['video_id']) if saved['enabled'] else 'Return to scheduled/local slideshow')
        return saved


PANEL=r'''<style>
#online-list .link-card{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);align-items:center;gap:16px}
#online-list .link-card h3{overflow-wrap:anywhere;margin-top:0}
#online-list .link-card img{width:min(100%,284px);aspect-ratio:16/9;object-fit:cover;background:#080b12}
@media(max-width:680px){#online-list .link-card{grid-template-columns:1fr}}
</style><h2>Online videos</h2><p>This library stores links only. It requires internet access. Schedule videos and live streams under <a href="/events#seasonal">Events → Seasonal events → Choose media</a>. Event videos play once per slideshow loop; live streams use the time per turn below.</p>
<p>Tick a link to include it in the normal slideshow and end manual playback. <strong>Play now (solo)</strong> plays only that link until you resume the slideshow.</p><p><button type="button" id="online-stop">Resume slideshow and events</button></p><p id="online-status" role="status"></p>
<form id="online-form"><input type="hidden" id="online-id"><p><label>Name<br><input id="online-title" maxlength="100" required style="width:min(100%,760px)"></label></p>
<p><label>YouTube link<br><input id="online-url" required style="width:min(100%,760px)" placeholder="https://www.youtube.com/watch?v=…"></label></p>
<p><label>Type <select id="online-kind"><option value="video">Video</option><option value="live">Live stream</option></select></label> <label>Audio <select id="online-muted"><option value="default">Default</option><option value="play">Play audio</option><option value="mute" selected>Mute</option></select></label> <label>Live time per turn (minutes) <input id="online-duration" type="number" min="1" max="1440" value="10" style="width:90px"></label></p>
<button type="submit" id="online-save">Save video link</button> <button type="button" id="online-new">New / clear</button></form>
<h3>Saved videos and streams</h3><div id="online-list"></div>
<p><small>Internet and YouTube embedding permission are required. Error 150/101 means the video owner/YouTube blocks embedding; it is not an HDMI fault. These links are not downloaded files. Upload an original MP4 in Import for offline playback. Play now (solo) takes over events until stopped. Failed links are skipped for five minutes; if all event links fail, the normal local slideshow resumes.</small></p>
<script>(()=>{
const el=id=>document.getElementById('online-'+id),status=el('status');let entries=[];
async function api(path,method='GET',data){const r=await fetch('/api/'+path,{method,headers:{'Content-Type':'application/json'},body:data?JSON.stringify(data):undefined}),x=await r.json();if(!r.ok)throw Error(x.detail||'Online video request failed');return x}
function edit(x={}){el('id').value=x.id||'';el('title').value=x.title||'';el('url').value=x.url||'';el('kind').value=x.kind||'video';el('muted').value=x.audio_mode||'mute';el('duration').value=x.duration||10}
let activeCover=null,refreshing=false;
function restoreCover(){
 if(!activeCover)return;
 activeCover.src=activeCover.dataset.poster;
 activeCover.removeAttribute('title');
 activeCover=null;
}
async function refreshCover(){
 const list=el('list');
 if(refreshing)return;
 if(document.hidden||!list.getClientRects().length||!entries.length){restoreCover();return}
 refreshing=true;
 try{
  const state=await api('playback/now');
  const video=state.live&&state.online;
  const entry=video&&entries.find(x=>x.video_id===video.video_id&&
   (video.entry_id?x.id===video.entry_id:state.path==='youtube:'+x.id||state.path==='youtube:'+video.video_id));
  const cover=entry&&list.querySelector('img[data-entry="'+entry.id+'"]');
  if(cover!==activeCover)restoreCover();
  if(!cover||!state.slide||document.hidden||!list.getClientRects().length)return;
  activeCover=cover;
  const picture=new Image();
  picture.src='/api/playback/online-frame?slide='+encodeURIComponent(state.slide)+'&t='+Date.now();
  await picture.decode();
  if(activeCover===cover){cover.src=picture.src;cover.title='Playing on HDMI · refreshed every 5 seconds'}
 }catch{restoreCover()}finally{refreshing=false}
}
setInterval(refreshCover,5000);
document.addEventListener('visibilitychange',refreshCover);
el('folder')?.addEventListener('toggle',refreshCover);
async function load(){entries=await api('online-videos');restoreCover();const count=el('count');if(count)count.textContent=entries.length+(entries.length===1?' link':' links');el('list').replaceChildren();if(!entries.length)el('list').textContent='No saved online videos yet.';for(const x of entries){const row=document.createElement('div'),card=document.createElement('div'),cover=document.createElement('img');
 row.className='settings-card link-card';cover.loading='lazy';cover.alt=x.title;cover.referrerPolicy='no-referrer';
 cover.src='https://i.ytimg.com/vi/'+x.video_id+'/hqdefault.jpg';cover.dataset.poster=cover.src;cover.dataset.entry=x.id;row.append(card,cover);
 const name=document.createElement('h3'),text=document.createElement('p');name.textContent=x.title;text.textContent=x.kind==='live'?'Live stream · '+x.duration+' minutes per turn':'Video · plays to end each turn';card.append(name,text);
 if(el('folder')){
  const box=document.createElement('div'),icon=document.createElement('span'),choice=document.createElement('select');
  box.className='video-sound';box.dataset.online='youtube:'+x.id;
  icon.textContent=x.muted?'🔇':'🔊';icon.setAttribute('aria-hidden','true');
  choice.setAttribute('aria-label','Audio for '+x.title);
  for(const [mode,title] of [['default','Default'],['play','Play audio'],['mute','Mute']])choice.add(new Option(title,mode));
  choice.value=choice.dataset.mode=x.audio_mode;choice.dataset.default=x.default_muted?'1':'0';
  box.addEventListener('audio-saved',e=>{x.audio_mode=e.detail;if(el('id').value===x.id)el('muted').value=e.detail});
  box.append(icon,choice);card.append(box);
 }
 const label=document.createElement('label'),tick=document.createElement('input');
 tick.type='checkbox';tick.checked=!!x.selected;tick.setAttribute('aria-label','Include '+x.title+' in normal slideshow');
 label.append(tick,' Include in normal slideshow');label.style.display='block';card.append(label);
 tick.onchange=async()=>{
  tick.disabled=true;
  try{
   const result=await api('online-videos/'+encodeURIComponent(x.id)+'/slideshow','POST',{selected:tick.checked});
   x.selected=result.selected;
   status.textContent=(x.selected?'Included in normal slideshow. ':'Removed from normal slideshow. ')+(result.manual?'Solo playback is still active.':'Scheduled events and normal slideshow enabled.');
  }catch(e){tick.checked=!!x.selected;status.textContent=e.message}
  finally{tick.disabled=false}
 };
 if(x.last_error){const problem=document.createElement('p');problem.className='status-error';problem.textContent=/Player error (101|150)\b/.test(x.last_error)?'YouTube blocks embedded playback for this link (error 150/101). Choose another link or an original local video.':'Last playback issue: '+x.last_error;card.append(problem)}for(const [title,action] of [['Edit',()=>{edit(x);el('title').focus()}],['Play now (solo)',async()=>{await api('online-video','POST',{enabled:true,entry_id:x.id});status.textContent='Manual online playback requested; this overrides events until stopped.'}],['Delete',async()=>{if(confirm('Delete '+x.title+'?')){await api('online-videos/'+encodeURIComponent(x.id),'DELETE');await load()}}]]){const b=document.createElement('button');b.type='button';b.textContent=title;b.onclick=()=>Promise.resolve().then(action).catch(e=>status.textContent=e.message);card.append(b)}el('list').append(row)}refreshCover()}
el('form').onsubmit=async e=>{e.preventDefault();el('save').disabled=true;try{await api('online-videos','POST',{id:el('id').value||null,title:el('title').value,url:el('url').value,kind:el('kind').value,muted:el('muted').value!=='play',audio_mode:el('muted').value,duration:Number(el('duration').value)});edit();await load();status.textContent='Video link saved. Tick it for the normal slideshow or add it to a seasonal event.'}catch(e){status.textContent=e.message}finally{el('save').disabled=false}};
el('stop').onclick=async()=>{try{await api('online-video','POST',{enabled:false});status.textContent='Manual playback stopped. Scheduled events and local slideshow can play.'}catch(e){status.textContent=e.message}};el('new').onclick=()=>edit();
el('url').onchange=()=>{if(/youtube\.com\/live\//i.test(el('url').value))el('kind').value='live'};
(async()=>{try{await load();const x=await api('online-video');status.textContent=x.enabled?'Manual online playback is enabled. Stop it to use event schedules.':'Scheduled events / local slideshow selected.';if(x.last_error)status.textContent+=' Last YouTube issue: '+x.last_error}catch(e){status.textContent=e.message}})();
})();</script>'''


PLAYER_JS=r'''
const onlineVideo=(()=>{
 let config={enabled:false},signature='',player=null,cover=null,active=false,scheduled=false,current=null,attempt=0,watch=null,lastTime=0,lastMove=0;const failed=new Map();
 function clear(){attempt++;active=false;scheduled=false;clearInterval(watch);watch=null;try{player?.destroy()}catch{}player=null;cover?.remove();cover=null}
 function effective(list,normal){const chosen=list.filter(x=>x.kind!=='youtube'||!(failed.get(x.video_id)>Date.now()));return chosen.length?chosen:normal}
 function finish(token){if(token!==attempt)return;clear();blocked=false;next();syncSong()}
 function fail(reason,token){if(token!==attempt)return;diagEvent('playlist_error','YouTube: '+reason,'youtube:'+current.video_id);failed.set(current.video_id,Date.now()+300000);clear();blocked=false;const x=effectiveDisplay({items,birthday,fallback_items:normalItems});items=x.items;birthday=x.birthday;at=step=-1;syncSong();next()}
 function play(data,event){
  active=true;scheduled=event;current={...data,kind:data.online_kind||data.kind};const token=++attempt;lastTime=0;lastMove=Date.now();const started=Date.now();
  movie.pause();movie.style.display='none';imgs.forEach(x=>{x.onload=null;x.style.opacity='0'});blocked=!current.muted;syncSong();window.celebrate(null);note.hidden=true;
  cover=document.createElement('div');cover.style.cssText='position:fixed;inset:0;background:black;z-index:100';const host=document.createElement('div');host.id='online-youtube-'+token;cover.append(host);document.body.append(cover);
  function create(){
   if(token!==attempt||player)return;
   try{
    player=new YT.Player(host.id,{host:'https://www.youtube-nocookie.com',width:'100%',height:'100%',videoId:current.video_id,playerVars:{autoplay:1,playsinline:1,controls:1,origin:location.origin},events:{
     onReady:e=>{if(token!==attempt)return;current.muted?e.target.mute():e.target.unMute();e.target.playVideo()},
     onStateChange:e=>{if(token!==attempt)return;if(e.data===2){blocked=false;syncSong()}if(e.data===1){blocked=!e.target.isMuted()&&e.target.getVolume()>0;syncSong();lastMove=Date.now();present({kind:'youtube',path:current.path||'youtube:'+current.video_id})}if(e.data===0){if(scheduled)finish(token);else if(current.kind==='video'){lastMove=Date.now();e.target.seekTo(0,true);e.target.playVideo()}else fail('Live broadcast ended',token)}},
     onError:e=>fail('Player error '+e.data+' (video may block embedding)',token),onAutoplayBlocked:()=>fail('Autoplay was blocked',token)
    }});
    const frame=player.getIframe();frame.setAttribute('allow','autoplay; encrypted-media; fullscreen; picture-in-picture');frame.setAttribute('referrerpolicy','strict-origin-when-cross-origin');
   }catch(e){fail('Player could not start: '+e.message,token)}
  }
  if(window.YT?.Player)create();else{const previous=window.onYouTubeIframeAPIReady;window.onYouTubeIframeAPIReady=()=>{try{previous?.()}catch{}create()};document.getElementById('pv-youtube-api')?.remove();const script=document.createElement('script');script.id='pv-youtube-api';script.src='https://www.youtube.com/iframe_api';script.onerror=()=>fail('YouTube could not be reached',token);document.head.append(script)}
  watch=setInterval(()=>{if(token!==attempt)return;try{if(scheduled&&current.kind==='live'&&Date.now()-started>=current.duration_seconds*1000){finish(token);return}if(player?.getPlayerState?.()===1){const audible=!player.isMuted()&&player.getVolume()>0;if(audible!==blocked){blocked=audible;syncSong()}}const position=player?.getCurrentTime?.();if(Number.isFinite(position)&&Math.abs(position-lastTime)>.1){lastTime=position;lastMove=Date.now()}if(Date.now()-lastMove>45000&&player?.getPlayerState?.()!==2)fail('No playback progress for 45 seconds',token)}catch{fail('Player disconnected',token)}},2000);
 }
 setInterval(()=>{if(config.enabled&&!active&&!(failed.get(config.video_id)>Date.now()))next()},5000);
 return {
  snapshot(){
   if(!active||!current||!player)return null;
   try{return {entry_id:current.entry_id,video_id:current.video_id,name:current.name,online_kind:current.kind,
    seconds:player.getCurrentTime?.()||0,duration:player.getDuration?.()||0,
    paused:player.getPlayerState?.()!==1}}catch{return null}
  },
  configure(value){const key=JSON.stringify(value||{enabled:false});if(key===signature)return false;signature=key;clear();config=value||{enabled:false};if(config.enabled)failed.delete(config.video_id);blocked=false;return true},
  intercept(){if(scheduled&&active)clear();if(!config.enabled||failed.get(config.video_id)>Date.now())return false;if(!active)play(config,false);return true},
  playItem(item){if(failed.get(item.video_id)>Date.now()){setTimeout(next,1000);return}play(item,true)},effective
 };
})();
function effectiveDisplay(data){
 if(!Array.isArray(data.items))return data;
 normalItems=data.fallback_items||normalItems;
 const before=data.items,chosen=onlineVideo.effective(before,normalItems);
 if(data.birthday&&chosen!==before){const indices=new Map(chosen.map((x,i)=>[x.path,i]));const order=data.birthday.order.map(x=>typeof x==='number'&&x>=0?indices.get(before[x]?.path):x).filter(x=>x!==undefined);data.birthday=order.length?{...data.birthday,order}:null}
 data.items=chosen;return data;
}
'''


PREVIEW_JS=r'''
const onlinePreview=(()=>{
 const panel=document.createElement("div"),thumb=document.createElement("img"),tools=document.createElement("p"),
 button=document.createElement("button"),bar=document.createElement("progress"),time=document.createElement("span"),
 remove=document.getElementById("remove-slide");
 panel.style.cssText="position:absolute;inset:0;z-index:6;background:#080b12";
 thumb.style.cssText="width:100%;height:100%;object-fit:contain;color:white";
 thumb.referrerPolicy="no-referrer";panel.append(thumb);v.parentElement.append(panel);
 button.type="button";button.textContent="Start live preview";bar.setAttribute("aria-label","HDMI playback progress");
 bar.style.cssText="width:min(40%,360px);margin:0 12px;accent-color:#56cbbb";
 tools.append(button,bar,time);caption.after(tools);panel.hidden=tools.hidden=true;
 let current=null,frame=null,priorDisabled=false;
 let captureTimer=null,generation=0;
 function cancelCapture(){clearInterval(captureTimer);captureTimer=null;generation++}
 function capture(){
  if(!current?.slide||frame||document.hidden)return;
  const ticket=++generation,image=new Image();
  image.onload=()=>{if(ticket===generation){thumb.src=image.src;status.textContent="HDMI snapshot · refreshes every 5 seconds"}};
  image.onerror=()=>{if(ticket===generation){thumb.src="https://i.ytimg.com/vi/"+current.video_id+"/hqdefault.jpg";status.textContent="HDMI snapshot unavailable · showing video cover"}};
  image.src="/api/playback/online-frame?slide="+encodeURIComponent(current.slide)+"&t="+Date.now();
 }
 function resumeCapture(){
  cancelCapture();
  if(current?.slide&&!frame){capture();captureTimer=setInterval(capture,5000)}
 }
 function stop(){
  frame?.remove();frame=null;thumb.hidden=false;button.textContent="Start live preview";
 }
 function clear(){
  if(!current)return;
  cancelCapture();stop();current=null;panel.hidden=tools.hidden=true;remove.disabled=priorDisabled;
  thumb.removeAttribute("src");caption.textContent="";status.textContent="";
 }
 function clock(t){
  const n=Math.floor(t||0),pad=x=>String(x).padStart(2,"0");
  return (n>=3600?Math.floor(n/3600)+":":"")+pad(Math.floor(n/60)%60)+":"+pad(n%60);
 }
 function showVideo(info,following){
  if(!info||!/^[A-Za-z0-9_-]{11}$/.test(info.video_id)){clear();return}
  if(current?.video_id!==info.video_id){
   clear();priorDisabled=remove.disabled;remove.disabled=true;stopTimer();v.pause();v.style.display="none";
   a.style.opacity=b.style.opacity="0";empty.style.display="none";window.photoNames(null);
   document.getElementById("metadata-overlay").hidden=true;
   thumb.alt=info.name||"YouTube thumbnail";thumb.src="https://i.ytimg.com/vi/"+info.video_id+"/hqdefault.jpg";
   panel.hidden=tools.hidden=false;
  }
  const changed=current?.slide!==info.slide;current=info;if(changed)resumeCapture();
  const stream=info.online_kind==="live",total=info.duration||0,seconds=info.seconds||0;
  caption.textContent=(info.name||"YouTube")+" · "+(stream?"Live stream":"YouTube video");
  bar.hidden=!following||stream||!total;
  if(!bar.hidden){bar.max=total;bar.value=seconds}
  time.textContent=!following?" Selected link":stream?" Live on HDMI":" HDMI "+clock(seconds)+(total?" / "+clock(total):"")+(info.paused?" · Paused":"");
  if(!info.slide||frame||changed)status.textContent=frame?"Separate YouTube player · approximate timing · controls affect this browser only.":"Thumbnail only · start a muted preview without changing HDMI playback.";
 }
 button.onclick=()=>{
  if(frame){stop();resumeCapture();status.textContent="Thumbnail preview";return}
  if(!current)return;
  cancelCapture();frame=document.createElement("iframe");frame.title=current.name||"YouTube preview";
  frame.style.cssText="width:100%;height:100%;border:0";frame.allow="autoplay; encrypted-media; fullscreen; picture-in-picture";
  frame.referrerPolicy="strict-origin-when-cross-origin";
  const start=current.online_kind==="live"?"":"&start="+Math.floor(current.seconds||0);
  frame.src="https://www.youtube-nocookie.com/embed/"+current.video_id+"?autoplay=1&mute=1&playsinline=1"+start;
  thumb.hidden=true;panel.append(frame);button.textContent="Stop live preview";
  status.textContent="Separate YouTube player · approximate timing · controls affect this browser only.";
 };
 return {showVideo,clear};
})();
'''

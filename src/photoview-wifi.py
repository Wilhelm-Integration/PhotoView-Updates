#!/usr/bin/python3 -I
"""PhotoView Wi-Fi socket handler: bounded status, radio, scan and connect actions."""
import json, re, subprocess, sys
NM='/usr/bin/nmcli'
ENV={'LC_ALL':'C.UTF-8','PATH':'/usr/bin:/bin','TERM':'dumb'}

def run(args,timeout=12,password=None):
    return subprocess.run([NM,*args],input=(password+'\n' if password else ''),capture_output=True,
                          encoding='utf-8',errors='replace',env=ENV,timeout=timeout)

def fields(line):
    return [re.sub(r'\\([:\\])',r'\1',v) for v in re.split(r'(?<!\\):',line)]

def status():
    devices=run(['-t','-e','yes','-f','DEVICE,TYPE,STATE','device','status'],4)
    radio=run(['-t','-f','WIFI-HW,WIFI','general'],4)
    if devices.returncode or radio.returncode:raise ValueError('Wi-Fi management unavailable. Check NetworkManager.')
    rows=[fields(line) for line in devices.stdout.splitlines()]
    wireless=sorted(r[0] for r in rows if len(r)==3 and r[1]=='wifi' and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}',r[0]))
    radios=radio.stdout.strip().split(':')
    if len(radios)!=2 or any(v not in ('enabled','disabled') for v in radios):raise ValueError('Unable to read Wi-Fi radio status.')
    hardware,enabled=(v=='enabled' for v in radios)
    state='absent' if not wireless else 'hardware-blocked' if not hardware else 'enabled' if enabled else 'disabled'
    return dict(supported=bool(wireless),devices=wireless,interface='wlan0' if 'wlan0' in wireless else next(iter(wireless),''),
                enabled=enabled,hardware_enabled=hardware,state=state,control_available=True,
                wifi_connected=any(len(r)==3 and r[1]=='wifi' and r[2].startswith('connected') for r in rows),
                ethernet_connected=any(len(r)==3 and r[1]=='ethernet' and r[2].startswith('connected') for r in rows))

def networks(refresh,interface):
    result=run(['-t','-e','yes','-f','IN-USE,BSSID,SIGNAL,SECURITY,SSID','device','wifi','list','ifname',interface,'--rescan','yes' if refresh else 'no'],20 if refresh else 4)
    if result.returncode:raise ValueError('Scan failed. Check the Wi-Fi adapter and radio.')
    rows=[]
    for line in result.stdout.splitlines():
        parts=re.split(r'(?<!\\):',line,maxsplit=4)
        if len(parts)!=5:continue
        active,mac,signal,sec,name=[re.sub(r'\\([:\\])',r'\1',v) for v in parts]
        if not name or name=='--' or not signal.isdigit():continue
        kind=('open' if sec in ('','--') else 'personal' if 'WPA' in sec and not any(x in sec for x in ('802.1X','EAP','Enterprise')) else 'other')
        rows.append(dict(active=active=='*',mac=mac,name=name,signal=int(signal),security=sec or 'Open',kind=kind))
    return sorted(rows,key=lambda n:(not n['active'],-n['signal']))

def handle(data):
    if not isinstance(data,dict):raise ValueError('Invalid request.')
    action=data.get('action')
    if action not in ('status','radio','scan','connect'):raise ValueError('Unknown action.')
    current=status()
    if action=='status':return current
    if not current['supported']:raise ValueError('No Wi-Fi adapter detected on this Pi.')
    if action=='radio':
        enabled=data.get('enabled')
        if type(enabled) is not bool:raise ValueError('Choose Wi-Fi on or off.')
        if not enabled and data.get('confirm_disconnect') is not True:raise ValueError('Confirm before turning Wi-Fi off; wireless connections will close.')
        if enabled and not current['hardware_enabled']:raise ValueError('Wi-Fi is blocked by hardware. Release the hardware switch first.')
        if run(['radio','wifi','on' if enabled else 'off'],6).returncode:raise ValueError('Could not change the Wi-Fi radio.')
        updated=status()
        if updated['enabled']!=enabled:raise ValueError('Could not verify the Wi-Fi radio change. Refresh its status.')
        return updated
    if current['state']!='enabled':raise ValueError('Wi-Fi is turned off or blocked. Turn it on before scanning or connecting.')
    interface=current['interface']
    if action=='scan':
        unique={}
        for n in networks(True,interface):unique.setdefault((n['name'],n['security']),n)
        return {'networks':list(unique.values())}
    mac=data.get('mac','')
    if not isinstance(mac,str) or not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}',mac):raise ValueError('Invalid network.')
    def selected():
        return next((n for n in networks(False,interface) if n['mac']==mac and n['name']==data.get('name') and n['security']==data.get('security')),None)
    n=selected()
    if not n:raise ValueError('Network changed. Scan again.')
    if n['active']:return {'connected':True}
    if n['kind']=='other':raise ValueError('Only open and WPA Personal networks are supported.')
    pw=data.get('password','')
    if not isinstance(pw,str) or any(c in pw for c in '\r\n\0') or len(pw.encode())>64:raise ValueError('Invalid password.')
    if n['kind']=='personal' and not pw:raise ValueError('Enter the Wi-Fi password.')
    if n['kind']=='open' and pw:raise ValueError('Scan again before joining an open network.')
    result=run(['--ask','--wait','30','device','wifi','connect',mac,'ifname',interface],35,pw)
    if result.returncode:raise ValueError('Could not connect. Check the password and signal, then scan again.')
    check=selected()
    if not check or not check['active']:raise ValueError('Could not verify this connection. Scan again.')
    return {'connected':True}
if __name__=='__main__':
    try:reply=handle(json.loads(sys.stdin.buffer.readline(4096)))
    except subprocess.TimeoutExpired:reply={'error':'NetworkManager timed out. Refresh Wi-Fi status and try again.'}
    except ValueError as exc:reply={'error':str(exc) if type(exc) is ValueError else 'Invalid request.'}
    except Exception:reply={'error':'Unable to complete the Wi-Fi request.'}
    print(json.dumps(reply),flush=True)

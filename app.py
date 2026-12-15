#!/usr/bin/env python3
"""Small LAN-only DayZ control panel; Python standard library only."""
import json, mimetypes, os, re, shutil, subprocess, threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
SERVER = Path('~/gameservers/dayz-server')
MISSION_ROOT = SERVER / 'mpmissions'
LOADOUT = ROOT / 'config/loadout.json'
START, END = '// >>> DAYZ-CONTROL GENERATED LOADOUT START', '// >>> DAYZ-CONTROL GENERATED LOADOUT END'
lock = threading.Lock()
home_cache_lock = threading.Lock()
home_cache = {'at': 0.0, 'data': None}

def load_config():
    return json.loads(LOADOUT.read_text())
def active_mission():
    # Bug history: this was once a hardcoded module-level constant pinned to
    # Chernarus. Every item/loadout Apply then silently wrote into Chernarus's
    # init.c regardless of which map the server was actually running - a
    # per-player loadout applied while e.g. Nasdara was live had zero effect,
    # with no error anywhere, because the live mission's init.c was never
    # touched. Fixed 2026-12-15: always resolve the mission folder from the
    # server's *current* template= map, not a fixed default. Do not
    # reintroduce a static ACTIVE_MISSION constant.
    return MISSION_ROOT / current_map()
def item_classnames():
    mission=active_mission()
    allowed=set()
    for xml in (mission/'db/types.xml', mission/'db/economy.xml'):
        allowed.update(re.findall(r'<type\s+name="([A-Za-z0-9_]+)"', xml.read_text(errors='replace')))
    return allowed

def safe_items(items, nested=False):
    if not isinstance(items, list) or len(items) > 100: raise ValueError('items must be a list of at most 100 entries')
    allowed=item_classnames()
    clean=[]
    for row in items:
        if not isinstance(row,dict): raise ValueError('Each item must be an object')
        name=row.get('classname','')
        count=row.get('count',1)
        if name not in allowed: raise ValueError('Unknown item classname: '+str(name))
        if not isinstance(count,int) or isinstance(count,bool) or not 1 <= count <= 100: raise ValueError('count must be 1..100')
        item={'classname':name,'count':count}
        contains=row.get('contains',[])
        if contains:
            if nested: raise ValueError('Nested containers are limited to one level')
            item['contains']=safe_items(contains,nested=True)
        clean.append(item)
    return clean

def item_categories():
    grouped={}
    type_file=active_mission()/'db/types.xml'
    for match in re.finditer(r'<type\s+name="([A-Za-z0-9_]+)"[^>]*>(.*?)</type>',type_file.read_text(errors='replace'),re.S):
        classname,body=match.groups()
        category=re.search(r'<category\s+name="([^"]+)"\s*/?>',body)
        raw=category.group(1).lower() if category else 'other'
        label={'weapons':'Weapons','food':'Food','clothes':'Clothing','containers':'Containers','tools':'Tools','explosives':'Explosives'}.get(raw,'Other')
        grouped.setdefault(label,[]).append(classname)
    for names in grouped.values(): names.sort()
    for name in item_classnames():
        if not any(name in values for values in grouped.values()): grouped.setdefault('Other',[]).append(name)
    grouped.setdefault('Other',[])
    return {k:sorted(set(v)) for k,v in grouped.items()}
def script_str(s): return '"'+s.replace('\\','\\\\').replace('"','\\"')+'"'
def make_generated(cfg):
    lines=[START, '    void DayZControlEquip(PlayerBase player, string steamId)', '    {', '        if (!player) return;']
    serial=0
    def emit(items, indent):
        nonlocal serial
        for it in items:
            serial+=1
            if not it.get('contains'):
                lines.append(f'{indent}for (int dc_{serial} = 0; dc_{serial} < {it["count"]}; dc_{serial}++) player.GetInventory().CreateInInventory({script_str(it["classname"])});')
                continue
            parent=f'dc_parent_{serial}'
            lines.append(f'{indent}for (int dc_{serial} = 0; dc_{serial} < {it["count"]}; dc_{serial}++)')
            lines.append(f'{indent}{{')
            lines.append(f'{indent}    EntityAI {parent} = player.GetInventory().CreateInInventory({script_str(it["classname"])});')
            lines.append(f'{indent}    if ({parent})')
            lines.append(f'{indent}    {{')
            for child in it['contains']:
                serial+=1
                # Bug: a nested item was always placed via CreateInInventory,
                # which targets generic cargo space. A weapon parent (e.g. a
                # magazine "inside" a rifle) has no cargo - it has attachment
                # slots - so the magazine never visually loaded into the gun.
                # Try CreateAttachment first (correct for magazines/optics/
                # suppressors on a weapon parent); it returns null for a
                # parent with no matching attachment slot, so this still
                # falls through to CreateInInventory for genuine cargo
                # containers (backpack/vest/coat pocket), unchanged from
                # before for that case.
                lines.append(f'{indent}        for (int dc_{serial} = 0; dc_{serial} < {child["count"]}; dc_{serial}++)')
                lines.append(f'{indent}        {{')
                lines.append(f'{indent}            EntityAI dc_child_{serial} = {parent}.GetInventory().CreateAttachment({script_str(child["classname"])});')
                lines.append(f'{indent}            if (!dc_child_{serial}) dc_child_{serial} = {parent}.GetInventory().CreateInInventory({script_str(child["classname"])});')
                lines.append(f'{indent}        }}')
            lines.append(f'{indent}    }}')
            lines.append(f'{indent}}}')
    for group, sid in [('default',None)]+[('players',k) for k in sorted(cfg.get('players',{}))]:
        items=safe_items(cfg['default']['items'] if group=='default' else cfg['players'][sid]['items'])
        if sid is None:
            lines.append('        // Default items apply to everyone; player-specific items are added in addition.')
            emit(items,'        ')
        else:
            lines.append(f'        if (steamId == {script_str(sid)})')
            lines.append('        {')
            emit(items,'            ')
            lines.append('        }')
    lines += ['    }', END]
    return '\n'.join(lines)
def apply_loadout(cfg):
    mission=active_mission()/'init.c'; src=mission.read_text()
    generated=make_generated(cfg)
    if START in src and END in src:
        src=re.sub(re.escape(START)+r'.*?'+re.escape(END),generated,src,flags=re.S)
    else:
        if START in src or END in src: raise ValueError('Found incomplete generated block; refusing to edit init.c')
        # Inject helper in class and call from StartingEquipSetup after existing vanilla equip setup.
        pos=src.index('\n\tvoid SetRandomHealth')
        src=src[:pos]+'\n'+generated+'\n'+src[pos:]
        marker='\n\t}\n};\n\nMission CreateCustomMission'
        if marker not in src: raise ValueError('Could not locate end of StartingEquipSetup')
        # Bug history: GetId() returns DayZ's internal hashed GUID (the "id="
        # field in admin logs), not the raw Steam64 - so a per-player
        # loadout's "steamId == '<digits>'" comparison could never match any
        # real connecting player. GetPlainId() returns the actual SteamID64
        # (matches the "steamID=" field in the same admin log lines).
        #
        # Bug history: the call was originally inserted at the very END of
        # StartingEquipSetup, i.e. AFTER the vanilla code already randomly
        # assigns a shirt/pants/shoes. A custom clothing item targeting an
        # already-occupied slot (e.g. pants) can't equip there and falls back
        # into the nearest cargo space - typically the vanilla item's own
        # pockets ("the pants were inside the pants"). Call it right after
        # player.RemoveAllItems() instead, while every slot is still empty,
        # so custom items claim their slot first; any vanilla item that would
        # have used the same slot is what falls back to cargo instead.
        call_marker='\n\t\tplayer.RemoveAllItems();'
        if call_marker not in src: raise ValueError('Could not locate player.RemoveAllItems() in StartingEquipSetup')
        src=src.replace(call_marker,call_marker+'\n\t\tDayZControlEquip(player, player.GetIdentity().GetPlainId());',1)
    if not mission.with_suffix('.c.bak').exists(): shutil.copy2(mission,mission.with_suffix('.c.bak'))
    mission.write_text(src)
    subprocess.run(['systemctl','--user','restart','dayz-server.service'],check=True)
def terrain_mod_folder(suffix):
    # Newer DLC terrain (e.g. Sakhal, Nasdara) ships as its own top-level
    # folder with its own addons/ subfolder, structured exactly like a
    # Workshop mod (just without an @ prefix). Older terrain (Chernarus,
    # Livonia) is merged straight into the shared addons/ folder instead.
    # Empirically verified on this host 2026-12-15: both map families need
    # this folder passed via -mod= for the mission to actually load.
    d = SERVER / suffix
    if (d / 'addons').is_dir() and any(d.glob('addons/worlds_'+suffix+'*.pbo')):
        return suffix
    return None
def missions():
    out=[]
    for p in sorted(MISSION_ROOT.glob('dayzOffline.*')):
        if not p.is_dir(): continue
        suffix=p.name.split('.',1)[1]
        installed=any(SERVER.glob('addons/worlds_'+suffix+'*.pbo')) or terrain_mod_folder(suffix) is not None
        out.append({'name':p.name,'installed':installed})
    return out
def mods(): return sorted(p.name for p in SERVER.iterdir() if p.name.startswith('@') and (p.is_dir() or p.is_symlink()))
def _extract_flag(line, flag):
    q = re.search(r'"'+re.escape(flag)+r'=([^"]*)"', line)
    if q: return q.group(1)
    u = re.search(re.escape(flag)+r'=(\S+)', line)
    return u.group(1) if u else ''
def server_status():
    unit = Path('~/.config/systemd/user/dayz-server.service')
    line_match = re.search(r'^ExecStart=.*$', unit.read_text(), re.M) if unit.exists() else None
    exec_line = line_match.group(0) if line_match else ''
    client = [x for x in _extract_flag(exec_line, '-mod').split(';') if x]
    server_only = [x for x in _extract_flag(exec_line, '-serverMod').split(';') if x]
    try:
        out = subprocess.run(['systemctl','--user','show','dayz-server.service','-p','ActiveState','-p','SubState','-p','MainPID'],
                              capture_output=True, text=True, check=True).stdout
        props = dict(l.split('=',1) for l in out.strip().splitlines() if '=' in l)
    except Exception:
        props = {}
    return {
        'state': props.get('ActiveState','unknown'),
        'substate': props.get('SubState','unknown'),
        'online': props.get('ActiveState') == 'active' and props.get('SubState') == 'running',
        'pid': props.get('MainPID','0'),
        'map': current_map(),
        'mods_client': client,
        'mods_server': server_only,
    }

def home_overview():
    # Read a bounded set of retained RPTs. These provide successful connect
    # events and Steam64 IDs, but do not reliably represent who is online now
    # or per-player ping; avoid presenting historical activity as live state.
    profile_dir=SERVER/'profiles'
    logs=sorted(profile_dir.glob('*.RPT'),key=lambda p:p.stat().st_mtime,reverse=True)[:100]
    unique=set(); connections=[]; total=0
    for log in logs:
        try:
            date_match=re.search(r'(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})',log.name)
            date=date_match.group(1) if date_match else ''
            for line in log.read_text(errors='replace').splitlines():
                if 'is connected' not in line: continue
                match=re.search(r'Player\s+"((?:\\.|[^"\\])*)"\s+\(steamID=(\d{17})',line)
                if not match: continue
                name,steam_id=match.groups(); unique.add(steam_id); total+=1
                clock=re.match(r'\s*(\d{2}:\d{2}:\d{2})',line)
                when=(date+' '+clock.group(1)) if date and clock else date
                connections.append({'name':re.sub(r'\\([\\"])',r'\1',name) or 'Unknown','at':when})
        except OSError:
            continue
    connections.sort(key=lambda item:item['at'],reverse=True)

    status=server_status(); pid=status.get('pid','0'); memory_mb=None; cpu_percent=None
    if pid.isdigit() and int(pid)>0:
        try:
            for line in Path('/proc/'+pid+'/status').read_text().splitlines():
                if line.startswith('VmRSS:'):
                    memory_mb=round(int(line.split()[1])/1024,1); break
            cpu=subprocess.run(['ps','-p',pid,'-o','pcpu='],capture_output=True,text=True,check=True).stdout.strip()
            if cpu: cpu_percent=round(float(cpu),1)
        except (OSError,ValueError,subprocess.SubprocessError):
            pass

    cfg=(SERVER/'serverDZ.cfg').read_text(errors='replace')
    def cfg_value(key, default=''):
        match=re.search(r'^\s*'+re.escape(key)+r'\s*=\s*("[^"\r\n]*"|[^;\r\n]+)',cfg,re.M)
        return match.group(1).strip().strip('"') if match else default
    def number(key, default):
        try: return float(cfg_value(key,str(default)))
        except ValueError: return default
    now=datetime.now().astimezone()
    return {
        'status':status,
        'players':{'connections':total,'unique_players':len(unique),'recent':connections[:8],
                   'source':'last 100 retained server RPT logs'},
        'resources':{'memory_mb':memory_mb,'cpu_percent_avg':cpu_percent},
        'clock':{'mode':cfg_value('serverTime','unknown'),'host_local':now.strftime('%I:%M %p %Z').lstrip('0'),
                 'day_acceleration':number('serverTimeAcceleration',1),
                 'night_acceleration':number('serverNightTimeAcceleration',1),
                 'persistent':cfg_value('serverTimePersistent','1') not in ('0','false','False')}
    }

def home_data():
    # Reuse the snapshot briefly: the panel polls every 10s and the profile
    # RPTs can be large, while a few seconds of staleness is immaterial here.
    now=os.times().elapsed
    with home_cache_lock:
        if home_cache['data'] is not None and now-home_cache['at']<5:
            return home_cache['data']
        data=home_overview(); home_cache.update(at=now,data=data)
        return data
def known_players():
    # DayZ RPTs record stable Steam64 IDs on successful connection lines.
    # Read only server-owned logs; never infer IDs from character save files.
    profile_dir=SERVER/'profiles'
    logs=sorted(profile_dir.glob('*.RPT'),key=lambda p:p.stat().st_mtime,reverse=True)[:100]
    found={}
    for log in logs:
        try:
            log_date=re.search(r'(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})',log.name)
            date=log_date.group(1) if log_date else ''
            for line in log.read_text(errors='replace').splitlines():
                if 'is connected' not in line: continue
                match=re.search(r'Player\s+"((?:\\.|[^"\\])*)"\s+\(steamID=(\d{17})',line)
                if not match: continue
                name,steam_id=match.groups()
                name=re.sub(r'\\([\\"])',r'\1',name)
                time_match=re.match(r'\s*(\d{2}:\d{2}:\d{2})',line)
                seen=(date+' '+time_match.group(1)) if date and time_match else date
                prior=found.get(steam_id)
                if not prior or seen>prior['last_seen']:
                    found[steam_id]={'steamid':steam_id,'name':name or 'Unknown','last_seen':seen}
        except OSError:
            continue
    return sorted(found.values(),key=lambda player:(player['name'].casefold(),player['steamid']))
def current_map():
    m=re.search(r'template\s*=\s*"([^"]+)"', (SERVER/'serverDZ.cfg').read_text())
    return m.group(1) if m else ''
def _mod_flag(name, values):
    # Always emit a quoted "flag=value" token so mod names containing spaces
    # (e.g. "@ZomBerry Admin Tools") survive as ONE argv entry. Bug history:
    # an earlier unquoted version split such names apart at the space,
    # corrupting the live unit file - fixed 2026-12-15, do not regress.
    if not values: return ''
    return ' "'+name+'='+';'.join(values)+'"'
def _strip_existing_flag(exec_line, name):
    # Strip BOTH the quoted form ("name=...") and a bare unquoted form
    # (name=nonwhitespace) - earlier code only handled the unquoted form
    # and silently failed to remove quoted segments it had itself written.
    exec_line = re.sub(r'\s+"'+re.escape(name)+r'=[^"]*"', '', exec_line)
    exec_line = re.sub(r'\s+'+re.escape(name)+r'=\S+', '', exec_line)
    return exec_line
def apply_server(data):
    m=data.get('map'); available={x['name'] for x in missions()}
    if m not in available: raise ValueError('Unknown mission')
    if not next(x for x in missions() if x['name']==m)['installed']: raise ValueError('Terrain not installed for '+m)
    avail=set(mods()); selections=data.get('mods',{})
    if set(selections)-avail: raise ValueError('A selected mod is no longer available')
    client=[x for x in avail if selections.get(x)=='client']; server=[x for x in avail if selections.get(x)=='server']
    terrain=terrain_mod_folder(m.split('.',1)[1])
    if terrain and terrain not in client: client=[terrain]+client  # required infra, not an optional admin choice
    cfg=SERVER/'serverDZ.cfg'; txt=cfg.read_text()
    if not re.search(r'(template\s*=\s*")[^"]+("\s*;)',txt): raise ValueError('Could not find template line')
    new=re.sub(r'(template\s*=\s*")[^"]+("\s*;)',lambda x:x.group(1)+m+x.group(2),txt,count=1)
    unit=Path('~/.config/systemd/user/dayz-server.service'); utxt=unit.read_text()
    line=re.search(r'^ExecStart=.*$',utxt,re.M)
    if not line: raise ValueError('Missing ExecStart')
    exec_line=line.group(0)
    exec_line=_strip_existing_flag(exec_line,'-mod')
    exec_line=_strip_existing_flag(exec_line,'-serverMod')
    exec_line += _mod_flag('-mod', client)
    exec_line += _mod_flag('-serverMod', server)
    newunit=utxt[:line.start()]+exec_line+utxt[line.end():]
    if not cfg.with_suffix('.cfg.bak').exists(): shutil.copy2(cfg,cfg.with_suffix('.cfg.bak'))
    if not unit.with_suffix('.service.bak').exists(): shutil.copy2(unit,unit.with_suffix('.service.bak'))
    cfg.write_text(new); unit.write_text(newunit)
    subprocess.run(['systemctl','--user','daemon-reload'],check=True)
    subprocess.run(['systemctl','--user','restart','dayz-server.service'],check=True)
class Handler(BaseHTTPRequestHandler):
    def respond(self,obj,status=200):
        raw=json.dumps(obj).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        path=urlparse(self.path).path
        if path=='/':
            data=(ROOT/'static/index.html').read_bytes(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
        elif path=='/api/loadouts': self.respond({'config':load_config()})
        elif path=='/api/meta': self.respond({'items':sorted(item_classnames()),'categories':item_categories(),'maps':missions(),'mods':mods(),'map':current_map()})
        elif path=='/api/status': self.respond(server_status())
        elif path=='/api/home': self.respond(home_data())
        elif path=='/api/players': self.respond({'players':known_players()})
        else:
            static_root=(ROOT/'static').resolve()
            candidate=(static_root/path.lstrip('/')).resolve()
            if candidate.is_file() and static_root in candidate.parents:
                ctype=mimetypes.guess_type(str(candidate))[0] or 'application/octet-stream'
                data=candidate.read_bytes(); self.send_response(200); self.send_header('Content-Type',ctype); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
            else:
                self.respond({'error':'not found'},404)
    def do_POST(self):
        try:
            data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))))
            with lock:
                if self.path=='/api/loadouts':
                    cfg={'default':{'items':safe_items(data.get('default',{}).get('items',[]))},'players':{}}
                    for sid,v in data.get('players',{}).items():
                        if not re.fullmatch(r'\d{17}',sid): raise ValueError('Player keys must be 17-digit Steam64 IDs')
                        cfg['players'][sid]={'items':safe_items(v.get('items',[]))}
                    LOADOUT.write_text(json.dumps(cfg,indent=2)+'\n'); apply_loadout(cfg)
                elif self.path=='/api/server': apply_server(data)
                else: return self.respond({'error':'not found'},404)
            self.respond({'ok':True})
        except Exception as e: self.respond({'error':str(e)},400)
    def log_message(self,*args): pass
if __name__=='__main__':
    os.chdir(ROOT); print('DayZ control listening on 0.0.0.0:9797',flush=True); ThreadingHTTPServer(('0.0.0.0',9797),Handler).serve_forever()

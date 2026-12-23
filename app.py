#!/usr/bin/env python3
"""Small LAN-only DayZ control panel; Python standard library only."""
import json, math, mimetypes, os, re, shutil, socket, struct, subprocess, sys, threading, time, zlib
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET
from instances import InstanceConfig, InstanceRuntime, ServiceFailure
import a2s, listeners, serverlogs
import jobs as J
import provisioning as P
from registry_manager import RegistryManager

ROOT = Path(__file__).resolve().parent
# Thin module-level views of the RegistryManager snapshot. The manager swaps them
# atomically on reload(); request code reads them once per request (_target) and
# then holds the runtime object. Tests may mock.patch these names.
REGISTRY = RUNTIMES = DEFAULT_RUNTIME = None

def _publish_snapshot(snap):
    global REGISTRY, RUNTIMES, DEFAULT_RUNTIME
    REGISTRY, RUNTIMES, DEFAULT_RUNTIME = snap.registry, snap.runtimes, snap.default_runtime

MANAGER = RegistryManager(ROOT, on_swap=_publish_snapshot)
MANAGER.load()
AUTOSTART_WORKER = False   # __main__ sets True; tests never spawn the provisioning thread
LISTENER_PROBE = listeners.listeners_with_pids
PROC_OWNER = listeners.pid_belongs_to_unit
A2S_QUERY = a2s.query_info
START, END = '// >>> DAYZ-CONTROL GENERATED LOADOUT START', '// >>> DAYZ-CONTROL GENERATED LOADOUT END'

def _context(instance=None):
    """Resolve an explicit runtime; omitted context is V1's default alias only."""
    if instance is None:
        return DEFAULT_RUNTIME
    if isinstance(instance, InstanceRuntime):
        return instance
    if isinstance(instance, InstanceConfig):
        runtime = RUNTIMES.get(instance.id)
        if runtime is None or runtime.config != instance:
            raise ValueError('Unknown server instance')
        return runtime
    raise TypeError('instance context must be an InstanceRuntime or InstanceConfig')

class RevisionConflict(ValueError):
    pass

def _file_revision(path):
    path=Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else 'missing'

def _revision_map(instance, mission=None):
    ctx=_context(instance); mission=mission or current_map(ctx)
    mission_dir=ctx.config.mission_root/mission
    return {
        'serverDZ.cfg':_file_revision(ctx.config.server_cfg),
        'unit_file':_file_revision(ctx.config.unit_file),
        'loadout_file':_file_revision(ctx.config.loadout_file),
        'types.xml':_file_revision(mission_dir/'db'/'types.xml'),
        'messages.xml':_file_revision(mission_dir/'db'/'messages.xml'),
        'init.c':_file_revision(mission_dir/'init.c'),
        'init.c:'+mission:_file_revision(mission_dir/'init.c'),
        'cfggameplay.json':_file_revision(mission_dir/'cfggameplay.json'),
        f'types.xml:{mission}':_file_revision(mission_dir/'db'/'types.xml'),
        f'messages.xml:{mission}':_file_revision(mission_dir/'db'/'messages.xml'),
        f'cfggameplay.json:{mission}':_file_revision(mission_dir/'cfggameplay.json'),
    }

def _require_revisions(expected, actual, keys):
    if not isinstance(expected,dict):
        raise RevisionConflict('Configuration revision is required; reload before applying')
    stale=[key for key in keys if expected.get(key)!=actual.get(key)]
    if stale:
        raise RevisionConflict('Configuration changed outside this editor; reload before applying')

# Deliberately curated: editable serverDZ.cfg fields only. Join/admin passwords
# and every unknown setting stay on disk and are never returned by this API.
SERVER_SETTING_FIELDS = [
    ('hostname','Server name','text','Identity',None,None),
    ('description','Description','text','Identity',None,None),
    ('motdInterval','MOTD interval (seconds)','int','Identity',1,3600),
    ('maxPlayers','Maximum players','int','Access',1,100),
    ('enableWhitelist','Whitelist enabled','bool','Access',None,None),
    ('verifySignatures','Verify signatures','bool','Access',None,None),
    ('forceSameBuild','Require matching build','bool','Access',None,None),
    ('disableVoN','Disable voice chat','bool','Gameplay',None,None),
    ('enableCfgGameplayFile','Enable mission gameplay settings file','bool','Gameplay',None,None),
    ('vonCodecQuality','Voice quality','int','Gameplay',0,30),
    ('thirdPersonView','Third-person view','int','Gameplay',0,1),
    ('disableCrosshair','Disable crosshair','bool','Gameplay',None,None),
    ('disablePersonalLight','Disable personal light','bool','Gameplay',None,None),
    ('serverTime','Starting world time','time','World clock',None,None),
    ('serverTimeAcceleration','Day acceleration','float','World clock',0,100),
    ('serverNightTimeAcceleration','Night acceleration','float','World clock',0,100),
    ('serverTimePersistent','Persist world time','bool','World clock',None,None),
    ('loginQueueConcurrentPlayers','Concurrent queue joins','int','Queue',0,100),
    ('loginQueueMaxPlayers','Maximum queue size','int','Queue',0,500),
    ('storageAutoFix','Repair storage on startup','bool','Maintenance',None,None),
    ('logAverageFps','FPS log interval (seconds)','int','Telemetry',0,3600),
    ('logMemory','Memory log interval (seconds)','int','Telemetry',0,3600),
    ('logPlayers','Player-count log interval (seconds)','int','Telemetry',0,3600),
]
SERVER_SETTING_KEYS = {field[0] for field in SERVER_SETTING_FIELDS}
ECONOMY_FIELDS = ('nominal','min','lifetime','restock')
MESSAGES_DEFAULT = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<messages>\n</messages>\n'
MESSAGE_TAGS = {'deadline','shutdown','repeat','delay','onconnect','text'}

def load_config(instance=None):
    path=_context(instance).config.loadout_file
    if not path.exists():
        return {'default': {'items': []}, 'players': {}}
    return json.loads(path.read_text())
def active_mission(instance=None):
    # Bug history: this was once a hardcoded module-level constant pinned to
    # Chernarus. Every item/loadout Apply then silently wrote into Chernarus's
    # init.c regardless of which map the server was actually running - a
    # per-player loadout applied while e.g. Nasdara was live had zero effect,
    # with no error anywhere, because the live mission's init.c was never
    # touched. Fixed 2026-12-15: always resolve the mission folder from the
    # server's *current* template= map, not a fixed default. Do not
    # reintroduce a static ACTIVE_MISSION constant.
    ctx=_context(instance)
    return ctx.config.mission_root / current_map(ctx)
def item_classnames(instance=None):
    mission=active_mission(instance)
    allowed=set()
    for xml in (mission/'db/types.xml', mission/'db/economy.xml'):
        allowed.update(re.findall(r'<type\s+name="([A-Za-z0-9_]+)"', xml.read_text(errors='replace')))
    return allowed

def safe_items(items, nested=False, instance=None):
    if not isinstance(items, list) or len(items) > 100: raise ValueError('items must be a list of at most 100 entries')
    allowed=item_classnames(instance)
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
            item['contains']=safe_items(contains,nested=True,instance=instance)
        clean.append(item)
    return clean

def item_categories(instance=None):
    ctx=_context(instance)
    grouped={}
    type_file=active_mission(ctx)/'db/types.xml'
    for match in re.finditer(r'<type\s+name="([A-Za-z0-9_]+)"[^>]*>(.*?)</type>',type_file.read_text(errors='replace'),re.S):
        classname,body=match.groups()
        category=re.search(r'<category\s+name="([^"]+)"\s*/?>',body)
        raw=category.group(1).lower() if category else 'other'
        label={'weapons':'Weapons','food':'Food','clothes':'Clothing','containers':'Containers','tools':'Tools','explosives':'Explosives'}.get(raw,'Other')
        grouped.setdefault(label,[]).append(classname)
    for names in grouped.values(): names.sort()
    for name in item_classnames(ctx):
        if not any(name in values for values in grouped.values()): grouped.setdefault('Other',[]).append(name)
    grouped.setdefault('Other',[])
    return {k:sorted(set(v)) for k,v in grouped.items()}
def script_str(s): return '"'+s.replace('\\','\\\\').replace('"','\\"')+'"'
def make_generated(cfg, instance=None):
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
        items=safe_items(cfg['default']['items'] if group=='default' else cfg['players'][sid]['items'],instance=instance)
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
def apply_loadout(cfg, instance=None):
    ctx=_context(instance)
    mission=active_mission(ctx)/'init.c'; original=mission.read_text(); src=original
    generated=make_generated(cfg,ctx)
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
    if src!=original: _write_config_text(mission,src,ctx)
    ctx.service.run(ctx.config,'restart')
def terrain_mod_folder(suffix, instance=None):
    ctx=_context(instance)
    # Newer DLC terrain (e.g. Sakhal, Nasdara) ships as its own top-level
    # folder with its own addons/ subfolder, structured exactly like a
    # Workshop mod (just without an @ prefix). Older terrain (Chernarus,
    # Livonia) is merged straight into the shared addons/ folder instead.
    # Empirically verified on this host 2026-12-15: both map families need
    # this folder passed via -mod= for the mission to actually load.
    d = ctx.config.server_dir / suffix
    if (d / 'addons').is_dir() and any(d.glob('addons/worlds_'+suffix+'*.pbo')):
        return suffix
    return None
def missions(instance=None):
    ctx=_context(instance)
    out=[]
    for p in sorted(ctx.config.mission_root.glob('dayzOffline.*')):
        if not p.is_dir(): continue
        suffix=p.name.split('.',1)[1]
        installed=any(ctx.config.server_dir.glob('addons/worlds_'+suffix+'*.pbo')) or terrain_mod_folder(suffix,ctx) is not None
        out.append({'name':p.name,'installed':installed})
    return out

def _mission_dir(name, instance=None):
    ctx=_context(instance); mission_root=ctx.config.mission_root
    if not isinstance(name,str) or not re.fullmatch(r'dayzOffline\.[A-Za-z0-9_]+',name):
        raise ValueError('Invalid mission name')
    available={entry['name'] for entry in missions(ctx)}
    if name not in available: raise ValueError('Unknown mission')
    mission=(mission_root/name).resolve()
    if mission_root.resolve() not in mission.parents: raise ValueError('Invalid mission path')
    return mission

def _validate_messages_xml(text):
    if not isinstance(text,str) or len(text.encode('utf-8'))>65536 or '\x00' in text:
        raise ValueError('messages.xml must be text no larger than 64 KiB')
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',text,re.I):
        raise ValueError('DTD and entity declarations are not supported')
    try: root=ET.fromstring(text)
    except ET.ParseError as exc: raise ValueError('Invalid messages.xml: '+str(exc))
    if root.tag!='messages': raise ValueError('messages.xml root element must be <messages>')
    entries=root.findall('message')
    if len(entries)>64: raise ValueError('messages.xml can contain at most 64 messages')
    for index,message in enumerate(entries,1):
        children=list(message)
        tags=[child.tag for child in children]
        if not children or any(tag not in MESSAGE_TAGS for tag in tags):
            raise ValueError(f'Message {index} contains an unsupported or missing field')
        if tags.count('text')!=1 or len(tags)!=len(set(tags)):
            raise ValueError(f'Message {index} must contain one <text> and no duplicate fields')
        for child in children:
            value=(child.text or '').strip()
            if child.tag=='text':
                if not value or len(value)>2048: raise ValueError(f'Message {index} text must be 1–2048 characters')
            elif child.tag in ('shutdown','onconnect'):
                if value not in ('0','1'): raise ValueError(f'Message {index} <{child.tag}> must be 0 or 1')
            elif not re.fullmatch(r'\d{1,7}',value):
                raise ValueError(f'Message {index} <{child.tag}> must be a whole number of minutes')
    return root

def _messages_path(mission, instance=None):
    base=_mission_dir(mission,instance); path=base/'db'/'messages.xml'
    if base not in path.resolve().parents: raise ValueError('Mission messages path escapes its mission directory')
    return path

def _read_messages(mission, instance=None):
    path=_messages_path(mission,instance)
    return {'map':mission,'exists':path.is_file(),'xml':path.read_text(errors='strict') if path.is_file() else MESSAGES_DEFAULT,
            'revision':_file_revision(path)}

def _gameplay_path(mission, instance=None):
    base=_mission_dir(mission,instance); path=base/'cfggameplay.json'
    if base not in path.resolve().parents: raise ValueError('Mission gameplay path escapes its mission directory')
    return path

def _validate_gameplay_json(text):
    if not isinstance(text,str) or len(text.encode('utf-8'))>1048576 or '\x00' in text:
        raise ValueError('cfggameplay.json must be text no larger than 1 MiB')
    def unique_object(pairs):
        result={}
        for key,value in pairs:
            if key in result: raise ValueError('cfggameplay.json contains duplicate key: '+key)
            result[key]=value
        return result
    def reject_constant(value): raise ValueError('cfggameplay.json contains invalid numeric value: '+value)
    try: root=json.loads(text,object_pairs_hook=unique_object,parse_constant=reject_constant)
    except (json.JSONDecodeError,RecursionError) as exc: raise ValueError('Invalid cfggameplay.json: '+str(exc))
    if not isinstance(root,dict): raise ValueError('cfggameplay.json root must be a JSON object')
    if isinstance(root.get('version'),bool) or not isinstance(root.get('version'),int) or root['version']<1:
        raise ValueError('cfggameplay.json must include a positive integer "version"')
    return root

def _read_gameplay(mission, instance=None):
    path=_gameplay_path(mission,instance)
    if not path.is_file(): raise ValueError('cfggameplay.json is missing from '+mission)
    return {'map':mission,'json':path.read_text(errors='strict'),'revision':_file_revision(path)}

def _write_gameplay(mission,text,dry_run=False,instance=None):
    _validate_gameplay_json(text)
    ctx=_context(instance); path=_gameplay_path(mission,ctx)
    if not path.is_file(): raise ValueError('cfggameplay.json is missing from '+mission)
    original=path.read_text(errors='strict')
    if text==original: return False
    if dry_run: return True
    _write_config_text(path,text,ctx)
    return True

def _write_messages(mission,text,dry_run=False,instance=None):
    _validate_messages_xml(text)
    ctx=_context(instance); path=_messages_path(mission,ctx)
    if not path.parent.is_dir(): raise ValueError('Mission db directory does not exist')
    original=path.read_text(errors='strict') if path.is_file() else MESSAGES_DEFAULT
    if text==original: return False
    if dry_run: return True
    if not path.exists():
        try:
            with path.open('x',encoding='utf-8') as stream: stream.write(MESSAGES_DEFAULT)
        except FileExistsError: pass
    _write_config_text(path,text,ctx)
    return True
def mods(instance=None):
    return sorted(p.name for p in _context(instance).config.server_dir.iterdir()
                  if p.name.startswith('@') and (p.is_dir() or p.is_symlink()))
def _extract_flag(line, flag):
    q = re.search(r'"'+re.escape(flag)+r'=([^"]*)"', line)
    if q: return q.group(1)
    u = re.search(re.escape(flag)+r'=(\S+)', line)
    return u.group(1) if u else ''
def server_status(instance=None):
    ctx=_context(instance); config=ctx.config
    unit = config.unit_file
    line_match = re.search(r'^ExecStart=.*$', unit.read_text(), re.M) if unit.exists() else None
    exec_line = line_match.group(0) if line_match else ''
    client = [x for x in _extract_flag(exec_line, '-mod').split(';') if x]
    server_only = [x for x in _extract_flag(exec_line, '-serverMod').split(';') if x]
    try:
        out = ctx.service.run(config,'show').stdout
        props = dict(l.split('=',1) for l in out.strip().splitlines() if '=' in l)
    except Exception:
        props = {}
    pid=props.get('MainPID','0'); restart_pending=False
    if props.get('ActiveState')=='active' and pid.isdigit() and int(pid)>0:
        try:
            started=subprocess.run(['ps','-p',pid,'-o','lstart='],capture_output=True,text=True,check=True,timeout=2).stdout.strip()
            process_start=datetime.strptime(started,'%a %b %d %H:%M:%S %Y').astimezone().timestamp()
            watch=[config.server_cfg,unit,active_mission(ctx)/'db'/'types.xml',active_mission(ctx)/'init.c']
            restart_pending=any(p.exists() and p.stat().st_mtime>process_start+2 for p in watch)
        except (OSError,ValueError,subprocess.SubprocessError):
            restart_pending=False
    return {
        'state': props.get('ActiveState','unknown'),
        'substate': props.get('SubState','unknown'),
        'online': props.get('ActiveState') == 'active' and props.get('SubState') == 'running',
        'pid': props.get('MainPID','0'),
        'map': current_map(ctx),
        'restart_pending':restart_pending,
        'mods_client': client,
        'mods_server': server_only,
    }

def _be_packet(payload):
    framed=b'\xff'+payload
    return b'BE'+struct.pack('<I',zlib.crc32(framed)&0xffffffff)+framed

def _be_payload(packet):
    if len(packet)<8 or packet[:2]!=b'BE' or packet[6]!=0xff:
        return b''
    framed=packet[6:]
    if zlib.crc32(framed)&0xffffffff != struct.unpack('<I',packet[2:6])[0]:
        return b''
    return packet[7:]

def _rcon_settings(instance=None):
    config=_context(instance).config
    password=config.rcon_secret_file.read_text().strip()
    if not password: raise ValueError('RCon is not configured')
    return {'rconpassword':password,'rconport':str(config.rcon_port)}

def _rcon_command(command, instance=None):
    ctx=_context(instance)
    if ctx.rcon_client is not None:
        return ctx.rcon_client(command,ctx.config)
    cfg=_rcon_settings(instance); port=int(cfg['rconport']); password=cfg['rconpassword']
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.0); sock.connect(('127.0.0.1',port))
        sock.send(_be_packet(b'\x00'+password.encode('ascii')))
        logged_in=False
        for _ in range(4):
            try: payload=_be_payload(sock.recv(4096))
            except socket.timeout: break
            if len(payload)>=2 and payload[0]==0:
                logged_in=payload[1]==1; break
        if not logged_in: raise ConnectionError('BattlEye RCon login failed or timed out')
        seq=0
        sock.send(_be_packet(b'\x01'+bytes([seq])+command.encode('ascii')))
        pieces={}; expected=None; body=None; deadline=time.monotonic()+2.0
        while time.monotonic()<deadline:
            try: payload=_be_payload(sock.recv(8192))
            except socket.timeout: break
            if len(payload)<2: continue
            if payload[0]==2:
                sock.send(_be_packet(b'\x02'+payload[1:2])); continue
            if payload[0]!=1 or payload[1]!=seq: continue
            chunk=payload[2:]
            if len(chunk)>=3 and chunk[0]==0:
                expected=chunk[1]; pieces[chunk[2]]=chunk[3:]
                if expected and len(pieces)>=expected: break
            elif chunk:
                body=chunk; break
            elif body is not None: break
        try: sock.send(_be_packet(b'\x01'+bytes([1])+b'@logout'))
        except OSError: pass
        if expected is not None:
            return b''.join(pieces.get(i,b'') for i in range(expected)).decode('cp1252','replace')
        if body is not None: return body.decode('cp1252','replace')
        raise TimeoutError('BattlEye RCon did not return the players list')

def _parse_rcon_players(output):
    players=[]
    for line in output.splitlines():
        match=re.match(r'^\s*Player\s+#?(\d+)\s+"(.+?)".*?ping\s*[=:]\s*(\d+)',line,re.I)
        if match:
            players.append({'slot':int(match.group(1)),'name':match.group(2),'ping_ms':int(match.group(3))}); continue
        # BattlEye's standard table is slot, address, ping, GUID, name. Keep
        # only slot/name/ping in the API; never surface addresses or GUIDs.
        match=re.match(r'^\s*#?\s*(\d+)\s+(?:\[[^]]+\]|\S+:\d+)\s+(\d+)\s+\S+\s+(.+?)\s*$',line)
        if match:
            players.append({'slot':int(match.group(1)),'ping_ms':int(match.group(2)),'name':match.group(3)})
    return players

def live_players(instance=None):
    ctx=_context(instance)
    now=time.monotonic()
    with ctx.rcon_lock:
        if ctx.rcon_cache['data'] is not None and now-ctx.rcon_cache['at']<8:
            return ctx.rcon_cache['data']
        try:
            output=_rcon_command('players',ctx)
            players=_parse_rcon_players(output)
            no_players=bool(re.search(r'no players|0 players',output,re.I))
            data={'available':True,'players':players,
                  'count':len(players) if players or no_players else None,
                  'avg_ping_ms':round(sum(p['ping_ms'] for p in players)/len(players)) if players else None,
                  'max_ping_ms':max((p['ping_ms'] for p in players),default=None),
                  'detail':'Live BattlEye player list' if players or no_players else 'RCon connected; player response format was not recognized'}
        except Exception as exc:
            # Do not return config text, password, raw packets, or player IP/GUID.
            data={'available':False,'players':[],'count':None,'avg_ping_ms':None,'max_ping_ms':None,
                  'detail':str(exc) if str(exc) in ('RCon is not configured','BattlEye RCon login failed or timed out','BattlEye RCon did not return the players list') else 'BattlEye RCon unavailable'}
        ctx.rcon_cache.update(at=now,data=data)
        return data

def latest_logged_metrics(instance=None):
    profile=_context(instance).config.profiles_dir; files=[profile/'server_console.log']
    files+=sorted(profile.glob('*.RPT'),key=lambda p:p.stat().st_mtime,reverse=True)[:1]
    text=[]
    for path in files:
        if path.is_file():
            try: text.extend(path.read_text(errors='replace').splitlines()[-2500:])
            except OSError: pass
    joined='\n'.join(text)
    fps=re.findall(r'(?:Average server FPS|Average FPS)\s*:\s*([0-9]+(?:\.[0-9]+)?)',joined,re.I)
    memory=re.findall(r'Used memory\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(KB|MB|GB)',joined,re.I)
    players=re.findall(r'Players\s*:\s*(\d+)\s+in total',joined,re.I)
    memory_mb=None
    if memory:
        amount,unit=memory[-1]; scale={'KB':1/1024,'MB':1,'GB':1024}[unit.upper()]
        memory_mb=round(float(amount)*scale,1)
    return {'fps':round(float(fps[-1]),1) if fps else None,'memory_mb':memory_mb,
            'players':int(players[-1]) if players else None}

def record_home_sample(sample, instance=None):
    ctx=_context(instance); history_file=ctx.config.history_file
    now=time.time()
    with ctx.history_lock:
        try:
            samples=json.loads(history_file.read_text()) if history_file.exists() else []
            if not isinstance(samples,list): samples=[]
        except (OSError,ValueError): samples=[]
        # Older dashboard samples stored ps's per-core percentage, which could
        # exceed 100%. Convert those historic points once so the chart uses
        # the same total-host-capacity scale as new samples.
        cpu_count=max(1,os.cpu_count() or 1)
        for point in samples:
            if isinstance(point,dict) and point.get('cpu_basis')!='host_capacity':
                if point.get('cpu_pct') is not None:
                    try: point['cpu_pct']=round(min(100.0,max(0.0,float(point['cpu_pct'])/cpu_count)),1)
                    except (TypeError,ValueError): point['cpu_pct']=None
                point['cpu_basis']='host_capacity'
        if samples:
            try:
                if now-float(samples[-1].get('epoch',0))<30: return samples[-720:]
            except (TypeError,ValueError): pass
        sample['epoch']=now; sample['cpu_basis']='host_capacity'
        samples.append(sample)
        samples=samples[-720:]
        history_file.parent.mkdir(parents=True,exist_ok=True)
        temp=history_file.with_suffix('.tmp')
        temp.write_text(json.dumps(samples,separators=(',',':'))+'\n')
        os.chmod(temp,0o600); temp.replace(history_file)
        return samples

def home_overview(instance=None):
    ctx=_context(instance); config=ctx.config
    # Read a bounded set of retained RPTs. These provide successful connect
    # events and Steam64 IDs, but do not reliably represent who is online now
    # or per-player ping; avoid presenting historical activity as live state.
    profile_dir=config.profiles_dir
    logs=sorted(profile_dir.glob('*.RPT'),key=lambda p:p.stat().st_mtime,reverse=True)[:100]
    unique=set(); connections=[]; total=0; daily_counts={}
    for log in logs:
        try:
            date_match=re.search(r'(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})',log.name)
            date=date_match.group(1) if date_match else ''
            current_date=datetime.strptime(date,'%Y-%m-%d').date() if date else None
            previous_seconds=None
            for line in log.read_text(errors='replace').splitlines():
                clock=re.match(r'\s*(\d{2}):(\d{2}):(\d{2})',line)
                if clock and current_date:
                    seconds=int(clock.group(1))*3600+int(clock.group(2))*60+int(clock.group(3))
                    if previous_seconds is not None and previous_seconds-seconds>12*3600:
                        current_date+=timedelta(days=1)
                    previous_seconds=seconds
                if 'is connected' not in line: continue
                match=re.search(r'Player\s+"((?:\\.|[^"\\])*)"\s+\(steamID=(\d{17})',line)
                if not match: continue
                name,steam_id=match.groups(); unique.add(steam_id); total+=1
                when=(current_date.isoformat()+' '+clock.group(0).strip()) if current_date and clock else date
                if current_date:
                    day=current_date.isoformat()
                    daily_counts[day]=daily_counts.get(day,0)+1
                connections.append({'name':re.sub(r'\\([\\"])',r'\1',name) or 'Unknown','at':when})
        except OSError:
            continue
    connections.sort(key=lambda item:item['at'],reverse=True)

    status=server_status(ctx); pid=status.get('pid','0'); memory_mb=None; cpu_percent=None
    if pid.isdigit() and int(pid)>0:
        try:
            for line in Path('/proc/'+pid+'/status').read_text().splitlines():
                if line.startswith('VmRSS:'):
                    memory_mb=round(int(line.split()[1])/1024,1); break
            cpu=subprocess.run(['ps','-p',pid,'-o','pcpu='],capture_output=True,text=True,check=True,timeout=2).stdout.strip()
            if cpu:
                # ps reports multithreaded process use as a percentage of one
                # logical CPU, so normalize against total host capacity.
                cpu_percent=round(min(100.0,max(0.0,float(cpu)/max(1,os.cpu_count() or 1))),1)
        except (OSError,ValueError,subprocess.SubprocessError):
            pass

    cfg=config.server_cfg.read_text(errors='replace')
    def cfg_value(key, default=''):
        match=re.search(r'^\s*'+re.escape(key)+r'\s*=\s*("[^"\r\n]*"|[^;\r\n]+)',cfg,re.M)
        return match.group(1).strip().strip('"') if match else default
    def number(key, default):
        try: return float(cfg_value(key,str(default)))
        except ValueError: return default
    now=datetime.now().astimezone(); rcon=live_players(ctx); logged=latest_logged_metrics(ctx); fps=logged['fps']
    dayz_memory=logged['memory_mb'] if logged['memory_mb'] is not None else memory_mb
    history=record_home_sample({'time':now.strftime('%H:%M'),
        'players':rcon['count'] if rcon['count'] is not None else logged['players'],
        'ping_ms':rcon['avg_ping_ms'],'fps':fps,'cpu_pct':cpu_percent,'memory_mb':dayz_memory},ctx)
    return {
        'status':status,
        'players':{'connections':total,'unique_players':len(unique),'recent':connections[:8],
                   'source':'last 100 retained server RPT logs','live':rcon},
        'resources':{'memory_mb':dayz_memory,'memory_source':'DayZ log' if logged['memory_mb'] is not None else 'Linux RSS',
                     'cpu_percent_avg':cpu_percent,'fps':fps},
        'history':history,
        'daily_connects':[{'time':(now.date()-timedelta(days=offset)).strftime('%m-%d'),
                           'connects':daily_counts.get((now.date()-timedelta(days=offset)).isoformat(),0)}
                          for offset in range(13,-1,-1)],
        'clock':{'mode':cfg_value('serverTime','unknown'),'host_local':now.strftime('%I:%M %p %Z').lstrip('0'),
                 'day_acceleration':number('serverTimeAcceleration',1),
                 'night_acceleration':number('serverNightTimeAcceleration',1),
                 'persistent':cfg_value('serverTimePersistent','1') not in ('0','false','False')}
    }

def home_data(instance=None):
    ctx=_context(instance)
    # Reuse the snapshot briefly: the panel polls every 10s and the profile
    # RPTs can be large, while a few seconds of staleness is immaterial here.
    now=os.times().elapsed
    with ctx.home_lock:
        if ctx.home_cache['data'] is not None and now-ctx.home_cache['at']<5:
            return ctx.home_cache['data']
        data=home_overview(ctx); ctx.home_cache.update(at=now,data=data)
        return data
def known_players(instance=None):
    # DayZ RPTs record stable Steam64 IDs on successful connection lines.
    # Read only server-owned logs; never infer IDs from character save files.
    profile_dir=_context(instance).config.profiles_dir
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
def current_map(instance=None):
    m=re.search(r'template\s*=\s*"([^"]+)"', _context(instance).config.server_cfg.read_text())
    return m.group(1) if m else ''

def _cfg_line_parts(line):
    match=re.match(r'^(\s*[A-Za-z][A-Za-z0-9_]*\s*=\s*)(.*)$',line)
    if not match: return None
    prefix,tail=match.groups(); quoted=False; escaped=False
    for index,char in enumerate(tail):
        if escaped: escaped=False; continue
        if char=='\\' and quoted: escaped=True; continue
        if char=='"': quoted=not quoted
        elif char==';' and not quoted:
            raw=tail[:index].strip(); suffix=tail[index:]
            value=raw
            if len(raw)>=2 and raw[0]=='"' and raw[-1]=='"':
                value=raw[1:-1].replace('\\"','"').replace('\\\\','\\')
            return prefix,value,suffix
    return None

def _read_server_settings(instance=None):
    cfg_path=_context(instance).config.server_cfg
    values={}
    for line in cfg_path.read_text(errors='replace').splitlines():
        match=re.match(r'^\s*([A-Za-z][A-Za-z0-9_]*)\s*=',line)
        if not match or match.group(1) not in SERVER_SETTING_KEYS: continue
        parts=_cfg_line_parts(line)
        if parts: values[match.group(1)]=parts[1]
    return values

def _settings_payload(instance=None):
    values=_read_server_settings(instance)
    fields=[{'key':key,'label':label,'type':kind,'group':group,'min':minimum,'max':maximum}
            for key,label,kind,group,minimum,maximum in SERVER_SETTING_FIELDS]
    return {'map':current_map(instance),'fields':fields,'settings':values,'motd_lines':_read_motd(instance),
            'revisions':_revision_map(instance),'restore_revisions':_restore_revision_map(instance)}

def _motd_array_span(text):
    match=re.search(r'(?im)^\s*motd\s*\[\s*\]\s*=\s*\{',text)
    if not match: return None
    opening=text.find('{',match.start(),match.end()); quoted=False; escaped=False; closing=None
    for index in range(opening,len(text)):
        char=text[index]
        if escaped: escaped=False; continue
        if char=='\\' and quoted: escaped=True; continue
        if char=='"': quoted=not quoted
        elif not quoted and char=='}': closing=index; break
    if closing is None: raise ValueError('Could not safely parse motd[] in serverDZ.cfg')
    return match.start(),opening,closing

def _parse_motd(text):
    span=_motd_array_span(text)
    if not span: return []
    _,opening,closing=span; content=text[opening+1:closing]; values=[]; index=0
    while index<len(content):
        if content[index].isspace() or content[index]==',': index+=1; continue
        if content[index]!='"': raise ValueError('Could not safely parse motd[] string in serverDZ.cfg')
        index+=1; chars=[]
        while index<len(content):
            char=content[index]; index+=1
            if char=='"': break
            if char=='\\' and index<len(content) and content[index] in ('\\','"'):
                char=content[index]; index+=1
            chars.append(char)
        else: raise ValueError('Could not safely parse motd[] string in serverDZ.cfg')
        values.append(''.join(chars))
    return values

def _read_motd(instance=None):
    return _parse_motd(_context(instance).config.server_cfg.read_text(errors='replace'))

def _normalize_motd(value):
    if not isinstance(value,list) or len(value)>64: raise ValueError('MOTD must be a list of at most 64 lines')
    clean=[]
    for line in value:
        if not isinstance(line,str) or len(line)>255 or any(char in line for char in '\r\n\x00'):
            raise ValueError('Each MOTD line must be text of at most 255 characters')
        clean.append(line)
    return clean

def _normalize_setting(key,value):
    definition=next((f for f in SERVER_SETTING_FIELDS if f[0]==key),None)
    if not definition: raise ValueError('Setting is not editable: '+str(key))
    _,label,kind,_,minimum,maximum=definition
    if kind=='bool':
        if value is True or str(value).lower() in ('1','true','yes'): return '1'
        if value is False or str(value).lower() in ('0','false','no'): return '0'
        raise ValueError(label+' must be enabled or disabled')
    if kind in ('int','float'):
        if isinstance(value,bool): raise ValueError(label+' must be numeric')
        try: number=float(value)
        except (ValueError,TypeError): raise ValueError(label+' must be numeric')
        if not math.isfinite(number) or number<minimum or number>maximum:
            raise ValueError(f'{label} must be between {minimum} and {maximum}')
        if kind=='int' and not number.is_integer(): raise ValueError(label+' must be a whole number')
        return str(int(number)) if kind=='int' else format(number,'.8g')
    if not isinstance(value,str): raise ValueError(label+' must be text')
    if len(value)>255 or any(c in value for c in '\r\n\x00'): raise ValueError(label+' is too long or contains a line break')
    if key=='serverTime' and not re.fullmatch(r'(?:SystemTime|\d{4}/\d{2}/\d{2}/\d{2}/\d{2})?',value):
        raise ValueError('World time must be SystemTime or YYYY/MM/DD/HH/MM')
    return value

def _write_server_settings(values,dry_run=False,instance=None):
    ctx=_context(instance)
    if not isinstance(values,dict): raise ValueError('settings must be an object')
    if set(values)-SERVER_SETTING_KEYS-{'motd_lines'}: raise ValueError('Request includes a protected or unsupported serverDZ.cfg field')
    motd_lines=_normalize_motd(values['motd_lines']) if 'motd_lines' in values else None
    clean={key:_normalize_setting(key,value) for key,value in values.items() if key!='motd_lines'}
    if not clean and motd_lines is None: return False
    path=ctx.config.server_cfg; original=path.read_text(errors='replace'); lines=original.splitlines(keepends=True)
    seen=set(); updated=[]
    for line in lines:
        match=re.match(r'^\s*([A-Za-z][A-Za-z0-9_]*)\s*=',line)
        key=match.group(1) if match else None
        if key not in clean:
            updated.append(line); continue
        parts=_cfg_line_parts(line.rstrip('\r\n'))
        if not parts: raise ValueError('Could not safely parse '+key+' in serverDZ.cfg')
        prefix,_,suffix=parts
        value=clean[key]
        if next(f[2] for f in SERVER_SETTING_FIELDS if f[0]==key) in ('text','time'):
            value='"'+value.replace('\\','\\\\').replace('"','\\"')+'"'
        updated.append(prefix+value+suffix+('\n' if line.endswith('\n') else ''))
        seen.add(key)
    for key,value in clean.items():
        if key in seen: continue
        kind=next(f[2] for f in SERVER_SETTING_FIELDS if f[0]==key)
        if kind in ('text','time'): value='"'+value.replace('\\','\\\\').replace('"','\\"')+'"'
        updated.append(f'\n{key} = {value};\n')
    new=''.join(updated)
    if motd_lines is not None:
        span=_motd_array_span(new)
        encoded='{'+', '.join('"'+line.replace('\\','\\\\').replace('"','\\"')+'"' for line in motd_lines)+'}'
        if span:
            _,opening,closing=span; new=new[:opening]+encoded+new[closing+1:]
        else:
            new=new.rstrip()+f'\nmotd[] = {encoded};\n'
    if new==original: return False
    if dry_run: return True
    _atomic_server_file(path,new,ctx)
    return True

def _atomic_server_file(path,text,instance=None):
    _write_config_text(path,text,instance)

def _ensure_original_snapshot(path):
    path=Path(path); original=path.with_name(path.name+'.orig')
    if original.exists(): return original
    if not path.exists(): raise ValueError('Cannot snapshot missing config: '+path.name)
    # Older panel versions preserved a one-time *.bak before their first edit.
    # Prefer that pre-panel file when upgrading; otherwise snapshot the current
    # file before its first write under the rolling-backup policy.
    legacy=path.with_name(path.name+'.bak')
    shutil.copy2(legacy if legacy.exists() else path,original)
    return original

def _backup_before_write(path):
    path=Path(path)
    _ensure_original_snapshot(path)
    backup=path.with_name(path.name+'.bak')
    oldest=path.with_name(path.name+'.bak.4')
    if oldest.exists(): oldest.unlink()
    for index in range(4,0,-1):
        source=path.with_name(path.name+f'.bak.{index-1}') if index>1 else backup
        target=path.with_name(path.name+f'.bak.{index}')
        if source.exists(): os.replace(source,target)
    shutil.copy2(path,backup)

def _write_config_text(path,text,instance=None):
    path=Path(path)
    if not path.exists(): raise ValueError('Config file does not exist: '+path.name)
    _backup_before_write(path)
    temp=path.with_name(path.name+'.dayz-control.tmp')
    temp.write_bytes(text if isinstance(text,bytes) else text.encode())
    os.chmod(temp,path.stat().st_mode & 0o777)
    temp.replace(path)

def _default_config_paths(instance=None):
    ctx=_context(instance); config=ctx.config
    missions={active_mission(ctx)}
    original_cfg=config.server_dir/'serverDZ.cfg.orig'
    if original_cfg.is_file():
        text=original_cfg.read_text(errors='replace')
        match=re.search(r'template\s*=\s*"([^"]+)"',text)
        if match and re.fullmatch(r'dayzOffline\.[A-Za-z0-9_]+',match.group(1)):
            original_mission=config.mission_root/match.group(1)
            if original_mission.is_dir(): missions.add(original_mission)
    paths=[config.server_cfg,config.unit_file]
    for mission in sorted(missions):
        paths.extend((mission/'db'/'types.xml',mission/'init.c'))
    for messages in config.mission_root.glob('dayzOffline.*/db/messages.xml'):
        if messages.is_file() and messages.with_name(messages.name+'.orig').is_file(): paths.append(messages)
    for gameplay in config.mission_root.glob('dayzOffline.*/cfggameplay.json'):
        if gameplay.is_file() and gameplay.with_name(gameplay.name+'.orig').is_file(): paths.append(gameplay)
    return paths

def _restore_revision_map(instance=None):
    ctx=_context(instance); result={}
    for path in _default_config_paths(ctx):
        if path == ctx.config.unit_file: key='unit_file'
        elif path == ctx.config.server_cfg: key='serverDZ.cfg'
        else:
            try: suffix=path.relative_to(ctx.config.mission_root).as_posix()
            except ValueError: suffix=path.name
            key='restore:'+suffix
        result[key]=_file_revision(path)
    return result

def _restore_defaults(restart=False,instance=None,revisions=None):
    ctx=_context(instance)
    if not isinstance(restart,bool): raise ValueError('restart must be true or false')
    paths=_default_config_paths(ctx); snapshots=[]
    _require_revisions(revisions,_restore_revision_map(ctx),list(_restore_revision_map(ctx)))
    for path in paths:
        original=path.with_name(path.name+'.orig')
        if not path.is_file() or not original.is_file():
            raise ValueError('Missing saved original for '+path.name+'; no files were restored')
        snapshots.append((path,original))
    changed=[]
    for path,original in snapshots:
        baseline=original.read_bytes()
        if path.read_bytes()==baseline: continue
        _write_config_text(path,baseline,ctx)
        changed.append(path)
    unit=ctx.config.unit_file
    if unit in changed: ctx.service.daemon_reload()
    if changed and restart: _restart_dayz(ctx)
    return {'changed':bool(changed),'files':[path.name for path in changed],
            'map':current_map(ctx),'restarted':bool(changed and restart)}

def _economy_file(instance=None,mission=None):
    base=active_mission(instance) if mission is None else _mission_dir(mission,instance)
    return base/'db'/'types.xml'

def _read_economy(instance=None,mission=None):
    path=_economy_file(instance,mission); root=ET.parse(path).getroot(); items=[]
    for entry in root.findall('type'):
        name=entry.get('name')
        if not name: continue
        row={'classname':name}
        for field in ECONOMY_FIELDS:
            raw=entry.findtext(field)
            if raw is None or not re.fullmatch(r'\s*\d+\s*',raw):
                raise ValueError(f'{name} has a missing or non-numeric {field} value')
            row[field]=int(raw.strip())
        row['category']=next((x.get('name','') for x in entry.findall('category')),'')
        items.append(row)
    return {'map':mission or current_map(instance),'items':items,'revision':_file_revision(path)}

def _write_economy(edits,path=None,dry_run=False,instance=None):
    if not isinstance(edits,list) or len(edits)>5000: raise ValueError('items must be a list')
    ctx=_context(instance)
    path=Path(path) if path is not None else _economy_file(ctx); text=path.read_text(errors='strict'); root=ET.fromstring(text)
    current={}
    for entry in root.findall('type'):
        name=entry.get('name')
        if name:
            current[name]={field:int((entry.findtext(field) or '').strip()) for field in ECONOMY_FIELDS}
    clean={}
    for row in edits:
        if not isinstance(row,dict): raise ValueError('Each economy edit must be an object')
        name=row.get('classname')
        if not isinstance(name,str) or name not in current: raise ValueError('Unknown classname: '+str(name))
        if name in clean: raise ValueError('Duplicate economy edit: '+name)
        if set(row)-({'classname'}|set(ECONOMY_FIELDS)): raise ValueError('Unsupported economy field')
        values={}
        for field,value in row.items():
            if field=='classname': continue
            if isinstance(value,bool) or not isinstance(value,int) or not 0<=value<=1000000:
                raise ValueError(f'{name}.{field} must be a whole number between 0 and 1000000')
            values[field]=value
        resulting={**current[name],**values}
        if resulting['min']>resulting['nominal']:
            raise ValueError(f'{name}: minimum cannot exceed nominal')
        if values and resulting!=current[name]: clean[name]=values
    if not clean: return False
    token=re.compile(r'<!--.*?-->|<type\b[^>]*>.*?</type\s*>',re.S)
    attr=re.compile(r'\bname\s*=\s*(["\'])(.*?)\1',re.S)
    replacements={}
    for match in token.finditer(text):
        block=match.group(0)
        if block.startswith('<!--'): continue
        name_match=attr.search(block.split('>',1)[0])
        if not name_match or name_match.group(2) not in clean: continue
        name=name_match.group(2); updated=block
        for field,value in clean[name].items():
            tag=re.compile(r'(<'+field+r'\b[^>]*>)(.*?)(</'+field+r'\s*>)',re.S)
            def replace_value(found):
                content=found.group(2)
                number=re.fullmatch(r'(\s*)\d+(\s*)',content)
                if not number: raise ValueError(f'{name}.{field} is not a simple numeric element')
                return found.group(1)+number.group(1)+str(value)+number.group(2)+found.group(3)
            updated,count=tag.subn(replace_value,updated,count=1)
            if count!=1: raise ValueError(f'{name} is missing a {field} element')
        replacements[(match.start(),match.end())]=updated
    if len(replacements)!=len(clean): raise ValueError('Could not safely locate every requested type entry')
    pieces=[]; offset=0
    for (start,end),replacement in sorted(replacements.items()):
        pieces.extend((text[offset:start],replacement)); offset=end
    pieces.append(text[offset:]); new=''.join(pieces)
    ET.fromstring(new)
    if dry_run: return True
    _atomic_server_file(path,new,ctx)
    return True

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
def apply_server(data,dry_run=False,instance=None):
    ctx=_context(instance); config=ctx.config
    if 'restart' in data and not isinstance(data['restart'],bool): raise ValueError('restart must be true or false')
    m=data.get('map'); available={x['name'] for x in missions(ctx)}
    if m not in available: raise ValueError('Unknown mission')
    if not next(x for x in missions(ctx) if x['name']==m)['installed']: raise ValueError('Terrain not installed for '+m)
    avail=set(mods(ctx)); selections=data.get('mods',{})
    if set(selections)-avail: raise ValueError('A selected mod is no longer available')
    client=[x for x in avail if selections.get(x)=='client']; server=[x for x in avail if selections.get(x)=='server']
    terrain=terrain_mod_folder(m.split('.',1)[1],ctx)
    if terrain and terrain not in client: client=[terrain]+client  # required infra, not an optional admin choice
    cfg=config.server_cfg; txt=cfg.read_text()
    if not re.search(r'(template\s*=\s*")[^"]+("\s*;)',txt): raise ValueError('Could not find template line')
    new=re.sub(r'(template\s*=\s*")[^"]+("\s*;)',lambda x:x.group(1)+m+x.group(2),txt,count=1)
    unit=config.unit_file; utxt=unit.read_text()
    line=re.search(r'^ExecStart=.*$',utxt,re.M)
    if not line: raise ValueError('Missing ExecStart')
    exec_line=line.group(0)
    exec_line=_strip_existing_flag(exec_line,'-mod')
    exec_line=_strip_existing_flag(exec_line,'-serverMod')
    exec_line += _mod_flag('-mod', client)
    exec_line += _mod_flag('-serverMod', server)
    newunit=utxt[:line.start()]+exec_line+utxt[line.end():]
    changed_cfg=new!=txt; changed_unit=newunit!=utxt; changed=changed_cfg or changed_unit
    if dry_run: return {'changed':changed,'restarted':False}
    _require_revisions(data.get('revisions'),_revision_map(ctx,m),['serverDZ.cfg','unit_file'])
    if changed_cfg:
        _write_config_text(cfg,new,ctx)
    if changed_unit:
        _write_config_text(unit,newunit,ctx)
        ctx.service.daemon_reload()
    restart=bool(data.get('restart',True))
    if changed and restart: _restart_dayz(ctx)
    return {'changed':changed,'restarted':bool(changed and restart)}

def _restart_dayz(instance=None):
    ctx=_context(instance)
    ctx.service.run(ctx.config,'restart')

def _apply_configuration(data,instance=None):
    ctx=_context(instance)
    if not isinstance(data,dict): raise ValueError('configuration must be an object')
    restart=data.get('restart',False)
    if not isinstance(restart,bool): raise ValueError('restart must be true or false')
    server_data={'map':data.get('map'),'mods':data.get('mods',{}),'restart':False,
                 'revisions':data.get('revisions')}
    settings=data.get('settings',{})
    items=data.get('items',[])
    messages_by_mission=data.get('messages_by_mission',{})
    gameplay_by_mission=data.get('gameplay_by_mission',{})
    if not isinstance(settings,dict): raise ValueError('settings must be an object')
    if not isinstance(messages_by_mission,dict) or len(messages_by_mission)>16:
        raise ValueError('messages_by_mission must be an object with at most 16 missions')
    if not isinstance(gameplay_by_mission,dict) or len(gameplay_by_mission)>16:
        raise ValueError('gameplay_by_mission must be an object with at most 16 missions')

    # Validate every section before writing any of them. Economy edits target
    # the map selected in this same form, so map switches and loot edits apply
    # together to the intended mission.
    apply_server(server_data,dry_run=True,instance=ctx)
    economy_path=ctx.config.mission_root/data['map']/'db'/'types.xml'
    actual_revisions=_revision_map(ctx,data['map'])
    required_revisions=['serverDZ.cfg','unit_file']
    if items: required_revisions.append('types.xml:'+data['map'])
    for mission in messages_by_mission:
        actual_revisions['messages.xml:'+mission]=_file_revision(_messages_path(mission,ctx))
        required_revisions.append('messages.xml:'+mission)
    for mission in gameplay_by_mission:
        actual_revisions['cfggameplay.json:'+mission]=_file_revision(_gameplay_path(mission,ctx))
        required_revisions.append('cfggameplay.json:'+mission)
    _require_revisions(data.get('revisions'),actual_revisions,required_revisions)
    if items:
        _write_economy(items,path=economy_path,dry_run=True,instance=ctx)
    _write_server_settings(settings,dry_run=True,instance=ctx)
    for mission,xml in messages_by_mission.items(): _write_messages(mission,xml,dry_run=True,instance=ctx)
    for mission,gameplay in gameplay_by_mission.items(): _write_gameplay(mission,gameplay,dry_run=True,instance=ctx)

    economy_changed=_write_economy(items,path=economy_path,instance=ctx) if items else False
    settings_changed=_write_server_settings(settings,instance=ctx) if settings else False
    messages_changed=[]
    for mission,xml in messages_by_mission.items():
        if _write_messages(mission,xml,instance=ctx): messages_changed.append(mission)
    gameplay_changed=[]
    for mission,gameplay in gameplay_by_mission.items():
        if _write_gameplay(mission,gameplay,instance=ctx): gameplay_changed.append(mission)
    # The shared revision check ran before any writes. Settings and economy may
    # have legitimately changed their target files inside this operation, so
    # refresh only the internal apply_server check to include those writes.
    server_data['revisions']=_revision_map(ctx,data['map'])
    server_result=apply_server(server_data,instance=ctx)
    changed=bool(economy_changed or settings_changed or messages_changed or gameplay_changed or server_result['changed'])
    if changed and restart: _restart_dayz(ctx)
    return {'changed':changed,'restarted':bool(changed and restart),
            'server_changed':server_result['changed'],'economy_changed':economy_changed,
            'settings_changed':settings_changed,'messages_changed':messages_changed,
            'gameplay_changed':gameplay_changed,'validated':True}

def _running_mods(pid):
    if not isinstance(pid,str) or not pid.isdigit() or int(pid)<1:
        return None
    try:
        args=Path('/proc/'+pid+'/cmdline').read_bytes().split(b'\0')
        args=[arg.decode('utf-8','replace') for arg in args if arg]
    except OSError:
        return None
    result={'client':[],'server':[]}
    for index,arg in enumerate(args):
        for flag,key in (('-mod','client'),('-serverMod','server')):
            value=''
            if arg.startswith(flag+'='): value=arg[len(flag)+1:]
            elif arg==flag and index+1<len(args): value=args[index+1]
            if value:
                result[key]=[part for part in value.split(';') if part]
    return result

def _fleet_row(ctx):
    config=ctx.config; warnings=[]
    try:
        status=server_status(ctx)
        players=live_players(ctx)
        logged=latest_logged_metrics(ctx)
        memory_mb=None; cpu_percent=None
        pid=status.get('pid','0')
        if pid.isdigit() and int(pid)>0:
            try:
                for line in Path('/proc/'+pid+'/status').read_text().splitlines():
                    if line.startswith('VmRSS:'):
                        memory_mb=round(int(line.split()[1])/1024,1); break
                cpu=subprocess.run(['ps','-p',pid,'-o','pcpu='],capture_output=True,text=True,check=True,timeout=2).stdout.strip()
                if cpu:
                    cpu_percent=round(min(100.0,max(0.0,float(cpu)/max(1,os.cpu_count() or 1))),1)
            except (OSError,ValueError,subprocess.SubprocessError):
                warnings.append('Process resource metrics unavailable')
        if not players['available']: warnings.append('Live player and ping metrics unavailable')
        if config.query_port is None: warnings.append('Query port is unknown; LAN discovery is unverified')
        if status['state']=='unknown': warnings.append('Service state unavailable')
        running=_running_mods(pid) if status.get('online') else None
        return {
            'id':config.id,'label':config.label,'available':True,
            'state':status['state'],'substate':status['substate'],'online':status['online'],
            'pid':status['pid'],'map':status['map'],'map_source':'serverDZ.cfg (configured)',
            'mission_ready':None,'mission_ready_reason':'Not verified by the control panel',
            'configured_mods':{'client':status['mods_client'],'server':status['mods_server']},
            'running_mods':running,
            'restart_pending':status['restart_pending'],
            'players':{'count':players['count'],'avg_ping_ms':players['avg_ping_ms'],
                       'max_ping_ms':players['max_ping_ms'],'available':players['available']},
            'resources':{'cpu_percent_host_capacity':cpu_percent,
                         'rss_mb':memory_mb,'dayz_logged_memory_mb':logged['memory_mb'],
                         'fps':logged['fps'],'scope':'process'},
            'endpoints':{'game_udp_port':config.game_port,'query_udp_port':config.query_port,
                         'rcon_port':'loopback-only'},
            'warnings':warnings,'lan_acceptance':_lan_latest(ctx),
        }
    except Exception:
        return {'id':config.id,'label':config.label,'available':False,'state':'unknown',
                'online':False,'players':{'count':None,'avg_ping_ms':None,'max_ping_ms':None,'available':False},
                'resources':{'cpu_percent_host_capacity':None,'rss_mb':None,'dayz_logged_memory_mb':None,
                             'fps':None,'scope':'process'},
                'endpoints':{'game_udp_port':config.game_port,'query_udp_port':config.query_port,
                             'rcon_port':'loopback-only'},
                'warnings':['Status collection failed']}

def fleet_overview():
    runtimes=list(RUNTIMES.values())
    if not runtimes:
        return {'default_instance_id':REGISTRY.default_instance_id,'instances':[]}
    with ThreadPoolExecutor(max_workers=min(8,len(runtimes))) as pool:
        rows=list(pool.map(_fleet_row,runtimes))
    return {'default_instance_id':REGISTRY.default_instance_id,'instances':rows}

# ---------------------------------------------------------------- V3 M3 ----
LAN_RESULTS = ('listed','joined','not_listed','join_failed')
LAN_FILE = 'dayz-control-lan-acceptance.json'
PROVISIONING = None
_PROV_LOCK = threading.Lock()
PROC_ALIVE = lambda pid: Path('/proc/'+str(pid)).exists()

class ProvisioningService:
    """Lazily built provisioning stack; enabled only with an operator config in local_token mode."""
    def __init__(self, config=None, reason='', engine=None, tokens=None):
        self.config=config; self.reason=reason; self.engine=engine
        self.tokens=tokens; self.scanner=getattr(engine,'scanner',None)
    @property
    def enabled(self): return self.engine is not None and self.config is not None and self.config.writes_enabled

def _build_provisioning():
    try: config=P.load_config(ROOT)
    except P.ProvisioningError as exc: return ProvisioningService(reason='Provisioning config is invalid: '+str(exc))
    if config is None: return ProvisioningService(reason='Provisioning is not configured on this host')
    if not config.writes_enabled: return ProvisioningService(config=config,reason='Provisioning is disabled (authorization_mode is not local_token)')
    state=J.default_state_root(ROOT)
    scanner=P.CatalogScanner(config); tokens=P.DEFAULT_TOKENS
    engine=J.ProvisioningEngine(config,scanner,J.JobStore(state),J.ApprovalStore(state),tokens,
                                J.DirUnitInstaller(),ROOT,MANAGER.path,manager=MANAGER)
    return ProvisioningService(config,'',engine,tokens)

def _provisioning():
    global PROVISIONING
    with _PROV_LOCK:
        if PROVISIONING is None: PROVISIONING=_build_provisioning()
        return PROVISIONING

def start_worker():
    """Start the single provisioning worker (idempotent). Never called implicitly under test."""
    svc=_provisioning()
    if svc.enabled: svc.engine.start()
    return svc.enabled

def startup_provisioning():
    svc=_provisioning()
    if not svc.enabled: return []
    touched=svc.engine.reconcile_all(); start_worker(); return touched

def _show_props(ctx):
    try:
        out=ctx.service.run(ctx.config,'show').stdout
        return dict(l.split('=',1) for l in str(out).strip().splitlines() if '=' in l)
    except Exception: return {}

def _selected_ports(config):
    return {'game_udp_block':list(config.reserved_game_udp) if config.reserved_game_udp else None,
            'query_udp_port':config.query_port,'rcon_udp_port':config.rcon_port}

def _port_set(config):
    ports=set()
    if config.reserved_game_udp: ports.update(range(config.reserved_game_udp[0],config.reserved_game_udp[1]+1))
    elif config.game_port: ports.add(config.game_port)
    for p in (config.query_port,config.rcon_port):
        if p is not None: ports.add(p)
    return ports

def _observed_for(ctx,main_pid):
    rows=LISTENER_PROBE(); wanted=_port_set(ctx.config); out=[]
    for proto,port,pid in rows:
        if proto!='udp' or port not in wanted: continue
        owned=pid is not None and PROC_OWNER(pid,ctx.config.unit_name,main_pid)
        out.append({'proto':proto,'port':port,'owned_by_instance':bool(owned),'owner_known':pid is not None})
    return sorted(out,key=lambda r:r['port'])

def start_with_preflight(ctx):
    props=_show_props(ctx); pid=props.get('MainPID','0'); main_pid=int(pid) if pid.isdigit() and int(pid)>0 else None
    try: before=_observed_for(ctx,main_pid)
    except listeners.ListenerError:
        raise RequestFailure('Could not inspect host listeners; start refused',503,'listener_probe_failed')
    foreign=[r['port'] for r in before if not r['owned_by_instance']]
    if foreign:
        raise RequestFailure('Port(s) '+', '.join(map(str,sorted(set(foreign))))+' are held by a process that is not this instance; nothing was started or stopped',409,'port_conflict')
    ctx.service.run(ctx.config,'start')
    try: after=_observed_for(ctx,main_pid); note=None
    except listeners.ListenerError: after=None; note='Post-start listener inspection failed'
    return {'ok':True,'requested_action':'start','command_completed':True,'mission_ready':None,
            'preflight':{'conflicts':[],'observed_before':before},
            'selected_ports':_selected_ports(ctx.config),'observed_sockets':after,
            'message':'systemd accepted the start; sockets may bind later. Check /readiness for mission and query state.'+(' '+note if note else '')}

def _cfg_hostname(config):
    try: text=config.server_cfg.read_text(errors='replace')
    except OSError: return None
    m=re.search(r'^\s*hostname\s*=\s*"([^"\r\n]*)"',text,re.M)
    return m.group(1) if m else None

def readiness(ctx):
    config=ctx.config; props=_show_props(ctx)
    state=props.get('ActiveState'); pid=props.get('MainPID')
    active={'ok':(state=='active' and props.get('SubState')=='running') if state else None,
            'reason':('systemd '+state+'/'+props.get('SubState','?')) if state else 'Service state unavailable (unverified)'}
    pid_ok=None
    if pid is not None and pid.isdigit():
        pid_ok=int(pid)>0 and bool(PROC_ALIVE(pid))
    running={'ok':pid_ok,'reason':'main process present' if pid_ok else ('no main process' if pid_ok is False else 'unverified')}
    ev=serverlogs.readiness_evidence(config.profiles_dir)
    mission={'ok':ev['mission_ready'],'reason':('marker: '+ev['marker']) if ev.get('marker') else ev.get('reason'),
             'log':ev.get('log'),'failures':ev.get('failures',[]),
             'note':'RPT marker wording is DayZ-version dependent; not observed is not proof of failure'}
    if config.query_port is None:
        query={'ok':None,'reason':'Query port is unknown; unverified'}
    else:
        res=A2S_QUERY('127.0.0.1',config.query_port,expected_name=_cfg_hostname(config))
        info=res.get('info') or {}
        query={'ok':True if res['verified'] else None,'reason':res['reason'],
               'info':{k:info.get(k) for k in ('name','map','players','max_players','version')} if info else None,
               'note':'A local reply is not proof of LAN browser listing'}
    return {'service_active':active,'process_running':running,'mission_ready':mission,
            'query_reachable_local':query,'selected_ports':_selected_ports(config),
            'lan_acceptance':lan_acceptance_summary(ctx)}

def _lan_read(config):
    try:
        data=json.loads((config.profiles_dir/LAN_FILE).read_text())
        return data if isinstance(data,list) else []
    except (OSError,ValueError): return []

def lan_acceptance_summary(ctx):
    rows=_lan_read(ctx.config)
    return {'source':'operator_reported','latest':rows[-1] if rows else None,'count':len(rows)}

def record_lan_acceptance(ctx,data):
    version=data.get('client_version'); result=data.get('result'); notes=data.get('notes','')
    if not isinstance(version,str) or not version.strip() or len(version)>64 or re.search(r'[\x00-\x1f]',version):
        raise ValueError('client_version must be 1 to 64 printable characters')
    if result not in LAN_RESULTS: raise ValueError('result must be one of '+', '.join(LAN_RESULTS))
    if not isinstance(notes,str) or len(notes)>500: raise ValueError('notes must be text of at most 500 characters')
    notes=re.sub(r'[\x00-\x08\x0b-\x1f]','',notes)
    entry={'at':datetime.now().astimezone().isoformat(timespec='seconds'),'instance_id':ctx.config.id,
           'client_version':version.strip(),'result':result,'notes':notes,'source':'operator_reported'}
    with ctx.history_lock:
        rows=(_lan_read(ctx.config)+[entry])[-50:]
        ctx.config.profiles_dir.mkdir(parents=True,exist_ok=True)
        J.atomic_write(ctx.config.profiles_dir/LAN_FILE,(json.dumps(rows,indent=1)+'\n').encode(),0o600)
    return entry

def _lan_latest(ctx):
    try: return lan_acceptance_summary(ctx)
    except Exception: return {'source':'operator_reported','latest':None,'count':0}

class RequestFailure(Exception):
    def __init__(self,message,status,code=None):
        super().__init__(message); self.status=status; self.code=code

class Handler(BaseHTTPRequestHandler):
    max_body_bytes=2*1024*1024

    def respond(self,obj,status=200,instance_id=None):
        if instance_id and isinstance(obj,dict): obj={**obj,'instance_id':instance_id}
        raw=json.dumps(obj,separators=(',',':')).encode()
        self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(raw)))
        self.end_headers(); self.wfile.write(raw)

    def _error(self,error):
        if isinstance(error,J.ProvisioningDisabled):
            self.respond({'error':str(error),'code':'provisioning_disabled'},503)
        elif isinstance(error,J.RegistryConflict):
            self.respond({'error':str(error),'code':'registry_conflict'},409)
        elif isinstance(error,J.JobNotFound):
            self.respond({'error':'Unknown job','code':'job_not_found'},404)
        elif isinstance(error,(J.ApprovalError,P.PlanTokenError)):
            self.respond({'error':str(error),'code':'authorization_failed'},403)
        elif isinstance(error,P.ProvisioningError):
            self.respond({'error':J.sanitize_error(error),'code':'provisioning_error'},400)
        elif isinstance(error,RequestFailure):
            self.respond({'error':str(error),'code':error.code},error.status)
        elif isinstance(error,RevisionConflict):
            self.respond({'error':str(error),'code':'revision_conflict'},409)
        elif isinstance(error,KeyError):
            self.respond({'error':'Unknown server instance','code':'instance_not_found'},404)
        elif isinstance(error,ValueError):
            self.respond({'error':str(error),'code':'invalid_request'},400)
        elif isinstance(error,ServiceFailure):
            self.respond({'error':str(error),'code':'service_unavailable'},503)
        else:
            self.respond({'error':'Request failed','code':'internal_error'},500)

    def _target(self,method):
        path=urlparse(self.path).path
        if path=='/api/instances' and method=='GET': return None,'fleet',True
        if path=='/api/provisioning' or path.startswith('/api/provisioning/'):
            # Global routes are claimed by do_GET/do_POST before this alias logic; reaching
            # here means nothing matched: never fall back to the legacy alias.
            raise RequestFailure('Unknown provisioning route',404,'not_found')
        if path.startswith('/api/instances/'):
            pieces=path.strip('/').split('/')
            if len(pieces)!=4 or pieces[0:2]!=['api','instances']:
                raise RequestFailure('Invalid instance route',404,'not_found')
            instance_id,suffix=pieces[2],pieces[3]
            ctx=RUNTIMES.get(instance_id)
            if ctx is None: raise RequestFailure('Unknown server instance',404,'instance_not_found')
            return ctx,suffix,True
        if path.startswith('/api/'):
            if len(RUNTIMES)!=1:
                raise RequestFailure('Select an instance in the request path',409,'instance_required')
            return DEFAULT_RUNTIME,path[len('/api/'):],False
        return None,None,False

    def _json_body(self,limit=None):
        limit=limit or self.max_body_bytes
        try: length=int(self.headers.get('Content-Length','0'))
        except ValueError: raise RequestFailure('Invalid Content-Length',400,'invalid_request')
        if length<1:
            raise RequestFailure('A JSON request body is required',400,'invalid_json')
        if length>limit:
            raise RequestFailure('Request body exceeds '+str(limit//1024)+' KiB',413,'body_too_large')
        try: data=json.loads(self.rfile.read(length))
        except (json.JSONDecodeError,UnicodeError): raise RequestFailure('Request body must be valid JSON',400,'invalid_json')
        if not isinstance(data,dict): raise RequestFailure('Request body must be a JSON object',400,'invalid_json')
        return data

    def _verify_same_origin(self):
        if self.headers.get('X-DayZ-Control')!='1':
            raise RequestFailure('Required application request header is missing',403,'request_forbidden')
        origin=self.headers.get('Origin'); host=self.headers.get('Host','')
        if not origin or urlparse(origin).netloc.casefold()!=host.casefold():
            raise RequestFailure('Cross-origin mutation rejected',403,'request_forbidden')

    max_provisioning_body=64*1024

    def _require_app_header(self):
        if self.headers.get('X-DayZ-Control')!='1':
            raise RequestFailure('Required application request header is missing',403,'request_forbidden')
        origin=self.headers.get('Origin')
        if origin and urlparse(origin).netloc.casefold()!=self.headers.get('Host','').casefold():
            raise RequestFailure('Cross-origin request rejected',403,'request_forbidden')

    def _provisioning_get(self,path):
        svc=_provisioning(); pieces=path.strip('/').split('/')
        if pieces==['api','provisioning','catalog']:
            if not svc.enabled:
                return {'enabled':False,'reason':svc.reason,'catalog':None,'catalog_fingerprint':None}
            catalog=svc.scanner.scan()
            return {'enabled':True,'reason':None,'catalog':catalog.public,'catalog_fingerprint':catalog.fingerprint}
        if pieces==['api','provisioning','jobs']:
            if not svc.enabled: raise J.ProvisioningDisabled(svc.reason)
            return {'jobs':[J.public_view(j) for j in svc.engine.store.all()]}
        if len(pieces)==4 and pieces[:3]==['api','provisioning','jobs']:
            if not svc.enabled: raise J.ProvisioningDisabled(svc.reason)
            return svc.engine.get(pieces[3])
        raise RequestFailure('Unknown provisioning route',404,'not_found')

    def _provisioning_post(self,path):
        self._verify_same_origin()
        svc=_provisioning(); pieces=path.strip('/').split('/'); status=200
        known=pieces in (['api','provisioning','preview'],['api','provisioning','jobs']) or (
            len(pieces)==5 and pieces[:3]==['api','provisioning','jobs'] and pieces[4]=='cancel')
        if not known: raise RequestFailure('Unknown provisioning route',404,'not_found')
        data=self._json_body(self.max_provisioning_body)
        if not svc.enabled: raise J.ProvisioningDisabled(svc.reason)
        engine=svc.engine
        if pieces[2]=='preview':
            catalog=svc.scanner.scan()
            req=data.get('request',data)
            result=P.preview(svc.config,MANAGER.snapshot.registry,catalog,req,pending=engine.pending_ports(),store=svc.tokens)
        elif pieces[-1]=='cancel':
            result=engine.cancel(pieces[3])
        else:
            key=data.get('idempotency_key')
            if not isinstance(data.get('request'),dict): raise ValueError('request object is required')
            secret_inputs=data.get('secrets')
            if secret_inputs is not None and not isinstance(secret_inputs,dict): raise ValueError('secrets must be an object')
            existing=engine.store.find_key(key) if isinstance(key,str) else None
            if existing is not None: job=existing
            else:
                fingerprint,digest=svc.tokens.lookup(data.get('plan_token'))
                job=engine.submit(data['request'],idempotency_key=key,plan_token=data['plan_token'],plan_digest=digest,
                                  catalog_fingerprint=fingerprint,approval_token=data.get('approval_token'),secret_inputs=secret_inputs)
                if AUTOSTART_WORKER: start_worker()
            result=J.public_view(job); status=202
        return result,status

    @staticmethod
    def _confirm(data,ctx):
        if data.get('confirm_instance_id')!=ctx.config.id:
            raise RequestFailure('Confirmation must identify the target instance',400,'confirmation_required')

    def do_GET(self):
        path=urlparse(self.path).path
        try:
            if path=='/':
                data=(ROOT/'static/index.html').read_bytes()
                self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
                self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(data)))
                self.end_headers(); self.wfile.write(data); return
            if path=='/api/provisioning' or path.startswith('/api/provisioning/'):
                return self.respond(self._provisioning_get(path))
            ctx,suffix,scoped=self._target('GET')
            if suffix=='fleet': return self.respond(fleet_overview())
            if ctx is None:
                static_root=(ROOT/'static').resolve(); candidate=(static_root/path.lstrip('/')).resolve()
                if candidate.is_file() and static_root in candidate.parents:
                    ctype=mimetypes.guess_type(str(candidate))[0] or 'application/octet-stream'; data=candidate.read_bytes()
                    self.send_response(200); self.send_header('Content-Type',ctype); self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
                return self.respond({'error':'not found','code':'not_found'},404)
            query=parse_qs(urlparse(self.path).query)
            if suffix=='loadouts': result={'config':load_config(ctx),'revision':_file_revision(ctx.config.loadout_file)}
            elif suffix=='meta': result={'items':sorted(item_classnames(ctx)),'categories':item_categories(ctx),'maps':missions(ctx),'mods':mods(ctx),'map':current_map(ctx),'revisions':_revision_map(ctx)}
            elif suffix=='status': result=server_status(ctx)
            elif suffix=='home': result={**home_data(ctx),'lan_acceptance':_lan_latest(ctx)}
            elif suffix=='readiness': result=readiness(ctx)
            elif suffix=='logs': result=self._logs(ctx,query)
            elif suffix=='players': result={'players':known_players(ctx)}
            elif suffix=='settings': result=_settings_payload(ctx)
            elif suffix=='messages':
                mission=query.get('map',[current_map(ctx)])[0]; result=_read_messages(mission,ctx)
            elif suffix=='gameplay':
                mission=query.get('map',[current_map(ctx)])[0]; result=_read_gameplay(mission,ctx)
            elif suffix=='economy': result=_read_economy(ctx,query.get('map',[current_map(ctx)])[0])
            else: return self.respond({'error':'not found','code':'not_found'},404)
            self.respond(result,instance_id=ctx.config.id if scoped else None)
        except Exception as error: self._error(error)

    def _logs(self,ctx,query):
        if set(query)-{'file','tail','raw','filter'}: raise ValueError('Unsupported log parameter')
        kind=query.get('file',['rpt'])[0]
        if kind not in serverlogs.KINDS: raise ValueError('file must be one of '+', '.join(serverlogs.KINDS))
        try: tail=int(query.get('tail',[serverlogs.DEFAULT_TAIL])[0])
        except ValueError: raise ValueError('tail must be an integer')
        if not 1<=tail<=serverlogs.MAX_TAIL: raise ValueError('tail must be 1 to '+str(serverlogs.MAX_TAIL))
        flt=query.get('filter',[None])[0]
        if flt not in (None,'login'): raise ValueError('filter must be login')
        raw=query.get('raw',['0'])[0]
        if raw not in ('0','1'): raise ValueError('raw must be 0 or 1')
        if raw=='1': self._require_app_header()
        return serverlogs.read_log(ctx.config.profiles_dir,kind,tail,raw=raw=='1',login_only=flt=='login')

    def do_POST(self):
        scoped=False; ctx=None
        try:
            path=urlparse(self.path).path
            if path=='/api/provisioning' or path.startswith('/api/provisioning/'):
                result,status=self._provisioning_post(path)
                return self.respond(result,status)
            self._verify_same_origin()
            ctx,suffix,scoped=self._target('POST')
            if ctx is None: raise RequestFailure('Unknown API route',404,'not_found')
            data=self._json_body()
            with ctx.mutation_lock:
                if suffix=='lifecycle':
                    self._confirm(data,ctx); action=data.get('action')
                    if action not in {'start','stop','restart'}:
                        raise ValueError('action must be start, stop, or restart')
                    players=live_players(ctx)
                    ctx.service.run(ctx.config,action)
                    result={'ok':True,'requested_action':action,'command_completed':True,
                            'mission_ready':None,'players':{'count':players['count'],'available':players['available']},
                            'message':'systemd accepted the action; mission readiness is not yet verified'}
                elif suffix=='start':
                    self._confirm(data,ctx); result=start_with_preflight(ctx)
                elif suffix=='lan-acceptance':
                    result={'ok':True,'recorded':record_lan_acceptance(ctx,data)}
                elif suffix=='loadouts':
                    self._confirm(data,ctx)
                    _require_revisions(data.get('revisions'),_revision_map(ctx),['loadout_file'])
                    cfg={'default':{'items':safe_items(data.get('default',{}).get('items',[]),instance=ctx)},'players':{}}
                    players_cfg=data.get('players',{})
                    if not isinstance(players_cfg,dict): raise ValueError('players must be an object')
                    for sid,v in players_cfg.items():
                        if not isinstance(sid,str) or not re.fullmatch(r'\d{17}',sid): raise ValueError('Player keys must be 17-digit Steam64 IDs')
                        if not isinstance(v,dict): raise ValueError('Player loadout must be an object')
                        cfg['players'][sid]={'items':safe_items(v.get('items',[]),instance=ctx)}
                    loadout_text=json.dumps(cfg,indent=2)+'\n'; loadout=ctx.config.loadout_file
                    if not loadout.exists():
                        loadout.parent.mkdir(parents=True,exist_ok=True)
                        loadout.write_text(json.dumps({'default':{'items':[]},'players':{}},indent=2)+'\n')
                        _ensure_original_snapshot(loadout)
                    if loadout.read_text()!=loadout_text: _write_config_text(loadout,loadout_text,ctx)
                    apply_loadout(cfg,ctx); result={'ok':True,'changed':True,'restarted':True}
                elif suffix=='server':
                    if data.get('restart',True): self._confirm(data,ctx)
                    result={'ok':True,**apply_server(data,instance=ctx)}
                elif suffix=='configuration':
                    if data.get('restart',False): self._confirm(data,ctx)
                    result={'ok':True,**_apply_configuration(data,ctx)}
                elif suffix=='settings':
                    restart=data.get('restart',False)
                    if not isinstance(restart,bool): raise ValueError('restart must be true or false')
                    if restart: self._confirm(data,ctx)
                    _require_revisions(data.get('revisions'),_revision_map(ctx),['serverDZ.cfg'])
                    changed=_write_server_settings(data.get('settings',{}),instance=ctx)
                    if changed and restart: _restart_dayz(ctx)
                    result={'ok':True,'changed':changed,'restarted':bool(changed and restart)}
                elif suffix=='restore-defaults':
                    restart=data.get('restart',False)
                    if not isinstance(restart,bool): raise ValueError('restart must be true or false')
                    if restart: self._confirm(data,ctx)
                    result={'ok':True,**_restore_defaults(restart,ctx,data.get('revisions'))}
                elif suffix=='economy':
                    restart=data.get('restart',False)
                    if not isinstance(restart,bool): raise ValueError('restart must be true or false')
                    if restart: self._confirm(data,ctx)
                    mission=current_map(ctx)
                    _require_revisions(data.get('revisions'),_revision_map(ctx,mission),['types.xml:'+mission])
                    changed=_write_economy(data.get('items',[]),instance=ctx)
                    if changed and restart: _restart_dayz(ctx)
                    result={'ok':True,'changed':changed,'restarted':bool(changed and restart)}
                else: raise RequestFailure('Unknown API route',404,'not_found')
            self.respond(result,instance_id=ctx.config.id if scoped else None)
        except Exception as error: self._error(error)

    def log_message(self,*args): pass
if __name__=='__main__':
    if sys.argv[1:] == ['--validate-instances']:
        from instances import validate_cli
        raise SystemExit(validate_cli(ROOT))
    AUTOSTART_WORKER=True
    try: startup_provisioning()
    except Exception as exc: print('Provisioning startup skipped:',type(exc).__name__,flush=True)
    os.chdir(ROOT); print('DayZ control listening on 0.0.0.0:9797',flush=True)
    def sample_home_periodically():
        while True:
            try: home_data()
            except Exception: pass
            time.sleep(30)
    threading.Thread(target=sample_home_periodically,daemon=True,name='home-telemetry').start()
    ThreadingHTTPServer(('0.0.0.0',9797),Handler).serve_forever()

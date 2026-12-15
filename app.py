#!/usr/bin/env python3
"""Small LAN-only DayZ control panel; Python standard library only."""
import json, os, re, shutil, subprocess, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
SERVER = Path('~/gameservers/dayz-server')
MISSION_ROOT = SERVER / 'mpmissions'
ACTIVE_MISSION = MISSION_ROOT / 'dayzOffline.chernarusplus'
LOADOUT = ROOT / 'config/loadout.json'
START, END = '// >>> DAYZ-CONTROL GENERATED LOADOUT START', '// >>> DAYZ-CONTROL GENERATED LOADOUT END'
lock = threading.Lock()

def load_config():
    return json.loads(LOADOUT.read_text())
def safe_items(items):
    if not isinstance(items, list) or len(items) > 100: raise ValueError('items must be a list of at most 100 entries')
    allowed = set()
    for xml in (ACTIVE_MISSION/'db/types.xml', ACTIVE_MISSION/'db/economy.xml'):
        allowed.update(re.findall(r'<type\s+name="([A-Za-z0-9_]+)"', xml.read_text(errors='replace')))
    clean=[]
    for row in items:
        name=row.get('classname','') if isinstance(row,dict) else ''
        count=row.get('count',1) if isinstance(row,dict) else 0
        if name not in allowed: raise ValueError('Unknown item classname: '+str(name))
        if not isinstance(count,int) or isinstance(count,bool) or not 1 <= count <= 100: raise ValueError('count must be 1..100')
        clean.append({'classname':name,'count':count})
    return clean
def script_str(s): return '"'+s.replace('\\','\\\\').replace('"','\\"')+'"'
def make_generated(cfg):
    lines=[START, '    void DayZControlEquip(PlayerBase player, string steamId)', '    {', '        if (!player) return;']
    for group, sid in [('default',None)]+[('players',k) for k in sorted(cfg.get('players',{}))]:
        items=safe_items(cfg['default']['items'] if group=='default' else cfg['players'][sid]['items'])
        if sid is None:
            lines.append('        // Default items apply to everyone; player-specific items are added in addition.')
            for it in items: lines.append(f'        for (int dc_{len(lines)} = 0; dc_{len(lines)} < {it["count"]}; dc_{len(lines)}++) player.GetInventory().CreateInInventory({script_str(it["classname"])});')
        else:
            lines.append(f'        if (steamId == {script_str(sid)})')
            lines.append('        {')
            for it in items: lines.append(f'            for (int dc_{len(lines)} = 0; dc_{len(lines)} < {it["count"]}; dc_{len(lines)}++) player.GetInventory().CreateInInventory({script_str(it["classname"])});')
            lines.append('        }')
    lines += ['    }', END]
    return '\n'.join(lines)
def apply_loadout(cfg):
    mission=ACTIVE_MISSION/'init.c'; src=mission.read_text()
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
        src=src.replace(marker,'\n\t\tDayZControlEquip(player, player.GetIdentity().GetId());'+marker,1)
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
def current_map():
    m=re.search(r'template\s*=\s*"([^"]+)"', (SERVER/'serverDZ.cfg').read_text())
    return m.group(1) if m else ''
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
    def flag(s): return ' -mod='+ ';'.join(s) if s else ''
    line=re.search(r'^ExecStart=.*$',utxt,re.M)
    if not line: raise ValueError('Missing ExecStart')
    exec_line=line.group(0)
    exec_line=re.sub(r'\s+-mod=\S+','',exec_line); exec_line=re.sub(r'\s+-serverMod=\S+','',exec_line)
    exec_line += flag(client)
    if server: exec_line += ' -serverMod='+';'.join(server)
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
            data=(ROOT/'static/index.html').read_bytes(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
        elif path=='/api/loadouts': self.respond({'config':load_config()})
        elif path=='/api/meta': self.respond({'items':sorted(set(sum([re.findall(r'<type\s+name="([A-Za-z0-9_]+)"', (ACTIVE_MISSION/'db'/x).read_text(errors='replace')) for x in ['types.xml','economy.xml']],[]))),'maps':missions(),'mods':mods(),'map':current_map()})
        else: self.respond({'error':'not found'},404)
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

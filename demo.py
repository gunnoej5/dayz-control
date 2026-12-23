#!/usr/bin/env python3
"""Run a loopback-only V2 UI demo with disposable synthetic server data.

No DayZ installation, systemd service, RCon socket, or persistent project data
is used. All POST routes target temporary fixture files and fake service/RCon
adapters. Ctrl-C exits and removes the temporary fixture tree.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path


class DemoService:
    """In-memory service state; deliberately never invokes systemctl."""
    def __init__(self, online: bool):
        self.online = online

    def run(self, config, action: str):
        if action == "start" or action == "restart":
            self.online = True
            write_demo_logs(Path(config.profiles_dir))
        elif action == "stop":
            self.online = False

        class Result:
            pass

        result = Result()
        result.stdout = (
            f"ActiveState=active\nSubState=running\nMainPID={os.getpid()}\n"
            if self.online else
            "ActiveState=inactive\nSubState=dead\nMainPID=0\n"
        )
        return result

    def daemon_reload(self):
        return None


def _copy_original(path: Path) -> None:
    shutil.copy2(path, path.with_name(path.name + ".orig"))


def _build_instance(root: Path, instance_id: str, label: str, terrain: str,
                    game_port: int, query_port: int) -> dict:
    server = root / instance_id / "server"
    mission_name = "dayzOffline." + terrain
    mission = server / "mpmissions" / mission_name
    database = mission / "db"
    profiles = server / "profiles"
    control = root / instance_id / "control"
    unit = root / "units" / f"dayz-server@{instance_id}.service"
    mod = "@Demo " + label
    (database).mkdir(parents=True)
    (server / "addons").mkdir(parents=True)
    (server / mod).mkdir()
    profiles.mkdir()
    control.mkdir(parents=True)
    unit.parent.mkdir(parents=True, exist_ok=True)
    (server / "addons" / f"worlds_{terrain}.pbo").touch()

    (database / "types.xml").write_text(
        "<?xml version=\"1.0\"?>\n<types>\n"
        "  <type name=\"Apple\"><nominal>40</nominal><min>20</min>"
        "<lifetime>3600</lifetime><restock>0</restock><category name=\"food\"/></type>\n"
        "  <type name=\"AK74\"><nominal>8</nominal><min>2</min>"
        "<lifetime>7200</lifetime><restock>1800</restock><category name=\"weapons\"/></type>\n"
        "</types>\n", encoding="utf-8")
    (database / "economy.xml").write_text("<economy/>\n", encoding="utf-8")
    (database / "messages.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<messages>\n'
        '  <message><deadline>120</deadline><shutdown>0</shutdown><text>Demo message</text></message>\n'
        "</messages>\n", encoding="utf-8")
    (mission / "cfggameplay.json").write_text(
        '{\n  "version": 1,\n  "GeneralData": { "disableBaseDamage": false }\n}\n',
        encoding="utf-8")
    (mission / "init.c").write_text(
        "class CustomMission\n{\n"
        "    void StartingEquipSetup(PlayerBase player, bool clothesChosen)\n"
        "    {\n        player.RemoveAllItems();\n    }\n};\n"
        "Mission CreateCustomMission(string path)\n{ return new CustomMission(); }\n",
        encoding="utf-8")

    server_cfg = server / "serverDZ.cfg"
    server_cfg.write_text(
        f'hostname = "{label} — Synthetic Demo";\n'
        f'template = "{mission_name}";\n'
        'description = "Disposable local V2 preview; not a real game server.";\n'
        'motd[] = { "Synthetic demo data", "No real server will be changed" };\n'
        'motdInterval = 1;\nmaxPlayers = 60;\n'
        'enableWhitelist = 0;\nverifySignatures = 2;\nforceSameBuild = 1;\n'
        'enableCfgGameplayFile = 1;\nserverTime = "2024/6/1/12/00";\n'
        'serverTimeAcceleration = 4;\nserverNightTimeAcceleration = 12;\n'
        'serverTimePersistent = 1;\nlogAverageFps = 30;\nlogMemory = 60;\nlogPlayers = 60;\n',
        encoding="utf-8")
    unit.write_text(
        "[Unit]\nDescription=Synthetic demo only\n[Service]\n"
        f"WorkingDirectory={server}\n"
        f'ExecStart=/synthetic/dayz -config=serverDZ.cfg -profiles=profiles '
        f'-port={game_port} -steamQueryPort={query_port} -mod="{terrain};{mod}"\n',
        encoding="utf-8")

    loadout = control / "loadout.json"
    loadout.write_text(json.dumps({
        "default": {"items": [{"classname": "Apple", "count": 3}]},
        "players": {},
    }, indent=2) + "\n", encoding="utf-8")
    now = datetime.now().astimezone()
    rpt = profiles / (now.strftime("%Y-%m-%d_%H-%M-%S") + ".RPT")
    rpt.write_text(
        '12:00:00 Player "Demo Survivor" (steamID=11111111111111111) is connected\n'
        '12:05:00 Player "Synthetic Guest" (steamID=22222222222222222) is connected\n'
        "Server: FPS 48.5\nServer: Memory 5120 MB\n", encoding="utf-8")

    write_demo_logs(profiles)
    for path in (server_cfg, unit, database / "types.xml", database / "messages.xml",
                 mission / "cfggameplay.json", mission / "init.c"):
        _copy_original(path)

    return {
        "id": instance_id,
        "label": label + " Demo",
        "server_dir": str(server),
        "unit_name": unit.name,
        "unit_file": str(unit),
        "profiles_dir": str(profiles),
        "loadout_file": str(loadout),
        "game_port": game_port,
        "reserved_game_udp": [game_port, game_port + 4],
        "query_port": query_port,
        "rcon_port": query_port + 10000,
        "rcon_secret_file": str(profiles / "demo-only-secret-path"),
    }


# ---------------------------------------------------------------- V3 M4 ----
DEMO_APPROVAL_TOKEN = "demo-approval-token"
DEMO_LOG_LINES = (
    '12:00:01.100 Mission read.\n'
    '12:00:02.200 Player connect enabled\n'
    '12:03:10.300 Player "Demo Survivor" (steamID=76561198000000001) is connected\n'
    '12:03:10.310 Player "Demo Survivor" (id=76561198000000001) from 192.168.1.50:2304 has connected\n'
    '12:04:00.400 LoginMachine::WaitAuthPlayerLoginState player 76561198000000002 '
    '(uid=AbCdEfGhIjKlMnOpQrStUv==) kicked from server from 192.168.1.77:51234\n'
    '12:05:00.500 StateMachine: player 76561198000000002 reconnecting from 10.0.0.9\n'
    'Server: FPS 47.0\n'
)


def write_demo_logs(profiles: Path) -> None:
    """Synthetic log files with fake Steam64 IDs/IPs so redaction is visible."""
    profiles.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    if not list(profiles.glob("*.RPT")):
        (profiles / (stamp + ".RPT")).write_text(DEMO_LOG_LINES, encoding="utf-8")
    if not list(profiles.glob("*.ADM")):
        (profiles / (stamp + ".ADM")).write_text(
            '12:03:10 | Player "Demo Survivor" (id=76561198000000001) is connected\n'
            '12:09:00 | Player "Demo Survivor" (id=76561198000000001) has been disconnected\n',
            encoding="utf-8")
    if not list(profiles.glob("script_*.log")):
        (profiles / ("script_" + stamp + ".log")).write_text(
            "12:00:03 Demo script log line\n", encoding="utf-8")
    if not list(profiles.glob("error_*.log")):
        (profiles / ("error_" + stamp + ".log")).write_text("(no errors)\n", encoding="utf-8")
    console = profiles / "server_console.log"
    if not console.exists():
        console.write_text("console: server ready for 192.168.1.50 (synthetic)\n", encoding="utf-8")


class DemoApprovals:
    """Mixin factory result: accepts the documented demo token, else real hashed tokens."""


def make_demo_approvals(state_root):
    import jobs as J

    class Approvals(J.ApprovalStore):
        def check(self, token, plan_digest):
            if token == DEMO_APPROVAL_TOKEN:
                return None
            return super().check(token, plan_digest)

        def consume(self, token, plan_digest):
            if token == DEMO_APPROVAL_TOKEN:
                return None
            return super().consume(token, plan_digest)

    return Approvals(state_root)


def seed_sources(root: Path) -> dict:
    """Synthetic approved roots: one installation, two templates, two mods (one unavailable)."""
    base = root / "sources"
    inst = base / "installs" / "dz-demo-1.27"
    files = {
        inst / "DayZServer_x64": b"#!/bin/true\n",
        inst / "addons" / "ai.pbo": b"a" * 4096,
        inst / "addons" / "worlds_chernarusplus_data.pbo": b"w" * 2048,
        inst / "keys" / "dayz.bikey": b"key",
        inst / "dta" / "core.pbo": b"c" * 1024,
        base / "templates" / "dayzOffline.chernarusplus" / "db" / "types.xml": b"<types/>\n",
        base / "templates" / "dayzOffline.chernarusplus" / "db" / "messages.xml": b"<messages/>\n",
        base / "templates" / "dayzOffline.sakhal" / "db" / "types.xml": b"<types/>\n",
        base / "mods" / "@CF" / "addons" / "cf.pbo": b"c" * 512,
        base / "mods" / "@CF" / "keys" / "cf.bikey": b"key",
        base / "mods" / "@CF" / "meta.cpp": b'name = "Community Framework";\n',
        base / "mods" / "@Dep" / "addons" / "d.pbo": b"d" * 128,
        base / "mods" / "@Dep" / "mod.cpp": b'requiredAddons[] = {"CF"};\n',
        base / "mods" / "@Broken" / "meta.cpp": b'name = "Broken";\n',   # no addons dir => unavailable
    }
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    os.chmod(inst / "DayZServer_x64", 0o755)
    return {"installs": base / "installs", "templates": base / "templates", "mods": base / "mods"}


def make_fake_copier(delay: float):
    def copier(src, dst):
        time.sleep(delay)
        shutil.copyfile(src, dst)
        return os.path.getsize(dst)
    return copier


def build_provisioning(root: Path, manager, delay: float = 0.6):
    """Fake provisioning stack: synthetic roots, slow fake copier, demo approval token,
    unit files into a temp dir with a no-op daemon-reload. Returns (config, engine)."""
    import jobs as J
    import provisioning as P
    roots = seed_sources(root)
    (root / "inst").mkdir(exist_ok=True)
    config = P.parse_config({
        "approved_install_roots": [str(roots["installs"])],
        "approved_mod_roots": [str(roots["mods"])],
        "template_roots": [str(roots["templates"])],
        "target_parent": str(root / "inst"),
        "port_pools": {"game": [[2502, 2599]], "query": [[27126, 27140]], "rcon": [[28026, 28040]]},
        "disk_reserve_bytes": 0, "max_instances": 8, "authorization_mode": "local_token"})
    state = root / "state"
    engine = J.ProvisioningEngine(
        config, P.CatalogScanner(config), J.JobStore(state / "jobs"), make_demo_approvals(state),
        P.DEFAULT_TOKENS, J.DirUnitInstaller(root / "deployed-units", lambda: None),
        Path(__file__).resolve().parent, manager.path, copier=make_fake_copier(delay),
        observed=lambda: set(), manager=manager)
    return config, engine


def demo_rcon(command, config):
    if config.id == "alpha":
        return ('Player #0 "Demo Survivor" ping=42\n'
                'Player #1 "Synthetic Guest" ping=58\n')
    return "No players"


def adapt_runtime(runtime) -> None:
    """Replace real systemd/RCon adapters on any runtime (including freshly deployed ones)."""
    if not isinstance(runtime.service, DemoService):
        runtime.service = DemoService(False)
    runtime.rcon_client = demo_rcon
    write_demo_logs(Path(runtime.config.profiles_dir))


def make_fake_a2s(manager):
    def query(host, port, *, timeout=1.5, expected_name=None, sock_factory=None):
        for runtime in manager.snapshot.runtimes.values():
            if runtime.config.query_port == port and getattr(runtime.service, "online", False):
                info = {"name": expected_name or runtime.config.label, "map": "synthetic",
                        "players": 0, "max_players": 10, "version": "demo"}
                return {"verified": True, "reason": "synthetic A2S reply (fake, loopback demo)", "info": info}
        return {"verified": False, "reason": "timeout (nothing answering on this synthetic port)", "info": None}
    return query


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9798,
                        help="loopback TCP port (default: 9798)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    with tempfile.TemporaryDirectory(prefix="dayz-control-demo-") as temp:
        root = Path(temp)
        registry_file = root / "instances.json"
        instances = [
            _build_instance(root, "alpha", "Alpha", "chernarusplus", 2302, 27016),
            _build_instance(root, "beta", "Beta", "nasdara", 2402, 27026),
        ]
        registry_file.write_text(json.dumps({
            "schema_version": 1,
            "default_instance_id": "alpha",
            "instances": instances,
        }, indent=2) + "\n", encoding="utf-8")
        os.environ["DAYZ_INSTANCES_FILE"] = str(registry_file)

        # Import only after the temporary registry exists. Importing app.py
        # resolves this fixture registry; the adapters below replace all real
        # systemd and RCon access before the HTTP server starts.
        import app

        for runtime in app.RUNTIMES.values():
            runtime.service = DemoService(runtime.config.id == "alpha")
            runtime.rcon_client = demo_rcon

        # V3 M4: fake provisioning stack. Deployed instances also get fake adapters.
        manager = app.MANAGER
        manager._on_swap = lambda snap: (app._publish_snapshot(snap),
                                         [adapt_runtime(r) for r in snap.runtimes.values()])
        config, engine = build_provisioning(root, manager)
        app.PROVISIONING = app.ProvisioningService(config, "", engine, engine.plan_tokens)
        app.LISTENER_PROBE = lambda: []
        app.A2S_QUERY = make_fake_a2s(manager)
        engine.start()

        from http.server import ThreadingHTTPServer
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.port), app.Handler)
        except OSError as exc:
            print(f"Could not bind local demo to 127.0.0.1:{args.port}: {exc}")
            return 1
        print("Synthetic V2 demo only; no DayZ/systemd/RCon actions are used.")
        print(f"Demo approval token for the deploy wizard: {DEMO_APPROVAL_TOKEN}")
        print(f"Open http://127.0.0.1:{args.port}/  (Ctrl-C stops and removes demo data)",
              flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping demo and removing temporary fixtures.")
        finally:
            engine.stop() if hasattr(engine, "stop") else None
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
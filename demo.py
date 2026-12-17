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
from datetime import datetime
from pathlib import Path


class DemoService:
    """In-memory service state; deliberately never invokes systemctl."""
    def __init__(self, online: bool):
        self.online = online

    def run(self, config, action: str):
        if action == "start" or action == "restart":
            self.online = True
        elif action == "stop":
            self.online = False

        class Result:
            pass

        result = Result()
        result.stdout = (
            "ActiveState=active\nSubState=running\nMainPID=0\n"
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

            def demo_rcon(command, config):
                if config.id == "alpha":
                    return ('Player #0 "Demo Survivor" ping=42\n'
                            'Player #1 "Synthetic Guest" ping=58\n')
                return "No players"

            runtime.rcon_client = demo_rcon

        from http.server import ThreadingHTTPServer
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.port), app.Handler)
        except OSError as exc:
            print(f"Could not bind local demo to 127.0.0.1:{args.port}: {exc}")
            return 1
        print("Synthetic V2 demo only; no DayZ/systemd/RCon actions are used.")
        print(f"Open http://127.0.0.1:{args.port}/  (Ctrl-C stops and removes demo data)",
              flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping demo and removing temporary fixtures.")
        finally:
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

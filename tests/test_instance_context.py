import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app
from instances import InstanceConfig, InstanceRuntime


class FakeService:
    def __init__(self, state=""):
        self.calls = []
        self.state = state

    def run(self, config, action):
        self.calls.append((config.id, action))
        return mock.Mock(stdout=self.state if action == "show" else "")

    def daemon_reload(self):
        self.calls.append(("host", "daemon-reload"))


class InstanceContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.contexts = {}
        for instance_id, map_name, port, mod in (
                ("alpha", "chernarusplus", 2302, "@Alpha"),
                ("beta", "nasdara", 2402, "@Beta")):
            server = root / instance_id / "server"
            mission_root = server / "mpmissions"
            mission = mission_root / f"dayzOffline.{map_name}"
            (mission / "db").mkdir(parents=True)
            (server / "addons").mkdir(parents=True)
            (server / "addons" / f"worlds_{map_name}.pbo").touch()
            (server / mod).mkdir()
            (mission / "db" / "types.xml").write_text(
                '<types><type name="Apple"><nominal>10</nominal><min>2</min>'
                '<lifetime>3600</lifetime><restock>0</restock></type></types>')
            (mission / "db" / "economy.xml").write_text('<economy/>')
            (mission / "db" / "messages.xml").write_text('<messages/>')
            (mission / "cfggameplay.json").write_text('{"version":1}\n')
            (mission / "init.c").write_text("class CustomMission\n{\n\tvoid SetRandomHealth() {}\n\tvoid StartingEquipSetup()\n\t{\n\t\tplayer.RemoveAllItems();\n\t}\n};\n\nMission CreateCustomMission\n")
            cfg = server / "serverDZ.cfg"
            cfg.write_text(f'template = "dayzOffline.{map_name}";\nhostname = "{instance_id}";\n')
            unit = root / "units" / f"dayz-server@{instance_id}.service"
            unit.parent.mkdir(parents=True, exist_ok=True)
            unit.write_text(f"[Service]\nExecStart=/server -config=serverDZ.cfg -port={port}\n")
            profiles = server / "profiles"
            profiles.mkdir()
            loadout = root / instance_id / "control" / "loadout.json"
            loadout.parent.mkdir(parents=True)
            loadout.write_text('{"default":{"items":[]},"players":{}}\n')
            for original in (cfg, unit, mission / "db" / "types.xml", mission / "init.c",
                             mission / "db" / "messages.xml", mission / "cfggameplay.json"):
                shutil.copy2(original, original.with_name(original.name + ".orig"))
            config = InstanceConfig(
                id=instance_id, label=instance_id, server_dir=server,
                unit_name=unit.name, unit_file=unit, profiles_dir=profiles,
                loadout_file=loadout, game_port=port,
                reserved_game_udp=(port, port + 4), query_port=port + 20000,
                rcon_port=port + 21000,
                rcon_secret_file=profiles / "rcon.secret")
            runtime = InstanceRuntime(config)
            runtime.service = FakeService(f"ActiveState=active\nSubState=running\nMainPID=0\n")
            runtime.rcon_client = lambda command, cfg, iid=instance_id: f"No players on {iid}"
            self.contexts[instance_id] = runtime

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def tree_hash(path):
        result = {}
        for child in sorted(path.rglob("*")):
            if child.is_file():
                result[str(child.relative_to(path))] = hashlib.sha256(child.read_bytes()).hexdigest()
        return result

    def test_mission_status_rcon_and_caches_are_instance_local(self):
        alpha, beta = self.contexts["alpha"], self.contexts["beta"]
        self.assertEqual(app.current_map(alpha), "dayzOffline.chernarusplus")
        self.assertEqual(app.current_map(beta), "dayzOffline.nasdara")
        self.assertEqual(app.active_mission(alpha).parent, alpha.config.mission_root)
        self.assertEqual(app.active_mission(beta).parent, beta.config.mission_root)
        self.assertEqual(app.live_players(alpha)["count"], 0)
        self.assertEqual(app.live_players(beta)["count"], 0)
        self.assertIsNot(alpha.home_cache, beta.home_cache)
        self.assertIsNot(alpha.rcon_cache, beta.rcon_cache)
        self.assertTrue(app.server_status(beta)["online"])
        self.assertEqual(beta.service.calls[-1], ("beta", "show"))

    def test_configuration_and_loadout_apply_to_beta_without_changing_alpha(self):
        alpha, beta = self.contexts["alpha"], self.contexts["beta"]
        alpha_before = self.tree_hash(alpha.config.server_dir.parent)
        mission = "dayzOffline.nasdara"
        payload = {
            "map": mission,
            "mods": {"@Beta": "client"},
            "settings": {"hostname": "Beta Updated"},
            "items": [{"classname": "Apple", "nominal": 15}],
            "messages_by_mission": {mission: '<messages><message><text>Beta only</text></message></messages>'},
            "gameplay_by_mission": {mission: '{"version":1,"BetaOnly":true}\n'},
            "restart": True,
            "revisions": app._revision_map(beta, mission),
        }
        result = app._apply_configuration(payload, beta)
        self.assertTrue(result["changed"])
        self.assertTrue(result["restarted"])
        self.assertEqual(self.tree_hash(alpha.config.server_dir.parent), alpha_before)
        self.assertIn(("beta", "restart"), beta.service.calls)
        self.assertNotIn(("alpha", "restart"), alpha.service.calls)

        loadout = {"default": {"items": [{"classname": "Apple", "count": 1}]}, "players": {}}
        app.apply_loadout(loadout, beta)
        self.assertIn("DayZControlEquip", app.active_mission(beta).joinpath("init.c").read_text())
        self.assertNotIn("DayZControlEquip", app.active_mission(alpha).joinpath("init.c").read_text())
        self.assertEqual(self.tree_hash(alpha.config.server_dir.parent), alpha_before)
        self.assertEqual(beta.service.calls[-1], ("beta", "restart"))

        restored = app._restore_defaults(restart=False, instance=beta,
                                         revisions=app._restore_revision_map(beta))
        self.assertTrue(restored["changed"])
        self.assertIn('hostname = "beta";', beta.config.server_cfg.read_text())
        self.assertNotIn("DayZControlEquip", app.active_mission(beta).joinpath("init.c").read_text())
        self.assertEqual(self.tree_hash(alpha.config.server_dir.parent), alpha_before)

    def test_stale_configuration_revision_rejects_before_writing(self):
        beta = self.contexts["beta"]
        mission = app.current_map(beta)
        stale = app._revision_map(beta, mission)
        config_path = beta.config.server_cfg
        config_path.write_text(config_path.read_text() + 'description = "external edit";\n')
        changed_hash = hashlib.sha256(config_path.read_bytes()).hexdigest()
        with self.assertRaises(app.RevisionConflict):
            app._apply_configuration({
                "map": mission, "mods": {}, "settings": {"hostname": "should-not-write"},
                "revisions": stale,
            }, beta)
        self.assertEqual(hashlib.sha256(config_path.read_bytes()).hexdigest(), changed_hash)
        self.assertNotIn(("beta", "restart"), beta.service.calls)


if __name__ == "__main__":
    unittest.main()

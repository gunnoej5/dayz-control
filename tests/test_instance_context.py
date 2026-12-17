import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app
from instances import InstanceConfig, InstanceRegistry, InstanceRuntime


class FakeService:
    def __init__(self, state=""):
        self.calls = []
        self.state = state

    def run(self, config, action):
        self.calls.append((config.id, action))
        return mock.Mock(stdout=self.state if action == "show" else "")

    def daemon_reload(self):
        self.calls.append(("host", "daemon-reload"))


class HandlerHarness(app.Handler):
    def __init__(self, path, body=None, headers=None):
        self.path = path
        payload = b"" if body is None else json.dumps(body).encode()
        self.rfile = io.BytesIO(payload)
        self.wfile = io.BytesIO()
        self.headers = dict(headers or {})
        self.headers.setdefault("Content-Length", str(len(payload)))
        self.status = None
        self.response_headers = {}

    def send_response(self, status, message=None): self.status = status
    def send_header(self, key, value): self.response_headers[key] = value
    def end_headers(self): pass

    def result(self): return json.loads(self.wfile.getvalue())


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
            if instance_id == "beta":
                alternate = mission_root / "dayzOffline.chernarusplus"
                (alternate / "db").mkdir(parents=True)
                (server / "addons" / "worlds_chernarusplus.pbo").touch()
                (alternate / "db" / "types.xml").write_text(
                    '<types><type name="Banana"><nominal>4</nominal><min>1</min>'
                    '<lifetime>1200</lifetime><restock>0</restock></type></types>')
                (alternate / "db" / "economy.xml").write_text('<economy/>')
                (alternate / "db" / "messages.xml").write_text('<messages/>')
                (alternate / "cfggameplay.json").write_text('{"version":1}\n')
                (alternate / "init.c").write_text("class CustomMission {};\n")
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

    def test_scoped_http_routes_fleet_alias_rejection_and_sanitized_summary(self):
        alpha, beta = self.contexts["alpha"], self.contexts["beta"]
        registry = InstanceRegistry("alpha", (alpha.config, beta.config))
        with mock.patch.multiple(app, RUNTIMES=self.contexts, DEFAULT_RUNTIME=alpha, REGISTRY=registry):
            fleet = HandlerHarness("/api/instances")
            fleet.do_GET()
            self.assertEqual(fleet.status, 200)
            rows = fleet.result()["instances"]
            self.assertEqual({row["id"] for row in rows}, {"alpha", "beta"})
            self.assertTrue(all("/tmp/" not in json.dumps(row) for row in rows))
            self.assertTrue(all("mission_ready" in row for row in rows))

            scoped = HandlerHarness("/api/instances/beta/meta")
            scoped.do_GET()
            self.assertEqual(scoped.status, 200)
            self.assertEqual(scoped.result()["instance_id"], "beta")
            self.assertEqual(scoped.result()["map"], "dayzOffline.nasdara")

            for suffix in ("loadouts", "status", "home", "players", "settings",
                           "messages?map=dayzOffline.nasdara", "gameplay?map=dayzOffline.nasdara",
                           "economy"):
                with self.subTest(route=suffix):
                    response = HandlerHarness(f"/api/instances/beta/{suffix}")
                    response.do_GET()
                    self.assertEqual(response.status, 200, response.wfile.getvalue())
                    self.assertEqual(response.result()["instance_id"], "beta")
                    self.assertNotIn(str(beta.config.server_dir), json.dumps(response.result()))

            alias = HandlerHarness("/api/meta")
            alias.do_GET()
            self.assertEqual(alias.status, 409)
            self.assertEqual(alias.result()["code"], "instance_required")

            unknown = HandlerHarness("/api/instances/missing/status")
            unknown.do_GET()
            self.assertEqual(unknown.status, 404)

    def test_scoped_economy_reads_selected_mission_not_running_mission(self):
        beta = self.contexts["beta"]
        self.assertEqual(app.current_map(beta), "dayzOffline.nasdara")
        selected = app._read_economy(beta, "dayzOffline.chernarusplus")
        self.assertEqual(selected["map"], "dayzOffline.chernarusplus")
        self.assertEqual([row["classname"] for row in selected["items"]], ["Banana"])
        self.assertNotEqual(selected["revision"], app._read_economy(beta)["revision"])

        registry = InstanceRegistry("alpha", (self.contexts["alpha"].config, beta.config))
        with mock.patch.multiple(app, RUNTIMES=self.contexts,
                                 DEFAULT_RUNTIME=self.contexts["alpha"], REGISTRY=registry):
            response = HandlerHarness(
                "/api/instances/beta/economy?map=dayzOffline.chernarusplus")
            response.do_GET()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.result()["instance_id"], "beta")
            self.assertEqual(response.result()["map"], "dayzOffline.chernarusplus")
            self.assertEqual(response.result()["items"][0]["classname"], "Banana")

    def test_http_mutations_require_same_origin_target_confirmation_and_revision(self):
        alpha, beta = self.contexts["alpha"], self.contexts["beta"]
        registry = InstanceRegistry("alpha", (alpha.config, beta.config))
        headers = {"Host": "panel.local", "Origin": "http://panel.local",
                   "X-DayZ-Control": "1"}
        with mock.patch.multiple(app, RUNTIMES=self.contexts, DEFAULT_RUNTIME=alpha, REGISTRY=registry):
            cross_origin = HandlerHarness("/api/instances/beta/lifecycle", {"action": "stop",
                                                "confirm_instance_id": "beta"},
                                          {**headers, "Origin": "http://evil.local"})
            cross_origin.do_POST()
            self.assertEqual(cross_origin.status, 403)
            self.assertFalse(beta.service.calls)

            wrong_target = HandlerHarness("/api/instances/beta/lifecycle", {"action": "stop",
                                               "confirm_instance_id": "alpha"}, headers)
            wrong_target.do_POST()
            self.assertEqual(wrong_target.status, 400)
            self.assertFalse(beta.service.calls)

            lifecycle = HandlerHarness("/api/instances/beta/lifecycle", {"action": "restart",
                                              "confirm_instance_id": "beta"}, headers)
            lifecycle.do_POST()
            self.assertEqual(lifecycle.status, 200)
            self.assertEqual(lifecycle.result()["instance_id"], "beta")
            self.assertEqual(beta.service.calls[-1], ("beta", "restart"))
            self.assertNotIn(("alpha", "restart"), alpha.service.calls)

            stale = app._revision_map(beta)
            beta.config.server_cfg.write_text(beta.config.server_cfg.read_text() + 'description = "external";\n')
            stale_post = HandlerHarness("/api/instances/beta/configuration", {
                "map": app.current_map(beta), "settings": {"hostname": "nope"}, "mods": {},
                "revisions": stale,
            }, headers)
            stale_post.do_POST()
            self.assertEqual(stale_post.status, 409)
            self.assertEqual(stale_post.result()["code"], "revision_conflict")

    def test_all_scoped_configuration_mutators_pin_to_selected_instance(self):
        alpha, beta = self.contexts["alpha"], self.contexts["beta"]
        registry = InstanceRegistry("alpha", (alpha.config, beta.config))
        headers = {"Host": "panel.local", "Origin": "http://panel.local", "X-DayZ-Control": "1"}
        mission = app.current_map(beta)
        before_alpha = self.tree_hash(alpha.config.server_dir.parent)
        with mock.patch.multiple(app, RUNTIMES=self.contexts, DEFAULT_RUNTIME=alpha, REGISTRY=registry):
            def post(suffix, body):
                handler = HandlerHarness(f"/api/instances/beta/{suffix}", body, headers)
                handler.do_POST()
                self.assertEqual(handler.status, 200, handler.wfile.getvalue())
                self.assertEqual(handler.result()["instance_id"], "beta")
                return handler.result()

            # All edit routes use fresh per-file revisions. Disruptive requests
            # carry an explicit confirmation bound to beta's ID.
            post("server", {"map": mission, "mods": {"@Beta": "client"}, "restart": False,
                            "revisions": app._revision_map(beta, mission)})
            post("settings", {"settings": {"description": "beta settings"}, "restart": False,
                              "revisions": app._revision_map(beta, mission)})
            post("economy", {"items": [{"classname": "Apple", "nominal": 12}], "restart": False,
                             "revisions": app._revision_map(beta, mission)})
            post("configuration", {"map": mission, "mods": {}, "settings": {}, "restart": False,
                                    "revisions": app._revision_map(beta, mission)})
            post("restore-defaults", {"restart": False,
                                       "revisions": app._restore_revision_map(beta)})
            post("loadouts", {"default": {"items": []}, "players": {},
                               "confirm_instance_id": "beta",
                               "revisions": app._revision_map(beta, mission)})

        self.assertEqual(self.tree_hash(alpha.config.server_dir.parent), before_alpha)
        self.assertIn(("beta", "restart"), beta.service.calls)
        self.assertNotIn(("alpha", "restart"), alpha.service.calls)


if __name__ == "__main__":
    unittest.main()

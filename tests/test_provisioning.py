import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import provisioning as P
from instances import legacy_registry, load_registry

REPO = Path(__file__).resolve().parents[1]
POOLS = {"game": ((2402, 2499),), "query": ((27026, 27040),), "rcon": ((28026, 28040),)}


def touch(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def config_dict(root, **over):
    base = {"approved_install_roots": [str(root / "installs")], "approved_mod_roots": [str(root / "mods")],
            "template_roots": [str(root / "templates")], "target_parent": str(root),
            "port_pools": {"game": [[2402, 2499]], "query": [[27026, 27040]], "rcon": [[28026, 28040]]},
            "disk_reserve_bytes": 0, "max_instances": 8, "authorization_mode": "disabled"}
    base.update(over)
    return base


def make_world(root, standalone=False, shared=True):
    inst = root / "installs" / "dz1"
    touch(inst / "DayZServer_x64", b"bin")
    touch(inst / "addons" / "ai.pbo", b"a" * 100)
    touch(inst / "keys" / "dayz.bikey")
    if shared:
        touch(inst / "addons" / "worlds_chernarusplus_data.pbo", b"w")
    if standalone:
        touch(inst / "sakhal" / "addons" / "worlds_sakhal.pbo", b"s")
    for suffix in ("chernarusplus", "sakhal", "nowhere"):
        touch(root / "templates" / ("dayzOffline." + suffix) / "db" / "types.xml", b"<types/>")
    touch(root / "mods" / "@CF" / "addons" / "cf.pbo", b"c" * 50)
    touch(root / "mods" / "@CF" / "keys" / "cf.bikey")
    touch(root / "mods" / "@CF" / "meta.cpp", b'name = "Community Framework";\n')
    touch(root / "mods" / "@Dep" / "addons" / "d.pbo", b"d")
    touch(root / "mods" / "@Dep" / "mod.cpp", b'requiredAddons[] = {"CF"};\n')
    return inst


def cfg_of(root, **over):
    return P.parse_config(config_dict(root, **over))


def by_name(rows, name):
    return next(r for r in rows if r["name"] == name)


def empty_registry(root, **env):
    unit = root / "legacy.service"
    unit.write_text("[Service]\nExecStart=/srv/dayz -port=2302\n")
    return legacy_registry(root, {"DAYZ_SERVER_DIR": str(root / "srv"), "DAYZ_SERVER_UNIT": str(unit)})


def registry_with(root, game, query, rcon):
    row = {"id": "alpha", "label": "A", "server_dir": str(root / "a/server"),
           "unit_name": "a.service", "unit_file": str(root / "a.service"),
           "profiles_dir": str(root / "a/profiles"), "loadout_file": str(root / "a/l.json"),
           "game_port": game, "reserved_game_udp": [game, game + 4], "query_port": query,
           "rcon_port": rcon, "rcon_secret_file": str(root / "a/profiles/s")}
    path = root / "instances.json"
    path.write_text(json.dumps({"schema_version": 1, "default_instance_id": "alpha", "instances": [row]}))
    return load_registry(root, path, {})


NO_LISTENERS = lambda: set()
BIG_DISK = lambda p: SimpleNamespace(free=10 ** 12)


class ConfigTests(unittest.TestCase):
    def test_missing_file_disables_provisioning(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertIsNone(P.load_config(Path(t), environ={}))

    def test_example_config_parses(self):
        cfg = P.parse_config(json.loads((REPO / "config" / "provisioning.example.json").read_text()))
        self.assertEqual(cfg.authorization_mode, "disabled")
        self.assertFalse(cfg.writes_enabled)

    def test_invalid_values_rejected(self):
        root = Path("/tmp/x")
        bad = [{"max_instances": True}, {"max_instances": 0}, {"disk_reserve_bytes": "1"},
               {"authorization_mode": "open"}, {"target_parent": "relative/path"},
               {"approved_install_roots": []}, {"approved_install_roots": ["/a/../b"]},
               {"port_pools": {"game": [[3000, 2000]], "query": [[27026, 27030]], "rcon": [[28026, 28030]]}},
               {"port_pools": {"game": [[80, 90]], "query": [[27026, 27030]], "rcon": [[28026, 28030]]}},
               {"port_pools": {"game": [[2402, 70000]], "query": [[27026, 27030]], "rcon": [[28026, 28030]]}},
               {"port_pools": {"game": [[True, 2500]], "query": [[27026, 27030]], "rcon": [[28026, 28030]]}},
               {"port_pools": {"game": [[2402, 2500]], "query": [[27026, 27030]]}}]
        for over in bad:
            with self.subTest(over=over), self.assertRaises(P.ConfigError):
                P.parse_config(config_dict(root, **over))

    def test_unknown_and_missing_keys_rejected(self):
        raw = config_dict(Path("/tmp/x"))
        with self.assertRaises(P.ConfigError):
            P.parse_config({**raw, "extra": 1})
        del raw["target_parent"]
        with self.assertRaises(P.ConfigError):
            P.parse_config(raw)

    def test_invalid_file_is_error_not_default(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "p.json"
            path.write_text("{not json")
            with self.assertRaises(P.ConfigError):
                P.load_config(Path(t), path, {})
            path.write_text(json.dumps(config_dict(Path(t))))
            path.chmod(0o666)
            with self.assertRaises(P.ConfigError):
                P.load_config(Path(t), path, {})


class CatalogTests(unittest.TestCase):
    def scan(self, root, **kw):
        return P.CatalogScanner(cfg_of(root), **kw).scan()

    def test_discovers_installation_templates_and_mods(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root)
            cat = self.scan(root).public
            self.assertEqual([r["name"] for r in cat["installations"]], ["dz1"])
            self.assertEqual(len(cat["templates"]), 3)
            self.assertEqual([r["name"] for r in cat["mods"]], ["@CF", "@Dep"])
            cf = by_name(cat["mods"], "@CF")
            self.assertEqual(cf["display_name"], "Community Framework")
            self.assertEqual(cf["roles"], ["client", "server"])
            self.assertEqual(by_name(cat["mods"], "@Dep")["dependencies"], ["CF"])

    def test_non_installation_dirs_ignored(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root)
            touch(root / "installs" / "junk" / "addons" / "a.pbo")  # no binary
            self.assertEqual(len(self.scan(root).public["installations"]), 1)

    def test_terrain_pairing_shared_and_standalone(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root, standalone=True)
            cat = self.scan(root).public
            inst = cat["installations"][0]["id"]
            self.assertEqual(by_name(cat["templates"], "dayzOffline.chernarusplus")["deployable_with"], {inst: "shared"})
            self.assertEqual(by_name(cat["templates"], "dayzOffline.sakhal")["deployable_with"], {inst: "standalone"})
            nowhere = by_name(cat["templates"], "dayzOffline.nowhere")
            self.assertEqual(nowhere["deployable_with"], {})
            self.assertIn("terrain", nowhere["reason"])

    def test_template_without_types_is_unavailable(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root)
            (root / "templates" / "dayzOffline.sakhal" / "db" / "types.xml").unlink()
            row = by_name(self.scan(root).public["templates"], "dayzOffline.sakhal")
            self.assertFalse(row["available"])

    def test_symlink_inside_approved_root_accepted(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            inst = make_world(root)
            os.symlink(root / "mods" / "@CF", inst / "@LinkedCF")
            cat = self.scan(root).public
            # same resolved target is offered once (deduplicated), still available
            self.assertTrue(all(m["available"] for m in cat["mods"]))
            self.assertEqual(len(cat["mods"]), 2)

    def test_escaping_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as t, tempfile.TemporaryDirectory() as outside:
            root = Path(t).resolve()
            inst = make_world(root)
            touch(Path(outside) / "addons" / "evil.pbo")
            os.symlink(outside, inst / "@Evil")
            row = by_name(self.scan(root).public["mods"], "@Evil")
            self.assertFalse(row["available"])
            self.assertIn("outside approved roots", row["reason"])

    def test_nested_symlink_and_special_file_make_mod_unavailable(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root)
            os.symlink("/etc/passwd", root / "mods" / "@CF" / "addons" / "link.pbo")
            os.mkfifo(root / "mods" / "@Dep" / "addons" / "fifo")
            cat = self.scan(root).public
            self.assertFalse(by_name(cat["mods"], "@CF")["available"])
            self.assertIn("special", by_name(cat["mods"], "@Dep")["reason"])

    def test_hardlinked_file_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root)
            os.link(root / "mods" / "@CF" / "addons" / "cf.pbo", root / "mods" / "@CF" / "addons" / "cf2.pbo")
            self.assertFalse(by_name(self.scan(root).public["mods"], "@CF")["available"])

    def test_no_absolute_paths_in_public_catalog(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root, standalone=True)
            text = json.dumps(self.scan(root).public)
            self.assertNotIn(str(root), text)
            self.assertNotIn(t, text)
            self.assertNotIn("/", text.replace("deployable", ""))

    def test_ids_are_stable_and_scan_is_cached(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t).resolve()
            make_world(root)
            now = [0.0]
            scanner = P.CatalogScanner(cfg_of(root), ttl=30, clock=lambda: now[0])
            first = scanner.scan()
            touch(root / "mods" / "@New" / "addons" / "n.pbo")
            self.assertIs(scanner.scan(), first)
            now[0] = 31
            second = scanner.scan()
            self.assertEqual(len(second.public["mods"]), 3)
            ids = {r["id"] for r in first.public["mods"]}
            self.assertTrue(ids <= {r["id"] for r in second.public["mods"]})
            self.assertNotEqual(first.fingerprint, second.fingerprint)


class PortTests(unittest.TestCase):
    def occ(self, root, registry=None, observed=(), pending=()):
        return P.build_occupancy(registry or empty_registry(root), observed, pending)

    def test_first_free_skips_registry_observed_and_pending(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            reg = registry_with(root, 2402, 27026, 28026)
            plan = P.allocate_first_free(POOLS, self.occ(root, reg, observed={("udp", 2412), ("udp", 27027)}, pending=[28027]))
            # 2402 block taken by registry, 2412 block hit by an observed listener
            self.assertEqual(plan.game_port, 2422)
            self.assertEqual(plan.reserved_game_udp, (2422, 2426))
            self.assertEqual((plan.query_port, plan.rcon_port), (27028, 28028))

    def test_legacy_query_27016_is_excluded(self):
        with tempfile.TemporaryDirectory() as t:
            occ = self.occ(Path(t))
            self.assertEqual(occ.source(27016), "registry")
            pools = {**POOLS, "query": ((27016, 27017),)}
            self.assertEqual(P.allocate_first_free(pools, occ).query_port, 27017)
            with self.assertRaises(P.PortConflict):
                P.validate_ports(pools, occ, 2412, 27016, 28026)

    def test_pool_exhausted(self):
        with tempfile.TemporaryDirectory() as t:
            occ = self.occ(Path(t), pending=[27026, 27027])
            pools = {**POOLS, "query": ((27026, 27027),)}
            with self.assertRaises(P.PoolExhausted):
                P.allocate_first_free(pools, occ)
            with self.assertRaises(P.PoolExhausted):
                P.allocate_random(pools, occ)
            tiny = {**POOLS, "game": ((2402, 2405),)}
            with self.assertRaises(P.PoolExhausted):
                P.allocate_first_free(tiny, self.occ(Path(t)))

    def test_manual_validation_rules(self):
        with tempfile.TemporaryDirectory() as t:
            occ = self.occ(Path(t))
            ok = P.validate_ports(POOLS, occ, 2412, 27030, 28030)
            self.assertEqual(ok.reserved_game_udp, (2412, 2416))
            cases = [(True, 27030, 28030), ("2412", 27030, 28030), (2412.0, 27030, 28030),
                     (2412, 27030, None), (80, 27030, 28030), (65534, 27030, 28030),
                     (3000, 27030, 28030), (2412, 27030, 27030), (2412, 28030, 28030),
                     (2412, 2000, 28030), (2412, 27030, 2414)]
            for game, query, rcon in cases:
                with self.subTest(case=(game, query, rcon)), self.assertRaises(P.InvalidPort):
                    P.validate_ports(POOLS, occ, game, query, rcon)
            wide = {"game": ((2402, 2499), (65000, 65535)), "query": ((27026, 27040),), "rcon": ((28026, 28040),)}
            with self.assertRaises(P.InvalidPort):
                P.validate_ports(wide, occ, 65534, 27030, 28030)
            with self.assertRaises(P.PortConflict):
                P.validate_ports(POOLS, self.occ(Path(t), observed={("udp", 2414)}), 2412, 27030, 28030)

    def test_manual_overlap_with_registry_block(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            occ = self.occ(root, registry_with(root, 2402, 27026, 28026))
            with self.assertRaises(P.PortConflict):
                P.validate_ports(POOLS, occ, 2406, 27030, 28030)  # overlaps 2402..2406
            P.validate_ports(POOLS, occ, 2407, 27030, 28030)

    def test_randomize_valid_and_in_pool(self):
        with tempfile.TemporaryDirectory() as t:
            occ = self.occ(Path(t))
            seen = set()
            for _ in range(40):
                plan = P.allocate_random(POOLS, occ)
                seen.add(plan.game_port)
                self.assertTrue(2402 <= plan.game_port and plan.reserved_game_udp[1] <= 2499)
                self.assertTrue(27026 <= plan.query_port <= 27040)
                self.assertTrue(28026 <= plan.rcon_port <= 28040)
                P.validate_ports(POOLS, occ, plan.game_port, plan.query_port, plan.rcon_port)
            self.assertGreater(len(seen), 1)

    def test_parse_ss_output(self):
        text = ("UNCONN 0 0 0.0.0.0:2302 0.0.0.0:*\nUNCONN 0 0 127.0.0.1:28016 0.0.0.0:*\n"
                "LISTEN 0 4 [::]:8080 [::]:*\nshort line\n")
        self.assertEqual(P.parse_ss_output(text, "udp"), {("udp", 2302), ("udp", 28016), ("udp", 8080)})


class PreviewTests(unittest.TestCase):
    def setup_world(self, t, **kw):
        root = Path(t).resolve()
        make_world(root, **kw)
        cfg = cfg_of(root)
        scanner = P.CatalogScanner(cfg)
        cat = scanner.scan()
        reg = registry_with(root, 2402, 27026, 28026)
        req = {"slug": "beta", "label": "Beta", "installation_id": cat.public["installations"][0]["id"],
               "template_id": by_name(cat.public["templates"], "dayzOffline.chernarusplus")["id"],
               "mods": [{"id": by_name(cat.public["mods"], "@CF")["id"], "role": "client"}],
               "ports": {"mode": "auto"}}
        return root, cfg, scanner, cat, reg, req

    def run_preview(self, cfg, reg, cat, req, store=None, disk=BIG_DISK, pending=()):
        return P.preview(cfg, reg, cat, req, observed=NO_LISTENERS, pending=pending, disk_usage=disk,
                         store=store or P.PlanTokenStore())

    def test_happy_path_issues_token(self):
        with tempfile.TemporaryDirectory() as t:
            root, cfg, _, cat, reg, req = self.setup_world(t)
            result = self.run_preview(cfg, reg, cat, req)
            self.assertTrue(result["ok"], result["blockers"])
            self.assertEqual(result["ports"]["game_port"], 2412)
            self.assertTrue(result["plan_token"])
            self.assertNotIn(str(root), json.dumps(result))
            self.assertEqual(result["summary"]["terrain"]["layout"], "shared")

    def test_blockers_dup_id_unknown_ids_terrain_and_dependency(self):
        with tempfile.TemporaryDirectory() as t:
            root, cfg, _, cat, reg, req = self.setup_world(t)
            codes = lambda r: {b["code"] for b in r["blockers"]}
            self.assertIn("duplicate_id", codes(self.run_preview(cfg, reg, cat, {**req, "slug": "alpha"})))
            self.assertIn("unknown_installation", codes(self.run_preview(cfg, reg, cat, {**req, "installation_id": "../etc"})))
            sakhal = by_name(cat.public["templates"], "dayzOffline.sakhal")["id"]
            self.assertIn("terrain_missing", codes(self.run_preview(cfg, reg, cat, {**req, "template_id": sakhal})))
            dep = by_name(cat.public["mods"], "@Dep")["id"]
            r = self.run_preview(cfg, reg, cat, {**req, "mods": [{"id": dep, "role": "server"}]})
            self.assertIn("unresolved_dependency", codes(r))
            self.assertIsNone(r["plan_token"])
            r = self.run_preview(cfg, reg, cat, {**req, "mods": [{"id": dep, "role": "server"}, {"id": req["mods"][0]["id"], "role": "server"}]})
            self.assertNotIn("unresolved_dependency", codes(r))

    def test_capacity_shortfall_blocks(self):
        with tempfile.TemporaryDirectory() as t:
            root, cfg, _, cat, reg, req = self.setup_world(t)
            tight = lambda p: SimpleNamespace(free=100)
            r = self.run_preview(cfg, reg, cat, req, disk=tight)
            self.assertIn("insufficient_disk", {b["code"] for b in r["blockers"]})
            self.assertGreater(r["capacity"]["shortfall_bytes"], 0)
            self.assertGreater(r["capacity"]["required_bytes"], 150)
            self.assertIsNone(r["plan_token"])

    def test_reserve_counts_against_free_space(self):
        with tempfile.TemporaryDirectory() as t:
            root, _, _, cat, reg, req = self.setup_world(t)
            cfg = cfg_of(root, disk_reserve_bytes=10 ** 9)
            cap = P.estimate_capacity(cfg, cat, req["installation_id"], req["template_id"], [],
                                      lambda p: SimpleNamespace(free=10 ** 9 + 10))
            self.assertFalse(cap["ok"])
            cap = P.estimate_capacity(cfg, cat, req["installation_id"], req["template_id"], [],
                                      lambda p: SimpleNamespace(free=10 ** 9 + 10 ** 6))
            self.assertTrue(cap["ok"])

    def test_stale_source_invalidates_token(self):
        with tempfile.TemporaryDirectory() as t:
            root, cfg, scanner, cat, reg, req = self.setup_world(t)
            store = P.PlanTokenStore()
            result = self.run_preview(cfg, reg, cat, req, store=store)
            store.validate(result["plan_token"], cat.fingerprint, result["plan_digest"])
            touch(root / "mods" / "@CF" / "addons" / "cf.pbo", b"changed-and-longer")
            fresh = scanner.scan(force=True)
            self.assertNotEqual(fresh.fingerprint, cat.fingerprint)
            with self.assertRaises(P.PlanTokenError):
                store.validate(result["plan_token"], fresh.fingerprint)

    def test_token_expiry_and_single_use(self):
        now = [1000.0]
        store = P.PlanTokenStore(ttl=600, clock=lambda: now[0])
        token, _ = store.issue("fp", "digest")
        with self.assertRaises(P.PlanTokenError):
            store.validate(token, "fp", "other")
        store.validate(token, "fp", "digest", consume=True)
        with self.assertRaises(P.PlanTokenError):
            store.validate(token, "fp", "digest")
        token, _ = store.issue("fp", "digest")
        now[0] += 601
        with self.assertRaises(P.PlanTokenError):
            store.validate(token, "fp", "digest")

    def test_pending_reservation_and_manual_conflict_reported(self):
        with tempfile.TemporaryDirectory() as t:
            root, cfg, _, cat, reg, req = self.setup_world(t)
            r = self.run_preview(cfg, reg, cat, {**req, "ports": {"mode": "manual", "game_port": 2412, "query_port": 27030, "rcon_port": 28030}},
                                 pending=[2414])
            self.assertEqual([b["code"] for b in r["blockers"]], ["portconflict"])
            r = self.run_preview(cfg, reg, cat, {**req, "ports": {"mode": "manual", "game_port": True, "query_port": 27030, "rcon_port": 28030}})
            self.assertEqual([b["code"] for b in r["blockers"]], ["invalidport"])

    def test_preview_writes_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            root, cfg, _, cat, reg, req = self.setup_world(t)
            before = sorted(str(p) for p in root.rglob("*"))
            self.run_preview(cfg, reg, cat, req)
            self.assertEqual(before, sorted(str(p) for p in root.rglob("*")))


if __name__ == "__main__":
    unittest.main()

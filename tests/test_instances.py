import json
import tempfile
import unittest
from pathlib import Path

from instances import (InstanceConfig, InstanceRuntime, RegistryError, ServiceFailure,
                       SystemdUserService, load_registry, runtime_map)


REPO = Path(__file__).resolve().parents[1]


def entry(instance_id="alpha", suffix="alpha", port=2302):
    return {
        "id": instance_id,
        "label": f"Synthetic {instance_id}",
        "server_dir": f"/tmp/v2-test/{suffix}/server",
        "unit_name": f"dayz-server@{instance_id}.service",
        "unit_file": f"/tmp/v2-test/units/dayz-server@{instance_id}.service",
        "profiles_dir": f"/tmp/v2-test/{suffix}/profiles",
        "loadout_file": f"/tmp/v2-test/{suffix}/control/loadout.json",
        "game_port": port,
        "reserved_game_udp": [port, port + 4],
        "query_port": port + 20000,
        "rcon_port": port + 21000,
        "rcon_secret_file": f"/tmp/v2-test/{suffix}/profiles/rcon.secret",
    }


def write_registry(path, entries, default="alpha", version=1):
    path.write_text(json.dumps({"schema_version": version,
                                "default_instance_id": default,
                                "instances": entries}))


class InstanceRegistryTests(unittest.TestCase):
    def test_synthetic_example_is_valid_and_runtime_state_is_separate(self):
        registry = load_registry(REPO, REPO / "config" / "instances.example.json", environ={})
        self.assertEqual([row.id for row in registry.instances], ["alpha", "beta"])
        runtime = runtime_map(registry)
        self.assertIsInstance(runtime["alpha"], InstanceRuntime)
        self.assertIsNot(runtime["alpha"].home_cache, runtime["beta"].home_cache)
        self.assertIsNot(runtime["alpha"].mutation_lock, runtime["beta"].mutation_lock)

    def test_missing_registry_preserves_v1_env_paths_without_side_effects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / "legacy-server"
            unit = root / "legacy.service"
            unit.write_text("[Service]\nExecStart=/srv/dayz -port=2512\n")
            registry = load_registry(root, root / "absent.json", {
                "DAYZ_SERVER_DIR": str(server), "DAYZ_SERVER_UNIT": str(unit),
            })
            legacy = registry.instances[0]
            self.assertTrue(registry.legacy_mode)
            self.assertEqual(legacy.id, "legacy")
            self.assertEqual(legacy.server_dir, server.resolve())
            self.assertEqual(legacy.unit_name, "legacy.service")
            self.assertEqual(legacy.game_port, 2512)
            self.assertIsNone(legacy.query_port)
            self.assertEqual(legacy.loadout_file, (root / "config" / "loadout.json").resolve())
            self.assertFalse(server.exists())

    def test_invalid_registry_fails_closed_instead_of_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "instances.json"
            path.write_text("not json")
            with self.assertRaises(RegistryError):
                load_registry(Path(temp), path, {"DAYZ_SERVER_DIR": "/tmp/legacy"})

    def test_rejects_duplicate_ids_ports_and_writable_path_overlap(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "instances.json"
            alpha = entry()
            cases = [
                ([alpha, entry(instance_id="alpha", suffix="beta", port=2402)], "duplicate id"),
                ([alpha, entry(instance_id="beta", suffix="beta", port=2302)], "port overlap"),
            ]
            overlap = entry(instance_id="beta", suffix="beta", port=2402)
            overlap["profiles_dir"] = alpha["server_dir"] + "/profiles"
            cases.append(([alpha, overlap], "path overlap"))
            for rows, label in cases:
                with self.subTest(label=label):
                    write_registry(path, rows)
                with self.assertRaises(RegistryError):
                    load_registry(Path(temp), path, {})

    def test_rejects_duplicate_services_and_symlink_path_aliases(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "instances.json"
            alpha = entry()
            beta = entry(instance_id="beta", suffix="beta", port=2402)
            beta["unit_name"] = alpha["unit_name"]
            write_registry(path, [alpha, beta])
            with self.assertRaises(RegistryError):
                load_registry(root, path, {})

            base = root / "shared" / "server"
            base.mkdir(parents=True)
            alias = root / "alias"
            alias.symlink_to(base, target_is_directory=True)
            alpha["server_dir"] = str(base)
            beta["server_dir"] = str(alias)
            beta["unit_name"] = "dayz-server@beta.service"
            write_registry(path, [alpha, beta])
            with self.assertRaises(RegistryError):
                load_registry(root, path, {})

    def test_rejects_boolean_ports_unknown_schema_and_unsafe_id(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "instances.json"
            bad = entry()
            bad["game_port"] = True
            write_registry(path, [bad])
            with self.assertRaises(RegistryError):
                load_registry(Path(temp), path, {})
            write_registry(path, [entry()], version=True)
            with self.assertRaises(RegistryError):
                load_registry(Path(temp), path, {})
            bad = entry(instance_id="../alpha")
            write_registry(path, [bad], default="../alpha")
            with self.assertRaises(RegistryError):
                load_registry(Path(temp), path, {})

    def test_service_adapter_targets_exact_registered_unit_with_timeout(self):
        registry = load_registry(REPO, REPO / "config" / "instances.example.json", environ={})
        config = registry.instances[1]
        adapter = SystemdUserService(timeout=2.5)
        import subprocess
        from unittest import mock
        with mock.patch("instances.subprocess.run", return_value=mock.Mock(stdout="ok")) as run:
            adapter.run(config, "restart")
        self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "restart", "dayz-server@beta.service"])
        self.assertEqual(run.call_args.kwargs["timeout"], 2.5)
        with self.assertRaises(ValueError):
            adapter.run(config, "killall")
        with mock.patch("instances.subprocess.run", side_effect=subprocess.TimeoutExpired("systemctl", 2.5)):
            with self.assertRaises(ServiceFailure):
                adapter.run(config, "show")


if __name__ == "__main__":
    unittest.main()

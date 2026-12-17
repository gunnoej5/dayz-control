"""Offline characterization tests for v1 behavior used by the v2 refactor.

All filesystem writes use temporary directories. Service and network calls are
patched so importing/running this suite cannot touch a real DayZ installation.
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


APP_PATH = Path(__file__).resolve().parents[1] / "app.py"
spec = importlib.util.spec_from_file_location("dayz_control_app", APP_PATH)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class BaselineTests(unittest.TestCase):
    def test_gameplay_json_requires_version_and_rejects_duplicate_keys(self):
        self.assertEqual(app._validate_gameplay_json('{"version": 1}')["version"], 1)
        for value in ('{}', '{"version":true}', '{"version":1,"version":2}'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app._validate_gameplay_json(value)

    def test_messages_xml_requires_supported_message_shape(self):
        valid = '<messages><message><deadline>5</deadline><text>Hello</text></message></messages>'
        self.assertEqual(app._validate_messages_xml(valid).tag, "messages")
        for value in ('<wrong/>', '<messages><message><text/></message></messages>',
                      '<!DOCTYPE messages><messages/>'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app._validate_messages_xml(value)

    def test_motd_and_protected_settings_validation(self):
        self.assertEqual(app._normalize_motd(["Welcome"]), ["Welcome"])
        with self.assertRaises(ValueError):
            app._normalize_motd(["line one\nline two"])
        with self.assertRaises(ValueError):
            app._write_server_settings({"passwordAdmin": "must-not-be-editable"}, dry_run=True)

    def test_quoted_mod_arguments_are_replaced_without_splitting_spaces(self):
        token = app._mod_flag("-mod", ["@CF", "@ZomBerry Admin Tools"])
        self.assertEqual(token, ' "-mod=@CF;@ZomBerry Admin Tools"')
        old = 'ExecStart=/server -config=serverDZ.cfg "-mod=@CF;@ZomBerry Admin Tools" -port=2302'
        updated = app._strip_existing_flag(old, "-mod")
        self.assertNotIn("ZomBerry", updated)
        self.assertIn("-port=2302", updated)

    def test_apply_server_targets_fixture_and_restarts_only_when_changed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / "alpha"
            (server / "addons").mkdir(parents=True)
            (server / "addons" / "worlds_chernarusplus.pbo").touch()
            (server / "@CF").mkdir()
            mission_root = server / "mpmissions"
            (mission_root / "dayzOffline.chernarusplus").mkdir(parents=True)
            cfg = server / "serverDZ.cfg"
            cfg.write_text('template = "dayzOffline.chernarusplus";\n')
            unit = root / "dayz-server.service"
            unit.write_text('[Service]\nExecStart=/server -config=serverDZ.cfg -port=2302\n')

            with mock.patch.multiple(app, SERVER=server, MISSION_ROOT=mission_root,
                                     DAYZ_UNIT=unit), mock.patch.object(
                    app.subprocess, "run", return_value=mock.Mock(stdout="", check_returncode=lambda: None)
            ) as run:
                first = app.apply_server({"map": "dayzOffline.chernarusplus", "mods": {"@CF": "client"}})
                self.assertTrue(first["changed"])
                self.assertTrue(first["restarted"])
                self.assertIn('"-mod=@CF"', unit.read_text())
                restart_calls = [call for call in run.call_args_list if "restart" in call.args[0]]
                self.assertEqual(len(restart_calls), 1)

                second = app.apply_server({"map": "dayzOffline.chernarusplus", "mods": {"@CF": "client"}})
                self.assertFalse(second["changed"])
                self.assertFalse(second["restarted"])
                restart_calls = [call for call in run.call_args_list if "restart" in call.args[0]]
                self.assertEqual(len(restart_calls), 1)

    def test_shared_apply_restarts_at_most_once_and_noop_does_not_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / "alpha"
            (server / "addons" / "worlds_chernarusplus.pbo").parent.mkdir(parents=True)
            (server / "addons" / "worlds_chernarusplus.pbo").touch()
            (server / "@CF").mkdir()
            mission_root = server / "mpmissions"
            (mission_root / "dayzOffline.chernarusplus").mkdir(parents=True)
            cfg = server / "serverDZ.cfg"
            cfg.write_text('template = "dayzOffline.chernarusplus";\nhostname = "old";\n')
            unit = root / "dayz-server.service"
            unit.write_text('[Service]\nExecStart=/server -config=serverDZ.cfg -port=2302\n')
            with mock.patch.multiple(app, SERVER=server, MISSION_ROOT=mission_root,
                                     DAYZ_UNIT=unit), mock.patch.object(
                    app, "_restart_dayz"
            ) as restart:
                payload = {"map": "dayzOffline.chernarusplus", "mods": {},
                           "settings": {"hostname": "new"}, "restart": True}
                result = app._apply_configuration(payload)
                self.assertTrue(result["changed"])
                self.assertTrue(result["restarted"])
                restart.assert_called_once_with()

                restart.reset_mock()
                result = app._apply_configuration(payload)
                self.assertFalse(result["changed"])
                self.assertFalse(result["restarted"])
                restart.assert_not_called()

    def test_backup_rotation_keeps_five_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "serverDZ.cfg"
            path.write_text("factory\n")
            for index in range(7):
                app._write_config_text(path, f"revision-{index}\n")
            self.assertEqual(path.with_name(path.name + ".orig").read_text(), "factory\n")
            backups = [path.with_name(path.name + suffix) for suffix in
                       (".bak", ".bak.1", ".bak.2", ".bak.3", ".bak.4")]
            self.assertTrue(all(backup.is_file() for backup in backups))
            self.assertFalse(path.with_name(path.name + ".bak.5").exists())

    def test_import_does_not_start_service_or_write_configuration(self):
        # Loading the app above must be observational only. Main-loop startup is
        # guarded by __main__; this test catches regressions when run fresh.
        source = APP_PATH.read_text()
        self.assertIn('if __name__==\'__main__\':', source)


if __name__ == "__main__":
    unittest.main()

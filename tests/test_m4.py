"""V3 M4: UI wiring checks (JS is not unit-tested) and demo-fixture end-to-end."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import app
import demo
import provisioning as P
from registry_manager import RegistryManager

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def inline_js():
    return "\n".join(re.findall(r"<script>(.*?)</script>", HTML, re.S))


class UiStatic(unittest.TestCase):
    def test_inline_js_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x.js"
            f.write_text(inline_js(), encoding="utf-8")
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_assets_are_served_by_static_route(self):
        refs = set(re.findall(r"""(?:src|href)=["'](/[^"'#?]+)""", HTML))
        refs |= set(re.findall(r"url\(['\"]?(/[^'\")]+)", HTML))
        refs |= set(re.findall(r"'(/[\w.-]+\.(?:jpg|png|svg|ttf))'", HTML))
        self.assertTrue(refs)
        static = ROOT / "static"
        for ref in refs:
            if ref.startswith("/api/"):
                continue
            self.assertTrue((static / ref.lstrip("/")).is_file(), ref)

    def test_api_paths_are_routed(self):
        src = (ROOT / "app.py").read_text(encoding="utf-8")
        literals = set(re.findall(r"""['"](/api/[A-Za-z0-9_/\-]*)""", HTML))
        self.assertIn("/api/provisioning/catalog", literals)
        self.assertIn("/api/readiness", literals)
        for lit in literals:
            p = lit.rstrip("/")
            if p == "/api/instances":
                self.assertIn("'/api/instances'", src)
            elif p.startswith("/api/provisioning"):
                parts = p.split("/")[3:]
                for part in parts:
                    self.assertIn("'" + part + "'", src, lit)
            else:
                suffix = p[len("/api/"):].split("/")[0]
                self.assertTrue(("'" + suffix + "'") in src, lit)

    def test_wizard_markers_present(self):
        for needle in ("Deploy new game server", "Randomize available set", "mint-approval",
                       "192.168.0.0/21", "idempotency_key", "id=\"logs\"", "Record LAN acceptance",
                       "Login events only", "Show raw", "Auto-refresh"):
            self.assertIn(needle, HTML)


class DemoFixtures(unittest.TestCase):
    def test_catalog_enabled_and_job_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            reg = root / "instances.json"
            inst = demo._build_instance(root, "alpha", "Alpha", "chernarusplus", 2302, 27016)
            reg.write_text(json.dumps({"schema_version": 1, "default_instance_id": "alpha",
                                       "instances": [inst]}))
            manager = RegistryManager(ROOT, reg)
            manager.load()
            config, engine = demo.build_provisioning(root, manager, delay=0)
            catalog = engine.scanner.scan()
            pub = catalog.public
            self.assertEqual(len(pub["installations"]), 1)
            self.assertEqual(len(pub["templates"]), 2)
            self.assertEqual(len(pub["mods"]), 3)
            self.assertEqual(sum(1 for m in pub["mods"] if not m["available"]), 1)
            svc = app.ProvisioningService(config, "", engine, engine.plan_tokens)
            self.assertTrue(svc.enabled)
            tmpl = next(t for t in pub["templates"] if t["deployable_with"])
            req = {"slug": "gamma", "label": "Gamma", "installation_id": pub["installations"][0]["id"],
                   "template_id": tmpl["id"], "mods": [], "ports": {"mode": "auto"}}
            pv = P.preview(config, manager.snapshot.registry, catalog, req, observed=lambda: set(),
                           store=engine.plan_tokens)
            self.assertTrue(pv["ok"], pv["blockers"])
            jreq = {k: req[k] for k in ("slug", "label", "installation_id", "template_id", "mods")}
            jreq["ports"] = {k: pv["ports"][k] for k in ("game_port", "query_port", "rcon_port")}
            job = engine.submit(jreq, idempotency_key="m4-test-0001", plan_token=pv["plan_token"],
                                plan_digest=pv["plan_digest"], catalog_fingerprint=pv["catalog_fingerprint"],
                                approval_token=demo.DEMO_APPROVAL_TOKEN)
            while engine.run_next() is not None:
                pass
            self.assertEqual(engine.get(job["id"])["status"], "succeeded")
            self.assertIn("gamma", manager.snapshot.runtimes)

    def test_demo_logs_show_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            demo.write_demo_logs(Path(tmp))
            import serverlogs
            clean = "\n".join(serverlogs.read_log(Path(tmp), "rpt", 200)["lines"])
            self.assertNotIn("76561198000000001", clean)
            self.assertNotIn("192.168.1.50", clean)
            self.assertIn("[steam64]", clean)
            raw = "\n".join(serverlogs.read_log(Path(tmp), "rpt", 200, raw=True)["lines"])
            self.assertIn("76561198000000001", raw)


if __name__ == "__main__":
    unittest.main()

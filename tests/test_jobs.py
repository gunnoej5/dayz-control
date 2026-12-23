import hashlib
import io
import json
import os
import shlex
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import jobs as J
import provisioning as P
from instances import legacy_registry, load_registry, materialize
from test_provisioning import config_dict, make_world, touch

NO_LISTENERS = lambda: set()
BIG_DISK = lambda p: SimpleNamespace(free=10 ** 12)


class Crash(BaseException):
    """Simulated process death: escapes the engine's own error handling."""


def tree_hash(*dirs):
    digest = hashlib.sha256()
    for top in dirs:
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames.sort()
            for name in sorted(dirnames + filenames):
                path = os.path.join(dirpath, name)
                info = os.lstat(path)
                digest.update(("%s|%o|%d\n" % (path, info.st_mode, info.st_size)).encode())
                if stat.S_ISLNK(info.st_mode):
                    digest.update(os.readlink(path).encode())
                elif stat.S_ISREG(info.st_mode):
                    digest.update(Path(path).read_bytes())
    return digest.hexdigest()


class Env:
    def __init__(self, root, mode="local_token", explicit=True, extra_source=False, **engine_kw):
        self.root = Path(root).resolve()
        make_world(self.root)
        os.chmod(self.root / "installs" / "dz1" / "DayZServer_x64", 0o755)
        touch(self.root / "mods" / "@CF" / "addons" / "cf.pbo", b"c" * 50)
        if extra_source:
            self.add_denied_files()
        (self.root / "inst").mkdir()
        (self.root / "config").mkdir()
        self.registry_path = self.root / "instances.json"
        unit = self.root / "legacy.service"
        unit.write_text("[Service]\nExecStart=/srv/dayz -port=2302\n")
        self.env = {"DAYZ_SERVER_DIR": str(self.root / "srv"), "DAYZ_SERVER_UNIT": str(unit)}
        self.legacy = legacy_registry(self.root, self.env)
        if explicit:
            doc = {"schema_version": 1, "default_instance_id": "legacy",
                   "instances": [materialize(i) for i in self.legacy.instances]}
            self.registry_path.write_text(json.dumps(doc, indent=2) + "\n")
        self.cfg = P.parse_config(config_dict(self.root, target_parent=str(self.root / "inst"),
                                              authorization_mode=mode))
        self.scanner = P.CatalogScanner(self.cfg)
        self.state = self.root / "state"
        self.store = J.JobStore(self.state / "jobs")
        self.approvals = J.ApprovalStore(self.state)
        self.tokens = P.PlanTokenStore()
        self.reloads = []
        self.installer = J.DirUnitInstaller(self.root / "units", lambda: self.reloads.append(1))
        self.engine_kw = engine_kw
        self.engine = self.new_engine()

    def new_engine(self, **over):
        kw = dict(environ=self.env, observed=NO_LISTENERS, disk_usage=BIG_DISK)
        kw.update(self.engine_kw)
        kw.update(over)
        engine = J.ProvisioningEngine(self.cfg, self.scanner, self.store, self.approvals, self.tokens,
                                      self.installer, self.root, self.registry_path, **kw)
        return engine

    def add_denied_files(self):
        r = self.root
        touch(r / "installs" / "dz1" / "addons" / "old.bak", b"bak")
        touch(r / "installs" / "dz1" / "battleye" / "beserver_x64_active_1.cfg", b"RConPassword SOURCESECRET\n")
        touch(r / "installs" / "dz1" / "battleye" / "BEServer_x64.so", b"so")
        touch(r / "installs" / "dz1" / "storage_1" / "data.bin", b"persist")
        touch(r / "installs" / "dz1" / "profiles" / "crash.RPT", b"rpt")
        touch(r / "installs" / "dz1" / "serverDZ.cfg", b"passwordAdmin = \"SOURCESECRET\";")
        touch(r / "templates" / "dayzOffline.chernarusplus" / "db" / "types.xml.orig", b"orig")
        touch(r / "templates" / "dayzOffline.chernarusplus" / "db" / "dump.mdmp", b"dump")
        touch(r / "templates" / "dayzOffline.chernarusplus" / "loadout.json", b"{}")
        touch(r / "mods" / "@CF" / "debug.log", b"log")

    # -- helpers --
    def registry(self):
        return load_registry(self.root, self.registry_path, self.env)

    def sources_hash(self):
        return tree_hash(self.root / "installs", self.root / "templates", self.root / "mods")

    def registry_bytes(self):
        try:
            return self.registry_path.read_bytes()
        except FileNotFoundError:
            return None

    def plan(self, slug="beta", mods=(), ports=None, label="Beta Server", settings=None):
        catalog = self.scanner.scan()
        pub = catalog.public
        inst = pub["installations"][0]["id"]
        tmpl = next(t for t in pub["templates"] if t["name"] == "dayzOffline.chernarusplus")["id"]
        picked = [{"id": next(m for m in pub["mods"] if m["name"] == name)["id"], "role": role} for name, role in mods]
        req = {"slug": slug, "label": label, "installation_id": inst, "template_id": tmpl, "mods": picked,
               "ports": ports or {"mode": "auto"}}
        result = P.preview(self.cfg, self.registry(), catalog, req, observed=NO_LISTENERS, store=self.tokens,
                           disk_usage=BIG_DISK, pending=self.engine.pending_ports())
        assert result["ok"], result["blockers"]
        job_req = {k: req[k] for k in ("slug", "label", "installation_id", "template_id", "mods")}
        job_req["ports"] = {k: result["ports"][k] for k in ("game_port", "query_port", "rcon_port")}
        if settings:
            job_req["settings"] = settings
        return job_req, result

    def deploy(self, slug="beta", key=None, mods=(), secret_inputs=None, engine=None, **plan_kw):
        job_req, result = self.plan(slug, mods, **plan_kw)
        approval, _ = self.approvals.mint(result["plan_digest"])
        engine = engine or self.engine
        job = engine.submit(job_req, idempotency_key=key or ("key-" + slug + "-0001"), plan_token=result["plan_token"],
                            plan_digest=result["plan_digest"], catalog_fingerprint=result["catalog_fingerprint"],
                            approval_token=approval, secret_inputs=secret_inputs)
        job["_approval"], job["_plan_token"] = approval, result["plan_token"]
        return job

    def residue(self):
        left = []
        parent = self.root / "inst"
        left += [n for n in os.listdir(parent)]
        units = self.root / "units"
        if units.exists():
            left += ["unit:" + n for n in os.listdir(units)]
        return left


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.store = J.ApprovalStore(Path(self.tmp.name) / "s", clock=lambda: self.now[0])
        self.digest = "a" * 64

    def tearDown(self):
        self.tmp.cleanup()

    def test_token_is_single_use(self):
        token, _ = self.store.mint(self.digest)
        self.store.consume(token, self.digest)
        with self.assertRaises(J.ApprovalError):
            self.store.consume(token, self.digest)

    def test_token_expires_after_ten_minutes(self):
        token, expires = self.store.mint(self.digest)
        self.assertEqual(expires, 1600.0)
        self.now[0] = 1600.5
        with self.assertRaises(J.ApprovalError):
            self.store.consume(token, self.digest)

    def test_token_bound_to_plan_digest_and_survives_wrong_attempt(self):
        token, _ = self.store.mint(self.digest)
        with self.assertRaises(J.ApprovalError):
            self.store.consume(token, "b" * 64)
        self.store.consume(token, self.digest)

    def test_only_hash_is_stored_and_dir_is_private(self):
        token, _ = self.store.mint(self.digest)
        blob = "".join(p.read_text() for p in self.store.dir.iterdir())
        self.assertNotIn(token, blob)
        self.assertIn(hashlib.sha256(token.encode()).hexdigest(), [p.stem for p in self.store.dir.iterdir()])
        self.assertEqual(stat.S_IMODE(os.stat(self.store.dir).st_mode), 0o700)

    def test_unknown_and_malformed_tokens_rejected(self):
        for bad in (None, "", "short", "x" * 40, 12345):
            with self.subTest(bad=bad), self.assertRaises(J.ApprovalError):
                self.store.consume(bad, self.digest)
        with self.assertRaises(J.ApprovalError):
            self.store.mint("not-a-digest")

    def test_cli_mint_prints_token_once_and_respects_mode(self):
        root = Path(self.tmp.name)
        cfg = root / "p.json"
        cfg.write_text(json.dumps(config_dict(root, authorization_mode="local_token")))
        cfg.chmod(0o600)
        out = io.StringIO()
        code = J.main(["mint-approval", "--plan-digest", self.digest, "--state-root", str(root / "st"),
                       "--config", str(cfg)], project_root=root, out=out)
        self.assertEqual(code, 0)
        token = out.getvalue().strip().splitlines()[-1]
        J.ApprovalStore(root / "st").consume(token, self.digest)
        cfg.write_text(json.dumps(config_dict(root, authorization_mode="disabled")))
        cfg.chmod(0o600)
        out = io.StringIO()
        code = J.main(["mint-approval", "--plan-digest", self.digest, "--state-root", str(root / "st2"),
                       "--config", str(cfg)], project_root=root, out=out)
        self.assertEqual(code, 3)
        self.assertNotIn("apv_", out.getvalue())


class SubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_disabled_mode_refuses_everything(self):
        env = Env(self.root, mode="disabled")
        with self.assertRaises(J.ProvisioningDisabled):
            env.deploy()
        self.assertEqual(env.store.all(), [])
        self.assertEqual(env.residue(), [])

    def test_submit_requires_valid_approval(self):
        env = Env(self.root)
        job_req, result = env.plan()
        common = dict(idempotency_key="key-beta-0001", plan_token=result["plan_token"],
                      plan_digest=result["plan_digest"], catalog_fingerprint=result["catalog_fingerprint"])
        with self.assertRaises(J.ApprovalError):
            env.engine.submit(job_req, approval_token=None, **common)
        wrong, _ = env.approvals.mint("c" * 64)
        with self.assertRaises(J.ApprovalError):
            env.engine.submit(job_req, approval_token=wrong, **common)
        self.assertEqual(env.store.all(), [])

    def test_approval_cannot_be_replayed_for_second_job(self):
        env = Env(self.root)
        job = env.deploy()
        env.engine.run_pending()
        again = dict(env.store.load(job["id"]))
        self.assertEqual(again["status"], "succeeded")
        job_req, result = env.plan("gamma")
        with self.assertRaises(J.ApprovalError):
            env.engine.submit(job_req, idempotency_key="key-gamma-0001", plan_token=result["plan_token"],
                              plan_digest=result["plan_digest"], catalog_fingerprint=result["catalog_fingerprint"],
                              approval_token=job["_approval"])

    def test_duplicate_idempotency_key_returns_existing_job(self):
        env = Env(self.root)
        first = env.deploy(key="same-key-0001")
        second = env.engine.submit({}, idempotency_key="same-key-0001", plan_token="x", plan_digest="d" * 64,
                                   catalog_fingerprint="f", approval_token="nope")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(env.store.all()), 1)
        env.engine.run_pending()
        env.engine.run_pending()
        self.assertEqual(len(env.registry().instances), 2)
        self.assertEqual(len(env.store.all()), 1)

    def test_mismatched_request_fails_validation(self):
        env = Env(self.root)
        job_req, result = env.plan()
        job_req["label"] = "Something else"
        approval, _ = env.approvals.mint(result["plan_digest"])
        env.engine.submit(job_req, idempotency_key="key-beta-0001", plan_token=result["plan_token"],
                          plan_digest=result["plan_digest"], catalog_fingerprint=result["catalog_fingerprint"],
                          approval_token=approval)
        (job,) = env.engine.run_pending()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["phase"], "validate")
        self.assertEqual(env.residue(), [])


class SuccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_ok(self, env, **kw):
        before = env.sources_hash()
        job = env.deploy(**kw)
        (done,) = env.engine.run_pending()
        self.assertEqual(done["status"], "succeeded", done["error"])
        self.assertEqual(env.sources_hash(), before)
        return done

    def test_deploy_creates_registered_stopped_instance(self):
        env = Env(self.root)
        done = self.run_ok(env, mods=[("@CF", "client")])
        reg = env.registry()
        self.assertEqual([i.id for i in reg.instances], ["legacy", "beta"])
        beta = reg.by_id("beta")
        self.assertTrue((beta.server_dir / "serverDZ.cfg").is_file())
        self.assertTrue(beta.unit_file.is_file())
        self.assertEqual(beta.loadout_file.read_text().count("items"), 1)
        self.assertEqual(json.loads(beta.loadout_file.read_text()), {"default": {"items": []}, "players": {}})
        self.assertEqual(env.reloads, [1])
        self.assertEqual(done["phase"], "done")
        self.assertEqual(env.engine.pending_ports(), set())
        self.assertEqual([n for n in os.listdir(env.root / "inst")], ["beta"])

    def test_generated_config_unit_and_secret(self):
        env = Env(self.root)
        self.run_ok(env, mods=[("@CF", "client"), ("@Dep", "server")],
                    secret_inputs={"join_password": "joinpw-1", "admin_password": "adminpw-2"})
        beta = env.registry().by_id("beta")
        cfg = (beta.server_dir / "serverDZ.cfg").read_text()
        self.assertIn("steamQueryPort = %d;" % beta.query_port, cfg)
        self.assertIn('template = "dayzOffline.chernarusplus";', cfg)
        self.assertIn('password = "joinpw-1";', cfg)
        self.assertIn('hostname = "Beta Server [beta]";', cfg)
        be = (beta.server_dir / "battleye" / "BEServer_x64.cfg").read_text()
        secret = beta.rcon_secret_file.read_text().strip()
        self.assertIn("RConPort %d" % beta.rcon_port, be)
        self.assertIn("RConIP 127.0.0.1", be)
        self.assertIn("RConPassword " + secret, be)
        self.assertEqual(len(secret), 32)
        self.assertEqual(stat.S_IMODE(os.stat(beta.rcon_secret_file).st_mode), 0o600)
        self.assertEqual(beta.unit_name, "dayz-server-beta.service")
        words = shlex.split(next(l for l in beta.unit_file.read_text().splitlines() if l.startswith("ExecStart="))[10:])
        self.assertIn("-port=%d" % beta.game_port, words)
        self.assertIn("-mod=@CF", words)
        self.assertIn("-serverMod=@Dep", words)
        self.assertIn("-config=serverDZ.cfg", words)
        self.assertTrue(any(w.startswith("-BEpath=") for w in words))
        self.assertFalse(any(w.startswith("-steamQueryPort") for w in words))
        self.assertTrue(words[0].endswith("DayZServer_x64"))

    def test_secrets_and_tokens_never_in_journal(self):
        env = Env(self.root)
        job = env.deploy(mods=[("@CF", "client")], secret_inputs={"join_password": "joinpw-1", "admin_password": "adminpw-2"})
        env.engine.run_pending()
        beta = env.registry().by_id("beta")
        rcon = beta.rcon_secret_file.read_text().strip()
        blob = "".join(p.read_text() for p in env.store.dir.iterdir())
        for secret in (rcon, "joinpw-1", "adminpw-2", job["_approval"], job["_plan_token"]):
            self.assertNotIn(secret, blob)
        self.assertIn('"has_join_password": true', blob)
        self.assertEqual(stat.S_IMODE(os.stat(env.store.dir).st_mode), 0o700)
        view = J.public_view(env.store.all()[0])
        self.assertNotIn(rcon, json.dumps(view))

    def test_denylist_files_never_copied_and_exec_bit_kept(self):
        env = Env(self.root, extra_source=True)
        self.run_ok(env, mods=[("@CF", "client")])
        beta = env.registry().by_id("beta").server_dir
        names = {os.path.join(d, f)[len(str(beta)):] for d, _, fs in os.walk(beta) for f in fs}
        flat = " ".join(sorted(names))
        for bad in ("old.bak", "beserver_x64_active_1.cfg", "storage_1", "crash.RPT", "types.xml.orig",
                    "dump.mdmp", "debug.log", "loadout.json.example"):
            self.assertNotIn(bad, flat)
        self.assertNotIn("SOURCESECRET", "".join(Path(p).read_text(errors="replace") for p in
                         [beta / "serverDZ.cfg", beta / "battleye" / "BEServer_x64.cfg"]))
        self.assertTrue((beta / "battleye" / "BEServer_x64.so").is_file())
        self.assertFalse((beta / "mpmissions" / "dayzOffline.chernarusplus" / "loadout.json").exists())
        self.assertTrue(os.access(beta / "DayZServer_x64", os.X_OK))
        src = os.stat(self.root / "installs" / "dz1" / "addons" / "ai.pbo")
        dst = os.stat(beta / "addons" / "ai.pbo")
        self.assertNotEqual((src.st_dev, src.st_ino), (dst.st_dev, dst.st_ino))
        self.assertEqual(dst.st_nlink, 1)
        self.assertTrue((beta / "keys" / "cf.bikey").is_file())
        self.assertTrue((beta / "@CF" / "addons" / "cf.pbo").is_file())

    def test_unselected_mods_and_templates_not_copied(self):
        env = Env(self.root)
        self.run_ok(env)
        beta = env.registry().by_id("beta").server_dir
        self.assertEqual(os.listdir(beta / "mpmissions"), ["dayzOffline.chernarusplus"])
        self.assertFalse((beta / "@CF").exists())

    def test_symlinked_mod_is_copied_as_real_content(self):
        env = Env(self.root)
        store = self.root / "mods" / "store" / "@Linked"
        touch(store / "addons" / "l.pbo", b"linked")
        touch(store / "keys" / "l.bikey")
        os.symlink(store, self.root / "mods" / "@Linked")
        self.run_ok(env, mods=[("@Linked", "client")])
        beta = env.registry().by_id("beta").server_dir
        copied = beta / "@Linked"
        self.assertFalse(copied.is_symlink())
        self.assertFalse((copied / "addons").is_symlink())
        self.assertEqual((copied / "addons" / "l.pbo").read_bytes(), b"linked")
        self.assertFalse((copied / "addons" / "l.pbo").is_symlink())

    def test_registry_merge_preserves_legacy_entry_when_no_registry_exists(self):
        env = Env(self.root, explicit=False)
        self.assertFalse(env.registry_path.exists())
        self.run_ok(env)
        doc = json.loads(env.registry_path.read_text())
        self.assertEqual(doc["instances"][0], materialize(env.legacy.instances[0]))
        self.assertEqual(doc["default_instance_id"], "legacy")
        reg = load_registry(self.root, env.registry_path, {})
        self.assertTrue(reg.by_id("legacy").legacy)
        self.assertIsNone(reg.by_id("legacy").query_port)
        self.assertEqual(len(reg.instances), 2)

    def test_registry_merge_keeps_existing_rows_and_backs_up(self):
        env = Env(self.root)
        old = env.registry_bytes()
        self.run_ok(env)
        doc = json.loads(env.registry_path.read_text())
        self.assertEqual(doc["instances"][0], json.loads(old)["instances"][0])
        backups = [p for p in self.root.glob("instances.json.bak-*")]
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old)

    def test_progress_reports_observed_bytes(self):
        env = Env(self.root)
        done = self.run_ok(env)
        prog = done["progress"]
        self.assertGreater(prog["bytes_total"], 0)
        self.assertEqual(prog["bytes_copied"], prog["bytes_total"])
        self.assertEqual(prog["files_copied"], prog["files_total"])

    def test_existing_target_or_unit_is_never_overwritten(self):
        env = Env(self.root)
        (self.root / "inst" / "beta").mkdir()
        (self.root / "inst" / "beta" / "keep.txt").write_text("mine")
        env.deploy()
        (job,) = env.engine.run_pending()
        self.assertEqual(job["status"], "failed")
        self.assertEqual((self.root / "inst" / "beta" / "keep.txt").read_text(), "mine")
        env2 = Env(Path(tempfile.mkdtemp(dir=self.root)))
        (env2.root / "units").mkdir()
        (env2.root / "units" / "dayz-server-beta.service").write_text("existing")
        env2.deploy()
        (job,) = env2.engine.run_pending()
        self.assertEqual(job["status"], "failed")
        self.assertEqual((env2.root / "units" / "dayz-server-beta.service").read_text(), "existing")
        self.assertEqual([n for n in os.listdir(env2.root / "inst")], [])


class FailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def fresh(self, n, **kw):
        sub = self.root / ("env%s" % n)
        sub.mkdir()
        return Env(sub, **kw)

    def assert_rolled_back(self, env, src_hash, reg_bytes, job):
        self.assertEqual(job["status"], "failed")
        self.assertTrue(job["cleaned"])
        self.assertEqual(env.sources_hash(), src_hash)
        self.assertEqual(env.registry_bytes(), reg_bytes)
        self.assertEqual(env.residue(), [])
        self.assertEqual(env.engine.pending_ports(), set())
        self.assertEqual(env.store.all()[0]["owned_artifacts"], [])

    def test_failure_after_every_phase_rolls_back(self):
        for index, phase in enumerate(J.PHASES):
            with self.subTest(phase=phase):
                def boom(name, target=phase):
                    if name == target:
                        raise RuntimeError("injected failure /secret/path hunter2")
                env = self.fresh("f%d" % index, extra_source=True, fault_hook=boom)
                src, reg = env.sources_hash(), env.registry_bytes()
                env.deploy(mods=[("@CF", "client")], secret_inputs={"join_password": "hunter2"})
                (job,) = env.engine.run_pending()
                if phase == "register":
                    self.assertEqual(job["status"], "succeeded")  # committed: finish, never undo
                    self.assertIn("beta", [i.id for i in env.registry().instances])
                    self.assertEqual(env.sources_hash(), src)
                    continue
                self.assert_rolled_back(env, src, reg, job)
                self.assertNotIn("hunter2", job["error"])
                self.assertNotIn("/secret", job["error"])
                self.assertEqual(len(env.registry().instances), 1)

    def test_crash_after_every_phase_is_reconciled(self):
        for index, phase in enumerate(J.PHASES):
            with self.subTest(phase=phase):
                def die(name, target=phase):
                    if name == target:
                        raise Crash()
                env = self.fresh("c%d" % index, fault_hook=die)
                src, reg = env.sources_hash(), env.registry_bytes()
                env.deploy(mods=[("@CF", "client")])
                with self.assertRaises(Crash):
                    env.engine.run_pending()
                self.assertEqual(env.store.all()[0]["status"], "running")
                if phase not in ("validate", "preflight"):
                    self.assertTrue(env.engine.pending_ports() or phase == "register")
                recovered = env.new_engine(fault_hook=None)
                touched = recovered.reconcile_all()
                self.assertEqual(len(touched), 1)
                job = env.store.all()[0]
                self.assertEqual(env.sources_hash(), src)
                self.assertEqual(recovered.pending_ports(), set())
                if phase == "register":
                    self.assertEqual(job["status"], "succeeded")
                    self.assertIn("beta", [i.id for i in env.registry().instances])
                else:
                    self.assertEqual(job["status"], "failed")
                    self.assertEqual(env.registry_bytes(), reg)
                    self.assertEqual(env.residue(), [])
                self.assertEqual(recovered.reconcile_all(), [])  # idempotent

    def test_crash_mid_copy_leaves_no_residue_after_reconcile(self):
        calls = []

        def crashing(src, dst):
            calls.append(1)
            if len(calls) == 4:
                raise Crash()
            return J.copy_file_reflink(src, dst)

        env = self.fresh("mc", copier=crashing)
        src = env.sources_hash()
        env.deploy()
        with self.assertRaises(Crash):
            env.engine.run_pending()
        self.assertTrue(any(n.startswith(".staging-") for n in os.listdir(env.root / "inst")))
        env.new_engine(copier=J.copy_file_reflink).reconcile_all()
        self.assertEqual(env.residue(), [])
        self.assertEqual(env.sources_hash(), src)

    def test_cancel_mid_copy_rolls_back(self):
        box = {}
        calls = []

        def cancelling(src, dst):
            calls.append(1)
            if len(calls) == 3:
                box["engine"].cancel(box["job"])
            return J.copy_file_reflink(src, dst)

        env = self.fresh("cx", copier=cancelling, extra_source=True)
        box["engine"] = env.engine
        src, reg = env.sources_hash(), env.registry_bytes()
        job = env.deploy(mods=[("@CF", "client")])
        box["job"] = job["id"]
        (done,) = env.engine.run_pending()
        self.assertEqual(done["status"], "cancelled")
        self.assertTrue(done["cleaned"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(env.sources_hash(), src)
        self.assertEqual(env.registry_bytes(), reg)
        self.assertEqual(env.residue(), [])
        self.assertEqual(env.engine.pending_ports(), set())

    def test_cancel_queued_job_never_runs(self):
        env = self.fresh("cq")
        job = env.deploy()
        self.assertEqual(env.engine.cancel(job["id"])["status"], "cancelled")
        self.assertEqual(env.engine.run_pending(), [])
        self.assertEqual(env.residue(), [])

    def test_catalog_drift_before_submit_fails_validation(self):
        env = self.fresh("d1")
        job = env.deploy()
        touch(env.root / "installs" / "dz1" / "addons" / "ai.pbo", b"changed" * 40)
        src = env.sources_hash()
        (done,) = env.engine.run_pending()
        self.assertEqual(done["status"], "failed")
        self.assertEqual(env.sources_hash(), src)
        self.assertEqual(env.residue(), [])

    def test_catalog_drift_fails_preflight(self):
        def mutate(name):
            if name == "validate":
                touch(env.root / "installs" / "dz1" / "addons" / "ai.pbo", b"changed" * 40)
        env = self.fresh("d2", fault_hook=mutate)
        env.deploy()
        (done,) = env.engine.run_pending()
        self.assertEqual((done["status"], done["phase"]), ("failed", "preflight"))
        self.assertIn("catalog changed", done["error"])
        self.assertEqual(env.residue(), [])

    def test_source_changing_mid_copy_fails_without_publishing(self):
        calls = []

        def changing(src, dst):
            calls.append(1)
            out = J.copy_file_reflink(src, dst)
            if len(calls) == 2:
                with open(src, "ab") as handle:
                    handle.write(b"more")
            return out

        env = self.fresh("d3", copier=changing)
        env.deploy()
        (done,) = env.engine.run_pending()
        self.assertEqual((done["status"], done["phase"]), ("failed", "copy"))
        self.assertIn("changed during copy", done["error"])
        self.assertEqual(env.residue(), [])

    def test_insufficient_disk_fails_preflight(self):
        env = self.fresh("d4", disk_usage=lambda p: SimpleNamespace(free=10))
        job_req, result = env.plan()
        approval, _ = env.approvals.mint(result["plan_digest"])
        env.engine.submit(job_req, idempotency_key="key-beta-0001", plan_token=result["plan_token"],
                          plan_digest=result["plan_digest"], catalog_fingerprint=result["catalog_fingerprint"],
                          approval_token=approval)
        (done,) = env.engine.run_pending()
        self.assertEqual((done["status"], done["phase"]), ("failed", "preflight"))
        self.assertEqual(env.residue(), [])

    def test_external_registry_edit_before_register_is_not_clobbered(self):
        def edit(name):
            if name == "install_unit":
                env.registry_path.write_bytes(env.registry_path.read_bytes() + b"\n")
        env = self.fresh("r1", fault_hook=edit)
        env.deploy()
        (done,) = env.engine.run_pending()
        self.assertEqual(done["status"], "failed")
        self.assertIn("Registry changed", done["error"])
        self.assertTrue(env.registry_bytes().endswith(b"\n\n"))
        self.assertEqual(len(env.registry().instances), 1)
        self.assertEqual(env.residue(), [])

    def test_external_registry_edit_during_merge_is_conflict(self):
        def edit():
            env.registry_path.write_bytes(env.registry_path.read_bytes() + b" ")
        env = self.fresh("r2", registry_hook=edit)
        env.deploy()
        (done,) = env.engine.run_pending()
        self.assertEqual(done["status"], "failed")
        self.assertIn("Registry changed", done["error"])
        self.assertEqual(len(env.registry().instances), 1)
        self.assertEqual(env.residue(), [])

    def test_crashed_job_reservation_blocks_ports_until_reconciled(self):
        def die(name):
            if name == "reserve":
                raise Crash()
        env = self.fresh("p1", fault_hook=die)
        env.deploy("beta")
        with self.assertRaises(Crash):
            env.engine.run_pending()
        held = env.engine.pending_ports()
        self.assertTrue(held)
        job_req, result = env.plan("gamma")
        self.assertTrue(held.isdisjoint({result["ports"]["game_port"], result["ports"]["query_port"],
                                         result["ports"]["rcon_port"]}))
        env.new_engine().reconcile_all()
        self.assertEqual(env.engine.pending_ports(), set())

    def test_retry_after_failure_reuses_job_and_creates_one_instance(self):
        state = {"fail": True}

        def flaky(name):
            if name == "copy" and state["fail"]:
                raise RuntimeError("disk hiccup")
        env = self.fresh("rt", fault_hook=flaky)
        job = env.deploy(mods=[])
        (done,) = env.engine.run_pending()
        self.assertEqual(done["status"], "failed")
        state["fail"] = False
        job_req, result = env.plan("beta")
        approval, _ = env.approvals.mint(done["plan_digest"])
        # the old plan token was consumed; mint a fresh preview bound to the same digest
        env.engine.retry(done["id"], plan_token=result["plan_token"], approval_token=approval)
        self.assertEqual(done["plan_digest"], result["plan_digest"])
        (again,) = env.engine.run_pending()
        self.assertEqual(again["status"], "succeeded")
        self.assertEqual(again["id"], done["id"])
        self.assertEqual([i.id for i in env.registry().instances], ["legacy", "beta"])
        self.assertEqual(env.reloads, [1])


if __name__ == "__main__":
    unittest.main()

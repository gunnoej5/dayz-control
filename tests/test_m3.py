import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import a2s
import app
import serverlogs
from instances import InstanceRegistry, load_registry
from jobs import RegistryConflict
from registry_manager import RegistryManager
from tests.test_instances import entry, write_registry
from tests.test_jobs import Env

SAME = {'X-DayZ-Control': '1', 'Origin': 'http://fishtank:9797', 'Host': 'fishtank:9797'}


class Harness(app.Handler):
    def __init__(self, path, body=None, headers=None):
        self.path = path
        payload = b'' if body is None else json.dumps(body).encode()
        self.rfile = io.BytesIO(payload)
        self.wfile = io.BytesIO()
        self.headers = dict(headers or {})
        self.headers.setdefault('Content-Length', str(len(payload)))
        self.status = None
        self.response_headers = {}

    def send_response(self, status, message=None): self.status = status
    def send_header(self, key, value): self.response_headers[key] = value
    def end_headers(self): pass
    def result(self): return json.loads(self.wfile.getvalue())


def get(path, headers=None):
    h = Harness(path, headers=headers); h.do_GET(); return h


def post(path, body, headers=SAME):
    h = Harness(path, body=body, headers=headers); h.do_POST(); return h


class FakeService:
    def __init__(self, show='ActiveState=inactive\nSubState=dead\nMainPID=0\n'):
        self.calls = []; self.show = show

    def run(self, config, action):
        self.calls.append(action)
        return mock.Mock(stdout=self.show if action == 'show' else '')


def make_rows(root, ids=('alpha', 'beta'), base=2302):
    rows = []
    for i, name in enumerate(ids):
        row = entry(name, name, base + 100 * i)
        row['server_dir'] = str(root / name / 'server')
        row['profiles_dir'] = str(root / name / 'profiles')
        row['loadout_file'] = str(root / name / 'control' / 'loadout.json')
        row['unit_file'] = str(root / 'units' / row['unit_name'])
        row['rcon_secret_file'] = str(root / name / 'profiles' / 'rcon.secret')
        rows.append(row)
    return rows


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / 'instances.json'
        write_registry(self.path, make_rows(self.root))
        self.manager = RegistryManager(self.root, self.path, {})
        self.manager.load()

    def tearDown(self): self.temp.cleanup()

    def patched(self, manager=None, provisioning=None, **extra):
        manager = manager or self.manager
        snap = manager.snapshot
        return mock.patch.multiple(app, MANAGER=manager, REGISTRY=snap.registry, RUNTIMES=snap.runtimes,
                                   DEFAULT_RUNTIME=snap.default_runtime,
                                   PROVISIONING=provisioning or app.ProvisioningService(reason='not configured'),
                                   **extra)


class RegistryManagerTests(Base):
    def test_reload_preserves_existing_runtimes_and_adds_new(self):
        before = self.manager.snapshot
        alpha, beta = before.runtimes['alpha'], before.runtimes['beta']
        lock = alpha.mutation_lock
        write_registry(self.path, make_rows(self.root, ('alpha', 'beta', 'gamma')))
        after = self.manager.reload()
        self.assertIs(after.runtimes['alpha'], alpha)
        self.assertIs(after.runtimes['beta'], beta)
        self.assertIs(after.runtimes['alpha'].mutation_lock, lock)
        self.assertIn('gamma', after.runtimes)
        self.assertEqual(after.registry.default_instance_id, 'alpha')
        self.assertIs(after.default_runtime, alpha)

    def test_changed_config_gets_fresh_runtime_unchanged_kept(self):
        beta = self.manager.get('beta')
        rows = make_rows(self.root); rows[0]['label'] = 'Renamed'
        write_registry(self.path, rows)
        self.manager.reload()
        self.assertIs(self.manager.get('beta'), beta)
        self.assertEqual(self.manager.get('alpha').config.label, 'Renamed')

    def test_invalid_registry_reload_leaves_state_untouched(self):
        snap = self.manager.snapshot
        self.path.write_text('{not json')
        with self.assertRaises(Exception):
            self.manager.reload()
        self.assertIs(self.manager.snapshot, snap)

    def test_external_edit_during_load_is_a_conflict(self):
        def meddling_loader(root, path, env):
            registry = load_registry(root, path, env)
            write_registry(path, make_rows(self.root, ('alpha', 'beta', 'delta')))
            return registry
        manager = RegistryManager(self.root, self.path, {}, loader=meddling_loader)
        with self.assertRaises(RegistryConflict):
            manager.load()

    def test_expected_revision_mismatch_is_conflict(self):
        with self.assertRaises(RegistryConflict):
            self.manager.reload(expected_revision='0' * 64)

    def test_on_swap_publishes_snapshot_and_fleet_matches(self):
        seen = []
        manager = RegistryManager(self.root, self.path, {}, on_swap=seen.append)
        manager.load(); manager.reload()
        self.assertEqual(len(seen), 2)
        default, runtimes = manager.fleet()
        self.assertEqual(default, 'alpha')
        self.assertEqual([r.config.id for r in runtimes], ['alpha', 'beta'])


class GlobalRouteTests(Base):
    def test_disabled_catalog_and_writes(self):
        for ids in (('alpha',), ('alpha', 'beta')):
            write_registry(self.path, make_rows(self.root, ids)); self.manager.reload()
            with self.subTest(size=len(ids)), self.patched():
                h = get('/api/provisioning/catalog')
                self.assertEqual(h.status, 200)
                body = h.result()
                self.assertFalse(body['enabled']); self.assertTrue(body['reason'])
                for path, payload in (('/api/provisioning/preview', {'request': {}}),
                                      ('/api/provisioning/jobs', {'idempotency_key': 'k' * 10}),
                                      ('/api/provisioning/jobs/' + 'a' * 24 + '/cancel', {'x': 1})):
                    h = post(path, payload)
                    self.assertEqual(h.status, 503, path)
                    self.assertEqual(h.result()['code'], 'provisioning_disabled')
                self.assertEqual(get('/api/provisioning/jobs').status, 503)

    def test_unknown_provisioning_routes_404_never_legacy_fallback(self):
        for ids in (('alpha',), ('alpha', 'beta')):
            write_registry(self.path, make_rows(self.root, ids)); self.manager.reload()
            with self.subTest(size=len(ids)), self.patched():
                for path in ('/api/provisioning', '/api/provisioning/bogus', '/api/provisioning/jobs/x/y/z'):
                    h = get(path)
                    self.assertEqual(h.status, 404, path)
                    self.assertNotEqual(h.result().get('code'), 'instance_required')
                    h = post(path, {'a': 1})
                    self.assertEqual(h.status, 404, path)

    def test_post_requires_same_origin_header_and_bounded_body(self):
        with self.patched():
            self.assertEqual(post('/api/provisioning/preview', {}, headers={}).status, 403)
            self.assertEqual(post('/api/provisioning/preview', {}, headers={**SAME, 'Origin': 'http://evil'}).status, 403)
            h = Harness('/api/provisioning/preview', body={}, headers={**SAME, 'Content-Length': str(200000)})
            h.do_POST()
            self.assertEqual(h.status, 413)

    def test_enabled_flow_preview_submit_idempotent_and_runtime_refresh(self):
        env = Env(self.temp.name + '/env')
        manager = RegistryManager(env.root, env.registry_path, env.env)
        manager.load()
        legacy_rt = manager.get('legacy')
        engine = env.new_engine(manager=manager)
        svc = app.ProvisioningService(env.cfg, '', engine, env.tokens)
        with self.patched(manager=manager, provisioning=svc):
            cat = get('/api/provisioning/catalog').result()
            self.assertTrue(cat['enabled']); self.assertTrue(cat['catalog_fingerprint'])
            req, preview = env.plan('beta')
            self.assertTrue(preview['plan_token'])
            approval, _ = env.approvals.mint(preview['plan_digest'])
            body = {'plan_token': preview['plan_token'], 'approval_token': approval,
                    'idempotency_key': 'idem-key-0001', 'request': req}
            h = post('/api/provisioning/jobs', body)
            self.assertEqual(h.status, 202, h.wfile.getvalue())
            job = h.result()
            again = post('/api/provisioning/jobs', body)
            self.assertEqual(again.status, 202)
            self.assertEqual(again.result()['id'], job['id'])
            engine.run_pending()
            fetched = get('/api/provisioning/jobs/' + job['id']).result()
            self.assertEqual(fetched['status'], 'succeeded')
            self.assertIn(job['id'], [j['id'] for j in get('/api/provisioning/jobs').result()['jobs']])
            self.assertIsNotNone(manager.get('beta'))
            self.assertIs(manager.get('legacy'), legacy_rt)
            self.assertEqual(manager.snapshot.registry.default_instance_id, 'legacy')
            self.assertEqual(post('/api/provisioning/jobs/' + job['id'] + '/cancel', {'x': 1}).status, 200)

    def test_submit_without_valid_plan_token_creates_nothing(self):
        env = Env(self.temp.name + '/env')
        engine = env.new_engine()
        svc = app.ProvisioningService(env.cfg, '', engine, env.tokens)
        with self.patched(provisioning=svc):
            h = post('/api/provisioning/jobs', {'plan_token': 'nope', 'approval_token': 'x' * 12,
                                                'idempotency_key': 'idem-key-0002', 'request': {'slug': 'beta'}})
            self.assertEqual(h.status, 403)
        self.assertEqual(engine.store.all(), [])

    def test_worker_and_reconcile_are_explicit_and_guarded(self):
        engine = mock.Mock(); engine.reconcile_all.return_value = ['j1']
        svc = app.ProvisioningService(mock.Mock(writes_enabled=True), '', engine, None)
        with mock.patch.object(app, 'PROVISIONING', svc):
            self.assertEqual(engine.start.call_count, 0)     # nothing spawned implicitly
            self.assertEqual(app.startup_provisioning(), ['j1'])
            engine.start.assert_called_once()
        with mock.patch.object(app, 'PROVISIONING', app.ProvisioningService(reason='off')):
            self.assertEqual(app.startup_provisioning(), [])
            self.assertFalse(app.start_worker())


class StartPreflightTests(Base):
    def run_start(self, rows, owner):
        service = FakeService('ActiveState=inactive\nSubState=dead\nMainPID=0\n')
        ctx = self.manager.get('alpha'); ctx.service = service
        with self.patched(LISTENER_PROBE=lambda: rows, PROC_OWNER=lambda pid, unit, main: owner):
            h = post('/api/instances/alpha/start', {'confirm_instance_id': 'alpha'})
        return h, service

    def test_foreign_listener_fails_closed_and_nothing_started(self):
        h, service = self.run_start([('udp', 2304, 999)], owner=False)
        self.assertEqual(h.status, 409)
        self.assertEqual(h.result()['code'], 'port_conflict')
        self.assertNotIn('start', service.calls)

    def test_unknown_owner_is_ambiguous_and_blocks(self):
        h, service = self.run_start([('udp', 22302, None)], owner=True)
        self.assertEqual(h.status, 409); self.assertNotIn('start', service.calls)

    def test_no_listeners_proceeds_and_reports_selected_vs_observed(self):
        h, service = self.run_start([('udp', 5000, 1)], owner=False)
        self.assertEqual(h.status, 200, h.wfile.getvalue())
        body = h.result()
        self.assertIn('start', service.calls)
        self.assertEqual(body['selected_ports']['query_udp_port'], 22302)
        self.assertEqual(body['observed_sockets'], [])
        self.assertIsNone(body['mission_ready'])

    def test_own_listener_is_not_a_conflict(self):
        h, service = self.run_start([('udp', 2302, 4242)], owner=True)
        self.assertEqual(h.status, 200)
        self.assertTrue(h.result()['observed_sockets'][0]['owned_by_instance'])

    def test_probe_failure_refuses_start(self):
        import listeners
        service = FakeService(); self.manager.get('alpha').service = service
        def boom(): raise listeners.ListenerError('x')
        with self.patched(LISTENER_PROBE=boom):
            h = post('/api/instances/alpha/start', {'confirm_instance_id': 'alpha'})
        self.assertEqual(h.status, 503); self.assertNotIn('start', service.calls)

    def test_start_requires_confirmation_of_target(self):
        with self.patched():
            h = post('/api/instances/alpha/start', {'confirm_instance_id': 'beta'})
        self.assertEqual(h.status, 400)


def info_packet(name='Alpha Server', map_name='chernarusplus', players=3, max_players=10):
    body = (b'\xff\xff\xff\xffI\x11' + name.encode() + b'\0' + map_name.encode() + b'\0dayz\0DayZ\0'
            + bytes([0x00, 0x00, players, max_players, 0]) + b'dl\x00\x01' + b'1.28.0\0')
    return body


class FakeResponder:
    def __init__(self, mode, name='Alpha Server'):
        self.mode, self.name, self.requests = mode, name, []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0)); self.sock.settimeout(2)
        self.port = self.sock.getsockname()[1]
        self.stop = False
        self.thread = threading.Thread(target=self.loop, daemon=True); self.thread.start()

    def loop(self):
        challenge = b'\x01\x02\x03\x04'
        while not self.stop:
            try: data, addr = self.sock.recvfrom(2048)
            except OSError: continue
            self.requests.append(data)
            if self.mode == 'silent': continue
            if self.mode == 'truncated':
                self.sock.sendto(info_packet(self.name)[:12], addr); continue
            if self.mode == 'garbage':
                self.sock.sendto(b'hello', addr); continue
            if self.mode == 'challenge' and not data.endswith(challenge):
                self.sock.sendto(b'\xff\xff\xff\xffA' + challenge, addr); continue
            self.sock.sendto(info_packet(self.name), addr)

    def close(self):
        self.stop = True; self.sock.close()


class A2STests(unittest.TestCase):
    def query(self, mode, expected='Alpha Server', name='Alpha Server', timeout=1.0):
        responder = FakeResponder(mode, name)
        try:
            return a2s.query_info('127.0.0.1', responder.port, timeout=timeout, expected_name=expected), responder
        finally:
            responder.close()

    def test_direct_reply_verified_with_parsed_fields(self):
        result, _ = self.query('direct')
        self.assertTrue(result['verified'])
        info = result['info']
        self.assertEqual((info['name'], info['map'], info['folder'], info['game']),
                         ('Alpha Server', 'chernarusplus', 'dayz', 'DayZ'))
        self.assertEqual((info['players'], info['max_players'], info['version']), (3, 10, '1.28.0'))

    def test_challenge_is_answered_with_challenge_appended(self):
        result, responder = self.query('challenge')
        self.assertTrue(result['verified'])
        self.assertEqual(len(responder.requests), 2)
        self.assertTrue(responder.requests[1].endswith(b'\x01\x02\x03\x04'))

    def test_truncated_reply_unverified(self):
        result, _ = self.query('truncated')
        self.assertFalse(result['verified']); self.assertEqual(result['reason'], 'malformed_reply')

    def test_garbage_reply_unverified(self):
        self.assertFalse(self.query('garbage')[0]['verified'])

    def test_wrong_name_unverified(self):
        result, _ = self.query('direct', expected='Beta Server')
        self.assertFalse(result['verified']); self.assertEqual(result['reason'], 'identity_mismatch')

    def test_timeout_is_unverified_not_success(self):
        started = time.monotonic()
        result, _ = self.query('silent', timeout=0.3)
        self.assertFalse(result['verified']); self.assertEqual(result['reason'], 'timeout')
        self.assertLess(time.monotonic() - started, 2)

    def test_invalid_port_unverified(self):
        self.assertFalse(a2s.query_info('127.0.0.1', None)['verified'])

    def test_parse_info_rejects_truncated_packets(self):
        packet = info_packet()
        for cut in range(0, len(packet) - 8):
            with self.assertRaises(a2s.A2SError):
                a2s.parse_info(packet[:cut])


class ReadinessTests(Base):
    def setUp(self):
        super().setUp()
        self.ctx = self.manager.get('alpha')
        self.ctx.config.profiles_dir.mkdir(parents=True)

    def ready(self, query):
        self.ctx.service = FakeService('ActiveState=active\nSubState=running\nMainPID=321\n')
        with self.patched(A2S_QUERY=query, PROC_ALIVE=lambda pid: True):
            h = get('/api/instances/alpha/readiness')
        self.assertEqual(h.status, 200); return h.result()

    def test_each_state_separate_and_mission_marker_found(self):
        (self.ctx.config.profiles_dir / 'a.RPT').write_text('boot\n12:00 Mission read.\n')
        body = self.ready(lambda h, p, **k: {'verified': True, 'reason': 'ok', 'info': {'name': 'X', 'map': 'm', 'players': 0, 'max_players': 10, 'version': '1'}})
        self.assertTrue(body['service_active']['ok']); self.assertTrue(body['process_running']['ok'])
        self.assertTrue(body['mission_ready']['ok']); self.assertTrue(body['query_reachable_local']['ok'])
        self.assertIn('LAN', body['query_reachable_local']['note'])

    def test_timeout_and_missing_marker_stay_unverified(self):
        (self.ctx.config.profiles_dir / 'a.RPT').write_text('booting only\n')
        body = self.ready(lambda h, p, **k: {'verified': False, 'reason': 'timeout', 'info': None})
        self.assertIsNone(body['query_reachable_local']['ok'])
        self.assertIsNone(body['mission_ready']['ok'])

    def test_script_failure_marks_mission_not_ready(self):
        (self.ctx.config.profiles_dir / 'a.RPT').write_text("SCRIPT    (E): Can't compile init.c\n")
        body = self.ready(lambda h, p, **k: {'verified': False, 'reason': 'timeout', 'info': None})
        self.assertIs(body['mission_ready']['ok'], False)
        self.assertTrue(body['mission_ready']['failures'])

    def test_service_state_unavailable_is_unverified(self):
        class Broken:
            def run(self, *a): raise RuntimeError('x')
        self.ctx.service = Broken()
        with self.patched(A2S_QUERY=lambda *a, **k: {'verified': False, 'reason': 'timeout', 'info': None}):
            body = get('/api/instances/alpha/readiness').result()
        self.assertIsNone(body['service_active']['ok']); self.assertIsNone(body['process_running']['ok'])


class LogsTests(Base):
    def setUp(self):
        super().setUp()
        self.profiles = self.manager.get('alpha').config.profiles_dir
        self.profiles.mkdir(parents=True)

    def write(self, name, text, mtime):
        path = self.profiles / name
        path.write_text(text); os.utime(path, (mtime, mtime)); return path

    def logs(self, query, headers=None):
        with self.patched():
            return get('/api/instances/alpha/logs?' + query, headers)

    def test_newest_file_per_kind_selected(self):
        self.write('old.RPT', 'old line\n', 1000); self.write('new.RPT', 'new line\n', 2000)
        self.write('script_1.log', 's\n', 1); self.write('error_1.log', 'e\n', 1)
        self.write('x.ADM', 'adm\n', 1); self.write('server_console.log', 'con\n', 1)
        for kind, text in (('rpt', 'new line'), ('script', 's'), ('error', 'e'), ('adm', 'adm'), ('console', 'con')):
            body = self.logs('file=' + kind).result()
            self.assertEqual(body['lines'], [text], kind)
        self.assertEqual(self.logs('file=rpt').result()['name'], 'new.RPT')

    def test_tail_bound_and_validation(self):
        self.write('a.RPT', ''.join('line %d\n' % i for i in range(3000)), 5)
        self.assertEqual(len(self.logs('file=rpt').result()['lines']), 200)
        body = self.logs('file=rpt&tail=2000').result()
        self.assertEqual(len(body['lines']), 2000); self.assertEqual(body['lines'][-1], 'line 2999')
        self.assertEqual(self.logs('file=rpt&tail=2001').status, 400)
        self.assertEqual(self.logs('file=rpt&tail=0').status, 400)
        self.assertEqual(self.logs('file=rpt&tail=abc').status, 400)

    def test_large_file_read_is_byte_bounded(self):
        self.write('big.RPT', ('x' * 99 + '\n') * 40000 + 'LAST\n', 5)
        body = self.logs('file=rpt&tail=2000').result()
        self.assertTrue(body['truncated']); self.assertEqual(body['lines'][-1], 'LAST')

    def test_sanitization_and_raw_requires_header(self):
        line = ('Player "A" (76561198012345678) uid AbCdEfGhIjKlMnOpQrStUv== from 192.168.1.50:2304 '
                'has connected\n')
        self.write('a.RPT', line, 5)
        clean = self.logs('file=rpt').result()
        text = clean['lines'][0]
        for secret in ('76561198012345678', 'AbCdEfGhIjKlMnOpQrStUv', '192.168.1.50'):
            self.assertNotIn(secret, text)
        self.assertIn('[ip]:2304', text); self.assertTrue(clean['sanitized'])
        denied = self.logs('file=rpt&raw=1')
        self.assertEqual(denied.status, 403)
        raw = self.logs('file=rpt&raw=1', headers=SAME).result()
        self.assertIn('76561198012345678', raw['lines'][0]); self.assertFalse(raw['sanitized'])

    def test_path_parameters_and_traversal_rejected(self):
        (self.root / 'secret.RPT').write_text('top secret')
        for query in ('file=../secret.RPT', 'file=/etc/passwd', 'file=rpt&path=/etc/passwd',
                      'file=rpt&name=../x', 'file=..%2Fsecret'):
            self.assertEqual(self.logs(query).status, 400, query)

    def test_symlinked_log_is_ignored(self):
        outside = self.root / 'outside.RPT'; outside.write_text('outside\n')
        os.symlink(outside, self.profiles / 'link.RPT')
        body = self.logs('file=rpt').result()
        self.assertFalse(body['available'])

    def test_login_events_and_filter(self):
        self.write('a.RPT', 'noise\n12:00 StateMachine: WaitAuthPlayerLoginState\nmore noise\n'
                            '12:01 Player has connected\n12:02 kicked from server\n', 5)
        full = self.logs('file=rpt').result()
        self.assertEqual(len(full['login_events']), 3); self.assertEqual(len(full['lines']), 5)
        only = self.logs('file=rpt&filter=login').result()
        self.assertEqual(len(only['lines']), 3)
        self.assertEqual(self.logs('file=rpt&filter=other').status, 400)

    def test_missing_log_reports_unavailable(self):
        body = self.logs('file=adm').result()
        self.assertFalse(body['available']); self.assertEqual(body['lines'], [])


class LanAcceptanceTests(Base):
    def test_recorded_as_operator_reported_and_visible_in_summaries(self):
        ctx = self.manager.get('alpha')
        with self.patched():
            h = post('/api/instances/alpha/lan-acceptance',
                     {'client_version': '1.28.160', 'result': 'listed', 'notes': 'both visible'})
            self.assertEqual(h.status, 200, h.wfile.getvalue())
            rec = h.result()['recorded']
            self.assertEqual(rec['source'], 'operator_reported'); self.assertEqual(rec['result'], 'listed')
            summary = app.lan_acceptance_summary(ctx)
            self.assertEqual(summary['count'], 1); self.assertEqual(summary['latest']['client_version'], '1.28.160')
            with mock.patch.object(app, 'server_status', return_value={'state': 'inactive', 'substate': 'dead', 'online': False,
                                   'pid': '0', 'map': 'm', 'restart_pending': False, 'mods_client': [], 'mods_server': []}), \
                 mock.patch.object(app, 'live_players', return_value={'available': False, 'count': None, 'avg_ping_ms': None, 'max_ping_ms': None}), \
                 mock.patch.object(app, 'latest_logged_metrics', return_value={'memory_mb': None, 'fps': None}):
                fleet = app.fleet_overview()
            row = next(r for r in fleet['instances'] if r['id'] == 'alpha')
            self.assertEqual(row['lan_acceptance']['source'], 'operator_reported')
            self.assertEqual(row['lan_acceptance']['latest']['result'], 'listed')
            other = next(r for r in fleet['instances'] if r['id'] == 'beta')
            self.assertIsNone(other['lan_acceptance']['latest'])

    def test_validation_and_origin(self):
        with self.patched():
            for body in ({'client_version': '', 'result': 'listed'}, {'client_version': '1', 'result': 'maybe'},
                         {'client_version': '1', 'result': 'joined', 'notes': 'x' * 501}):
                self.assertEqual(post('/api/instances/alpha/lan-acceptance', body).status, 400)
            self.assertEqual(post('/api/instances/alpha/lan-acceptance',
                                  {'client_version': '1', 'result': 'joined'}, headers={}).status, 403)
        self.assertEqual(app.lan_acceptance_summary(self.manager.get('alpha'))['count'], 0)


if __name__ == '__main__':
    unittest.main()

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app
from instances import (InstanceRegistry, RegistryError, legacy_registry, load_registry,
                       materialize, runtime_map)
from tests.test_instances import entry, write_registry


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


def legacy_env(root):
    unit = root / 'dayz-server.service'
    unit.write_text('[Service]\nExecStart=/srv/dayz/DayZServer -config=serverDZ.cfg -port=2512 "-mod=@CF;@X Y"\n')
    return {'DAYZ_SERVER_DIR': str(root / 'srv'), 'DAYZ_SERVER_UNIT': str(unit), 'DAYZ_RCON_PORT': '28116'}


class LegacyMaterializationTests(unittest.TestCase):
    """M0: the first explicit registry must carry the legacy instance unchanged."""

    def test_materialized_legacy_entry_round_trips_through_explicit_registry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = legacy_env(root)
            imported = legacy_registry(root, env).instances[0]
            row = materialize(imported)
            self.assertIs(row['legacy'], True)
            self.assertIsNone(row['query_port'])
            self.assertEqual(row['game_port'], 2512)
            self.assertEqual(row['reserved_game_udp'], [2512, 2516])
            self.assertEqual(row['rcon_port'], 28116)
            path = root / 'instances.json'
            write_registry(path, [row], default='legacy')
            reloaded = load_registry(root, path, env)
            self.assertEqual(reloaded.instances[0], imported)
            self.assertTrue(reloaded.legacy_mode)

    def test_legacy_plus_new_instance_keeps_legacy_identity_and_unknown_query(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = legacy_env(root)
            imported = legacy_registry(root, env).instances[0]
            new = entry('beta', 'beta', 2402)
            path = root / 'instances.json'
            write_registry(path, [materialize(imported), new], default='legacy')
            registry = load_registry(root, path, env)
            self.assertEqual([i.id for i in registry.instances], ['legacy', 'beta'])
            self.assertFalse(registry.legacy_mode)
            legacy = registry.by_id('legacy')
            self.assertEqual(legacy, imported)
            self.assertIsNone(legacy.query_port)
            self.assertTrue(legacy.legacy)
            self.assertFalse(registry.by_id('beta').legacy)

    def test_materialize_non_legacy_entry_has_no_legacy_key(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'instances.json'
            write_registry(path, [entry()])
            config = load_registry(Path(temp), path, {}).instances[0]
            row = materialize(config)
            self.assertNotIn('legacy', row)
            self.assertEqual(row, entry())


class RegistryParsingTests(unittest.TestCase):
    """M0: the imported-legacy contract is enforced, never defaulted."""

    def check(self, entries, default='alpha'):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'instances.json'
            write_registry(path, entries, default=default)
            return load_registry(Path(temp), path, {})

    def test_null_query_port_requires_legacy_true(self):
        row = entry(); row['query_port'] = None
        with self.assertRaisesRegex(RegistryError, 'legacy'):
            self.check([row])

    def test_legacy_flag_must_be_boolean(self):
        for bad in ('true', 1, None, [True]):
            with self.subTest(value=bad):
                row = entry(); row['legacy'] = bad
                with self.assertRaisesRegex(RegistryError, 'boolean'):
                    self.check([row])

    def test_at_most_one_legacy_entry(self):
        first = entry('alpha', 'alpha', 2302); first['legacy'] = True; first['query_port'] = None
        second = entry('beta', 'beta', 2402); second['legacy'] = True; second['query_port'] = None
        with self.assertRaisesRegex(RegistryError, 'one imported legacy'):
            self.check([first, second])

    def test_legacy_false_is_accepted_as_ordinary_entry(self):
        row = entry(); row['legacy'] = False
        registry = self.check([row])
        self.assertFalse(registry.instances[0].legacy)
        self.assertFalse(registry.legacy_mode)

    def test_legacy_entry_with_known_query_port_still_reserves_it(self):
        row = entry(); row['legacy'] = True
        other = entry('beta', 'beta', 2402); other['query_port'] = row['query_port']
        with self.assertRaisesRegex(RegistryError, 'overlap'):
            self.check([row, other])

    def test_unknown_legacy_query_port_is_not_reserved(self):
        row = entry(); row['legacy'] = True; row['query_port'] = None
        other = entry('beta', 'beta', 2402)
        registry = self.check([row, other])
        self.assertIsNone(registry.by_id('alpha').query_port)


class GlobalRoutingTests(unittest.TestCase):
    """M0: global routes work with any fleet size; unknown IDs never fall back to legacy."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        rows = [entry('alpha', 'alpha', 2302), entry('beta', 'beta', 2402)]
        for row in rows:
            row['server_dir'] = str(root / row['id'] / 'server')
            row['profiles_dir'] = str(root / row['id'] / 'profiles')
            row['loadout_file'] = str(root / row['id'] / 'loadout.json')
            row['unit_file'] = str(root / 'units' / row['unit_name'])
            row['rcon_secret_file'] = str(root / row['id'] / 'rcon.secret')
        path = root / 'instances.json'
        write_registry(path, rows)
        self.registry = load_registry(root, path, {})
        self.runtimes = runtime_map(self.registry)
        self.single = InstanceRegistry('alpha', (self.registry.instances[0],))

    def tearDown(self): self.temp.cleanup()

    def patched(self, registry, runtimes):
        return mock.patch.multiple(app, REGISTRY=registry, RUNTIMES=runtimes,
                                   DEFAULT_RUNTIME=runtimes[registry.default_instance_id])

    def test_fleet_route_is_global_regardless_of_fleet_size(self):
        for registry in (self.registry, self.single):
            runtimes = {k: v for k, v in self.runtimes.items() if k in {i.id for i in registry.instances}}
            with self.subTest(size=len(runtimes)), self.patched(registry, runtimes):
                h = Harness('/api/instances'); h.do_GET()
                self.assertEqual(h.status, 200)
                self.assertEqual({r['id'] for r in h.result()['instances']}, set(runtimes))

    def test_unscoped_api_is_alias_only_for_single_instance_fleet(self):
        with self.patched(self.single, {'alpha': self.runtimes['alpha']}):
            ctx, suffix, scoped = Harness('/api/status')._target('GET')
            self.assertIs(ctx, self.runtimes['alpha']); self.assertEqual(suffix, 'status'); self.assertFalse(scoped)
        with self.patched(self.registry, self.runtimes):
            h = Harness('/api/status'); h.do_GET()
            self.assertEqual(h.status, 409)
            self.assertEqual(h.result()['code'], 'instance_required')

    def test_unknown_or_malformed_instance_routes_never_default(self):
        for registry, runtimes in ((self.single, {'alpha': self.runtimes['alpha']}),
                                   (self.registry, self.runtimes)):
            with self.patched(registry, runtimes):
                for path in ('/api/instances/missing/status', '/api/instances/alpha',
                             '/api/instances/alpha/status/extra', '/api/instances//status',
                             '/api/instances/ALPHA/status'):
                    with self.subTest(path=path, size=len(runtimes)):
                        h = Harness(path); h.do_GET()
                        self.assertEqual(h.status, 404, h.wfile.getvalue())

    def test_post_to_unscoped_route_in_multi_fleet_is_rejected_after_origin_check(self):
        same_origin = {'X-DayZ-Control': '1', 'Origin': 'http://fishtank:9797', 'Host': 'fishtank:9797'}
        with self.patched(self.registry, self.runtimes):
            # Cross-origin is refused first so routing details never leak to foreign pages.
            h = Harness('/api/server', body={'map': 'x'}); h.do_POST()
            self.assertEqual(h.status, 403)
            self.assertEqual(h.result()['code'], 'request_forbidden')
            h = Harness('/api/server', body={'map': 'x'}, headers=same_origin); h.do_POST()
            self.assertEqual(h.status, 409)
            self.assertEqual(h.result()['code'], 'instance_required')

    def test_non_api_paths_are_not_instance_routed(self):
        with self.patched(self.registry, self.runtimes):
            self.assertEqual(Harness('/')._target('GET'), (None, None, False))
            self.assertEqual(Harness('/static/banner.jpg')._target('GET'), (None, None, False))


if __name__ == '__main__':
    unittest.main()

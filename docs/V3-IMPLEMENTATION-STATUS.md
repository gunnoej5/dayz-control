# V3 implementation status

Development-branch checkpoint for the "Deploy new game server" feature
(docs/V3-DEPLOY-SERVER-SPEC.md). No live server, configuration, service,
firewall, persistence, or panel deployment has been changed by this work
unless a row below says otherwise.

## Decisions

D1–D4 approved as the spec's recommended defaults by the owner on 2026-12-19.
Recorded in V3-DEPLOY-SERVER-SPEC.md ("Recorded decisions"). Provisioning
writes are now unblocked, subject to the D4 approval-token gate.

## Milestones

| Milestone | State | Evidence |
|---|---|---|
| M0 — audit and decisions | Complete | Decisions recorded. Fixed the imported-legacy contract: `load_registry` now passes `legacy` to the parser, non-boolean/duplicate legacy entries are rejected, and `materialize()` round-trips an instance to its registry row. `tests/test_m0_regressions.py` adds 14 tests (legacy materialization, registry parsing, global routing); 36 tests pass. Port/query settings verified against the live host in V3-M0-PORT-FINDINGS.md. |
| M1 — catalog and preview | Complete (read-only) | New `provisioning.py`: strict config loader (missing file => disabled; invalid/group-writable file => error, never a default allowlist), read-only catalog scanner (installations, templates, mods; opaque ids, relative names, fingerprints, TTL cache, no absolute paths), shared/standalone terrain pairing, capacity estimate, port allocator (first-free, `secrets` randomize, manual validation; typed `PoolExhausted`/`PortConflict`/`InvalidPort`; legacy 27016 excluded) and `preview()` with expiring catalog-bound plan tokens. `tests/test_provisioning.py` adds 30 tests; `python3 -m pytest -q tests`: 66 passed (36 existing + 30). Limitations: dependency check is name-matching on `requiredAddons` only (best effort, unresolved => blocker); fingerprints use bounded mtime+size walks (200k files/tree; larger trees flagged approximate); symlinks/hardlinks/special files inside a mod or template mark it unavailable; ephemeral-range exclusion is optional (injectable, not default in preview); default `ss` listener probe is untested against a live host; no HTTP routes, no writes, token store is in-memory and single-process; mod `server` role needs no key but `client` role requires a .bikey. |
| M2 — job engine | Complete (engine only; no HTTP, nothing started) | New `jobs.py`: `JobStore` (0700 state root, one atomic JSON journal per job), `ApprovalStore` + `python3 -m jobs mint-approval` (sha256-hashed, 10-min, plan-digest-bound, single-use), single-worker engine with idempotency keys and a shared provisioning lock, ten resumable phases (validate, preflight, reserve, stage, copy, configure, verify, publish, install_unit, register), allowlist/denylist manifest, reflink/copy_file_range/copy2 copier (injectable), fresh serverDZ.cfg/BattlEye cfg/rcon secret/empty loadout/unit text, injectable unit installer, registry merge with file lock, disk-revision compare, backup and full re-validation, journal-driven rollback and `reconcile_all()`. `provisioning.compute_plan_digest` factored out of `preview()` (behaviour unchanged). `tests/test_jobs.py`: 34 tests incl. injected failure and simulated crash after every phase (source hash, registry bytes, residue, ports), mid-copy cancel/crash, drift, source-change-mid-copy, disk, registry conflicts, retry. Limitations: approval/plan tokens and passwords live only in memory, so a job interrupted by a restart is rolled back and must be retried with fresh tokens; a failure after `register` is treated as committed (finish, never undo); the plan-token store is in-process; FICLONE reflink path untested on a reflink filesystem (fallback tested); unit text is checked by shlex, not by `systemd-analyze verify`; `max_instances`/ports re-checked at reserve against observed listeners only via injected probe; HTTP wiring, runtime refresh and start are M3/M4. |
| M3 — registration, lifecycle, logs | Complete (offline; adapters faked in tests) | New `registry_manager.py` (`RegistryManager`: lock, `load()`, atomic `reload()` that reuses `InstanceRuntime` objects/locks/caches for unchanged ids, keeps default id, conflict if registry changes mid-load or expected revision differs; failed reload leaves state untouched). `app.py` now publishes REGISTRY/RUNTIMES/DEFAULT_RUNTIME as thin module-level views of the manager snapshot (existing tests that patch them still pass). `JobEngine` `register` phase calls `manager.reload()` after the atomic registry write (a reload failure never fails a committed job). Worker is lazy (`start_worker()`), `reconcile_all()` + worker only run from `__main__`. Global routes `/api/provisioning/{catalog,preview,jobs,jobs/{id},jobs/{id}/cancel}` dispatched before the unscoped alias (work with any fleet size; unknown `/api/provisioning/*` => 404; POST same-origin+header, 64 KiB body cap; disabled => catalog `enabled:false` + reason, writes 503). Scoped: `POST start` with listener preflight (`listeners.py`, ss -p; foreign/unknown-owner listener on the instance's game block/query/rcon => 409 `port_conflict`, nothing started/killed; probe failure => 503), `GET readiness` (service/process/mission/query reported separately; timeouts = unverified null), `a2s.py` (bounded UDP, challenge handling, truncated/garbage/wrong-name/timeout => unverified), `POST lan-acceptance` (stored as operator_reported in profiles dir, shown in fleet rows and home), `GET logs` (`serverlogs.py`; newest file per kind, 1 MiB bounded tail, no path param, sanitized unless same-origin-header `raw=1`, `login_events` + `filter=login`). `tests/test_m3.py`: 40 tests; `python3 -m pytest -q tests`: 140 passed. Limitations: RPT readiness markers (`Mission read`, `Player connect enabled`) are DayZ-version dependent and unverified against a live server; default `ss -p` ownership only sees same-user processes and cgroup match is best effort (unknown owner fails closed); preflight/start is a check-then-act race; `discovery-check` route not added (readiness covers local query); plan tokens remain in-process so a restart needs a new preview; no UI (M4); legacy query port unknown => query check unverified. |
| M4 — fleet wizard | Complete (UI + demo fixtures; browser-driven interaction NOT run, no browser used) | `static/index.html`: collapsed "Deploy new game server" section below fleet tiles (hidden with reason when catalog `enabled:false`), 8-step wizard, live-validated slug, debounced re-preview on any change, blockers disable Deploy, `crypto.randomUUID` idempotency key reused across double clicks, button disabled in flight, 2 s job polling with phase chips/byte counts/Cancel/Retry (retry = new preview + new approval), job id kept in sessionStorage so a refresh reconnects, drafts survive catalog/fleet refreshes (pruned only if an entry vanished), success refreshes fleet and opens the new instance Home. Instance page: Logs tab (file/tail/login filter/refresh/5 s auto/sticky scroll/raw toggle), Start button + 4-state readiness panel, LAN acceptance form. `demo.py`: fake config/catalog (1 install, 2 templates, 3 mods incl. unavailable), slow fake copier, demo approval token `demo-approval-token`, fake A2S/listeners/service, logs with fake Steam64/IP. `tests/test_m4.py` (6 tests; node --check, asset/route checks, demo job succeeds, redaction); `python3 -m pytest -q tests`: 146 passed. Limitations: no real-browser test; boot-autostart is display-only (panel does not enable units; review shows the `systemctl --user enable` command); ufw commands are display only; Perspective/time fields map to `first_person_only`, `time_mode`, `time_acceleration`; MOTD/description limits follow jobs.normalize_settings. |
| M5 — acceptance and docs | Not started | |

## Added scope (owner request 2026-12-23)

- **Per-instance server logs on the control plane.** Scoped read-only route
  `GET /api/instances/{id}/logs?file=rpt|script|error|adm|console&tail=N`
  (bounded tail, newest file of each kind under the instance's profiles dir,
  no path parameter, output sanitized of Steam64/uid/IP:port tokens unless an
  explicit `raw=1` same-origin request) plus a "Logs" tab on the instance
  page with a login-state filter (LoginMachine/StateMachine/kicked lines).
  Motivation: a WaitAuthPlayerLoginState kick was only diagnosable by shelling
  into the host. Target: M3 (route) and M4 (UI).

## Unresolved gates

- Live two-instance LAN-browser acceptance (both servers listed simultaneously) remains an operator-run check; not claimable from synthetic tests.
- Production query port for the legacy instance: observed UDP 27016 (engine default; `steamQueryPort` is not set in serverDZ.cfg). Registry keeps it `null` until the operator makes it explicit. M1 must exclude 27016 from pools.
## M4 curl evidence (demo.py, loopback 127.0.0.1:9798, synthetic only)

```
GET / -> 200
catalog enabled: 1 inst 2 tmpl 3 mods / True
preview: ok True blockers [] ports {'game_port': 2502, 'reserved_game_udp': [2502, 2506], 'query_port': 27126, 'rcon_port': 28026}
job POST -> id 2e6dc9cf7978771f07d05ab6
poll 1: running copy 0
poll 2: running copy 0
poll 3: succeeded done 6180
fleet: ['alpha', 'beta', 'gamma']
{"ok":true,"requested_action":"start","command_completed":true,"mission_ready":null,"preflight":{"conflicts":[],"observed_before":[]},"selected_ports":{"game_udp_block":[2502,2506],"query_udp_port":27
logs (sanitized):
True
12:00:01.100 Mission read.
12:00:02.200 Player connect enabled
12:03:10.300 Player "Demo Survivor" (steamID=[steam64]) is connected
12:03:10.310 Player "Demo Survivor" (id=[steam64]) from [ip]:2304 has connected
12:04:00.400 LoginMachine::WaitAuthPlayerLoginState player [steam64] (uid=[uid]) kicked from server from [ip]:51234
12:05:00.500 StateMachine: player [steam64] reconnecting from [ip]
Server: FPS 47.0
login filter:
4 lines
```

## Operator go-live checklist

1. Create `config/provisioning.json` (mode 0600, not group/world-writable) from `config/provisioning.example.json`; set real `approved_install_roots`, `template_roots`, `target_parent`, port pools, and add the Steam workshop directory to `approved_mod_roots`; set `"authorization_mode": "local_token"`.
2. Add `steamQueryPort = 27016;` to the legacy server's serverDZ.cfg (and restart it in a quiet window) so its query port is explicit; then set `query_port` in its registry row. Until then it stays unknown and 27016 is excluded from pools.
3. Restart the panel (once) so it picks up the config; the catalog then reports `enabled:true`.
4. In the wizard, review the plan, then mint approval on the host: `python3 -m jobs mint-approval --plan-digest <digest shown>` (10 min, single use) and paste it.
5. Run the ufw commands shown in the review (192.168.0.0/21, game block + query UDP).
6. After deployment, Start from the instance Home, check readiness, then record the LAN acceptance from a separate client.

# V2 implementation status

This is a development-branch checkpoint. No live server, configuration, service,
firewall, persistence, or panel deployment has been changed.

## Milestones

| Milestone | State | Evidence |
|---|---|---|
| M0 — test harness and baseline | Complete | 8 standard-library tests pass on synthetic fixtures. |
| M1 — registry and contexts | Complete | Registry parser, immutable config/runtime types, synthetic example, legacy fallback, and read-only CLI; 14 tests pass. |
| M2 — explicit-context backend | Complete | Paths, service actions, caches, history, RCon, revisions, and recovery use explicit runtime contexts; 18 synthetic tests pass. |
| M3 — scoped HTTP and lifecycle | Complete | Scoped v1 GET/POST routes, fleet summary, per-instance lifecycle, mutation protections, and 21 offline tests. |
| M4 — fleet and instance-aware UI | Implemented; browser gate unverified | Fleet/selector, instance-bound drafts and pollers, scoped API calls, and selected-map economy support are present. 22 offline tests pass; direct browser navigation to local fixture was blocked by managed-browser policy. |
| M5 — runbook and release review | Complete; live acceptance pending | Operator provisioning, port, migration, rollback, and release gates documented. Full offline checks and tracked-file review recorded below. |

## Baseline route inventory

GET routes: `/`, `/api/loadouts`, `/api/meta`, `/api/status`, `/api/home`,
`/api/players`, `/api/settings`, `/api/messages?map=…`, `/api/gameplay?map=…`,
`/api/economy`, plus guarded static assets.

POST routes: `/api/loadouts`, `/api/server`, `/api/configuration`,
`/api/settings`, `/api/restore-defaults`, `/api/economy`.

The current backend uses module-level path/service/cache/lock singletons. M0 tests
characterize selected validation, quoted mod flags, and the shared map/mod apply
restart behavior against temporary fixtures. The larger every-route A/B matrix
is deferred to M2/M3, when explicit contexts and scoped routing exist.

## Commands and results

M0 command and observed result:

```sh
python3 -m unittest discover -s tests -v
```

Result: **8 tests passed**. Covered gameplay JSON and messages XML validation,
MOTD/protected setting validation, quoted mod replacement, map/mod apply and
shared-configuration restart counts, five-version backup rotation with stable
`.orig`, and import guard. Service calls in apply tests are mocked; all paths
are temporary. The suite performs no network operation.

M1 commands and observed results:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile app.py instances.py
python3 app.py --validate-instances
git diff --check
```

Result: **14 tests passed**, syntax compilation passed, and whitespace check
passed. CLI output in this checkout was `Valid legacy fallback: 1 instance(s)`
with the current service unit name and query port reported as unknown. The CLI
only resolves the configured unit-file reference to derive its service name and
port; it does not execute systemctl, contact RCon, or write files. The synthetic
example validates as two separate instances.

M2 command and observed result:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile app.py instances.py
git diff --check
rg -n '\b(SERVER|MISSION_ROOT|DAYZ_UNIT|LOADOUT|RCON_PASSWORD_FILE|RCON_PORT|HISTORY_FILE)\b|systemctl.*dayz-server\.service' app.py
```

Result: **18 tests passed**. A/B synthetic fixtures exercised per-instance map
and mission resolution, status/service routing, fake RCon, independent caches,
shared configuration apply (map/mods, loot, settings, messages, gameplay),
loadout generation, backup/recovery, stale revision rejection, and no A-tree
hash changes while operating on B. All service and RCon calls were fake. Python
compilation and diff checks passed; the singleton/service-name search returned
no runtime matches.

M3 command and observed result:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile app.py instances.py
git diff --check
```

Result: **21 tests passed**. The handler harness covers the fleet endpoint, each
scoped v1 GET, each configuration mutator plus lifecycle, scoped response IDs,
legacy alias rejection in multi-instance mode, unknown IDs, cross-origin
rejection, target confirmation, stale revision 409s, and sanitized fleet data.
The HTTP harness uses in-memory streams; it opens no sockets. No real service
commands or RCon calls were made.

M4 commands and observed results:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile app.py instances.py
node --check /tmp/dayz-control-v2-page.js
python3 app.py --validate-instances
git diff --check
```

Result: **22 tests passed**. Added a beta-instance second mission and proved the
scoped economy endpoint returns the selected mission's unique `Banana` data
while its running map remains Nasdara. Python syntax, extracted inline-page JS,
registry validation, and whitespace checks passed. A disposable two-instance
HTTP fixture was started with fake systemd/RCon adapters; the managed browser
blocked direct localhost navigation before page rendering, and the fixture was
stopped without invoking any real service action. Therefore browser interaction
is explicitly unverified, not inferred from syntax or API tests.

Manual M4 browser acceptance checklist (run against a disposable fixture or
after a later authorized deployment):

1. Fleet shows both synthetic instances with different maps and ports; open
   each workspace and verify Home, Loadouts, and Server Configuration identify
   the selected instance.
2. Edit a loadout, map/mod, economy field, setting, messages.xml, and
   cfggameplay.json for Alpha; switch to Beta and verify no draft values leak.
   Switch back and verify Alpha's unsaved edits remain; reload the page and
   verify all drafts disappear.
3. Select a different installed map in Beta; verify the map label and economy,
   messages, and gameplay editors change together. Apply a harmless fixture
   change and verify only Beta's files/revision change.
4. Delay an API response, switch instances before it returns, and verify the
   stale response does not overwrite the newly selected instance.
5. Trigger Apply + Restart and lifecycle actions; verify each confirmation
   names the exact instance and its player count, then confirm that only the
   target fake service receives the requested action.

## Decisions and deviations

- Development branch: `codex/v2-multi-instance`, in worktree `dayz-control-v2`.
- Registry schema and runtime design remain as specified in
  `V2-MULTI-INSTANCE-SPEC.md`.
- Live acceptance gates are pending separate operator authorization.
- The validator checks registry structure and declared reservations only; it
  does not inspect host sockets or prove declared service/config values match
  live files. The runbook requires operator verification before provisioning.
- Browser-driven interaction is not yet verified because the managed browser
  blocked the disposable localhost fixture; the exact manual acceptance steps
  above remain outstanding.

## M5 release review

- Added [`V2-OPERATIONS-RUNBOOK.md`](V2-OPERATIONS-RUNBOOK.md) with private
  registry setup, port/unit checks, staged migration, release gates and rollback.
- README now distinguishes implemented code from accepted/released behavior and
  links the specification, handoff, status evidence and runbook.
- The automated suite remains synthetic and offline. Browser, live service,
  LAN-browser discovery, joins, resource capacity and reboot recovery are not
  verified. Do not call V2 released until the operator-approved gates in the
  specification are completed.
- No live DayZ files, services, persistence, firewall, or panel deployment
  were changed. No credentials, runtime registry or live player IDs were added.

## Local demo

`python3 demo.py` starts a loopback-only server on `127.0.0.1:9798` using
temporary Alpha/Beta fixture trees, fake systemd state, and fake RCon player
responses. Configuration and lifecycle controls are safe to exercise because
they cannot reach real services and write only inside the temporary tree. Ctrl-C
stops the server and removes that tree. A smoke run on port 19879 returned HTTP
200 for `/`, `/api/instances`, `/api/instances/alpha/meta`, the selected-map
Beta economy route, and Alpha home data; fixture fleet IDs, map, item and
synthetic player counts matched expectations. This API smoke check does not
replace the browser interaction checklist above.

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
| M4 — fleet and instance-aware UI | Not started | — |
| M5 — runbook and release review | Not started | — |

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

## Decisions and deviations

- Development branch: `codex/v2-multi-instance`, in worktree `dayz-control-v2`.
- Registry schema and runtime design remain as specified in
  `V2-MULTI-INSTANCE-SPEC.md`.
- Live acceptance gates are pending separate operator authorization.
- Current M0 test coverage is a characterization subset; full two-instance,
  every-route and concurrency coverage remains assigned to M2/M3.
- The UI remains default-instance-only until M4; its current requests do not yet
  send scoped paths, revision tokens, or the required same-origin header.

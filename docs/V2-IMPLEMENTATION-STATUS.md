# V2 implementation status

This is a development-branch checkpoint. No live server, configuration, service,
firewall, persistence, or panel deployment has been changed.

## Milestones

| Milestone | State | Evidence |
|---|---|---|
| M0 — test harness and baseline | Complete | 8 standard-library tests pass on synthetic fixtures. |
| M1 — registry and contexts | Not started | — |
| M2 — explicit-context backend | Not started | — |
| M3 — scoped HTTP and lifecycle | Not started | — |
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

## Decisions and deviations

- Development branch: `codex/v2-multi-instance`, in worktree `dayz-control-v2`.
- Registry schema and runtime design remain as specified in
  `V2-MULTI-INSTANCE-SPEC.md`.
- Live acceptance gates are pending separate operator authorization.
- Current M0 test coverage is a characterization subset; full two-instance,
  every-route and concurrency coverage remains assigned to M2/M3.

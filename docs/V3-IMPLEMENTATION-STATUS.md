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
| M0 — audit and decisions | In progress | Decisions recorded. Regression tests for legacy materialization, registry parsing and global routing: pending. Supported DayZ port/query settings: pending doc verification. |
| M1 — catalog and preview | Not started | |
| M2 — job engine | Not started | |
| M3 — registration and lifecycle | Not started | |
| M4 — fleet wizard | Not started | |
| M5 — acceptance and docs | Not started | |

## Unresolved gates

- Live two-instance LAN-browser acceptance (both servers listed simultaneously) remains an operator-run check; not claimable from synthetic tests.
- Production query port for the legacy instance is unknown.

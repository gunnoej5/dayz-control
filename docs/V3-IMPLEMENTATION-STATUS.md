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
| M1 — catalog and preview | Not started | |
| M2 — job engine | Not started | |
| M3 — registration and lifecycle | Not started | |
| M4 — fleet wizard | Not started | |
| M5 — acceptance and docs | Not started | |

## Unresolved gates

- Live two-instance LAN-browser acceptance (both servers listed simultaneously) remains an operator-run check; not claimable from synthetic tests.
- Production query port for the legacy instance: observed UDP 27016 (engine default; `steamQueryPort` is not set in serverDZ.cfg). Registry keeps it `null` until the operator makes it explicit. M1 must exclude 27016 from pools.

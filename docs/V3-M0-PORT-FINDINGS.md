# M0 — DayZ port and query settings (verified 2026-12-20)

Scope: establish which port settings are launch flags versus serverDZ.cfg
fields, and what the engine actually binds, before the M1 allocator is written.

## Sources

- Live host evidence (read-only): the production instance (unit
  dayz-server.service, PID 11974) was inspected with `systemctl --user show`,
  `ss -lunp` and a grep of serverDZ.cfg / battleye config. No files changed.
- Secondary: hosting-provider documentation and the community wiki (Bohemia's
  wiki is behind a bot wall from this host, so it could not be fetched directly;
  the convention below is consistent across every secondary source checked).

## Findings

| Setting | Where it lives | Production value | Observed bind |
|---|---|---|---|
| Game port | launch flag `-port=N` | `-port=2302` | UDP 0.0.0.0:2302 |
| Auxiliary game socket | engine-chosen, no setting | — | UDP 0.0.0.0:2304 (game+2); 2303/2305 **not** bound |
| Steam query port | serverDZ.cfg field `steamQueryPort = N;` — **not** a launch flag | **absent** from serverDZ.cfg | UDP 0.0.0.0:27016 (engine default when unset) |
| RCon | BattlEye `beserver_x64_active_*.cfg` `RConPort` / `RConIP` | 28016 / 127.0.0.1 | UDP 127.0.0.1:28016 |
| Steamworks P2P 8766 | — | — | not bound |

## Consequences for the design

1. The allocator writes `steamQueryPort` into the generated serverDZ.cfg and
   never emits a `-steamQueryPort` launch flag (spec §Port allocation).
2. The "base through base+4" UDP reservation stays as a conservative block. The
   engine bound base and base+2 here; treating base..base+4 as owned by one
   instance is cheap and avoids version-dependent surprises. Listener preflight
   must compare against observed sockets, not assume all five are bound.
3. The query port must be an explicit, non-overlapping assignment per instance.
   A second instance without an explicit `steamQueryPort` would collide on
   27016 with the legacy server.
4. **Legacy instance query port resolved as "observed 27016, unconfigured".**
   The registry keeps `query_port: null` for the imported legacy entry (it is
   not a verified configuration), and M1's allocator must exclude 27016 from
   every pool while the legacy instance is unresolved. The operator can close
   the gate by adding `steamQueryPort = 27016;` to the production serverDZ.cfg
   (restart required) and then recording 27016 in the registry.
5. RCon stays loopback-only per instance; each new instance gets its own
   BattlEye config with a unique `RConPort`.

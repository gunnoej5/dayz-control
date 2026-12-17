# V2: multiple local DayZ instances

Status: implementation specification, not a deployed feature. Baseline: `071ef71` (v1). Requested by gateway-owner, 2026-12-17. Read with [coding handoff](V2-CODING-HANDOFF.md).

## 1. Goal and boundaries

One existing manager controls multiple independently running DayZ dedicated servers on one Linux host. Preserve v1 behavior and appearance; add instance isolation, fleet status and explicit instance lifecycle controls. The initial release must be demonstrated with two instances, including simultaneous LAN-browser discovery and successful joins from a separate LAN client.

Keep Python standard library, ThreadingHTTPServer, plain HTML/CSS/JS and systemd user services. No frontend build pipeline, database, container platform, paid service or new runtime dependency. This is an extension of the requested custom v1 application, not a replacement management platform. No clustering, shared characters/persistence, automatic Workshop downloads, public hosting, remote hosts, bulk restart or browser-based arbitrary file/unit editing. Registry provisioning is operator-controlled, not a web CRUD feature in this release.

Development authorization covers repository code and isolated synthetic tests only. Live provisioning, firewall edits, Steam authentication/downloads, service deployment, game restarts, reboots and live persistence changes require separate operator approval. Do not exercise existing POST routes against the live panel for tests.

## 2. V1 contract to retain

Source and README at the baseline are authoritative; old deployment notes may describe earlier behavior. Inventory every route before refactoring.

- `app.py`: HTTP routes, config validation/writes, loadout generation, systemd status, RCon, metrics/history, recovery.
- `static/index.html`: Home, Loadouts and Server Configuration, map galleries, mod selection, dirty-state markers and shared apply controls. Retain branding, assets, accordions and responsive layout.
- GET suffixes: `meta`, `loadouts`, `status`, `home`, `players`, `settings`, `messages`, `gameplay`, `economy`. Preserve query semantics, including mission selection.
- POST suffixes: `loadouts`, `server`, `configuration`, `settings`, `restore-defaults`, `economy`. Preserve validated body semantics and responses unless explicitly extended below.
- Loadouts: default/per-player presets; known-player selection; one-level nesting; existing classname/count checks. Resolve the selected instance’s current mission per request. Preserve sentinel ownership of init.c, GetPlainId identity matching, attachment-first child creation and equipment call ordering. Do not rewrite unrelated mission code. Compile success is not proof of spawned equipment placement.
- Map/mod selection: terrain requirement automatically included; preserve quoted mod arguments with spaces, running-versus-configured distinction and unsaved selections.
- Economy edits only existing types.xml entries and existing allowlisted fields.
- Curated server settings and MOTD never expose password fields or overwrite unknown settings. Preserve nonbinary existing values such as verifySignatures=2.
- Per-mission messages.xml and cfggameplay.json validation, formatting preservation until edited, and map-specific drafts. The gameplay editor appears directly below its enable toggle only when Enabled. Preserve its DOM node/draft across settings rerenders; detach before clearing its parent if necessary.
- Shared configuration apply prevalidates every requested edit, saves for next restart or restarts at most once. No-op apply does not restart. Loadout apply retains its existing restart behavior, with explicit instance confirmation.
- Five rotating backup versions and protected local .orig baseline; recovery remains separate. These are LOCAL snapshots, not authenticated Bohemia defaults; use accurate UI wording. Presets are not silently reset by recovery.

## 3. Registry and filesystem model

Add local `config/instances.json`, ignored by git, and a synthetic `config/instances.example.json`. Registry location override: DAYZ_INSTANCES_FILE. Schema version 1:

```json
{
  "schema_version": 1,
  "default_instance_id": "alpha",
  "instances": [{
    "id": "alpha",
    "label": "Alpha",
    "server_dir": "/srv/dayz/alpha",
    "unit_name": "dayz-server@alpha.service",
    "unit_file": "/home/example/.config/systemd/user/dayz-server@alpha.service",
    "profiles_dir": "/srv/dayz/alpha/profiles",
    "loadout_file": "/srv/dayz/alpha/control/loadout.json",
    "game_port": 2302,
    "reserved_game_udp": [2302, 2306],
    "query_port": 27016,
    "rcon_port": 28016,
    "rcon_secret_file": "/srv/dayz/alpha/profiles/dayz-control-rcon.secret"
  }]
}
```

The values above are illustrative, NOT instructions to alter an existing server. Registry stores references, never password values. Existing history filename derives from profiles_dir. Mission root derives from server_dir/mpmissions. Server config derives from server_dir/serverDZ.cfg. Independently validate actual config/unit settings against registry; discrepancies are surfaced, never silently rewritten.

IDs: lowercase `[a-z0-9][a-z0-9_-]{0,47}`, unique. Validate schema types strictly, reject booleans as port integers, unknown schema versions, invalid ports, duplicate service targets and overlapping reservations. query_port may be null ONLY for an imported legacy instance with unverified query behavior; report unknown and block claims of verified discovery until inspected. New instances require explicit query ports. Ports must be unique across all game/query/RCon reservations; actual game sockets may be a subset of the reserved range.

Resolve paths once at startup. Reject shared/overlapping writable roots, aliases through symlinks, overlapping profiles/storage, duplicate loadout/secret files and shared unit files. Paths within one instance may nest normally. A mission name from the browser must resolve beneath that instance’s mission root; reject traversal and symlink escape. No arbitrary paths, service names, command flags or credentials from HTTP payloads. Separate full installations initially; no shared writable mission, mod configuration or persistence trees, hard-linked mutable files or automatic cloning of live storage.

Load registry at startup; changes require panel-only restart. Invalid registry fails closed with a sanitized diagnostic, never silently falls back to another instance. Registry mutation is out of scope. Missing registry activates one legacy context using existing env/default paths and existing loadout file, without writing or restarting anything. Derive the actual legacy service name from the configured unit path, not a hardcoded service. Reject ambiguous unsupported unit layouts with an actionable error.

## 4. Backend design

Introduce immutable InstanceConfig and per-instance InstanceRuntime (locks, caches, history, sample state). Pass an explicit context into every instance-dependent function. Never swap module globals, environment variables or current working directory per request. Global constants may describe formats/allowlists; global host-resource samples may be shared if labeled host-wide.

Replace singleton SERVER, MISSION_ROOT, DAYZ_UNIT, LOADOUT, RCON_PASSWORD_FILE, RCON_PORT, HISTORY_FILE and the home/RCon/history caches and locks. Audit every systemctl invocation, log lookup, backup enumeration and path helper, not only HTTP handlers. Separate a service adapter accepting registry-approved names and argument arrays; shell=True is forbidden. Support status/start/stop/restart with timeouts and structured failures. Tests inject a fake adapter and fake RCon transport; importing modules must not start a service or write configuration.

Per-instance mutation lock serializes apply, recovery and lifecycle operations on that instance. Different instances may operate independently. Define consistent lock ordering; avoid reacquiring a non-reentrant mutation lock in nested helpers. After writes/restarts invalidate only that instance’s caches. Bound network/command timeouts so one stopped or broken server cannot freeze the fleet response.

For multi-file apply: validate first, snapshot, perform atomic replacement per file, then at most one restart after all writes succeed. Existing writes are NOT a multi-file transaction: on failure, report exact completed/failed operations, no restart, preserve recoverable backups. Do not claim all-or-nothing semantics or automatically restore unrelated files. Include revision/hash checking for config edits; return 409 on external modification rather than overwrite unseen changes.

## 5. HTTP contract

- GET /api/instances: default_instance_id plus public instance summaries (id, label, state/substate, PID, configured and observed map/mod data where available, player count, resource metrics, public game/query endpoints, restart_pending, warnings). No secrets, absolute private paths or full process command lines. Unknown metrics are null with reason, not false zeroes.
- Scope every v1 route under /api/instances/{id}/{suffix}; keep v1 payload shapes and add instance_id to JSON responses. GET snapshot responses used for edits include revision; mutations submit it. Document the exact revision granularity used and tests covering cross-file changes.
- POST /api/instances/{id}/lifecycle with action start|stop|restart and confirm_instance_id matching path. Apply/recovery operations that restart also require matching confirmation. No bulk action. Return requested/completed state honestly; active systemd does not prove mission readiness.
- Unknown IDs: 404. Invalid input: 400. Conflicting revision, ports or in-flight operation: 409. Command failure: sanitized 502/503 as appropriate. Never fall back from a bad ID to the default instance.
- Legacy unscoped routes remain aliases only when exactly one instance exists. With multiple instances reject them with 409 instance_required; never silently mutate the selected/default instance.
- Fleet summary failures are per-row, not total failure. Protect mutation routes against cross-origin browser submission (same-origin validation and a required application header; no permissive CORS). These controls are not authentication. Preserve request size limits and safe static-file serving.

## 6. UI behavior

Add a Fleet landing view and persistent instance selector. Existing tabs remain the selected-instance workspace. Always show target name and ID beside Apply, Restore, Start, Stop and Restart. Confirm disruptive actions with target name and player count if known; warn when occupancy is unknown. Never automatically start a server after selection.

Store drafts in memory keyed by instance ID and mission where applicable; switching preserves them and displays per-instance dirty markers. Refresh may discard drafts only with the existing unsaved-navigation warning. Do not persist secrets/player data in new browser storage. Store only selected instance ID in localStorage if desired. On switch, abort or sequence-tag requests; late responses and poll results from A must never replace B. Pin submission to its original instance even if selection changes while it is in flight. No background poll overwrites drafts. Gameplay-editor visibility and content survive A/B switching, map switching, toggling and rerender.

Fleet rows show independent service status, mission readiness if verified, map, players, configured-versus-running mods, game/query ports, CPU/RAM and pending restart. Label host metrics separately; do not sum duplicated host usage. Provide direct-connect address as a convenience but never label discovery verified from a socket check.

## 7. Ports, provisioning and migration

Provide an operator runbook and dry-run registry validation command; no automatic installer downloading Steam content in this release. Preserve the current server’s ports and service on import. Proposed second reservation: UDP 2402–2406, explicit query UDP 27026, loopback RCon 28026. These are candidates pending collision checks, not guaranteed-free ports. Inspect DayZ documentation, actual command lines/config, sockets and client behavior; do not assume -port moves every auxiliary port. Check registry reservations AND host listeners before start. Exempt sockets owned by that same running instance appropriately; a preflight cannot eliminate the bind race, so report startup failures too.

Each new instance has distinct hostname, installation, mission/persistence, profiles, BattlEye config/secret, logs, loadouts and service. Set -port, explicit steamQueryPort, profiles/config paths and supported instance identity settings consistently. RCon binds loopback, never LAN. Do not rely on instanceId alone for storage isolation. Do not copy an active persistence database. Fresh persistence is the default for the second server.

Migration phases: (1) export sanitized dry-run mapping from v1 paths without mutation; (2) validate mapping and private backup outside git; (3) load legacy instance under new manager without changing its running process; (4) separately approve/provision second instance; (5) validate config/unit before enable/start; (6) restrict game/query ports and panel to intended LAN subnet; (7) execute release gates below. Preserve original service and persistence for rollback. Unit templates must preserve quoting for mod paths with spaces and must not overwrite unrelated existing unit directives.

LAN discovery is a release gate, not a promise based on query-port arithmetic. Distinct query ports may require client-specific discovery testing. If the stock LAN browser does not show both, document observed behavior and investigate supported server/client mechanisms; do not substitute direct-connect or publish the servers to the internet as a workaround.

Rollback: stop only the approved new instance, revert panel code/registry to legacy-compatible state and restart only the panel. Preserve new-instance data for inspection. Do not revert game persistence or stop the existing instance unless explicitly approved. Document which new-format files v1 cannot read.

## 8. Acceptance tests and release gates

Automated suite must use tempfile roots, synthetic players, fixtures and mocked service/network calls. Run without installed DayZ, sudo, network or real service mutation. Required cases:

1. Legacy env/default fallback matches v1 paths; invalid registry fails closed; example schema validates.
2. Duplicate IDs/ports/services/writable paths, symlink alias/escape, traversal and unknown IDs rejected.
3. Every v1 GET and POST executes against both A and B fixtures. Editing B changes no A file hashes, backups, histories or caches; service call targets B only. Include loadouts, map/mod, economy, settings, mission XML/JSON and recovery.
4. Concurrent requests cannot exchange player identities, secrets, mission roots or RCon results. Same-instance writes serialize; unrelated instances remain responsive.
5. Shared apply restarts at most once; no-op and invalid input restart zero times; write failure prevents restart and reports partial writes; stale revisions reject.
6. Quoted mod arguments, automatic terrain requirement, mission selection, sentinel idempotency and GetPlainId/call ordering regression tests. Preserve unrelated cfg/unit/mission content.
7. Backup retention and .orig protection remain instance-local; recovery never touches another instance or silently resets presets.
8. API has no secrets/private paths; static traversal and cross-origin mutation blocked; old routes reject ambiguous targets; unavailable instance returns per-instance failure.
9. UI test or reproducible browser checklist: A/B switch with drafts, rapid switch during slow fetch, poll during edits, switch during apply, dirty counts, selected-map galleries and gameplay editor toggle/rerender. Syntax checks alone do not satisfy this gate.

Operator-approved live gates (report separately from automated pass):

- Two distinct processes and expected game/query/RCon sockets; RCon loopback-only; both missions load without script/parse errors.
- Both servers visible simultaneously in a separate LAN client’s LAN browser with distinct names; join each and verify actual map/mod selection. Record client/version, ports and result privately.
- Restart/edit/restore B while A is occupied: A PID, uptime, persistence and connected client remain unaffected.
- Resource measurement with both active, including RSS, CPU, swap activity, available memory and server FPS under representative play. Do not infer capacity from idle RAM or swap allocation alone. Record supported operating envelope rather than invent a fixed player capacity.
- Approved host reboot: both intended enabled services recover, bind correct ports, retain separate persistence and are joinable.
- Exercise rollback on a nonproduction instance or an approved maintenance window.

Do not call v2 released if live gates are unverified. Code may be marked implementation-complete with explicit pending operator acceptance. No real IDs, credentials, runtime registry, snapshots, logs or live screenshots committed to this public repository.

# Deploy new game server — build specification

Status: D1–D4 approved as the recommended defaults by the owner on 2026-12-19 (see "Recorded decisions"). Implementation may proceed per the milestones; track progress in V3-IMPLEMENTATION-STATUS.md. Baseline: V2 at 3b0fca9. Read V2-MULTI-INSTANCE-SPEC.md, V2-CODING-HANDOFF.md and V2-OPERATIONS-RUNBOOK.md first. This extends local instance management with provisioning; it does not replace V2.

## Owner decisions before implementing deployment writes

D1. Installation source: recommend copying an administrator-approved local installation, using copy-on-write reflinks where supported and ordinary copies otherwise. No hardlinks or writable sharing. No Steam login/download/Workshop update in this milestone. Confirm local-copy-only scope.
D2. Mission baseline: recommend clean, explicitly approved mission templates and fresh persistence, empty loadout presets, new secrets. Never silently copy a running mission’s modified init.c, generated player-specific equipment, server configuration, admin lists or persistence. Existing .orig files are local snapshots, not vendor provenance. If clean templates are unavailable, block deployment until the operator supplies/approves them. Confirm this rather than cloning current mission gameplay.
D3. Startup: recommend Deploy creates and registers a stopped instance; separate explicit “Start and test LAN discovery” action. Autostart at host boot defaults off and is independently selectable. Confirm whether immediate startup should instead be the default.
D4. Authorization: recommend provisioning disabled until locally enabled, plus a short-lived one-use approval token generated through an operator CLI and entered in the final confirmation. The existing panel is unauthenticated: a same-origin header does not stop another LAN client creating servers and consuming disk/RAM. Confirm local approval, or explicitly accept LAN-wide provisioning access. Do not implement new writes until this decision is recorded.

### Recorded decisions (owner, 2026-12-19)

- D1 — APPROVED as recommended: local-copy-only source (reflink where supported, plain copy otherwise); no hardlinks, no shared writable trees, no Steam download/Workshop in this milestone.
- D2 — APPROVED as recommended: clean approved mission templates, fresh persistence, empty loadout presets, new secrets. Never clone a running mission's modified init.c, player gear, server config, admin lists or persistence. Block deployment when no approved clean template exists.
- D3 — APPROVED as recommended: Deploy creates and registers a stopped instance; starting and the LAN-discovery test are a separate explicit action; boot autostart defaults off.
- D4 — APPROVED as recommended: provisioning is disabled until locally enabled, and each deployment requires a short-lived one-use approval token minted by an operator CLI on the host and entered at final confirmation. LAN-wide unauthenticated provisioning is NOT accepted.

These are binding for all milestones below.

## Goal and explicit scope

Add a collapsed “Deploy new game server” section BELOW the fleet tiles on the Fleet page. Discover available maps/mods from approved local roots, gather initial setup, suggest or randomize valid port assignments, preview, create an isolated instance, register it without restarting existing games, and optionally start/test it with separate confirmation. Preserve existing fleet selection, thumbnails, tabs and in-memory drafts.

Python standard library backend and plain frontend; no runtime framework/build dependency. Use systemd user services and existing adapters. No firewall inspection requirement or firewall mutations, NAT/router configuration, public listing promise, remote hosts, game updates, server deletion UI or paid services. Warn that existing host/network policy can still prevent LAN access; never change rules as an automatic workaround. Existing local-copy and systemd mechanisms are sufficient; do not introduce an orchestration platform.

## UI workflow

1. Source: approved local installation selector, rescan button, version/build evidence, disk estimate and source validation warnings. Return opaque source/catalog IDs, not arbitrary filesystem inputs.
2. Identity: unique instance slug (generated from label, editable before creation), fleet label, distinct in-game hostname and description. Suggested hostname includes chosen map and short unique ID.
3. Map: picker of discovered mission+terrain pairs, thumbnail using existing image mapping. Missing terrain/mission/template disables the choice with a reason. Unknown/custom map gets a neutral image. Do not infer installation from owned DLC.
4. Mods: installed local @ directories and approved symlink targets; multi-select with Client / Server-only roles. Show required terrain assets separately and add them automatically to launch parameters. Dependencies must be explicitly confirmed if no trusted dependency metadata exists; flag missing dependencies, do not invent resolution. Preserve argument quoting for spaces and semicolons.
5. Initial settings: maximum players (conservative default 10, not a capacity promise), first/third-person selection mapped to the current supported setting, whitelist on/off (off default), world time mode, time acceleration, persistence on, optional MOTD. Use existing allowlisted validation. Gameplay JSON starts from the approved template; overrides remain off unless selected. Do not add arbitrary command-line arguments.
6. Access: optional masked join password and admin password; generate unique RCon secret internally. Secret fields have no GET echo, logs, localStorage or job-response values. Generate secret on final creation, not in public previews. No inheritance from source servers. If HTTPS is unavailable, disclose that browser-entered passwords travel over LAN HTTP; local secret entry is preferable.
7. Ports: suggested set with “Randomize available set” and advanced manual game/query/RCon fields; show reservations and observed conflicts distinctly. See allocator below.
8. Review: exact target ID/label, selected source/map/mods, estimated disk, fresh-world/no-player-data notice, ports, startup/autostart choices, local authorization if enabled. Final button says “Deploy NAME (ID)”; creates no server until confirmed.
9. Job progress: phase and observed byte/file counts when known, not invented percentages. Show sanitized failure details and retry/recovery instructions. Disable duplicate submit; refresh reconnects to job. Completed stopped instance appears immediately as its own fleet tile. Offer Open Home and Start and test LAN discovery.

## Catalog and source trust

Operator-owned local provisioning config defines allowed installation roots, approved external mod roots, template roots, target parent, port pools, disk reserve, limits and authorization mode. Local file is ignored by git, restrictive permissions; ship only a synthetic example. Browser cannot add paths or expand allowlists. Inspect existing config before changes and merge; no overwrite of unrelated keys.

Reuse missions()/terrain_mod_folder()/mods() behavior, but do not treat it as a full validator. Match mission suffix with shared addons/worlds assets OR standalone terrain/addons assets. Discover mission folders independently and require a trusted template pairing. Existing @ symlinks can be offered only if their resolved targets are inside approved roots; copy contents into the new instance, never preserve links to mutable live files. Reject traversal, escaping/nested symlinks, special device files and hardlink-based mutable sharing. Revalidate resolved paths and identity at use time.

Catalog refresh is read-only. Produce stable opaque IDs, relative display names, source revision/fingerprint, supported role, availability and reason. Do not return player names/IDs, secrets, full launch lines or private absolute paths. Cache scans with bounded lifetime. Bind deployment preview to catalog fingerprint; source updates during copy invalidate or fail the job, never silently produce mixed versions. Prevent concurrent update/provision operations on the same source. No need to stop the source game just to copy approved immutable assets.

## Port allocation and LAN discovery

Allocate a coordinated set, not unrelated random ports. Game base reserves the verified DayZ-required UDP block (current proposal base through base+4); explicit steamQueryPort is a separate nonoverlapping UDP assignment; RCon gets a unique loopback UDP port. Determine supported launch/config fields from current DayZ documentation/binary behavior before implementation; do not invent a -steamQueryPort flag if the setting belongs in serverDZ.cfg. Treat auxiliary bindings as version-dependent.

Pools are operator configured and exclude privileged ports, existing registry reservations, in-progress jobs, observed host listeners and the host’s ephemeral range where practical. Propose deterministic first-free by default; Randomize samples validated aligned blocks and query/RCon points using secrets, with bounded retries. Manual choices undergo identical validation. No fixed arithmetic that can exceed 65535. Reject booleans, malformed integers, duplicate and overlapping assignments.

Use one provisioning lock for allocation/registration and persistent job reservations. Preview reserves nothing indefinitely: issue expiring preview token, recheck and reserve atomically on confirm. Reservation prevents panel races, not external bind races. Before start inspect actual listeners, accounting for the same instance’s existing sockets; fail closed if ownership is ambiguous. Never kill a conflicting process. Report selected versus observed sockets after startup.

Write distinct hostname, explicit query port and game port consistently; bind game/query to the intended LAN-capable interface/all interfaces according to approved host config, RCon strictly loopback. Do not enable public forwarding or modify Steam-public-listing settings merely to make the LAN browser work. A dedicated query responder or fake discovery advertiser is not a substitute for DayZ discovery.

Verification states are separate: created, service command accepted, process running, mission ready, query reachable locally, query reachable from LAN client, listed in LAN browser, join verified. Use bounded Steam A2S_INFO queries with proper challenge handling and robust packet parsing to test query identity; a reply is not proof of browser listing. Use startup log evidence for mission readiness and detect script/config failures. Service active is insufficient.

Provide UI instructions and an explicit operator recording action for a SEPARATE LAN client: refresh stock DayZ LAN browser, verify distinct names and both entries simultaneously, join each, confirm correct map/mods. Record timestamp, client version, target ID and result, marked operator-reported. Do not infer remote success from localhost or direct-connect. If simultaneous LAN listing fails with alternate ports, report an unmet acceptance gate and investigate supported DayZ behavior; no guarantee until demonstrated. Direct-connect address is a fallback convenience only.

## Provisioning engine and recovery

Use a bounded background job queue, initially one provisioning job at a time, persisted under a private operator-owned state root. No request-long copy, uncontrolled threads or detached shell chains. Jobs have opaque IDs, client idempotency key, instance ID, phase, owned artifacts, catalog/preview fingerprints, reserved ports, observed progress and sanitized errors. Store no plaintext secrets in job journals.

Phases: validate request/approval → source and disk preflight → reserve ID/ports → create private staging tree → copy approved assets/templates → write fresh configuration/secrets → verify generated files/unit → publish installation → install new uniquely named unit → atomically merge registry → refresh runtime map → optional explicitly approved start → readiness/query checks.

Prefer reflink copies when supported; otherwise full copies. Estimate worst-case full-copy space and enforce free-space reserve; reflinks do not eliminate later disk growth. Never copy storage_*, profiles, databases, logs, crash dumps, credentials, .bak/.orig, generated equipment/player overrides or arbitrary unknown directories from a live source. Prefer an allowlisted asset manifest rather than only a blacklist. Include required binaries/libraries, terrain, selected mods and validated mod signing keys; keep mission/config templates separate. Set proper executable bits and ownership.

Fresh loadouts are empty; separate profiles/BattlEye/config/persistence paths and secrets per instance. Generate unit argument lists with proven systemd escaping (spaces, percent specifiers and newlines included); do not use shell=True. Validate systemd unit before installation. Never overwrite an existing instance directory, unit or registry ID. Autostart requires an explicit checkbox and only enables the newly created unit. daemon-reload is allowed after installation, never restart-all.

Write each config atomically with restrictive permissions for secrets; preserve backups of registry before merge. Publish staging with a same-filesystem rename. Multi-resource operations are not one filesystem transaction: journal checkpoints and reconcile after interruption. On failure do not restart existing games or delete unrelated files. Stop only a new instance actually started by that failed job. Retain quarantined job-owned files for recovery; explicit cleanup must verify ownership before deletion. Cancel is safe before commit; after publish/registration offer finish/reconcile rather than pretending nothing happened. Retry is idempotent and cannot duplicate the instance or launch a second process.

## Integrate V2 registry safely

Current app loads REGISTRY/RUNTIMES/DEFAULT_RUNTIME at import and UI only loads selector data from fleet. Introduce a registry manager with synchronized atomic add/reload; preserve existing runtime objects, locks/caches and default ID. Requests hold stable instance references; do not swap per-request globals. Fleet, sampler and HTTP target lookup use the same registry manager. No panel restart necessary after deployment.

First deployment when no instances.json exists must materialize the existing legacy instance unchanged and append the new one. Preserve loadout path, unit identity, ports and all private settings. Current parser accepts a legacy key syntactically but does not pass its value to _parse_instance; fix the imported-legacy contract and tests before relying on query_port=null in an explicit registry. Allow at most one validated imported legacy entry with unknown query port, and do not reserve unknown ports as if verified. Require operator resolution of unknown bindings that could conflict before new startup. Never convert an explicit missing/invalid override registry into silent legacy fallback.

Registry writes use global lock, disk revision comparison, temp-file/fsync/rename and validate the entire merged document. External modifications yield 409 and reconciliation, not lost updates. Two simultaneous deploys cannot claim the same ID/ports. A failed add does not remove existing instances.

## API proposal

- GET /api/provisioning/catalog: allowed choices, constraints, capacity estimates and fingerprints, no private paths/secrets.
- POST /api/provisioning/preview: validated selections/manual or randomized ports → expiring plan token, summary and blockers; no files/services created.
- POST /api/provisioning/jobs: preview token, explicit target confirmation, idempotency key and authorization proof → 202 job ID. Secrets sent only here if browser entry is approved.
- GET /api/provisioning/jobs/{job}: sanitized persisted status.
- POST /api/provisioning/jobs/{job}/cancel: safe phase-dependent cancellation.
- POST /api/instances/{id}/discovery-check: bounded local checks; does not start unless a separately confirmed lifecycle action does so.
- POST /api/instances/{id}/lan-acceptance: record operator-reported remote result distinctly from machine-observed evidence.

Add explicit global route dispatch BEFORE V2 unscoped alias handling (which currently rejects /api/* when there are multiple instances). Unknown IDs/actions never default to legacy. Bound bodies, scan/copy durations, rate and concurrent jobs; enforce same-origin/custom header plus the decided authorization. Approval expires, binds to plan digest and is consumed exactly once. Redact credentials from all exceptions, audit entries and progress. Expose only plan-owned file labels, not arbitrary paths.

## Coding-model execution plan

Use an isolated branch/worktree; production serves static files directly. Do not provision real servers, install units, restart games/panel, alter firewall or deploy code as part of implementation. Use fake service, copy and query adapters with temporary roots. No Steam/network downloads in tests. Read actual current code rather than assuming V2 status notes prove every safety requirement.

M0 — Audit and decisions: record D1–D4; map code changes and verify supported DayZ port/query settings using docs. Add regression tests for legacy materialization, registry parsing and global routing.
M1 — Catalog and preview: approved-root discovery, template pairing, mod copy/dependency validation, capacity estimates and port allocator. Tests for traversal/symlinks/stale source, collisions, exhausted pools and invalid manual values. No writes/services.
M2 — Job engine: persistent states, reservations, idempotency, staging copier, fresh configs/units/secrets, cancellation and fault recovery. Inject a failure after every phase, prove safe reconciliation.
M3 — Registration and lifecycle: atomic merged registry and runtime refresh, scoped start, listener preflight, query/readiness adapters. Test concurrent registration and external edits; source and existing instance never changed.
M4 — Fleet wizard: below cards, installed option pickers, randomized/manual ports, clear initial settings, preview/confirm/progress/retry, new tile and Home navigation. Preserve drafts during async catalog/fleet refresh. Accessibility, keyboard flow, delayed response and duplicate-click tests.
M5 — Acceptance/docs: synthetic end-to-end demo, deployment/recovery runbook, local approval CLI documentation and operator LAN acceptance checklist. Commit each passing milestone; checkpoint exact tests, limitations and unresolved gates in docs/V3-IMPLEMENTATION-STATUS.md. Do not claim complete with unresolved D1–D4 or missing safety tests.

## Required evidence

- Hash ALL A-instance writable artifacts and source assets before/after deploying B; A PID/unit/config/persistence/loadout/credentials remain unchanged. Include mutation failures and cancellation.
- Seed source with synthetic player IDs, credentials, persistence and generated mission code; assert none copied. Assert independent files/inodes for mutable state.
- Reflink fallback, insufficient disk, source changing mid-copy, invalid mission, missing mod keys/dependencies, duplicate ID, conflicting unit, existing target, socket conflict and startup failure all produce actionable safe results.
- Parallel previews/confirmations, replayed idempotency keys, registry external edit, app interruption at each checkpoint and resume never duplicate services or lose existing instances.
- All routes enforce authorization, input bounds and secret redaction; missing auth or cross-origin requests create nothing.
- Query parser handles malformed/truncated/challenge replies and wrong server identity; timeout stays unverified, not success.
- Browser interaction against synthetic fixtures: picker contents, randomize/manual override, review, confirmation, job progress after refresh, failure/retry, new card and exact Home routing. Demo actions must remain fake.
- Real acceptance only after separate approval: B starts on correct ports; no firewall changes; A and B appear simultaneously on a separate LAN client and both join correctly. Report blockers rather than silently weakening this requirement.

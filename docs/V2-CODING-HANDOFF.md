# V2 coding-model handoff

## Paste this task into the coding model

Implement the next unchecked milestone of docs/V2-MULTI-INSTANCE-SPEC.md in this repository. Read this handoff first, then the spec, README.md, app.py and static/index.html. Extend v1; do not rewrite the application or introduce runtime dependencies. Use a separate development worktree/branch so the live panel does not serve unfinished static assets from its checkout. Work only in that worktree and temporary synthetic fixture directories. Do not deploy, download game content, edit live server files, invoke real service mutations, change firewall rules or restart anything. Do not commit runtime data. Complete and test one milestone at a time, record evidence, then continue only within the assigned milestone range.

## Reading and source map

Baseline inspected: 071ef71. Check current HEAD and working tree before editing; preserve unrelated work. The spec describes the target, not current capabilities. Old installed skills may be stale: v1 now has shared configuration apply, rotating backups and mission XML/JSON editors. Inspect source rather than restoring older behavior.

| Area | Starting symbols |
|---|---|
| Singleton state | SERVER, MISSION_ROOT, DAYZ_UNIT, LOADOUT, RCON_PASSWORD_FILE, RCON_PORT, HISTORY_FILE, all caches/locks |
| Mission/loadouts | active_mission, item_classnames, safe_items, make_generated, apply_loadout |
| Map/mod service | terrain_mod_folder, missions, mods, current_map, apply_server, _extract_flag, _strip_existing_flag, _mod_flag |
| Status/players | server_status, _rcon_command, live_players, known_players, latest_logged_metrics |
| History/home | record_home_sample, home_overview, home_data |
| Editing/recovery | _write_server_settings, _write_economy, _write_messages, _write_gameplay, _apply_configuration, _default_config_paths, _restore_defaults, _restart_dayz |
| HTTP | Handler.do_GET/do_POST and response helpers; inspect exact class name |
| UI | api helper, renderSettings, updateGameplayEditorVisibility, loadGameplayForMap, dirty indicators, applyAllConfiguration, polling and startup |

Audit all callers after changing signatures. Small modules for registry/context and service adapters are welcome; avoid unrelated formatting or a framework migration.

## Milestones (each independently reviewable)

### M0 — Test harness and baseline
- Create standard-library unittest tests with synthetic two-instance trees; cover existing validation, mission targeting, quoted flags, backups and shared-apply restart count.
- Inject/mock service and RCon calls before tests invoke handlers. Make imports side-effect-free.
- Deliver: tests runnable via `python3 -m unittest discover -s tests -v`; route/feature checklist in docs/V2-IMPLEMENTATION-STATUS.md.
- Gate: no real files/services touched; existing v1 semantics characterized.

### M1 — Registry, contexts and legacy compatibility
- Implement registry parsing/validation, immutable config and per-instance runtime. Add ignored local registry pattern and a synthetic two-instance example.
- No registry means one legacy instance with unchanged paths; invalid registry never triggers fallback.
- Add read-only validation CLI and document usage. CLI must not connect to RCon or create secrets.
- Gate: schema, paths, ports, legacy env overrides and invalid-input tests pass.

### M2 — Explicit-context backend
- Thread context through every path/service/history/RCon operation; eliminate hardcoded restart/status targets.
- Preserve v1 config and generation logic; separate locks/caches/history. Add revision checks and fault-injection tests.
- Gate: run every functional operation against B, compare all A hashes and fake service calls, including concurrent tests. No context-swapping globals.

### M3 — Scoped HTTP and lifecycle
- Implement fleet endpoint, all scoped v1 routes, lifecycle actions, legacy alias rules and mutation protections.
- Implement sanitized structured errors and bounded status collection; unknown IDs never choose default.
- Gate: HTTP fixture tests exercise every route for A and B, errors, collisions, stale revisions and zero/one restart behavior.

### M4 — Fleet and instance-aware UI
- Add fleet view/selector without dropping v1 styling or controls. Bind drafts, pollers and async responses to instance IDs; map-specific drafts also bind to mission.
- Add explicit-target confirmation for disruptive actions and stopped/unavailable states. Preserve gameplay editor on repeated renderSettings calls.
- Gate: browser interaction against synthetic fixture backend, including delayed responses and switching mid-edit/apply. If browser automation is unavailable, provide exact manual checklist and mark gate unverified. Never claim JS syntax proves interactions.

### M5 — Migration/runbook and release review
- Add operator provisioning/migration/rollback runbook, synthetic service examples and acceptance checklist. Explain independent installs, fresh persistence, query-port uncertainty and LAN-only firewall boundaries.
- Update README with implemented behavior, CLI commands and limitations. Only label implemented features after tests.
- Gate: full offline test suite, Python syntax, extracted page JS syntax, diff review and public-data audit. Keep live acceptance pending until separately authorized and proven.

## Working rules for a smaller model

1. Start each milestone with a short list of files/functions to change. Do not implement all milestones in one giant patch.
2. Write or extend failing regression tests first when changing targeting or apply logic. Use synthetic alpha/beta trees with deliberately different mission names, ports, players and presets.
3. Do not simplify away validation, backup retention, terrain dependencies, mod quoting, existing settings or dirty indicators to make tests pass.
4. Keep service operations behind one adapter. Unit tests must fail if an unexpected real subprocess/network action escapes.
5. Never substitute game-join proof with active systemd or query replies. Keep implementation, synthetic validation and live validation separate.
6. Keep the public repository free of real player IDs, host-specific runtime paths, credentials, logs, registry data and live screenshots. Synthetic values must be labeled.
7. If the spec conflicts with actual source or documented DayZ behavior, record the concrete evidence and stop only the affected decision. Do not invent flags or silently relax isolation.
8. Commit one passing milestone at a time on the development branch. Do not merge/deploy automatically.

## Required checkpoint after every milestone

Update docs/V2-IMPLEMENTATION-STATUS.md (create during M0) with:
- Milestone completed/in progress; commit and changed files.
- Exact test commands and observed counts/results; unverified checks separately.
- API/schema decisions and any deviations requiring review.
- Remaining work, next milestone and explicit live-deployment status.

Provide the same short summary in the model reply. A checkpoint is a handoff, not a substitute for tests.

## Suggested review focus

An independent reviewer should first inspect path/service isolation and concurrent request handling, then write/restart ordering, stale-request UI behavior, and migration compatibility. Search for all old singleton identifiers and literal dayz-server.service references; acceptable remaining uses must be defaults/examples, not runtime target selection. Verify secrets never enter JSON/log output. Budget frontier-model review for these boundaries rather than routine markup work.

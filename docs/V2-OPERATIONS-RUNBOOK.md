# V2 multi-instance operations runbook

Status: implementation guidance for a future operator-approved rollout. It is
not proof that two DayZ servers run or appear together in the LAN browser. No
live servers were provisioned or changed while writing this document.

## Safety model

- Use independent installations and writable state for each server: mission and
  persistence, profiles/logs, BattlEye files, loadout data, and systemd unit.
- Do not clone a live persistence database or let two processes write the same
  files. Start the second server with fresh persistence.
- RCon should listen on loopback only. Do not put its password in the registry;
  the registry contains only the secret-file path.
- Never use the web panel to edit arbitrary paths, service names, or unit files.
  The registry is administrator-managed local configuration.
- The V2 application and synthetic tests do not provide authentication. Keep
  the panel on a trusted LAN and restrict it with the host firewall.

## Registry setup

1. Keep a private copy of the current unit/configuration mapping outside Git.
   Inspect the running service's unit and command line, `serverDZ.cfg`, mission
   root, profiles, loadout file, RCon binding, and actual game/query sockets.
   Avoid copying credentials or player data into issue trackers or commits.
2. Create local `config/instances.json` from
   [`instances.example.json`](../config/instances.example.json), replacing every
   synthetic path and label with the verified local values. The example is
   ignored neither as code nor executable config; its `/tmp/dayz-v2-synthetic`
   paths are placeholders only. The real `config/instances.json` is ignored by
   Git.
3. Preserve the existing service, ports, install and persistence as the first
   instance. Give every later instance a unique ID, service unit, installation,
   profile tree, loadout file and port reservation. Set the intended
   `default_instance_id` explicitly.
4. Run `python3 app.py --validate-instances`. This is read-only: it validates
   schema, IDs, paths/overlap and declared port reservations. It does **not**
   read socket ownership, prove the settings in the service/config match the
   registry, authenticate RCon, or start a service. Resolve those separately
   before any start.
5. Review the mapping by hand against actual unit and config files. Confirm the
   service's `-config`, `-profiles`, `-port`, `-steamQueryPort`, mod flags and
   mission template. Do not assume `-port` relocates query, RCon, or every
   auxiliary socket. If the query port cannot be proved, leave it unverified
   and do not claim LAN discovery.

## Port and unit planning

The spec's second-instance allocation—UDP game reservation 2402–2406, query
UDP 27026, loopback RCon 28026—is only a candidate. Check it against configured
reservations and actual host listeners immediately before provisioning. The
legacy query port is unknown until verified. A clean preflight does not remove
the bind race; inspect service startup output if a bind fails.

For each intended unit, inspect and preserve unrelated directives. Use an
instance-specific `ExecStart`, config, profiles and data paths. Quote arguments
containing spaces and semicolon-separated mod lists correctly. Ensure RCon's
bind address is loopback, not the LAN address. Run `systemd-analyze verify` on a
new unit file before approval to install it; do not overwrite the existing
service template or the running unit as part of this code release.

Firewall policy should allow only the game and verified query UDP ports needed
from the intended LAN. Keep RCon loopback-only and the unauthenticated manager
off public interfaces. Firewall changes are separate privileged operations and
are not performed by the application.

## Migration and controlled rollout

1. **Plan only:** record a sanitized mapping of each ID to label, service,
   installation, profiles, mission and ports. Keep absolute paths, credentials,
   player IDs and logs private.
2. **Back up privately:** make a recoverable copy of registry inputs and existing
   unit/config files. Do not treat the panel's `.orig` snapshots as a substitute
   for a host-level backup.
3. **Import existing server:** define it as the first instance without changing
   its service or persistence. Start the new panel code separately; do not
   restart the DayZ service just to test the panel.
4. **Provision second server only after separate approval:** use a separate
   installation and fresh persistence; validate its unit/config/ports and
   RCon binding before enabling or starting it.
5. **Verify one server at a time:** inspect systemd state, startup log and bound
   sockets. `active/running` is not mission readiness. Direct connect is not LAN
   discovery proof.
6. **Release gates:** use the checklist in the spec. Both servers must appear
   simultaneously in a separate LAN client's DayZ LAN browser and each must be
   joined successfully. Also prove editing/restarting/restoring B leaves A's
   process, persistence and occupied client undisturbed. Measure CPU, RSS,
   memory availability and swap under representative play, and verify reboot
   recovery before calling the release accepted.

The current implementation does not automatically check live port collisions,
provision an installation/unit, download Steam content, or verify client-side
discovery. Those remain operator preflight and acceptance tasks. Never report a
candidate query port or a successful direct-connect as verified LAN discovery.

## V3 M3 routes (development branch)

Global (any fleet size, same-origin header on POST): `GET /api/provisioning/catalog`
(`enabled:false` + reason when unconfigured), `POST /api/provisioning/preview`,
`POST /api/provisioning/jobs` (202 + job id), `GET /api/provisioning/jobs[/{id}]`,
`POST /api/provisioning/jobs/{id}/cancel`. Unknown `/api/provisioning/*` is 404.

Scoped under `/api/instances/{id}/`: `POST start` (refuses with 409 `port_conflict`
if another process holds its ports; never kills anything), `GET readiness`
(service, process, mission marker from RPT, local A2S query; unverified is null),
`POST lan-acceptance` (operator-reported, `client_version`, `result`, `notes`),
`GET logs?file=rpt|script|error|adm|console&tail=N[&filter=login]` (sanitized;
`raw=1` needs the app header). The mission-ready markers are version dependent.

## Rollback

Rollback should affect the panel/registry or the specifically approved new
instance only:

1. Identify and confirm the exact instance ID and service before any lifecycle
   action. Stop only the newly provisioned instance if the operator approved
   that action; do not stop the existing server as a cleanup shortcut.
2. Preserve the new instance's logs and persistence for diagnosis. Do not erase
   its data or restore the existing server's persistence from a copied tree.
3. Restore the prior panel checkout and private registry backup. If returning to
   V1, remove/rename the V2 registry only after checking the V1 path environment
   variables and defaults; missing registry intentionally selects one legacy
   instance, while a malformed registry fails closed.
4. Restart only the panel when the approved rollback requires it. Verify the
   original DayZ service, PID, ports and persistence remain unchanged.

## Current verification status

Offline implementation tests use synthetic files, fake service adapters and
fake RCon. Browser interactions are not yet verified because managed-browser
policy blocked the disposable localhost fixture. The exact browser checklist is
in [V2 implementation status](V2-IMPLEMENTATION-STATUS.md). No live migration,
server restart, LAN discovery, gameplay join, capacity or reboot result is
claimed.

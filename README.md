# Another DayZ SA Control Plane

A lightweight LAN web panel for a DayZ Standalone dedicated server. The backend uses Python's standard library; the frontend is a single static HTML page. The heading uses [28 Days Later by Filmhimmel](https://www.dafont.com/28-days-later.font), listed as free for personal use.

## Screenshots

These are screenshots of the app populated with synthetic demo data; they do not show a live server or real players.

![Home dashboard with synthetic demo data](screenshots/home.png)

![Server Configuration with synthetic demo data](screenshots/server-configuration.png)

## Features

- **Home:** server state, map and running mods, host/server resource stats, connection history and daily connection charts.
- **Loadouts:** default and per-player item loadouts, including one level of contained items.
- **Server Configuration:** map and mod selection, a simplified `types.xml` loot editor, curated `serverDZ.cfg` settings/MOTD controls, and per-mission editors for `messages.xml` and `cfggameplay.json`. The gameplay-settings enable flag is explicit because DayZ ignores `cfggameplay.json` unless enabled in `serverDZ.cfg`.
- **Apply controls:** save configuration for the next restart, or apply everything and restart once. Unsaved page edits are marked and are discarded by reloading.
- **Recovery:** five rotating `.bak` snapshots and a local `.orig` baseline for supported configuration files.

## V2 multi-instance implementation

The development branch now contains an instance registry, isolated per-server
backend contexts, scoped APIs, a fleet view and an instance selector. With no
`config/instances.json`, the manager retains the single-instance V1 path
fallback. An invalid registry fails closed. Registry values are local path and
port references—not passwords—and `config/instances.json` is ignored by Git.
Start from the synthetic example only as a schema reference; its `/tmp` paths
are not install instructions.

Validate a local registry without contacting services or changing files:

```sh
python3 app.py --validate-instances
```

This validates registry structure and reservations, not host socket availability,
actual DayZ query behavior, mission readiness, or LAN discovery. See the
[multi-instance operations runbook](docs/V2-OPERATIONS-RUNBOOK.md) before
provisioning. Do not call V2 released until the operator-approved two-server
LAN discovery, join, isolation, resource and reboot gates are completed.

Implementation details:

- [V2 multi-instance specification](docs/V2-MULTI-INSTANCE-SPEC.md)
- [Coding-model handoff and milestones](docs/V2-CODING-HANDOFF.md)
- [V2 implementation status and evidence](docs/V2-IMPLEMENTATION-STATUS.md)

## Planned: Deploy new game server

[Provisioning wizard build specification](docs/V3-DEPLOY-SERVER-SPEC.md) covers local map/mod discovery, initial settings, port allocation, isolated creation and LAN-discovery acceptance. Proposed defaults require owner decisions D1–D4 before deployment writes are implemented.

## Run

```sh
python3 app.py
```

Open `http://<server-host>:9797/` from the LAN. The supplied `systemd/dayz-control.service` is a template; adjust its working directory for your checkout before installing it as a user service. Set `DAYZ_SERVER_DIR` and `DAYZ_SERVER_UNIT` when the DayZ server files or unit are not under the defaults (`~/gameservers/dayz-server` and `~/.config/systemd/user/dayz-server.service`).

### Local synthetic demo

To preview V2 without a DayZ install or changing any configured server:

```sh
python3 demo.py
```

Open `http://127.0.0.1:9798/`. The demo binds to loopback, creates temporary
Alpha/Beta fixture trees, and replaces systemd and RCon with fake adapters.
Configuration edits and lifecycle buttons affect only those fixtures. Press
Ctrl-C to stop it; temporary data is removed automatically. To view a demo
running on another host, use an SSH local port forward, for example
`ssh -L 9798:127.0.0.1:9798 <user>@<host>`, then open the same loopback URL in
your browser. Do not change the bind address to expose this unauthenticated
demo to a network.

## Local data

Player-specific loadouts are runtime data. `config/loadout.json` is intentionally not tracked; the app starts with an empty configuration when it is absent. `config/loadout.example.json` shows the expected shape.

## License

The project code is licensed under the MIT License; see [LICENSE](LICENSE). Bundled third-party artwork, game/map imagery, trademarks, and fonts are not relicensed by this project and remain subject to their respective rights and terms.

## Important

This panel is intended for a trusted LAN. It binds to `0.0.0.0:9797` and has no built-in authentication, so restrict access with the host firewall and do not expose it directly to the internet. Applying a loadout restarts DayZ; configuration changes can either be saved for the next restart or applied with an immediate restart.

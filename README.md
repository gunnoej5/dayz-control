# Another DayZ SA Control Plane

A lightweight LAN web panel for a DayZ Standalone dedicated server. The backend uses Python's standard library; the frontend is a single static HTML page. The heading uses [28 Days Later by Filmhimmel](https://www.dafont.com/28-days-later.font), listed as free for personal use.

## Current screenshots

Captured from the running app after the centered 28 Days Later header update.

![Home dashboard with server status and statistics](screenshots/home.png)

![Server Configuration showing the selected map and running mods](screenshots/server-configuration.png)

## Features

- **Home:** server state, map and running mods, host/server resource stats, connection history and daily connection charts.
- **Loadouts:** default and per-player item loadouts, including one level of contained items.
- **Server Configuration:** map and mod selection, a simplified `types.xml` loot editor, and a curated `serverDZ.cfg` editor with MOTD controls.
- **Apply controls:** save configuration for the next restart, or apply everything and restart once. Unsaved page edits are marked and are discarded by reloading.
- **Recovery:** rotating `.bak` snapshots and a local `.orig` baseline for supported configuration files.

## Run

```sh
python3 app.py
```

Open `http://<server-host>:9797/` from the LAN. The supplied `systemd/dayz-control.service` can be installed as a user service if desired.

## Important

This panel is intended for a trusted LAN. It binds to `0.0.0.0:9797` and has no built-in authentication, so restrict access with the host firewall and do not expose it directly to the internet. Applying a loadout restarts DayZ; configuration changes can either be saved for the next restart or applied with an immediate restart.

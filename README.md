# DayZ Control

A small LAN-only DayZ dedicated-server panel: Python standard library backend, one static HTML/JS page, no dependencies. It listens on `0.0.0.0:9797` with no authentication; restrict reachability at the host/LAN firewall.

## Run

```sh
cd ~/dayz-control
python3 app.py
```

Open `http://<host-lan-address>:9797/`.

The supplied `systemd/dayz-control.service` is a user unit; it is provided but not installed or enabled by this project. To install it:

```sh
mkdir -p ~/.config/systemd/user
cp ~/dayz-control/systemd/dayz-control.service ~/.config/systemd/user/dayz-control.service
systemctl --user daemon-reload
systemctl --user enable --now dayz-control.service
```

The UI changes restart `dayz-server.service`. The map picker lists mission folders and disables maps without a corresponding `addons/worlds_<suffix>*.pbo`. Mods are limited to existing `@`-prefixed directories/symlinks and selecting unused/client `-mod`/server-only `-serverMod`; no Workshop install/download capability is present.

## Loadout model

`config/loadout.json` stores `default.items` and per-Steam64 `players.<id>.items`. Each entry is a classname and count, chosen from the active Chernarus mission's `db/types.xml` and `db/economy.xml`. Applying regenerates only the sentinel-delimited block in the mission's `init.c`, backs up the original to `init.c.bak` on first write, and restarts the server.

**V1 limitation:** items are flat additions into the player's inventory via `CreateInInventory`; there is no clothing-slot targeting, nested attachments, or gear replacement. Player-specific items are additive to the default items and existing mission starting gear.

## Live verification (2026-12-15)

Verified on the running host service. The loadout test temporarily applied one `Apple` to the default list. The generated code branches using `player.GetIdentity().GetId()` inside `StartingEquipSetup`; this build accepted `PlayerBase.GetIdentity()` and compiled the mission cleanly. The test item was then removed from `config/loadout.json` and a clean Chernarus restart completed.

Relevant journal excerpts:

```text
Dec 15 08:55:46 ... systemd[...]: Stopping dayz-server.service...
Dec 15 08:55:47 ... systemd[...]: Started dayz-server.service - DayZ dedicated server (Chernarus, :2302).
Dec 15 08:56:06 ... DayZServer[570529]: Mission read.
Dec 15 08:56:35 ... systemd[...]: Started dayz-server.service - DayZ dedicated server (Chernarus, :2302).
Dec 15 08:56:49 ... DayZServer[571940]: Mission read.
Dec 15 08:57:24 ... systemd[...]: Started dayz-server.service - DayZ dedicated server (Chernarus, :2302).
Dec 15 08:57:43 ... DayZServer[573595]: Mission read.
Dec 15 08:58:12 ... systemd[...]: Started dayz-server.service - DayZ dedicated server (Chernarus, :2302).
Dec 15 08:58:31 ... DayZServer[575115]: Mission read.
```

The `08:56:06` boot loaded the temporary Apple test and is the empirical `GetIdentity()`/generated-script compile proof. The `08:56:49` and `08:57:43` boots are respectively Livonia (`dayzOffline.enoch`) and restored Chernarus (`dayzOffline.chernarusplus`); both printed `Mission read.`. The final `08:58:31` boot is Chernarus with the test item removed. Targeted journal inspection found no script compile/parse error in these boots. Normal vanilla asset warnings and unrelated legacy preset/world warnings may still appear.

Final verified server state: `dayz-server.service` active, `NRestarts=0`, `serverDZ.cfg` template is `dayzOffline.chernarusplus`, and `config/loadout.json` has empty default and player item lists.

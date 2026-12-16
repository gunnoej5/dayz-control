# DayZ Control

A small LAN-only DayZ dedicated-server panel: Python standard library backend, one static HTML/JS page, no dependencies. It listens on `0.0.0.0:9797` with no authentication; restrict reachability at the host/LAN firewall.

## Run

```sh
cd ~/dayz-control
python3 app.py
```

Open `http://<host-lan-address>:9797/`.

## Home dashboard

The Home tab summarizes the live service state, configured map and launch mods, successful connections and unique Steam accounts found in the 100 most recently retained server RPT logs, and recent connection events. Server-process RSS and average CPU are read from `/proc`/`ps`; Panel RTT measures the browser's HTTP round-trip to this panel, not a DayZ player's in-game ping. The clock section shows the configured `serverTime` mode, host-local time, and day/night acceleration settings. It does not claim to expose the live accelerated in-game clock or a live online-player count; those need a game-side/RCon telemetry source not currently configured.

The supplied `systemd/dayz-control.service` is a user unit; it is provided but not installed or enabled by this project. To install it:

```sh
mkdir -p ~/.config/systemd/user
cp ~/dayz-control/systemd/dayz-control.service ~/.config/systemd/user/dayz-control.service
systemctl --user daemon-reload
systemctl --user enable --now dayz-control.service
```

The Loadouts tab's existing Apply action restarts `dayz-server.service`. The Server Configuration tab provides **Apply for next restart** (save without interrupting the server) and **Apply and restart**. A pending restart is surfaced in the status bar for changes to `serverDZ.cfg`, `types.xml`, `init.c`, or the server unit.

The map picker lists mission folders and marks a map installed if its terrain is found either in the shared `addons/` folder (older maps: Chernarus, Livonia) **or** in its own top-level `<suffix>/addons/` folder (newer DLC maps: Sakhal, Nasdara, shipped exactly like a Workshop mod, just without an `@` prefix). When such a map is selected, its terrain folder is automatically added to `-mod=` on apply — this is required infrastructure, not an optional admin choice, and is not exposed as a toggle. Separately, existing `@`-prefixed directories/symlinks can be selected as unused/client `-mod`/server-only `-serverMod`; no Workshop install/download capability is present.

The Economy editor reads only the configured map's `db/types.xml`, with classname search, category filtering, paged rows, multi-select, and percentage adjustment for `nominal`, `min`, `lifetime`, or `restock`. It edits existing entries only, validates nonnegative integer values and `min <= nominal`, preserves comments/formatting, and creates `types.xml.bak` before its first write. It does not import new mod entries or edit other economy files.

The Server Configuration tab has one expandable group each for Map & Mods, Loot Economy, Server Settings, and Recovery; all controls inside each group are shown together, without nested accordions. Unsaved edits are highlighted at the field and section level; they exist only in the current page, so reloading discards them and reloads saved values. The server settings editor is a curated allowlist of common `serverDZ.cfg` options (identity, access, gameplay, world time, queue, and telemetry). It edits the in-game chat MOTD as one message per line and its interval (`motd[]` and `motdInterval`). One shared **Apply all** action saves pending map/mod, economy, and server settings changes together; its restart variant performs a single DayZ restart after all sections validate and save. Economy edits target the map currently selected in the same form. It does not return or modify `password`, `passwordAdmin`, or unknown settings; existing lines and values outside the form are retained. The page uses `static/favicon.svg` as its browser-tab icon. The panel itself remains LAN-only and has no app-level authentication.

Every config file changed by the panel (including the saved loadout JSON) gets a rolling set of at most five `*.bak` revisions, plus an immutable `*.orig` snapshot. On upgrade, an existing legacy one-time `.bak` is preferred as the original; otherwise `.orig` is captured before the panel's first write. **Restore to Bohemia Defaults** restores the saved baselines for `serverDZ.cfg`, the DayZ systemd launch unit, and the current plus original-default mission's `types.xml`/`init.c`; it leaves the panel's saved player loadout presets alone and does not download a fresh vendor package. Restore-for-next-restart and restore-and-restart are separate actions.

## Loadout model

`config/loadout.json` stores `default.items` and per-Steam64 `players.<id>.items`. Entries have `classname` and `count` (1–100), with optional `contains` for cargo contents. Classnames are validated against the active mission's `db/types.xml` and `db/economy.xml`. The category picker groups items using each `<type>`'s `<category name="..."/>` in `types.xml`; `clothes` is labeled Clothing, while missing/unknown categories, `lootdispatch`, and economy-only entries appear under Other. Applying regenerates only the sentinel-delimited block in the mission's `init.c`, preserves rolling backups and an immutable `.orig` baseline for actual edits, and restarts the server.

The picker uses collapsible category groups, a global filter, item checkboxes, and quantity steppers. An item may contain a one-level list of items, for example `{"classname":"HikingJacket_Black","count":1,"contains":[{"classname":"Apple","count":1}]}`. Nested children cannot themselves contain items. Cargo/slot compatibility is not validated; the game engine may reject an incompatible combination and report a warning at runtime. Items are additions to player inventory (no clothing-slot targeting or gear replacement). Player-specific items are additive to the default items and existing mission starting gear.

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

## Nested loadout verification (2026-12-15)

Applied a temporary default loadout through the running panel API: one `HikingJacket_Black` containing one `Apple`. The generated Enforce Script uses `EntityAI` for the returned parent and calls `dc_parent_1.GetInventory().CreateInInventory("Apple")` inside the parent entity's inventory. The API compiled and the live server loaded the mission; targeted journal inspection found no generated-block script compile/parse errors. The test loadout was then cleared through the API and the clean mission loaded again.

Relevant journal excerpt:

```text
Dec 15 09:57:24 dayz-host DayZServer[706924]: Mission read.
Dec 15 09:58:25 dayz-host DayZServer[708816]: Mission read.
```

The first boot had the nested test configured; the second is the clean restart. No player connected during this verification, so actual in-world cargo insertion was not observed; the live proof establishes generated-script acceptance and mission load, not a client-side inspection of the spawned jacket. The server's existing unrelated preset/world warnings may still appear.

Final state after verification: `config/loadout.json` is empty, `dayz-server.service` is active with `NRestarts=0`, map remains `dayzOffline.chernarusplus`, and `-mod="@CF;@ZomBerry Admin Tools"` is unchanged.

## Sakhal and Nasdara (2026-12-15, follow-up)

Initial terrain detection only checked the shared `addons/` folder and incorrectly reported Sakhal and Nasdara as "terrain not installed" even though the owning Steam account (`server-instance`) does own both Frostline and Badlands DLC. The actual cause: both ship as self-contained top-level folders (`sakhal/addons/*.pbo`, `nasdara/addons/*.pbo`) structured like Workshop mods, not merged into the shared `addons/` folder the way Chernarus/Livonia are. They need `-mod=sakhal` / `-mod=nasdara` respectively to actually load — confirmed by switching the live server to each map with that flag added, both reaching `Mission read.` with zero restarts and no script errors (Sakhal: `09:22:13`, PID 623799; Nasdara: `09:23:49`, PID 628463), then restoring to Chernarus (`09:24:37`, clean). `app.py`'s `terrain_mod_folder()` now detects this pattern automatically and `apply_server()` adds the terrain folder to `-mod=` without the admin needing to configure it manually.

Bohemia's own `DayZ-Central-Economy` reference repo lists `dayzOffline.nasdara` and `dayzOffline.sakhal` as full first-class mission folders (complete with seasonal-event variants), corroborating that these are officially supported maps, not beta/experimental content.

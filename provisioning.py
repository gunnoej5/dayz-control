"""Read-only provisioning catalog, capacity estimate and port allocator (V3 M1).

Nothing here writes files, starts services, or contacts the network. The
operator-owned config/provisioning.json defines every trusted root; the
browser can only choose opaque IDs returned by the catalog.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from instances import ID_PATTERN, InstanceRegistry

PORT_FLOOR, PORT_CEIL = 1024, 65535
GAME_BLOCK = 5            # base .. base+4 reserved as one UDP block
GAME_STRIDE = 10          # aligned candidate bases inside a game pool
LEGACY_QUERY_PORT = 27016  # engine default when steamQueryPort is unset
PLAN_TTL_SECONDS = 600
CATALOG_TTL_SECONDS = 30
WALK_LIMIT = 200000
MAX_MODS = 64

ASSET_DIRS = frozenset({"addons", "keys", "dta", "battleye"})
NON_TERRAIN_DIRS = ASSET_DIRS | {"mpmissions", "profiles", "logs", "config", "battleye"}
SERVER_BINARIES = ("DayZServer_x64", "DayZServer")
MISSION_PATTERN = re.compile(r"dayzOffline\.([A-Za-z0-9_]+)\Z")


class ProvisioningError(Exception):
    """Base class; messages never contain filesystem paths or secrets."""


class ConfigError(ProvisioningError, ValueError):
    pass


class PortError(ProvisioningError, ValueError):
    pass


class PoolExhausted(PortError):
    pass


class PortConflict(PortError):
    pass


class InvalidPort(PortError):
    pass


class ListenerProbeError(ProvisioningError):
    pass


class PlanTokenError(ProvisioningError):
    pass


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

_CONFIG_KEYS = {"approved_install_roots", "approved_mod_roots", "template_roots", "target_parent",
                "port_pools", "disk_reserve_bytes", "max_instances", "authorization_mode"}
_POOL_KEYS = ("game", "query", "rcon")


@dataclass(frozen=True)
class ProvisioningConfig:
    approved_install_roots: tuple[Path, ...]
    approved_mod_roots: tuple[Path, ...]
    template_roots: tuple[Path, ...]
    target_parent: Path
    port_pools: dict[str, tuple[tuple[int, int], ...]]
    disk_reserve_bytes: int
    max_instances: int
    authorization_mode: str

    @property
    def writes_enabled(self) -> bool:
        return self.authorization_mode == "local_token"


def _cfg_path(value: Any, name: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ConfigError(f"{name} must be an absolute path string")
    raw = Path(value)
    if not raw.is_absolute() or ".." in raw.parts:
        raise ConfigError(f"{name} must be an absolute path without '..'")
    return raw


def _cfg_paths(value: Any, name: str, *, allow_empty: bool) -> tuple[Path, ...]:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ConfigError(f"{name} must be a" + (" " if allow_empty else " non-empty ") + "list of absolute paths")
    return tuple(_cfg_path(item, name) for item in value)


def _cfg_int(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{name} must be an integer from {low} to {high}")
    return value


def parse_config(raw: Any) -> ProvisioningConfig:
    if not isinstance(raw, dict):
        raise ConfigError("Provisioning config must be a JSON object")
    if set(raw) != _CONFIG_KEYS:
        raise ConfigError("Provisioning config keys do not match the schema")
    pools_raw = raw["port_pools"]
    if not isinstance(pools_raw, dict) or set(pools_raw) != set(_POOL_KEYS):
        raise ConfigError("port_pools must define exactly game, query and rcon")
    pools: dict[str, tuple[tuple[int, int], ...]] = {}
    for key in _POOL_KEYS:
        ranges = pools_raw[key]
        if not isinstance(ranges, list) or not ranges:
            raise ConfigError(f"port_pools.{key} must be a non-empty list of [low, high]")
        parsed = []
        for item in ranges:
            if not isinstance(item, list) or len(item) != 2:
                raise ConfigError(f"port_pools.{key} entries must be [low, high]")
            low = _cfg_int(item[0], f"port_pools.{key}", PORT_FLOOR, PORT_CEIL)
            high = _cfg_int(item[1], f"port_pools.{key}", PORT_FLOOR, PORT_CEIL)
            if low > high:
                raise ConfigError(f"port_pools.{key} range has low greater than high")
            parsed.append((low, high))
        pools[key] = tuple(sorted(parsed))
    mode = raw["authorization_mode"]
    if mode not in ("disabled", "local_token"):
        raise ConfigError("authorization_mode must be 'disabled' or 'local_token'")
    return ProvisioningConfig(
        approved_install_roots=_cfg_paths(raw["approved_install_roots"], "approved_install_roots", allow_empty=False),
        approved_mod_roots=_cfg_paths(raw["approved_mod_roots"], "approved_mod_roots", allow_empty=True),
        template_roots=_cfg_paths(raw["template_roots"], "template_roots", allow_empty=False),
        target_parent=_cfg_path(raw["target_parent"], "target_parent"),
        port_pools=pools,
        disk_reserve_bytes=_cfg_int(raw["disk_reserve_bytes"], "disk_reserve_bytes", 0, 1 << 60),
        max_instances=_cfg_int(raw["max_instances"], "max_instances", 1, 256),
        authorization_mode=mode,
    )


def load_config(project_root: Path, path: Path | None = None,
                environ: dict[str, str] | None = None) -> ProvisioningConfig | None:
    """Return the config, or None (provisioning disabled) when the file is absent.

    A present-but-invalid file raises ConfigError; it is never treated as a
    default allowlist.
    """
    env = os.environ if environ is None else environ
    selected = path
    if selected is None:
        override = env.get("DAYZ_PROVISIONING_FILE")
        selected = Path(override).expanduser() if override else Path(project_root) / "config" / "provisioning.json"
    try:
        info = selected.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError("Could not read provisioning config") from exc
    if info.st_mode & 0o022:
        raise ConfigError("Provisioning config must not be group- or world-writable")
    try:
        raw = json.loads(selected.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError("Provisioning config is not valid JSON") from exc
    return parse_config(raw)


# --------------------------------------------------------------------------
# Catalog scanner (read-only)
# --------------------------------------------------------------------------

def _inside(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _opaque_id(kind: str, resolved: Path) -> str:
    return hashlib.sha256(f"{kind}\0{resolved}".encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _tree_summary(top: Path, limit: int = WALK_LIMIT, prefix: str = "") -> dict[str, Any]:
    """Bounded deterministic walk. Never follows links; flags unsafe content."""
    digest = hashlib.sha256()
    files = size = 0
    problem = None
    truncated = False
    stack = [top]
    while stack and problem is None and not truncated:
        current = stack.pop()
        try:
            names = sorted(os.listdir(current))
        except OSError:
            problem = "unreadable directory"
            break
        subdirs = []
        for name in names:
            child = current / name
            try:
                info = os.lstat(child)
            except OSError:
                problem = "unreadable entry"
                break
            rel = prefix + str(child.relative_to(top))
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                problem = "contains a symlink"
                break
            if stat.S_ISDIR(mode):
                subdirs.append(child)
                continue
            if not stat.S_ISREG(mode):
                problem = "contains a special file"
                break
            if info.st_nlink > 1:
                problem = "contains a hardlinked file"
                break
            files += 1
            size += info.st_size
            digest.update(f"{rel}\0{info.st_size}\0{info.st_mtime_ns}\n".encode("utf-8", "surrogateescape"))
            if files >= limit:
                truncated = True
                break
        stack.extend(reversed(subdirs))
    return {"files": files, "bytes": size, "hash": digest.hexdigest(), "problem": problem, "truncated": truncated}


def _combine(parts: list[dict[str, Any]]) -> dict[str, Any]:
    digest = hashlib.sha256()
    out = {"files": 0, "bytes": 0, "problem": None, "truncated": False}
    for part in parts:
        digest.update(part["hash"].encode())
        out["files"] += part["files"]
        out["bytes"] += part["bytes"]
        out["problem"] = out["problem"] or part["problem"]
        out["truncated"] = out["truncated"] or part["truncated"]
    out["hash"] = digest.hexdigest()
    return out


def _world_asset(addons: Path, suffix: str) -> bool:
    """True if addons/ holds worlds_<suffix>.pbo or worlds_<suffix>_*.pbo."""
    wanted = "worlds_" + suffix.lower()
    try:
        for name in os.listdir(addons):
            low = name.lower()
            if low.endswith(".pbo") and (low[:-4] == wanted or low.startswith(wanted + "_")):
                info = os.lstat(addons / name)
                if stat.S_ISREG(info.st_mode):
                    return True
    except OSError:
        return False
    return False


def terrain_layout(install: Path, suffix: str) -> str | None:
    """'standalone' (<suffix>/addons), 'shared' (addons/), or None."""
    standalone = install / suffix
    if standalone.is_dir() and not standalone.is_symlink() and _world_asset(standalone / "addons", suffix):
        return "standalone"
    if _world_asset(install / "addons", suffix):
        return "shared"
    return None


def _read_text(path: Path, limit: int = 65536) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def parse_mod_metadata(mod_dir: Path) -> dict[str, Any]:
    text = _read_text(mod_dir / "meta.cpp") + "\n" + _read_text(mod_dir / "mod.cpp")
    name = re.search(r'(?m)^\s*name\s*=\s*"([^"]{1,120})"', text)
    deps: list[str] = []
    for block in re.findall(r"requiredAddons\s*\[\]\s*=\s*\{([^}]*)\}", text):
        deps.extend(re.findall(r'"([^"]{1,80})"', block))
    return {"meta_name": name.group(1) if name else None, "dependencies": sorted(set(deps))}


def _norm_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lstrip("@").lower())


@dataclass
class Catalog:
    public: dict[str, Any]
    _paths: dict[str, Path]

    @property
    def fingerprint(self) -> str:
        return self.public["fingerprint"]

    def path_for(self, entry_id: str) -> Path | None:
        """Private resolver for the job engine; never serialized."""
        return self._paths.get(entry_id)

    def entry(self, entry_id: str) -> dict[str, Any] | None:
        for group in ("installations", "templates", "mods"):
            for row in self.public[group]:
                if row["id"] == entry_id:
                    return row
        return None


class CatalogScanner:
    def __init__(self, config: ProvisioningConfig, ttl: float = CATALOG_TTL_SECONDS,
                 clock: Callable[[], float] = time.monotonic, walk_limit: int = WALK_LIMIT):
        self.config = config
        self.ttl = ttl
        self.clock = clock
        self.walk_limit = walk_limit
        self._lock = threading.Lock()
        self._cached: tuple[float, Catalog] | None = None

    def scan(self, force: bool = False) -> Catalog:
        with self._lock:
            now = self.clock()
            if not force and self._cached and now - self._cached[0] < self.ttl:
                return self._cached[1]
            catalog = self._scan()
            self._cached = (now, catalog)
            return catalog

    # -- internals ---------------------------------------------------------
    @staticmethod
    def _resolved_roots(roots: Iterable[Path]) -> list[Path]:
        out = []
        for root in roots:
            try:
                out.append(root.resolve(strict=True))
            except OSError:
                continue
        return out

    def _is_install(self, path: Path) -> bool:
        try:
            if not (path / "addons").is_dir():
                return False
            return any((path / name).is_file() for name in SERVER_BINARIES)
        except OSError:
            return False

    def _scan(self) -> Catalog:
        cfg = self.config
        paths: dict[str, Path] = {}
        install_roots = self._resolved_roots(cfg.approved_install_roots)
        mod_roots = self._resolved_roots(cfg.approved_mod_roots)
        all_roots = install_roots + mod_roots
        installs, templates, mods = [], [], []

        # installations
        seen = set()
        for root in cfg.approved_install_roots:
            try:
                rresolved = root.resolve(strict=True)
            except OSError:
                continue
            candidates = [root] if self._is_install(rresolved) else self._children(root)
            for cand in candidates:
                try:
                    resolved = cand.resolve(strict=True)
                except OSError:
                    continue
                if resolved in seen or not resolved.is_dir():
                    continue
                if not _inside(resolved, install_roots):
                    continue
                if not self._is_install(resolved):
                    continue
                seen.add(resolved)
                rel = "." if cand == root else cand.name
                installs.append(self._install_entry(resolved, rel if rel != "." else (root.name or "."), paths))

        # templates
        tseen = set()
        troots = self._resolved_roots(cfg.template_roots)
        for root in cfg.template_roots:
            try:
                rresolved = root.resolve(strict=True)
            except OSError:
                continue
            candidates = [root] if MISSION_PATTERN.fullmatch(root.name) else self._children(root)
            for cand in candidates:
                match = MISSION_PATTERN.fullmatch(cand.name)
                if not match:
                    continue
                try:
                    resolved = cand.resolve(strict=True)
                except OSError:
                    continue
                if resolved in tseen or not _inside(resolved, troots):
                    continue
                tseen.add(resolved)
                templates.append(self._template_entry(resolved, cand.name, match.group(1), paths))

        # mods: external roots then installation @ dirs
        mseen = set()
        for root in cfg.approved_mod_roots:
            for cand in self._children(root):
                if cand.name.startswith("@"):
                    row = self._mod_entry(cand, cand.name, all_roots, None, paths, mseen)
                    if row:
                        mods.append(row)
        for install in installs:
            base = paths[install["id"]]
            for cand in self._children(base):
                if cand.name.startswith("@"):
                    row = self._mod_entry(cand, cand.name, all_roots, install["id"], paths, mseen)
                    if row:
                        mods.append(row)

        # terrain pairing
        for template in templates:
            pairing = {}
            for install in installs:
                layout = terrain_layout(paths[install["id"]], template["suffix"])
                if layout and install["available"]:
                    pairing[install["id"]] = layout
            template["deployable_with"] = pairing
            if template["available"] and not pairing:
                template["reason"] = "terrain assets not found in any approved installation"

        for group in (installs, templates, mods):
            group.sort(key=lambda row: (row["name"], row["id"]))
        digest = hashlib.sha256()
        for row in sorted(installs + templates + mods, key=lambda r: r["id"]):
            digest.update(f"{row['id']}\0{row['fingerprint']}\0{int(row['available'])}\n".encode())
        public = {"installations": installs, "templates": templates, "mods": mods,
                  "fingerprint": digest.hexdigest()[:32]}
        return Catalog(public, paths)

    @staticmethod
    def _children(root: Path) -> list[Path]:
        try:
            return sorted(root.iterdir())
        except OSError:
            return []

    def _install_entry(self, resolved: Path, name: str, paths: dict[str, Path]) -> dict[str, Any]:
        entry_id = _opaque_id("installation", resolved)
        paths[entry_id] = resolved
        parts: list[dict[str, Any]] = []
        problem = None
        terrains: list[str] = []
        try:
            names = sorted(os.listdir(resolved))
        except OSError:
            names = []
            problem = "unreadable installation"
        for item in names:
            child = resolved / item
            try:
                info = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                if item in SERVER_BINARIES or re.fullmatch(r"[A-Za-z0-9_.+-]+\.(so|dll)(\.[0-9.]+)?", item):
                    parts.append({"files": 1, "bytes": info.st_size, "problem": None, "truncated": False,
                                  "hash": hashlib.sha256(f"{item}\0{info.st_size}\0{info.st_mtime_ns}".encode()).hexdigest()})
                continue
            if stat.S_ISLNK(info.st_mode):
                if item in ASSET_DIRS:
                    problem = problem or f"{item} is a symlink"
                continue
            if not stat.S_ISDIR(info.st_mode) or item.startswith("@"):
                continue
            standalone = item not in NON_TERRAIN_DIRS and _world_asset(child / "addons", item)
            if item in ASSET_DIRS or standalone:
                if standalone:
                    terrains.append(item)
                parts.append(_tree_summary(child, self.walk_limit, item + "/"))
        summary = _combine(parts)
        problem = problem or summary["problem"]
        return {
            "id": entry_id, "kind": "installation", "name": name,
            "fingerprint": summary["hash"][:32],
            "available": problem is None, "reason": problem or "",
            "size_bytes": summary["bytes"], "file_count": summary["files"],
            "size_truncated": summary["truncated"],
            "standalone_terrains": sorted(terrains),
        }

    def _template_entry(self, resolved: Path, name: str, suffix: str, paths: dict[str, Path]) -> dict[str, Any]:
        entry_id = _opaque_id("template", resolved)
        paths[entry_id] = resolved
        types = resolved / "db" / "types.xml"
        problem = None
        if not types.is_file() or types.is_symlink():
            problem = "missing db/types.xml"
        summary = _tree_summary(resolved, self.walk_limit)
        problem = problem or summary["problem"]
        return {
            "id": entry_id, "kind": "template", "name": name, "suffix": suffix,
            "fingerprint": summary["hash"][:32],
            "available": problem is None, "reason": problem or "",
            "size_bytes": summary["bytes"], "file_count": summary["files"],
            "size_truncated": summary["truncated"], "deployable_with": {},
        }

    def _mod_entry(self, cand: Path, name: str, roots: list[Path], install_id: str | None,
                   paths: dict[str, Path], seen: set[Path]) -> dict[str, Any] | None:
        try:
            resolved = cand.resolve(strict=True)
        except OSError:
            return None  # dangling link: nothing to offer
        if resolved in seen:
            return None
        seen.add(resolved)
        entry_id = _opaque_id("mod", resolved)
        paths[entry_id] = resolved
        problem = None
        if not _inside(resolved, roots):
            problem = "symlink target is outside approved roots"
        elif not resolved.is_dir():
            problem = "not a directory"
        elif not (resolved / "addons").is_dir():
            problem = "missing addons directory"
        summary = {"hash": hashlib.sha256(b"unscanned").hexdigest(), "bytes": 0, "files": 0, "truncated": False, "problem": None}
        if problem is None:
            summary = _tree_summary(resolved, self.walk_limit)
            problem = summary["problem"]
        meta = parse_mod_metadata(resolved) if problem is None else {"meta_name": None, "dependencies": []}
        keys = resolved / "keys"
        has_keys = problem is None and keys.is_dir() and any(p.suffix.lower() == ".bikey" for p in keys.iterdir())
        meta_hash = ""
        if problem is None and (resolved / "meta.cpp").is_file():
            meta_hash = hashlib.sha256((resolved / "meta.cpp").read_bytes()[:65536]).hexdigest()[:16]
        return {
            "id": entry_id, "kind": "mod", "name": name,
            "display_name": meta["meta_name"] or name,
            "fingerprint": summary["hash"][:32], "revision": meta_hash,
            "available": problem is None, "reason": problem or "",
            "size_bytes": summary["bytes"], "file_count": summary["files"],
            "size_truncated": summary["truncated"],
            "roles": ["client", "server"] if has_keys else ["server"],
            "has_keys": bool(has_keys),
            "dependencies": meta["dependencies"],
            "installation_id": install_id,
        }


# --------------------------------------------------------------------------
# Capacity
# --------------------------------------------------------------------------

def estimate_capacity(config: ProvisioningConfig, catalog: Catalog, installation_id: str,
                      template_id: str, mod_ids: Iterable[str],
                      disk_usage: Callable[[Path], Any] = shutil.disk_usage) -> dict[str, Any]:
    """Worst case (full copy, no reflinks) versus free space minus the reserve."""
    required = 0
    approximate = False
    for entry_id in [installation_id, template_id, *mod_ids]:
        row = catalog.entry(entry_id)
        if row is None:
            continue
        required += row["size_bytes"]
        approximate = approximate or row["size_truncated"]
    try:
        free = int(disk_usage(config.target_parent).free)
    except OSError:
        return {"ok": False, "required_bytes": required, "free_bytes": None,
                "reserve_bytes": config.disk_reserve_bytes, "shortfall_bytes": None,
                "approximate": approximate, "reason": "target filesystem is not readable"}
    usable = max(0, free - config.disk_reserve_bytes)
    short = max(0, required - usable)
    return {"ok": short == 0, "required_bytes": required, "free_bytes": free,
            "reserve_bytes": config.disk_reserve_bytes, "shortfall_bytes": short,
            "approximate": approximate, "reason": ""}


# --------------------------------------------------------------------------
# Port allocator
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PortPlan:
    game_port: int
    reserved_game_udp: tuple[int, int]
    query_port: int
    rcon_port: int

    def as_dict(self) -> dict[str, Any]:
        return {"game_port": self.game_port, "reserved_game_udp": list(self.reserved_game_udp),
                "query_port": self.query_port, "rcon_port": self.rcon_port}


def parse_ss_output(text: str, proto: str) -> set[tuple[str, int]]:
    """Parse 'ss -lunH' / 'ss -ltnH' output into {(proto, port)}."""
    found = set()
    for line in text.splitlines():
        cols = line.split()
        if len(cols) < 5:
            continue
        tail = cols[3].rsplit(":", 1)[-1]
        if tail.isdigit() and 0 < int(tail) <= PORT_CEIL:
            found.add((proto, int(tail)))
    return found


def observed_listeners(run: Callable[..., Any] = subprocess.run, timeout: float = 5.0) -> set[tuple[str, int]]:
    found: set[tuple[str, int]] = set()
    for flag, proto in (("-lunH", "udp"), ("-ltnH", "tcp")):
        try:
            result = run(["ss", flag], capture_output=True, text=True, check=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ListenerProbeError("Could not inspect host listeners") from exc
        found |= parse_ss_output(result.stdout, proto)
    return found


def ephemeral_range(path: str = "/proc/sys/net/ipv4/ip_local_port_range") -> tuple[int, int] | None:
    try:
        low, high = (int(x) for x in Path(path).read_text().split())
        return (low, high)
    except (OSError, ValueError):
        return None


class Occupancy:
    """Port -> why it is unavailable. Registry beats pending beats observed."""

    def __init__(self) -> None:
        self.ports: dict[int, str] = {}

    def add(self, port: int, source: str) -> None:
        self.ports.setdefault(port, source)

    def source(self, port: int) -> str | None:
        return self.ports.get(port)


def build_occupancy(registry: InstanceRegistry, observed: Iterable[tuple[str, int]] = (),
                    pending: Iterable[int] = (), ephemeral: tuple[int, int] | None = None) -> Occupancy:
    occ = Occupancy()
    for inst in registry.instances:
        if inst.reserved_game_udp:
            for port in range(inst.reserved_game_udp[0], inst.reserved_game_udp[1] + 1):
                occ.add(port, "registry")
        elif inst.game_port is not None:
            occ.add(inst.game_port, "registry")
        if inst.query_port is None:
            occ.add(LEGACY_QUERY_PORT, "registry")  # unresolved binding; assume engine default
        else:
            occ.add(inst.query_port, "registry")
        occ.add(inst.rcon_port, "registry")
    for port in pending:
        occ.add(port, "pending")
    for _proto, port in observed:
        occ.add(port, "observed")
    if ephemeral:
        for port in range(max(ephemeral[0], PORT_FLOOR), ephemeral[1] + 1):
            occ.add(port, "ephemeral")
    return occ


def _is_port(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _in_pool(pool: tuple[tuple[int, int], ...], low: int, high: int | None = None) -> bool:
    high = low if high is None else high
    return any(lo <= low and high <= hi for lo, hi in pool)


def _block_free(occ: Occupancy, base: int) -> bool:
    return all(occ.source(p) is None for p in range(base, base + GAME_BLOCK))


def validate_ports(pools: dict[str, tuple[tuple[int, int], ...]], occ: Occupancy,
                   game: Any, query: Any, rcon: Any) -> PortPlan:
    """Single rule set for manual values (and a final check of auto results)."""
    for label, value in (("game", game), ("query", query), ("rcon", rcon)):
        if not _is_port(value):
            raise InvalidPort(f"{label} port must be an integer")
        if value < PORT_FLOOR:
            raise InvalidPort(f"{label} port must be {PORT_FLOOR} or higher (privileged range)")
        if value > PORT_CEIL:
            raise InvalidPort(f"{label} port must be at most {PORT_CEIL}")
    if game + GAME_BLOCK - 1 > PORT_CEIL:
        raise InvalidPort("game port block would exceed 65535")
    block = (game, game + GAME_BLOCK - 1)
    if not _in_pool(pools["game"], *block):
        raise InvalidPort("game port block is outside the configured game pool")
    if not _in_pool(pools["query"], query):
        raise InvalidPort("query port is outside the configured query pool")
    if not _in_pool(pools["rcon"], rcon):
        raise InvalidPort("RCon port is outside the configured RCon pool")
    if query == rcon:
        raise InvalidPort("query and RCon ports must differ")
    for label, value in (("query", query), ("RCon", rcon)):
        if block[0] <= value <= block[1]:
            raise InvalidPort(f"{label} port overlaps the game port block")
    for label, ports in (("game block", range(block[0], block[1] + 1)), ("query port", [query]), ("RCon port", [rcon])):
        for port in ports:
            source = occ.source(port)
            if source:
                raise PortConflict(f"{label} conflicts with a {source} port")
    return PortPlan(game, block, query, rcon)


def _pool_values(pool: tuple[tuple[int, int], ...], stride: int = 1, span: int = 1) -> Iterable[int]:
    for lo, hi in pool:
        yield from range(lo, hi - span + 2, stride)


def _first_free(values: Iterable[int], ok: Callable[[int], bool]) -> int | None:
    return next((v for v in values if ok(v)), None)


def _choose(pools, occ, game_pick, other_pick) -> PortPlan:
    game = game_pick(lambda base: _block_free(occ, base))
    if game is None:
        raise PoolExhausted("No free game port block in the configured pool")
    block = range(game, game + GAME_BLOCK)
    query = other_pick("query", lambda p: occ.source(p) is None and p not in block)
    if query is None:
        raise PoolExhausted("No free query port in the configured pool")
    rcon = other_pick("rcon", lambda p: occ.source(p) is None and p not in block and p != query)
    if rcon is None:
        raise PoolExhausted("No free RCon port in the configured pool")
    return validate_ports(pools, occ, game, query, rcon)


def allocate_first_free(pools, occ: Occupancy) -> PortPlan:
    return _choose(
        pools, occ,
        lambda ok: _first_free(_pool_values(pools["game"], GAME_STRIDE, GAME_BLOCK), ok),
        lambda kind, ok: _first_free(_pool_values(pools[kind]), ok))


def allocate_random(pools, occ: Occupancy, randbelow: Callable[[int], int] = secrets.randbelow,
                    attempts: int = 200) -> PortPlan:
    """Sample valid aligned blocks and points; bounded retries, then fall back
    to first-free so a nearly full pool still succeeds (or raises PoolExhausted)."""
    def sample(values: list[int]) -> int:
        return values[randbelow(len(values))]

    game_values = list(_pool_values(pools["game"], GAME_STRIDE, GAME_BLOCK))
    sizes = {kind: sum(hi - lo + 1 for lo, hi in pools[kind]) for kind in ("query", "rcon")}

    def nth(kind: str, index: int) -> int:
        for lo, hi in pools[kind]:
            if index < hi - lo + 1:
                return lo + index
            index -= hi - lo + 1
        raise AssertionError("index out of range")

    if game_values:
        for _ in range(attempts):
            game = sample(game_values)
            query = nth("query", randbelow(sizes["query"]))
            rcon = nth("rcon", randbelow(sizes["rcon"]))
            try:
                return validate_ports(pools, occ, game, query, rcon)
            except PortError:
                continue
    return allocate_first_free(pools, occ)


# --------------------------------------------------------------------------
# Plan tokens and preview
# --------------------------------------------------------------------------

class PlanTokenStore:
    """In-memory, expiring, catalog-bound preview tokens. Reserve nothing."""

    def __init__(self, ttl: float = PLAN_TTL_SECONDS, clock: Callable[[], float] = time.time, limit: int = 256):
        self.ttl, self.clock, self.limit = ttl, clock, limit
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[float, str, str]] = {}

    def _prune(self, now: float) -> None:
        for token in [t for t, (exp, _, _) in self._tokens.items() if exp <= now]:
            del self._tokens[token]
        while len(self._tokens) >= self.limit:
            del self._tokens[min(self._tokens, key=lambda t: self._tokens[t][0])]

    def issue(self, catalog_fingerprint: str, plan_digest: str) -> tuple[str, float]:
        with self._lock:
            now = self.clock()
            self._prune(now)
            token = secrets.token_urlsafe(24)
            expires = now + self.ttl
            self._tokens[token] = (expires, catalog_fingerprint, plan_digest)
            return token, expires

    def lookup(self, token: Any) -> tuple[str, str]:
        """Non-consuming: (catalog_fingerprint, plan_digest) for a live token."""
        with self._lock:
            record = self._tokens.get(token) if isinstance(token, str) else None
            if record is None or record[0] <= self.clock():
                raise PlanTokenError("Preview token is unknown or expired")
            return record[1], record[2]

    def validate(self, token: Any, catalog_fingerprint: str, plan_digest: str | None = None,
                 consume: bool = False) -> None:
        with self._lock:
            now = self.clock()
            record = self._tokens.get(token) if isinstance(token, str) else None
            if record is None or record[0] <= now:
                if record is not None:
                    del self._tokens[token]
                raise PlanTokenError("Preview token is unknown or expired")
            if record[1] != catalog_fingerprint:
                raise PlanTokenError("Catalog changed since preview; preview again")
            if plan_digest is not None and record[2] != plan_digest:
                raise PlanTokenError("Plan does not match the preview")
            if consume:
                del self._tokens[token]


DEFAULT_TOKENS = PlanTokenStore()


def _blocker(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _dependency_blockers(selected: list[dict[str, Any]]) -> list[dict[str, str]]:
    have = set()
    for row in selected:
        have.add(_norm_name(row["name"]))
        if row.get("display_name"):
            have.add(_norm_name(row["display_name"]))
    out = []
    for row in selected:
        for dep in row["dependencies"]:
            if _norm_name(dep) not in have:
                out.append(_blocker("unresolved_dependency",
                                    f"{row['name']} requires {dep}, which is not selected (confirm manually if it ships inside another mod)"))
    return out


def compute_plan_digest(slug: str, label: str, install: dict[str, Any], template: dict[str, Any],
                        selected: list[dict[str, Any]], roles: dict[str, str], ports: dict[str, Any]) -> str:
    """Stable digest binding identity, sources (with fingerprints), mods/roles and ports.

    Shared by preview() and the job engine so a job can prove its request is
    exactly the previewed (and operator-approved) plan.
    """
    digest_src = json.dumps({
        "slug": slug, "label": label.strip(), "installation": [install["id"], install["fingerprint"]],
        "template": [template["id"], template["fingerprint"]],
        "mods": sorted([row["id"], row["fingerprint"], roles[row["id"]]] for row in selected),
        "ports": ports}, sort_keys=True)
    return hashlib.sha256(digest_src.encode()).hexdigest()


def preview(config: ProvisioningConfig, registry: InstanceRegistry, catalog: Catalog, request: Any, *,
            observed: Callable[[], Iterable[tuple[str, int]]] | None = None,
            pending: Iterable[int] = (), disk_usage: Callable[[Path], Any] = shutil.disk_usage,
            store: PlanTokenStore | None = None, ephemeral: tuple[int, int] | None = None,
            randbelow: Callable[[int], int] = secrets.randbelow) -> dict[str, Any]:
    """Validate a selection and propose a plan. Writes nothing, reserves nothing."""
    store = DEFAULT_TOKENS if store is None else store
    blockers: list[dict[str, str]] = []
    warnings: list[str] = []
    result: dict[str, Any] = {"ok": False, "blockers": blockers, "warnings": warnings, "summary": None,
                              "ports": None, "capacity": None, "plan_token": None, "expires_at": None,
                              "catalog_fingerprint": catalog.fingerprint}
    if not isinstance(request, dict):
        blockers.append(_blocker("invalid_request", "Request must be an object"))
        return result

    slug, label = request.get("slug"), request.get("label")
    if not isinstance(slug, str) or not ID_PATTERN.fullmatch(slug):
        blockers.append(_blocker("invalid_slug", "Instance ID must match [a-z0-9][a-z0-9_-]{0,47}"))
    elif registry.by_id(slug):
        blockers.append(_blocker("duplicate_id", "An instance with this ID already exists"))
    if not isinstance(label, str) or not label.strip() or len(label) > 80 or any(c in label for c in "\r\n\x00"):
        blockers.append(_blocker("invalid_label", "Label must be 1 to 80 single-line characters"))
    if len(registry.instances) + 1 > config.max_instances:
        blockers.append(_blocker("max_instances", "Configured instance limit reached"))

    install = catalog.entry(request.get("installation_id")) if isinstance(request.get("installation_id"), str) else None
    if install is None or install["kind"] != "installation":
        install = None
        blockers.append(_blocker("unknown_installation", "Choose a catalog installation"))
    elif not install["available"]:
        blockers.append(_blocker("installation_unavailable", "Installation is unavailable: " + install["reason"]))
    template = catalog.entry(request.get("template_id")) if isinstance(request.get("template_id"), str) else None
    layout = None
    if template is None or template["kind"] != "template":
        template = None
        blockers.append(_blocker("unknown_template", "Choose a catalog mission template"))
    elif not template["available"]:
        blockers.append(_blocker("template_unavailable", "Template is unavailable: " + template["reason"]))
    elif install is not None:
        layout = template["deployable_with"].get(install["id"])
        if layout is None:
            blockers.append(_blocker("terrain_missing", "Terrain assets for this map were not found in the chosen installation"))

    selections = request.get("mods", [])
    selected: list[dict[str, Any]] = []
    roles: dict[str, str] = {}
    if not isinstance(selections, list) or len(selections) > MAX_MODS:
        blockers.append(_blocker("invalid_mods", f"mods must be a list of at most {MAX_MODS} entries"))
        selections = []
    for item in selections:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item.get("role") not in ("client", "server"):
            blockers.append(_blocker("invalid_mods", "Each mod needs an id and a role of client or server"))
            continue
        row = catalog.entry(item["id"])
        if row is None or row["kind"] != "mod":
            blockers.append(_blocker("unknown_mod", "Unknown mod selection"))
        elif row["id"] in roles:
            blockers.append(_blocker("duplicate_mod", f"{row['name']} selected twice"))
        elif not row["available"]:
            blockers.append(_blocker("mod_unavailable", f"{row['name']} is unavailable: {row['reason']}"))
        elif item["role"] not in row["roles"]:
            blockers.append(_blocker("mod_role", f"{row['name']} cannot be a {item['role']} mod (no signing key)"))
        elif row["installation_id"] and install is not None and row["installation_id"] != install["id"]:
            blockers.append(_blocker("mod_installation", f"{row['name']} belongs to a different installation"))
        else:
            roles[row["id"]] = item["role"]
            selected.append(row)
    blockers.extend(_dependency_blockers(selected))
    for row in selected:
        if row["dependencies"]:
            warnings.append(f"{row['name']}: declared dependencies must be confirmed by the operator")

    # ports
    plan: PortPlan | None = None
    ports_req = request.get("ports", {"mode": "auto"})
    try:
        probe = observed if observed is not None else observed_listeners
        occ = build_occupancy(registry, probe(), pending, ephemeral)
        if not isinstance(ports_req, dict) or ports_req.get("mode") not in ("auto", "random", "manual"):
            raise InvalidPort("ports.mode must be auto, random or manual")
        mode = ports_req["mode"]
        if mode == "manual":
            plan = validate_ports(config.port_pools, occ, ports_req.get("game_port"),
                                  ports_req.get("query_port"), ports_req.get("rcon_port"))
        elif mode == "random":
            plan = allocate_random(config.port_pools, occ, randbelow)
        else:
            plan = allocate_first_free(config.port_pools, occ)
    except PortError as exc:
        blockers.append(_blocker(type(exc).__name__.lower(), str(exc)))
    except ListenerProbeError as exc:
        blockers.append(_blocker("listener_probe_failed", str(exc)))

    capacity = None
    if install is not None and template is not None:
        capacity = estimate_capacity(config, catalog, install["id"], template["id"], roles.keys(), disk_usage)
        if not capacity["ok"]:
            blockers.append(_blocker("insufficient_disk", capacity["reason"] or "Not enough free disk space after the reserve"))
        if capacity["approximate"]:
            warnings.append("Disk estimate is a lower bound: a source tree exceeded the scan limit")
    result["capacity"] = capacity
    result["ports"] = plan.as_dict() if plan else None
    result["summary"] = {
        "slug": slug if isinstance(slug, str) else None,
        "label": label.strip() if isinstance(label, str) else None,
        "installation": install["name"] if install else None,
        "template": template["name"] if template else None,
        "terrain": {"suffix": template["suffix"], "layout": layout} if template and layout else None,
        "mods": [{"name": row["name"], "role": roles[row["id"]]} for row in selected],
        "fresh_world": True,
    }
    result["ok"] = not blockers
    if not blockers and plan and install and template:
        digest = compute_plan_digest(slug, label, install, template, selected, roles, plan.as_dict())
        token, expires = store.issue(catalog.fingerprint, digest)
        result["plan_token"], result["expires_at"], result["plan_digest"] = token, expires, digest
    return result

"""Validated, immutable configuration for local DayZ server instances.

This module only resolves configuration references. It never opens server
files, starts services, contacts RCon, or provisions directories.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, RLock
from typing import Any


ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}\Z")
UNIT_PATTERN = re.compile(r"[A-Za-z0-9_.@:-]+\.service\Z")
PORT_MIN, PORT_MAX = 1, 65535


class RegistryError(ValueError):
    """Invalid instance registry; message is safe for local operator output."""


class ServiceFailure(RuntimeError):
    pass


class SystemdUserService:
    """Small, bounded adapter for registry-approved user service units."""
    def __init__(self, timeout: float = 8.0):
        self.timeout = timeout

    def run(self, instance: "InstanceConfig", action: str) -> subprocess.CompletedProcess[str]:
        if action not in {"show", "start", "stop", "restart"}:
            raise ValueError("Unsupported service action")
        args = ["systemctl", "--user", action, instance.unit_name]
        if action == "show":
            args.extend(["-p", "ActiveState", "-p", "SubState", "-p", "MainPID"])
        try:
            return subprocess.run(args, capture_output=True, text=True, check=True,
                                  timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise ServiceFailure("Service command timed out") from exc
        except subprocess.CalledProcessError as exc:
            # Do not reflect systemctl stderr or unit content into API errors.
            raise ServiceFailure("Service command failed") from exc

    def daemon_reload(self) -> None:
        try:
            subprocess.run(["systemctl", "--user", "daemon-reload"],
                           capture_output=True, text=True, check=True, timeout=self.timeout)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            raise ServiceFailure("systemd daemon reload failed") from exc


@dataclass(frozen=True)
class InstanceConfig:
    id: str
    label: str
    server_dir: Path
    unit_name: str
    unit_file: Path
    profiles_dir: Path
    loadout_file: Path
    game_port: int | None
    reserved_game_udp: tuple[int, int] | None
    query_port: int | None
    rcon_port: int
    rcon_secret_file: Path
    legacy: bool = False

    @property
    def mission_root(self) -> Path:
        return self.server_dir / "mpmissions"

    @property
    def server_cfg(self) -> Path:
        return self.server_dir / "serverDZ.cfg"

    @property
    def history_file(self) -> Path:
        return self.profiles_dir / "dayz-control-home-history.json"


@dataclass
class InstanceRuntime:
    config: InstanceConfig
    mutation_lock: RLock = field(default_factory=RLock)
    rcon_lock: Lock = field(default_factory=Lock)
    home_lock: Lock = field(default_factory=Lock)
    history_lock: Lock = field(default_factory=Lock)
    service: Any = field(default_factory=SystemdUserService)
    rcon_client: Any = None
    home_cache: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "data": None})
    rcon_cache: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "data": None})


@dataclass(frozen=True)
class InstanceRegistry:
    default_instance_id: str
    instances: tuple[InstanceConfig, ...]
    legacy_mode: bool = False

    def by_id(self, instance_id: str) -> InstanceConfig | None:
        return next((entry for entry in self.instances if entry.id == instance_id), None)


def _absolute_path(value: Any, field_name: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise RegistryError(f"{field_name} must be an absolute filesystem path")
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise RegistryError(f"{field_name} must be an absolute filesystem path")
    # resolve(strict=False) canonicalizes existing symlink prefixes too, so
    # aliases cannot bypass the cross-instance overlap checks.
    return raw.resolve(strict=False)


def _port(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not PORT_MIN <= value <= PORT_MAX:
        raise RegistryError(f"{field_name} must be an integer from {PORT_MIN} to {PORT_MAX}")
    return value


def _parse_instance(raw: Any, *, legacy: bool = False) -> InstanceConfig:
    if not isinstance(raw, dict):
        raise RegistryError("Each instance must be an object")
    required = {"id", "label", "server_dir", "unit_name", "unit_file", "profiles_dir",
                "loadout_file", "game_port", "reserved_game_udp", "query_port", "rcon_port",
                "rcon_secret_file"}
    optional = {"legacy"}
    if set(raw) - required - optional or required - set(raw):
        raise RegistryError("Instance fields do not match schema version 1")
    if "legacy" in raw:
        if type(raw["legacy"]) is not bool:
            raise RegistryError("legacy must be a boolean when present")
        if raw["legacy"] and not legacy:
            raise RegistryError("legacy entries are only accepted through registry import")
        if legacy and not raw["legacy"]:
            raise RegistryError("Imported legacy entry must set legacy to true")
    instance_id = raw["id"]
    if not isinstance(instance_id, str) or not ID_PATTERN.fullmatch(instance_id):
        raise RegistryError("Instance id must match [a-z0-9][a-z0-9_-]{0,47}")
    label = raw["label"]
    if not isinstance(label, str) or not label.strip() or len(label) > 80 or any(c in label for c in "\r\n\x00"):
        raise RegistryError("Instance label must be 1 to 80 printable single-line characters")
    unit_name = raw["unit_name"]
    if not isinstance(unit_name, str) or not UNIT_PATTERN.fullmatch(unit_name):
        raise RegistryError("unit_name must be a simple systemd .service unit name")

    game_port = None if legacy and raw["game_port"] is None else _port(raw["game_port"], "game_port")
    reserved_raw = raw["reserved_game_udp"]
    if reserved_raw is None and legacy:
        reserved = None
    elif (not isinstance(reserved_raw, list) or len(reserved_raw) != 2 or
          any(isinstance(x, bool) or not isinstance(x, int) for x in reserved_raw)):
        raise RegistryError("reserved_game_udp must contain two integer ports")
    else:
        low, high = reserved_raw
        if not PORT_MIN <= low <= high <= PORT_MAX:
            raise RegistryError("reserved_game_udp range is invalid")
        if game_port is None or not low <= game_port <= high:
            raise RegistryError("game_port must be inside reserved_game_udp")
        reserved = (low, high)

    query_raw = raw["query_port"]
    if query_raw is None and legacy:
        query_port = None
    elif query_raw is None:
        raise RegistryError("query_port may be null only for the imported legacy instance")
    else:
        query_port = _port(query_raw, "query_port")
    rcon_port = _port(raw["rcon_port"], "rcon_port")
    if query_port is not None and query_port == rcon_port:
        raise RegistryError("query_port and rcon_port must differ")
    if reserved and any(reserved[0] <= p <= reserved[1] for p in (query_port, rcon_port) if p is not None):
        raise RegistryError("query_port and rcon_port must be outside reserved_game_udp")

    return InstanceConfig(
        id=instance_id, label=label.strip(),
        server_dir=_absolute_path(raw["server_dir"], "server_dir"),
        unit_name=unit_name,
        unit_file=_absolute_path(raw["unit_file"], "unit_file"),
        profiles_dir=_absolute_path(raw["profiles_dir"], "profiles_dir"),
        loadout_file=_absolute_path(raw["loadout_file"], "loadout_file"),
        game_port=game_port, reserved_game_udp=reserved, query_port=query_port,
        rcon_port=rcon_port,
        rcon_secret_file=_absolute_path(raw["rcon_secret_file"], "rcon_secret_file"),
        legacy=legacy,
    )


def _paths_overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def _validate_registry(instances: list[InstanceConfig], default_id: Any) -> InstanceRegistry:
    if not instances:
        raise RegistryError("Registry must contain at least one instance")
    ids = [entry.id for entry in instances]
    if len(ids) != len(set(ids)):
        raise RegistryError("Instance IDs must be unique")
    if not isinstance(default_id, str) or default_id not in ids:
        raise RegistryError("default_instance_id must name a configured instance")
    if sum(1 for entry in instances if entry.legacy) > 1:
        raise RegistryError("At most one imported legacy instance is allowed")
    units = [entry.unit_name for entry in instances]
    unit_files = [entry.unit_file for entry in instances]
    if len(units) != len(set(units)) or len(unit_files) != len(set(unit_files)):
        raise RegistryError("Service names and unit files must be unique")

    # Every mutable root is compared across instances. Parent/child overlap is
    # rejected, not only exact duplicate paths, and paths are already resolved.
    roots = []
    for entry in instances:
        roots.append((entry.id, "server_dir", entry.server_dir))
        roots.extend(((entry.id, "profiles_dir", entry.profiles_dir),
                      (entry.id, "loadout_file", entry.loadout_file),
                      (entry.id, "unit_file", entry.unit_file),
                      (entry.id, "rcon_secret_file", entry.rcon_secret_file)))
    for index, (left_id, _, left) in enumerate(roots):
        for right_id, _, right in roots[index + 1:]:
            if left_id != right_id and _paths_overlap(left, right):
                raise RegistryError("Writable paths overlap between instances")

    # Port points/ranges are compared globally. A game port is intentionally
    # contained in its own reserved range; all other assignments must be apart.
    reservations: list[tuple[str, int, int]] = []
    for entry in instances:
        if entry.reserved_game_udp:
            reservations.append((entry.id, *entry.reserved_game_udp))
        for point in (entry.query_port, entry.rcon_port):
            if point is not None:
                reservations.append((entry.id, point, point))
    for index, (left_id, left_low, left_high) in enumerate(reservations):
        for right_id, right_low, right_high in reservations[index + 1:]:
            if left_id == right_id and left_low <= right_low and right_high <= left_high:
                # The range owns its own primary game port only.
                entry = next(row for row in instances if row.id == left_id)
                if right_low == right_high == entry.game_port:
                    continue
            if max(left_low, right_low) <= min(left_high, right_high):
                raise RegistryError("Game/query/RCon port reservations overlap")
    return InstanceRegistry(default_id, tuple(instances), len(instances) == 1 and instances[0].legacy)


def _unit_exec_arguments(unit_file: Path) -> list[str]:
    """Best-effort read-only extraction for legacy compatibility only."""
    try:
        text = unit_file.read_text(errors="replace")
    except OSError:
        return []
    match = re.search(r"(?m)^ExecStart\s*=\s*(.*)$", text)
    if not match:
        return []
    try:
        return shlex.split(match.group(1))
    except ValueError:
        return []


def legacy_registry(project_root: Path, environ: dict[str, str] | None = None) -> InstanceRegistry:
    env = os.environ if environ is None else environ
    server = Path(env.get("DAYZ_SERVER_DIR", str(Path.home() / "gameservers/dayz-server"))).expanduser().resolve(strict=False)
    unit_file = Path(env.get("DAYZ_SERVER_UNIT", str(Path.home() / ".config/systemd/user/dayz-server.service"))).expanduser().resolve(strict=False)
    args = _unit_exec_arguments(unit_file)
    game_port = 2302
    for arg in args:
        match = re.fullmatch(r"-port=(\d+)", arg)
        if match and 1 <= int(match.group(1)) <= PORT_MAX:
            game_port = int(match.group(1))
            break
    raw = {
        "id": "legacy", "label": "DayZ Server",
        "server_dir": str(server),
        "unit_name": unit_file.name,
        "unit_file": str(unit_file),
        "profiles_dir": str(server / "profiles"),
        "loadout_file": str(Path(project_root) / "config" / "loadout.json"),
        "game_port": game_port,
        "reserved_game_udp": [game_port, min(PORT_MAX, game_port + 4)],
        "query_port": None,
        "rcon_port": int(env.get("DAYZ_RCON_PORT", "28016")),
        "rcon_secret_file": str(server / "profiles" / "dayz-control-rcon.secret"),
    }
    config = _parse_instance(raw, legacy=True)
    return _validate_registry([config], config.id)


def load_registry(project_root: Path, path: Path | None = None,
                  environ: dict[str, str] | None = None) -> InstanceRegistry:
    """Load explicit registry, or exact V1 path defaults if absent."""
    env = os.environ if environ is None else environ
    selected = path
    if selected is None:
        override = env.get("DAYZ_INSTANCES_FILE")
        selected = Path(override).expanduser() if override else Path(project_root) / "config" / "instances.json"
    selected = selected.resolve(strict=False)
    if not selected.exists():
        return legacy_registry(project_root, env)
    try:
        raw = json.loads(selected.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RegistryError("Could not read instance registry JSON") from exc
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "default_instance_id", "instances"}:
        raise RegistryError("Registry must contain schema_version, default_instance_id, and instances")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        raise RegistryError("Unsupported instance registry schema_version")
    if not isinstance(raw["instances"], list):
        raise RegistryError("instances must be a list")
    instances = []
    for entry in raw["instances"]:
        if not isinstance(entry, dict):
            raise RegistryError("Each instance must be an object")
        legacy_flag = entry.get("legacy", False)
        if type(legacy_flag) is not bool:
            raise RegistryError("legacy must be a boolean when present")
        instances.append(_parse_instance(entry, legacy=legacy_flag))
    return _validate_registry(instances, raw["default_instance_id"])


def materialize(instance: InstanceConfig) -> dict[str, Any]:
    """Serialize one instance to the schema-version-1 registry entry shape.

    Round-trips through load_registry unchanged. Used when the first explicit
    registry is written so the imported legacy instance is preserved exactly.
    """
    row: dict[str, Any] = {
        "id": instance.id, "label": instance.label,
        "server_dir": str(instance.server_dir),
        "unit_name": instance.unit_name,
        "unit_file": str(instance.unit_file),
        "profiles_dir": str(instance.profiles_dir),
        "loadout_file": str(instance.loadout_file),
        "game_port": instance.game_port,
        "reserved_game_udp": list(instance.reserved_game_udp) if instance.reserved_game_udp else None,
        "query_port": instance.query_port,
        "rcon_port": instance.rcon_port,
        "rcon_secret_file": str(instance.rcon_secret_file),
    }
    if instance.legacy:
        row["legacy"] = True
    return row


def runtime_map(registry: InstanceRegistry) -> dict[str, InstanceRuntime]:
    """Construct isolated in-memory state; performs no filesystem access."""
    return {entry.id: InstanceRuntime(entry) for entry in registry.instances}


def validate_cli(project_root: Path) -> int:
    """Read-only validation entry point; deliberately omits private paths."""
    try:
        registry = load_registry(project_root)
    except RegistryError as exc:
        print(f"Invalid instance registry: {exc}")
        return 2
    mode = "legacy fallback" if registry.legacy_mode else "configured registry"
    print(f"Valid {mode}: {len(registry.instances)} instance(s); default={registry.default_instance_id}")
    for entry in registry.instances:
        query = "unknown" if entry.query_port is None else str(entry.query_port)
        print(f"- {entry.id}: {entry.label}; game={entry.game_port}; query={query}; unit={entry.unit_name}")
    print("Validation checks references only; no files, services, or network endpoints were changed.")
    return 0

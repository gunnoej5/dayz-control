"""Persistent provisioning job engine (V3 M2).

Creates a stopped, registered DayZ instance from an approved local source:
validate -> preflight -> reserve -> stage -> copy -> configure -> verify ->
publish -> install_unit -> register. Every phase is journalled (one JSON file
per job, written atomically) and can be rolled back from its journal. Nothing
here starts a service; unit installation and daemon-reload go through an
injectable adapter. Journals never contain passwords or tokens.
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import provisioning as P
from instances import ID_PATTERN, RegistryError, SystemdUserService, legacy_registry, load_registry, materialize

PHASES = ("validate", "preflight", "reserve", "stage", "copy", "configure", "verify",
          "publish", "install_unit", "register")
TERMINAL = frozenset({"failed", "cancelled", "succeeded"})
APPROVAL_TTL = 600
JOB_ID = re.compile(r"[0-9a-f]{24}\Z")
KEY_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{8,128}\Z")
DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
MARKER = ".dayz-control-job"
RCON_SECRET_NAME = "dayz-control-rcon.secret"
LIB_PATTERN = re.compile(r"[A-Za-z0-9_.+-]+\.(so|dll)(\.[0-9.]+)?\Z")
INSTALL_DIRS = ("addons", "dta", "bliss", "keys", "battleye")

# Anything matching these is never copied, wherever it appears in a source tree.
DENY_FILE_PATTERNS = ("*.log", "*.bak", "*.orig", "*.rpt", "*.adm", "*.mdmp", "*.dmp", "core", "core.*",
                      "*.secret", "*.pid", "serverdz.cfg", "instances.json", "loadout.json",
                      "loadout.json.*", "*.tmp", "*.part", MARKER)
DENY_DIR_PATTERNS = ("storage_*", "profiles", ".git", "__pycache__")
BATTLEYE_DENY = (".cfg", ".txt", ".log", ".bans")


class JobError(P.ProvisioningError):
    """Messages are operator-safe: no secrets, no absolute paths."""


class ProvisioningDisabled(JobError):
    pass


class ApprovalError(JobError):
    pass


class RegistryConflict(JobError):
    """The registry changed on disk since the job read it (HTTP 409 equivalent)."""


class StateRootError(JobError):
    pass


class JobNotFound(JobError):
    pass


class JobCancelled(Exception):
    pass


# --------------------------------------------------------------------------
# Filesystem helpers
# --------------------------------------------------------------------------

def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """temp file + fsync + rename (+ directory fsync)."""
    path = Path(path)
    tmp = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def ensure_private_dir(path: Path) -> Path:
    path = Path(path)
    if not path.exists():
        path.mkdir(mode=0o700, parents=True)
        os.chmod(path, 0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StateRootError("State directory must be a private directory owned by the operator (mode 0700)")
    return path


def copy_file_reflink(src: Path, dst: Path) -> int:
    """Reflink if the filesystem supports it, else copy_file_range, else plain copy."""
    sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        size = os.fstat(sfd).st_size
        dfd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            try:
                import fcntl as _fcntl
                _fcntl.ioctl(dfd, 0x40049409, sfd)  # FICLONE
                return size
            except OSError:
                pass
            try:
                os.ftruncate(dfd, 0)
                left = size
                while left > 0:
                    moved = os.copy_file_range(sfd, dfd, min(left, 1 << 30))
                    if moved == 0:
                        raise OSError("short copy")
                    left -= moved
                return size
            except (OSError, AttributeError):
                os.lseek(sfd, 0, os.SEEK_SET)
                os.ftruncate(dfd, 0)
                os.lseek(dfd, 0, os.SEEK_SET)
                with os.fdopen(os.dup(sfd), "rb") as rin, os.fdopen(os.dup(dfd), "wb") as rout:
                    shutil.copyfileobj(rin, rout, 1 << 20)
                return size
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)


def sanitize_error(exc: BaseException, secret_values: Iterable[str] = ()) -> str:
    if isinstance(exc, (JobError, P.ProvisioningError, RegistryError)):
        text = str(exc)
    else:
        text = "Unexpected " + type(exc).__name__ + " during provisioning"
    for value in secret_values:
        if value:
            text = text.replace(value, "<redacted>")
    text = re.sub(r"(/[^\s:'\"),]+)+", "<path>", text)
    return text[:300]


# --------------------------------------------------------------------------
# Approval tokens (D4)
# --------------------------------------------------------------------------

class ApprovalStore:
    """Short-lived, plan-bound, single-use tokens; only sha256 hashes are stored."""

    def __init__(self, root: Path, clock: Callable[[], float] = time.time, ttl: float = APPROVAL_TTL):
        self.dir = ensure_private_dir(Path(root) / "approvals")
        self.clock, self.ttl = clock, ttl
        self._lock = threading.Lock()

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _path(self, token: Any) -> Path:
        if not isinstance(token, str) or not 8 <= len(token) <= 200:
            raise ApprovalError("Approval token is missing or malformed")
        return self.dir / (self._hash(token) + ".json")

    def mint(self, plan_digest: str) -> tuple[str, float]:
        if not isinstance(plan_digest, str) or not DIGEST_PATTERN.fullmatch(plan_digest):
            raise ApprovalError("plan digest must be 64 lowercase hex characters")
        with self._lock:
            now = self.clock()
            self._prune(now)
            token = "apv_" + secrets.token_urlsafe(24)
            expires = now + self.ttl
            record = {"plan_digest": plan_digest, "expires": expires, "created": now}
            atomic_write(self._path(token), json.dumps(record).encode())
            return token, expires

    def _prune(self, now: float) -> None:
        for item in self.dir.glob("*.json"):
            try:
                if json.loads(item.read_text())["expires"] <= now:
                    item.unlink()
            except (OSError, ValueError, KeyError):
                continue

    def _load(self, token: Any, plan_digest: str) -> Path:
        path = self._path(token)
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            raise ApprovalError("Approval token is unknown or already used") from None
        if record.get("expires", 0) <= self.clock():
            try:
                path.unlink()
            except OSError:
                pass
            raise ApprovalError("Approval token has expired")
        if record.get("plan_digest") != plan_digest:
            raise ApprovalError("Approval token was issued for a different plan")
        return path

    def check(self, token: Any, plan_digest: str) -> None:
        with self._lock:
            self._load(token, plan_digest)

    def consume(self, token: Any, plan_digest: str) -> None:
        with self._lock:
            path = self._load(token, plan_digest)
            try:
                os.unlink(path)  # atomic: exactly one consumer wins, even across processes
            except FileNotFoundError:
                raise ApprovalError("Approval token is unknown or already used") from None


# --------------------------------------------------------------------------
# Job journal
# --------------------------------------------------------------------------

class JobStore:
    def __init__(self, root: Path, clock: Callable[[], float] = time.time):
        self.root = ensure_private_dir(Path(root))
        self.dir = ensure_private_dir(self.root / "jobs")
        self.clock = clock
        self.lock = threading.RLock()

    def _path(self, job_id: Any) -> Path:
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise JobNotFound("Unknown job")
        return self.dir / (job_id + ".json")

    def save(self, job: dict[str, Any]) -> None:
        with self.lock:
            job["updated"] = self.clock()
            atomic_write(self._path(job["id"]), json.dumps(job, indent=2, sort_keys=True).encode())

    def load(self, job_id: Any) -> dict[str, Any] | None:
        try:
            return json.loads(self._path(job_id).read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise JobError("Job journal is unreadable") from exc

    def all(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = []
            for item in sorted(self.dir.glob("*.json")):
                if JOB_ID.fullmatch(item.stem):
                    job = self.load(item.stem)
                    if job:
                        rows.append(job)
            return sorted(rows, key=lambda j: (j["created"], j["id"]))

    def find_key(self, key: str) -> dict[str, Any] | None:
        return next((j for j in self.all() if j["idempotency_key"] == key), None)


def public_view(job: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "idempotency_key", "instance_id", "phase", "status", "completed", "catalog_fingerprint",
            "plan_digest", "reserved_ports", "progress", "error", "created", "updated",
            "cancel_requested", "cleaned", "attempts")
    out = {k: job.get(k) for k in keys}
    out["owned"] = [a["kind"] for a in job.get("owned_artifacts", [])]
    return out


# --------------------------------------------------------------------------
# Request validation and generated file content
# --------------------------------------------------------------------------

def _cfg_text(value: Any, name: str, maxlen: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maxlen or (not value and not allow_empty):
        raise JobError(name + " must be text of 1 to " + str(maxlen) + " characters")
    if any(ord(c) < 32 or c in '"\\' for c in value):
        raise JobError(name + " contains unsupported characters")
    return value


def _int_in(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise JobError(name + " must be an integer from " + str(low) + " to " + str(high))
    return value


_SETTING_KEYS = {"hostname", "description", "max_players", "first_person_only", "whitelist", "time_mode",
                 "fixed_time", "time_acceleration", "motd"}


def normalize_settings(raw: Any, label: str, slug: str) -> dict[str, Any]:
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or set(raw) - _SETTING_KEYS:
        raise JobError("settings contain unknown fields")
    out: dict[str, Any] = {}
    out["hostname"] = _cfg_text(raw.get("hostname", label + " [" + slug + "]"), "hostname", 100)
    out["description"] = _cfg_text(raw.get("description", ""), "description", 200, True)
    out["max_players"] = _int_in(raw.get("max_players", 10), "max_players", 1, 127)
    for key in ("first_person_only", "whitelist"):
        if type(raw.get(key, False)) is not bool:
            raise JobError(key + " must be true or false")
        out[key] = raw.get(key, False)
    if raw.get("time_mode", "system") not in ("system", "fixed"):
        raise JobError("time_mode must be system or fixed")
    out["time_mode"] = raw.get("time_mode", "system")
    fixed = raw.get("fixed_time", "12:00")
    if not isinstance(fixed, str) or not re.fullmatch(r"([01]?[0-9]|2[0-3]):[0-5][0-9]", fixed):
        raise JobError("fixed_time must be HH:MM")
    out["fixed_time"] = fixed
    accel = raw.get("time_acceleration", 1)
    if isinstance(accel, bool) or not isinstance(accel, (int, float)) or not 0.1 <= accel <= 64:
        raise JobError("time_acceleration must be between 0.1 and 64")
    out["time_acceleration"] = accel
    motd = raw.get("motd")
    out["motd"] = None if motd is None else _cfg_text(motd, "motd", 200)
    return out


def normalize_request(request: Any, secret_inputs: dict[str, Any] | None) -> dict[str, Any]:
    """Return the journal-safe form of a request (passwords reduced to booleans)."""
    if not isinstance(request, dict):
        raise JobError("Request must be an object")
    slug, label = request.get("slug"), request.get("label")
    if not isinstance(slug, str) or not ID_PATTERN.fullmatch(slug):
        raise JobError("Instance ID must match [a-z0-9][a-z0-9_-]{0,47}")
    if not isinstance(label, str) or not label.strip() or len(label) > 80 or any(c in label for c in "\r\n\x00"):
        raise JobError("Label must be 1 to 80 single-line characters")
    for key in ("installation_id", "template_id"):
        if not isinstance(request.get(key), str) or not re.fullmatch(r"[0-9a-f]{16}", request[key]):
            raise JobError(key + " must be a catalog id")
    mods = request.get("mods", [])
    if not isinstance(mods, list) or len(mods) > P.MAX_MODS:
        raise JobError("mods must be a list")
    clean_mods = []
    for item in mods:
        if (not isinstance(item, dict) or set(item) != {"id", "role"} or item["role"] not in ("client", "server")
                or not isinstance(item["id"], str) or not re.fullmatch(r"[0-9a-f]{16}", item["id"])):
            raise JobError("Each mod needs an id and a role of client or server")
        clean_mods.append({"id": item["id"], "role": item["role"]})
    ports = request.get("ports")
    if not isinstance(ports, dict) or not {"game_port", "query_port", "rcon_port"} <= set(ports):
        raise JobError("ports must carry the previewed game_port, query_port and rcon_port")
    clean_ports = {k: ports[k] for k in ("game_port", "query_port", "rcon_port")}
    for key, value in clean_ports.items():
        if not P._is_port(value):
            raise JobError(key + " must be an integer")
    secret_inputs = secret_inputs or {}
    if set(secret_inputs) - {"join_password", "admin_password"}:
        raise JobError("Unknown secret input")
    for key, value in secret_inputs.items():
        _cfg_text(value, key, 64, True)
    return {
        "slug": slug, "label": label.strip(),
        "installation_id": request["installation_id"], "template_id": request["template_id"],
        "mods": clean_mods, "ports": clean_ports,
        "settings": normalize_settings(request.get("settings"), label.strip(), slug),
        "has_join_password": bool(secret_inputs.get("join_password")),
        "has_admin_password": bool(secret_inputs.get("admin_password")),
    }


def set_cfg_scalar(text: str, key: str, literal: str) -> str:
    pattern = re.compile(r"(?m)^([ \t]*)" + re.escape(key) + r"[ \t]*=[^;\n]*;[^\n]*$")
    line = key + " = " + literal + ";"
    if pattern.search(text):
        return pattern.sub(lambda m: m.group(1) + line, text, count=1)
    match = re.search(r"(?m)^[ \t]*class[ \t]+Missions", text)
    if match:
        return text[:match.start()] + line + "\n" + text[match.start():]
    return text.rstrip("\n") + "\n" + line + "\n"


def _q(value: str) -> str:
    return '"' + value + '"'


MINIMAL_CFG = (
    'hostname = "DayZ Server";\npassword = "";\npasswordAdmin = "";\nenableWhitelist = 0;\nmaxPlayers = 10;\n'
    'verifySignatures = 2;\nforceSameBuild = 1;\ndisableVoN = 0;\nvonCodecQuality = 20;\ndisable3rdPerson = 0;\n'
    'disableCrosshair = 0;\nserverTime = "SystemTime";\nserverTimeAcceleration = 1;\n'
    'serverNightTimeAcceleration = 1;\nserverTimePersistent = 0;\nguaranteedUpdates = 1;\n'
    'loginQueueConcurrentPlayers = 5;\nloginQueueMaxPlayers = 500;\ninstanceId = 1;\n'
    'storeHouseStateDisabled = false;\nstorageAutoFix = 1;\n')


def render_server_cfg(base: str | None, mission: str, settings: dict[str, Any], query_port: int,
                      join_password: str, admin_password: str) -> str:
    """Fresh serverDZ.cfg from the template's vendor file (or a minimal one).

    Passwords are always overwritten so nothing from a vendor file survives.
    """
    text = base if base is not None else MINIMAL_CFG
    time_literal = _q("SystemTime") if settings["time_mode"] == "system" else _q(
        "2015/9/10/" + settings["fixed_time"].split(":")[0] + "/" + settings["fixed_time"].split(":")[1])
    pairs = [("hostname", _q(settings["hostname"])), ("password", _q(join_password)),
             ("passwordAdmin", _q(admin_password)), ("maxPlayers", str(settings["max_players"])),
             ("enableWhitelist", "1" if settings["whitelist"] else "0"),
             ("disable3rdPerson", "1" if settings["first_person_only"] else "0"),
             ("serverTime", time_literal), ("serverTimeAcceleration", format(settings["time_acceleration"], "g")),
             ("steamQueryPort", str(query_port)), ("instanceId", "1")]
    for key, literal in pairs:
        text = set_cfg_scalar(text, key, literal)
    text = re.sub(r"(?ms)^[ \t]*motd\[\][ \t]*=[ \t]*\{[^}]*\};[^\n]*\n?", "", text)
    if settings["motd"]:
        text = set_cfg_scalar(text, "motdInterval", "1")
        match = re.search(r"(?m)^[ \t]*class[ \t]+Missions", text)
        block = "motd[] = {" + _q(settings["motd"]) + "};\n"
        text = text[:match.start()] + block + text[match.start():] if match else text.rstrip("\n") + "\n" + block
    text = re.sub(r'(?m)^([ \t]*)template[ \t]*=[ \t]*"[^"]*";', lambda m: m.group(1) + "template = " + _q(mission) + ";", text)
    if not re.search(r'(?m)^[ \t]*template[ \t]*=[ \t]*"' + re.escape(mission) + '";', text):
        text = re.sub(r"(?ms)^[ \t]*class[ \t]+Missions[ \t]*\{.*\};[ \t]*$", "", text).rstrip("\n") + "\n"
        text += "class Missions\n{\n    class DayZ\n    {\n        template = " + _q(mission) + ";\n    };\n};\n"
    if settings["description"]:
        text = "// " + settings["description"] + "\n" + text
    return text


def render_battleye_cfg(rcon_port: int, password: str) -> str:
    return "RConPassword " + password + "\nRConPort " + str(rcon_port) + "\nRConIP 127.0.0.1\nRestrictRCon 0\n"


_BARE = re.compile(r"[A-Za-z0-9_@+=:,./-]+\Z")


def systemd_quote(arg: str) -> str:
    """Quote one ExecStart word. Percent, dollar and control characters are refused outright."""
    if not arg or any(c in arg for c in "%$\n\r\x00"):
        raise JobError("A launch argument contains characters that cannot be quoted safely")
    if _BARE.fullmatch(arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_unit_text(label: str, slug: str, server_dir: Path, binary: str, game_port: int,
                    client_mods: list[str], server_mods: list[str]) -> str:
    if any(c in str(server_dir) for c in "%$\n\r"):
        raise JobError("Instance path contains characters that cannot be quoted safely")
    args = [str(server_dir / binary), "-config=serverDZ.cfg", "-profiles=" + str(server_dir / "profiles"),
            "-port=" + str(game_port), "-BEpath=" + str(server_dir / "battleye"),
            "-freezecheck", "-adminlog", "-dologs", "-netlog"]
    if client_mods:
        args.append("-mod=" + ";".join(client_mods))
    if server_mods:
        args.append("-serverMod=" + ";".join(server_mods))
    exec_line = " ".join(systemd_quote(a) for a in args)
    desc = ("DayZ dedicated server " + label + " (" + slug + ")").replace("%", "%%")
    return ("[Unit]\nDescription=" + desc + "\nAfter=network.target\n\n[Service]\n"
            "WorkingDirectory=" + systemd_quote(str(server_dir)) + "\nExecStart=" + exec_line + "\n"
            "Restart=on-failure\nRestartSec=10\nLimitNOFILE=16384\n\n[Install]\nWantedBy=default.target\n")


# --------------------------------------------------------------------------
# Allowlist manifest
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ManifestEntry:
    src: Path
    rel: str
    kind: str       # "dir" or "file"
    size: int
    mode: int
    mtime_ns: int


def is_denied(rel: str) -> bool:
    parts = [p.lower() for p in rel.split("/")]
    name = parts[-1]
    if any(fnmatch.fnmatchcase(p, pat) for p in parts[:-1] for pat in DENY_DIR_PATTERNS):
        return True
    if any(fnmatch.fnmatchcase(name, pat) for pat in DENY_DIR_PATTERNS):
        return True
    if any(fnmatch.fnmatchcase(name, pat) for pat in DENY_FILE_PATTERNS):
        return True
    if parts[0] == "battleye" and any(name.endswith(ext) for ext in BATTLEYE_DENY):
        return True
    return False


def _entry(path: Path, rel: str, info: os.stat_result, kind: str) -> ManifestEntry:
    return ManifestEntry(path, rel, kind, info.st_size if kind == "file" else 0, stat.S_IMODE(info.st_mode),
                         info.st_mtime_ns)


def _walk_tree(root: Path, prefix: str, out: list[ManifestEntry]) -> None:
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode):
        raise JobError("Source entry is not a directory: " + prefix)
    out.append(_entry(root, prefix, info, "dir"))
    stack = [(root, prefix)]
    while stack:
        current, rel = stack.pop()
        with os.scandir(current) as it:
            children = sorted(it, key=lambda e: e.name)
        for child in children:
            crel = rel + "/" + child.name
            if is_denied(crel):
                continue
            cinfo = child.stat(follow_symlinks=False)
            mode = cinfo.st_mode
            if stat.S_ISLNK(mode):
                raise JobError("Source contains a symlink: " + crel)
            if stat.S_ISDIR(mode):
                out.append(_entry(Path(child.path), crel, cinfo, "dir"))
                stack.append((Path(child.path), crel))
            elif stat.S_ISREG(mode):
                if cinfo.st_nlink > 1:
                    raise JobError("Source contains a hardlinked file: " + crel)
                out.append(_entry(Path(child.path), crel, cinfo, "file"))
            else:
                raise JobError("Source contains a special file: " + crel)


def build_manifest(install: Path, template: Path, template_name: str, standalone_suffix: str | None,
                   mods: list[tuple[str, Path]]) -> tuple[list[ManifestEntry], str]:
    """Allowlist: server binary+libs, addons/dta/bliss/keys/battleye (+standalone terrain),
    the chosen mission template, and selected mods by content. Returns (entries, binary name)."""
    out: list[ManifestEntry] = []
    binary = None
    for name in sorted(os.listdir(install)):
        info = os.lstat(install / name)
        if stat.S_ISREG(info.st_mode) and (name in P.SERVER_BINARIES or LIB_PATTERN.fullmatch(name)):
            if info.st_nlink > 1:
                raise JobError("Source contains a hardlinked file: " + name)
            out.append(_entry(install / name, name, info, "file"))
            if name in P.SERVER_BINARIES and (binary is None or P.SERVER_BINARIES.index(name) < P.SERVER_BINARIES.index(binary)):
                binary = name
    if binary is None:
        raise JobError("Installation has no server binary")
    dirs = list(INSTALL_DIRS) + ([standalone_suffix] if standalone_suffix else [])
    for name in dirs:
        path = install / name
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            if name == "addons":
                raise JobError("Installation has no addons directory") from None
            continue
        if stat.S_ISLNK(info.st_mode):
            raise JobError("Installation directory is a symlink: " + name)
        _walk_tree(path, name, out)
    _walk_tree(template, "mpmissions/" + template_name, out)
    seen_names = set()
    for name, path in mods:
        if name in seen_names:
            raise JobError("Two selected mods share the folder name " + name)
        seen_names.add(name)
        _walk_tree(path, name, out)
        keys = path / "keys"
        if keys.is_dir() and not keys.is_symlink():
            for key in sorted(keys.iterdir()):
                info = os.lstat(key)
                if key.suffix.lower() == ".bikey" and stat.S_ISREG(info.st_mode):
                    out.append(_entry(key, "keys/" + key.name, info, "file"))
    unique: dict[str, ManifestEntry] = {}
    for item in out:
        prior = unique.get(item.rel)
        if prior is not None:
            if item.kind == "file" and prior.src != item.src and not item.rel.startswith("keys/"):
                raise JobError("Conflicting sources for " + item.rel)
            continue
        unique[item.rel] = item
    return sorted(unique.values(), key=lambda e: (e.rel.count("/"), e.rel)), binary


def _dest_mode(src_mode: int) -> int:
    return ((src_mode & 0o777) & ~0o022) | 0o600


# --------------------------------------------------------------------------
# Unit installation adapter
# --------------------------------------------------------------------------

class DirUnitInstaller:
    """Installs unit files into a directory and reloads systemd through an injectable reloader."""

    def __init__(self, unit_dir: Path | None = None, reloader: Callable[[], None] | None = None):
        self.unit_dir = Path(unit_dir) if unit_dir else Path.home() / ".config" / "systemd" / "user"
        self._reloader = reloader if reloader is not None else SystemdUserService().daemon_reload

    def unit_path(self, name: str) -> Path:
        return self.unit_dir / name

    def install(self, name: str, text: str) -> Path:
        path = self.unit_path(name)
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)  # never overwrite
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        return path

    def remove(self, name: str, expected_sha256: str) -> bool:
        path = self.unit_path(name)
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha256:
                return False
            path.unlink()
            return True
        except OSError:
            return False

    def daemon_reload(self) -> None:
        self._reloader()


# --------------------------------------------------------------------------
# Registry merge
# --------------------------------------------------------------------------

def registry_revision(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return "absent"


def merge_registry(project_root: Path, registry_path: Path, row: dict[str, Any], *,
                   expected_revision: str | None, environ: dict[str, str] | None = None,
                   hook: Callable[[], None] | None = None, backup_tag: str = "job") -> bool:
    """Append row to the registry. Returns False if an identical row is already present.

    Materializes the legacy instance when no registry exists, validates the whole
    merged document, compares the on-disk revision just before the atomic write and
    keeps a backup of the previous file.
    """
    path = Path(registry_path)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        current = registry_revision(path)
        if expected_revision is not None and current != expected_revision:
            raise RegistryConflict("Registry changed on disk since the job read it; reconcile and retry")
        try:
            registry = load_registry(project_root, path, environ)
        except RegistryError as exc:
            raise JobError("Existing registry is invalid: " + str(exc)) from None
        if path.exists():
            doc = json.loads(path.read_text(encoding="utf-8"))
            rows, default = list(doc["instances"]), doc["default_instance_id"]
        else:
            rows, default = [materialize(i) for i in registry.instances], registry.default_instance_id
        for existing in rows:
            if existing.get("id") == row["id"]:
                if existing == row:
                    return False
                raise JobError("An instance with this ID is already registered")
        text = json.dumps({"schema_version": 1, "default_instance_id": default, "instances": rows + [row]},
                          indent=2) + "\n"
        probe = path.with_name("." + path.name + ".validate-" + secrets.token_hex(4))
        probe.write_text(text, encoding="utf-8")
        try:
            load_registry(project_root, probe, {})
        except RegistryError as exc:
            raise JobError("Merged registry failed validation: " + str(exc)) from None
        finally:
            probe.unlink(missing_ok=True)
        if hook:
            hook()
        if registry_revision(path) != current:
            raise RegistryConflict("Registry changed on disk during merge; reconcile and retry")
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
        if path.exists():
            atomic_write(path.with_name(path.name + ".bak-" + backup_tag), path.read_bytes(), 0o600)
        atomic_write(path, text.encode("utf-8"), mode)
        return True


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------

class ProvisioningEngine:
    def __init__(self, config: P.ProvisioningConfig, scanner: P.CatalogScanner, store: JobStore,
                 approvals: ApprovalStore, plan_tokens: P.PlanTokenStore, installer: Any,
                 project_root: Path, registry_path: Path, *, environ: dict[str, str] | None = None,
                 copier: Callable[[Path, Path], int] = copy_file_reflink,
                 observed: Callable[[], Iterable[tuple[str, int]]] = P.observed_listeners,
                 disk_usage: Callable[[Path], Any] = shutil.disk_usage,
                 fault_hook: Callable[[str], None] | None = None,
                 registry_hook: Callable[[], None] | None = None,
                 lock: threading.RLock | None = None, ephemeral: tuple[int, int] | None = None,
                 manager: Any = None):
        self.manager = manager      # RegistryManager (duck-typed): reload() after registration
        self.config, self.scanner, self.store = config, scanner, store
        self.approvals, self.plan_tokens, self.installer = approvals, plan_tokens, installer
        self.project_root, self.registry_path = Path(project_root), Path(registry_path)
        self.environ, self.copier, self.observed = environ, copier, observed
        self.disk_usage, self.fault_hook, self.registry_hook = disk_usage, fault_hook, registry_hook
        self.lock = lock if lock is not None else threading.RLock()   # shared provisioning lock
        self.ephemeral = ephemeral
        self._inputs: dict[str, dict[str, Any]] = {}     # in-memory only: tokens and passwords
        self._cancel: set[str] = set()
        self._active: set[str] = set()
        self._guard = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- submission --------------------------------------------------------
    def submit(self, request: Any, *, idempotency_key: Any, plan_token: Any, plan_digest: Any,
               catalog_fingerprint: Any, approval_token: Any = None,
               secret_inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        mode = self.config.authorization_mode
        if mode == "disabled":
            raise ProvisioningDisabled("Provisioning is disabled; enable local_token authorization in the operator config")
        if mode != "local_token":
            raise ProvisioningDisabled("Unsupported authorization mode")
        if not isinstance(idempotency_key, str) or not KEY_PATTERN.fullmatch(idempotency_key):
            raise JobError("idempotency_key must be 8 to 128 characters of [A-Za-z0-9_.:-]")
        if not isinstance(plan_digest, str) or not DIGEST_PATTERN.fullmatch(plan_digest):
            raise JobError("plan_digest is malformed")
        if not isinstance(catalog_fingerprint, str) or not catalog_fingerprint:
            raise JobError("catalog_fingerprint is required")
        with self.store.lock:
            existing = self.store.find_key(idempotency_key)
            if existing is not None:
                return existing
            clean = normalize_request(request, secret_inputs)
            self.approvals.check(approval_token, plan_digest)      # early, non-consuming
            now = self.store.clock()
            job = {"id": secrets.token_hex(12), "idempotency_key": idempotency_key, "instance_id": clean["slug"],
                   "phase": "queued", "status": "queued", "completed": [], "owned_artifacts": [],
                   "catalog_fingerprint": catalog_fingerprint, "plan_digest": plan_digest,
                   "reserved_ports": None, "reservation_active": False,
                   "progress": {"bytes_copied": 0, "bytes_total": 0, "files_copied": 0, "files_total": 0},
                   "error": None, "request": clean, "created": now, "updated": now, "attempts": 0,
                   "approval_consumed": False, "plan_token_consumed": False, "cancel_requested": False,
                   "cleaned": False, "registry_revision": None, "unit_sha256": None}
            self.store.save(job)
            self._inputs[job["id"]] = {"approval": approval_token, "plan_token": plan_token,
                                       "secrets": dict(secret_inputs or {})}
        self._wake.set()
        return job

    def retry(self, job_id: str, *, plan_token: Any, approval_token: Any,
              secret_inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Re-queue a failed/cancelled (already rolled back) job under the same id."""
        if self.config.authorization_mode != "local_token":
            raise ProvisioningDisabled("Provisioning is disabled")
        with self.store.lock:
            job = self.store.load(job_id)
            if job is None:
                raise JobNotFound("Unknown job")
            if job["status"] not in ("failed", "cancelled") or not job.get("cleaned"):
                raise JobError("Only a failed or cancelled job that has been rolled back can be retried")
            self.approvals.check(approval_token, job["plan_digest"])
            req = job["request"]
            if (bool(req["has_join_password"]) != bool((secret_inputs or {}).get("join_password")) or
                    bool(req["has_admin_password"]) != bool((secret_inputs or {}).get("admin_password"))):
                raise JobError("Retry must supply the same secret inputs as the original request")
            job.update({"status": "queued", "phase": "queued", "completed": [], "owned_artifacts": [],
                        "error": None, "approval_consumed": False, "plan_token_consumed": False,
                        "cancel_requested": False, "cleaned": False, "reserved_ports": None,
                        "reservation_active": False, "unit_sha256": None, "registry_revision": None,
                        "progress": {"bytes_copied": 0, "bytes_total": 0, "files_copied": 0, "files_total": 0}})
            self._cancel.discard(job_id)
            self.store.save(job)
            self._inputs[job_id] = {"approval": approval_token, "plan_token": plan_token,
                                    "secrets": dict(secret_inputs or {})}
        self._wake.set()
        return job

    def get(self, job_id: str) -> dict[str, Any]:
        job = self.store.load(job_id)
        if job is None:
            raise JobNotFound("Unknown job")
        return public_view(job)

    def pending_ports(self, exclude: str | None = None) -> set[int]:
        """Ports held by active job reservations (feed to provisioning.preview(pending=...))."""
        out: set[int] = set()
        for job in self.store.all():
            if job["id"] != exclude and job.get("reservation_active") and job.get("reserved_ports"):
                ports = job["reserved_ports"]
                lo, hi = ports["reserved_game_udp"]
                out.update(range(lo, hi + 1))
                out.update((ports["query_port"], ports["rcon_port"]))
        return out

    # -- cancellation ------------------------------------------------------
    def cancel(self, job_id: str) -> dict[str, Any]:
        with self.store.lock:
            job = self.store.load(job_id)
            if job is None:
                raise JobNotFound("Unknown job")
            if job["status"] == "queued":
                job.update({"status": "cancelled", "phase": "cancelled", "cleaned": True, "cancel_requested": True})
                self._inputs.pop(job_id, None)
                self.store.save(job)
            elif job["status"] == "running":
                if "register" in job["completed"]:
                    return public_view(job)
                self._cancel.add(job_id)
            return public_view(job)

    def _check_cancel(self, job: dict[str, Any]) -> None:
        if job["id"] in self._cancel:
            job["cancel_requested"] = True
            raise JobCancelled()

    # -- running -----------------------------------------------------------
    def run_next(self) -> dict[str, Any] | None:
        with self.store.lock:
            queued = [j for j in self.store.all() if j["status"] == "queued"]
            if not queued:
                return None
            job_id = queued[0]["id"]
        return self.run_job(job_id)

    def run_pending(self) -> list[dict[str, Any]]:
        done = []
        while True:
            job = self.run_next()
            if job is None:
                return done
            done.append(job)

    def run_job(self, job_id: str) -> dict[str, Any]:
        with self.store.lock:
            job = self.store.load(job_id)
            if job is None:
                raise JobNotFound("Unknown job")
            if job["status"] != "queued":
                return job
            job["status"], job["attempts"] = "running", job["attempts"] + 1
            self._active.add(job_id)
            self.store.save(job)
        try:
            for phase in PHASES:
                if phase in job["completed"]:
                    continue
                self._check_cancel(job)
                job["phase"] = phase
                self.store.save(job)
                getattr(self, "_phase_" + phase)(job)
                job["completed"].append(phase)
                self.store.save(job)
                if self.fault_hook:
                    self.fault_hook(phase)
            self._finish_success(job)
        except JobCancelled:
            self._finish_rollback(job, "cancelled", None)
        except Exception as exc:  # BaseException (a simulated crash) deliberately escapes
            if self._committed(job):
                self._finish_success(job)
            else:
                self._finish_rollback(job, "failed", exc)
        finally:
            self._active.discard(job_id)
            self._cancel.discard(job_id)
            self._inputs.pop(job_id, None)
        return job

    def _finish_success(self, job: dict[str, Any]) -> None:
        self._remove_staging_leftovers(job)
        if not job.get("runtime_refreshed"):
            self._refresh_runtime(job)
        job.update({"status": "succeeded", "phase": "done", "reservation_active": False, "error": None,
                    "cleaned": True})
        self.store.save(job)

    def _finish_rollback(self, job: dict[str, Any], status: str, exc: BaseException | None) -> None:
        secret_values = [v for v in self._inputs.get(job["id"], {}).get("secrets", {}).values() if isinstance(v, str)]
        error = sanitize_error(exc, secret_values) if exc is not None else None
        try:
            self._rollback(job)
        except Exception as rollback_exc:  # leave the journal truthful for a later reconcile
            job.update({"status": "failed", "reservation_active": False, "cleaned": False,
                        "error": (error or "cancelled") + "; cleanup incomplete: " + sanitize_error(rollback_exc)})
            self.store.save(job)
            return
        job.update({"status": status, "reservation_active": False, "error": error})
        self.store.save(job)

    # -- paths -------------------------------------------------------------
    def _paths(self, job: dict[str, Any]) -> dict[str, Any]:
        slug = job["request"]["slug"]
        parent = self.config.target_parent
        target = parent / slug
        unit_name = "dayz-server-" + slug + ".service"
        return {"staging": parent / (".staging-" + job["id"]), "target": target, "unit_name": unit_name,
                "unit_file": self.installer.unit_path(unit_name)}

    def _catalog(self, force: bool = False) -> P.Catalog:
        return self.scanner.scan(force=force)

    def _selection(self, job: dict[str, Any], catalog: P.Catalog) -> dict[str, Any]:
        req = job["request"]
        install = catalog.entry(req["installation_id"])
        template = catalog.entry(req["template_id"])
        if install is None or install["kind"] != "installation" or not install["available"]:
            raise JobError("Installation is no longer available")
        if template is None or template["kind"] != "template" or not template["available"]:
            raise JobError("Mission template is no longer available")
        layout = template["deployable_with"].get(install["id"])
        if layout is None:
            raise JobError("Terrain assets for this map were not found in the chosen installation")
        mods, roles = [], {}
        for item in req["mods"]:
            row = catalog.entry(item["id"])
            if row is None or row["kind"] != "mod" or not row["available"]:
                raise JobError("A selected mod is no longer available")
            if item["role"] not in row["roles"]:
                raise JobError(row["name"] + " cannot be a " + item["role"] + " mod")
            if row["id"] in roles:
                raise JobError("A mod was selected twice")
            if row["installation_id"] and row["installation_id"] != install["id"]:
                raise JobError(row["name"] + " belongs to a different installation")
            roles[row["id"]] = item["role"]
            mods.append(row)
        ports = req["ports"]
        plan = P.PortPlan(ports["game_port"], (ports["game_port"], ports["game_port"] + P.GAME_BLOCK - 1),
                          ports["query_port"], ports["rcon_port"])
        return {"install": install, "template": template, "layout": layout, "mods": mods, "roles": roles,
                "plan": plan}

    # -- phases ------------------------------------------------------------
    def _phase_validate(self, job: dict[str, Any]) -> None:
        if self.config.authorization_mode != "local_token":
            raise ProvisioningDisabled("Provisioning is disabled")
        catalog = self._catalog(force=True)
        sel = self._selection(job, catalog)
        digest = P.compute_plan_digest(job["request"]["slug"], job["request"]["label"], sel["install"],
                                       sel["template"], sel["mods"], sel["roles"], sel["plan"].as_dict())
        if digest != job["plan_digest"]:
            raise JobError("Request does not match the previewed plan")
        inputs = self._inputs.get(job["id"], {})
        if not job["approval_consumed"] or not job["plan_token_consumed"]:
            if not inputs:
                raise JobError("Approval inputs are no longer available; retry with fresh tokens")
        if not job["approval_consumed"]:
            self.approvals.check(inputs.get("approval"), digest)
        if not job["plan_token_consumed"]:
            self.plan_tokens.validate(inputs.get("plan_token"), job["catalog_fingerprint"], digest)
        if not job["approval_consumed"]:
            self.approvals.consume(inputs.get("approval"), digest)
            job["approval_consumed"] = True
            self.store.save(job)
        if not job["plan_token_consumed"]:
            self.plan_tokens.validate(inputs.get("plan_token"), job["catalog_fingerprint"], digest, consume=True)
            job["plan_token_consumed"] = True

    def _phase_preflight(self, job: dict[str, Any]) -> None:
        catalog = self._catalog(force=True)
        if catalog.fingerprint != job["catalog_fingerprint"]:
            raise JobError("Source catalog changed since the preview; preview again")
        sel = self._selection(job, catalog)
        capacity = P.estimate_capacity(self.config, catalog, sel["install"]["id"], sel["template"]["id"],
                                       sel["roles"].keys(), self.disk_usage)
        if not capacity["ok"]:
            raise JobError(capacity["reason"] or "Not enough free disk space after the reserve")
        parent = self.config.target_parent
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise JobError("Target parent directory is missing or not writable")
        for key in (sel["install"]["id"], sel["template"]["id"]):
            if catalog.path_for(key) is None:
                raise JobError("Source is no longer available")

    def _load_registry(self):
        try:
            return load_registry(self.project_root, self.registry_path, self.environ)
        except RegistryError as exc:
            raise JobError("Instance registry is invalid: " + str(exc)) from None

    def _phase_reserve(self, job: dict[str, Any]) -> None:
        paths = self._paths(job)
        with self.lock:
            registry = self._load_registry()
            slug = job["request"]["slug"]
            if registry.by_id(slug):
                raise JobError("An instance with this ID already exists")
            if len(registry.instances) + 1 > self.config.max_instances:
                raise JobError("Configured instance limit reached")
            for other in self.store.all():
                if (other["id"] != job["id"] and other.get("reservation_active")
                        and other["request"]["slug"] == slug):
                    raise JobError("Another job already reserves this instance ID")
            if os.path.lexists(paths["target"]):
                raise JobError("Target directory already exists")
            if os.path.lexists(paths["unit_file"]):
                raise JobError("A service unit with this name already exists")
            ports = job["request"]["ports"]
            occ = P.build_occupancy(registry, self.observed(), self.pending_ports(exclude=job["id"]), self.ephemeral)
            plan = P.validate_ports(self.config.port_pools, occ, ports["game_port"], ports["query_port"],
                                    ports["rcon_port"])
            job["reserved_ports"] = plan.as_dict()
            job["reservation_active"] = True
            job["registry_revision"] = registry_revision(self.registry_path)
            self.store.save(job)

    def _phase_stage(self, job: dict[str, Any]) -> None:
        staging = self._paths(job)["staging"]
        try:
            os.mkdir(staging, 0o700)
        except FileExistsError:
            if not self._owns(staging, job["id"]):
                raise JobError("Staging path is occupied by something this job does not own") from None
        marker = staging / MARKER
        atomic_write(marker, job["id"].encode())
        self._own(job, "staging", staging)

    def _own(self, job: dict[str, Any], kind: str, path: Path) -> None:
        entry = {"kind": kind, "path": str(path)}
        if entry not in job["owned_artifacts"]:
            job["owned_artifacts"].append(entry)
            self.store.save(job)

    @staticmethod
    def _owns(path: Path, job_id: str) -> bool:
        try:
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode):
                return False
            return (Path(path) / MARKER).read_text() == job_id
        except OSError:
            return False

    def _manifest(self, job: dict[str, Any]):
        catalog = self._catalog()
        sel = self._selection(job, catalog)
        standalone = sel["template"]["suffix"] if sel["layout"] == "standalone" else None
        mods = []
        for row in sel["mods"]:
            path = catalog.path_for(row["id"])
            if path is None:
                raise JobError("A selected mod is no longer available")
            mods.append((row["name"], path))
        entries, binary = build_manifest(catalog.path_for(sel["install"]["id"]), catalog.path_for(sel["template"]["id"]),
                                         sel["template"]["name"], standalone, mods)
        return entries, binary, sel

    def _phase_copy(self, job: dict[str, Any]) -> None:
        staging = self._paths(job)["staging"]
        if not self._owns(staging, job["id"]):
            raise JobError("Staging tree is missing")
        entries, _binary, _sel = self._manifest(job)
        progress = job["progress"]
        progress.update({"bytes_total": sum(e.size for e in entries), "files_total": sum(1 for e in entries if e.kind == "file"),
                         "bytes_copied": 0, "files_copied": 0})
        for index, entry in enumerate(entries):
            self._check_cancel(job)
            dst = staging / entry.rel
            if entry.kind == "dir":
                dst.mkdir(parents=True, exist_ok=True)
                os.chmod(dst, (entry.mode & 0o777) | 0o700)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            done = False
            try:
                done = dst.is_file() and not dst.is_symlink() and dst.stat().st_size == entry.size
            except OSError:
                done = False
            if not done:  # copies land via a .part name, so an existing file is complete
                part = dst.with_name(dst.name + ".part")
                self.copier(entry.src, part)
                os.replace(part, dst)
            os.chmod(dst, _dest_mode(entry.mode))
            now = os.lstat(entry.src)
            if now.st_size != entry.size or now.st_mtime_ns != entry.mtime_ns:
                raise JobError("Source file changed during copy: " + entry.rel)
            progress["bytes_copied"] += entry.size
            progress["files_copied"] += 1
            if progress["files_copied"] % 50 == 0:
                self.store.save(job)
        self.store.save(job)
        if self._catalog(force=True).fingerprint != job["catalog_fingerprint"]:
            raise JobError("Source catalog changed during copy; no mixed versions were published")

    def _phase_configure(self, job: dict[str, Any]) -> None:
        paths = self._paths(job)
        staging, target, req = paths["staging"], paths["target"], job["request"]
        if not self._owns(staging, job["id"]):
            raise JobError("Staging tree is missing")
        inputs = self._inputs.get(job["id"], {}).get("secrets", {})
        if (req["has_join_password"] and not inputs.get("join_password")) or (
                req["has_admin_password"] and not inputs.get("admin_password")):
            raise JobError("Secret inputs are no longer available; retry and supply them again")
        catalog = self._catalog()
        sel = self._selection(job, catalog)
        mission = sel["template"]["name"]
        _entries, binary, _ = self._manifest(job)
        vendor = catalog.path_for(sel["template"]["id"]) / "serverDZ.cfg"
        base = None
        try:
            info = os.lstat(vendor)
            if stat.S_ISREG(info.st_mode) and info.st_size <= 262144:
                base = vendor.read_text(encoding="utf-8", errors="replace")
        except OSError:
            base = None
        cfg = render_server_cfg(base, mission, req["settings"], req["ports"]["query_port"],
                                inputs.get("join_password", ""), inputs.get("admin_password", ""))
        for name in ("profiles", "battleye", "control"):
            (staging / name).mkdir(mode=0o700, exist_ok=True)
        secret_file = staging / "profiles" / RCON_SECRET_NAME
        try:
            rcon_password = secret_file.read_text().strip() or None
        except OSError:
            rcon_password = None
        rcon_password = rcon_password or secrets.token_hex(16)
        atomic_write(staging / "serverDZ.cfg", cfg.encode("utf-8"), 0o600)
        atomic_write(secret_file, (rcon_password + "\n").encode(), 0o600)
        atomic_write(staging / "battleye" / "BEServer_x64.cfg",
                     render_battleye_cfg(req["ports"]["rcon_port"], rcon_password).encode(), 0o600)
        atomic_write(staging / "control" / "loadout.json",
                     (json.dumps({"default": {"items": []}, "players": {}}, indent=2) + "\n").encode(), 0o600)
        client = sorted(m["name"] for m in sel["mods"] if sel["roles"][m["id"]] == "client")
        server = sorted(m["name"] for m in sel["mods"] if sel["roles"][m["id"]] == "server")
        unit = build_unit_text(req["label"], req["slug"], target, binary, req["ports"]["game_port"], client, server)
        atomic_write(staging / "control" / "unit.preview", unit.encode(), 0o600)
        job["unit_sha256"] = hashlib.sha256(unit.encode()).hexdigest()
        job["binary"] = binary
        self.store.save(job)

    def _unit_text(self, job: dict[str, Any]) -> str:
        return (self._paths(job)["staging"] / "control" / "unit.preview").read_text(encoding="utf-8")

    def _phase_verify(self, job: dict[str, Any]) -> None:
        paths, req = self._paths(job), job["request"]
        staging = paths["staging"]
        cfg = (staging / "serverDZ.cfg").read_text(encoding="utf-8")
        query = re.search(r"(?m)^[ \t]*steamQueryPort[ \t]*=[ \t]*(\d+);", cfg)
        mission = re.search(r'(?m)^[ \t]*template[ \t]*=[ \t]*"([^"]+)";', cfg)
        if not query or int(query.group(1)) != req["ports"]["query_port"]:
            raise JobError("Generated serverDZ.cfg is missing the query port")
        if not mission or not (staging / "mpmissions" / mission.group(1) / "db" / "types.xml").is_file():
            raise JobError("Generated serverDZ.cfg does not reference a copied mission")
        be = (staging / "battleye" / "BEServer_x64.cfg").read_text()
        if ("RConPort " + str(req["ports"]["rcon_port"])) not in be or "RConIP 127.0.0.1" not in be:
            raise JobError("Generated BattlEye config is invalid")
        unit = self._unit_text(job)
        line = re.search(r"(?m)^ExecStart=(.*)$", unit)
        try:
            words = shlex.split(line.group(1)) if line else []
        except ValueError:
            words = []
        if not words or "-port=" + str(req["ports"]["game_port"]) not in words or not words[0].endswith(job["binary"]):
            raise JobError("Generated unit ExecStart is invalid")
        if any(w.startswith("-steamQueryPort") for w in words):
            raise JobError("Generated unit must not carry a steamQueryPort flag")
        binary = staging / job["binary"]
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise JobError("Server binary is missing or not executable in the staging tree")
        if not any((staging / "keys").glob("*.bikey")):
            raise JobError("No signing keys were copied")
        if hashlib.sha256(unit.encode()).hexdigest() != job["unit_sha256"]:
            raise JobError("Unit text changed after generation")

    def _phase_publish(self, job: dict[str, Any]) -> None:
        paths = self._paths(job)
        with self.lock:
            if self._owns(paths["target"], job["id"]) and not os.path.lexists(paths["staging"]):
                self._own(job, "instance_dir", paths["target"])  # resumed after the rename
                return
            if os.path.lexists(paths["target"]):
                raise JobError("Target directory already exists")
            if os.path.lexists(paths["unit_file"]):
                raise JobError("A service unit with this name already exists")
            (paths["staging"] / "control" / "unit.preview").rename(paths["staging"] / "control" / "unit.txt")
            os.rename(paths["staging"], paths["target"])
            _fsync_dir(paths["target"].parent)
            job["owned_artifacts"] = [a for a in job["owned_artifacts"] if a["kind"] != "staging"]
            self._own(job, "instance_dir", paths["target"])

    def _phase_install_unit(self, job: dict[str, Any]) -> None:
        paths = self._paths(job)
        text = (paths["target"] / "control" / "unit.txt").read_text(encoding="utf-8")
        if hashlib.sha256(text.encode()).hexdigest() != job["unit_sha256"]:
            raise JobError("Unit text changed after generation")
        with self.lock:
            try:
                existing = paths["unit_file"].read_bytes()
            except FileNotFoundError:
                existing = None
            if existing is None:
                self.installer.install(paths["unit_name"], text)
            elif hashlib.sha256(existing).hexdigest() != job["unit_sha256"]:
                raise JobError("A service unit with this name already exists")
            self._own(job, "unit", paths["unit_file"])
            self.installer.daemon_reload()

    def _registry_row(self, job: dict[str, Any]) -> dict[str, Any]:
        paths, req = self._paths(job), job["request"]
        target = paths["target"].resolve(strict=False)
        ports = req["ports"]
        return {"id": req["slug"], "label": req["label"], "server_dir": str(target),
                "unit_name": paths["unit_name"], "unit_file": str(paths["unit_file"].resolve(strict=False)),
                "profiles_dir": str(target / "profiles"), "loadout_file": str(target / "control" / "loadout.json"),
                "game_port": ports["game_port"],
                "reserved_game_udp": [ports["game_port"], ports["game_port"] + P.GAME_BLOCK - 1],
                "query_port": ports["query_port"], "rcon_port": ports["rcon_port"],
                "rcon_secret_file": str(target / "profiles" / RCON_SECRET_NAME)}

    def _phase_register(self, job: dict[str, Any]) -> None:
        with self.lock:
            merge_registry(self.project_root, self.registry_path, self._registry_row(job),
                           expected_revision=job["registry_revision"], environ=self.environ,
                           hook=self.registry_hook, backup_tag=job["id"][:8])
        job["registered"] = True
        self._refresh_runtime(job)

    def _refresh_runtime(self, job: dict[str, Any]) -> None:
        """Make the registered instance visible without a panel restart. Never fails the job:
        the registry write is already committed; a later reload picks it up."""
        if self.manager is None:
            return
        try:
            self.manager.reload()
            job["runtime_refreshed"] = True
        except Exception:
            job["runtime_refreshed"] = False

    # -- recovery ----------------------------------------------------------
    def _is_registered(self, job: dict[str, Any]) -> bool:
        try:
            registry = load_registry(self.project_root, self.registry_path, self.environ)
        except RegistryError:
            return False
        entry = registry.by_id(job["request"]["slug"])
        return entry is not None and entry.server_dir == self._paths(job)["target"].resolve(strict=False) \
            and self._owns(self._paths(job)["target"], job["id"])

    def _committed(self, job: dict[str, Any]) -> bool:
        return "register" in job["completed"] or (
            "publish" in job["completed"] and self._is_registered(job))

    def _remove_owned_tree(self, path: Path, job_id: str) -> bool:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return False
        if not self._owns(path, job_id):
            try:
                os.rmdir(path)      # a crash between mkdir and marker leaves an empty dir
                return True
            except OSError:
                return False
        shutil.rmtree(path)
        return True

    def _remove_staging_leftovers(self, job: dict[str, Any]) -> None:
        self._remove_owned_tree(self._paths(job)["staging"], job["id"])

    def _rollback(self, job: dict[str, Any]) -> list[str]:
        """Remove only what this job provably owns: marked trees and a unit with our digest."""
        removed: list[str] = []
        paths = self._paths(job)
        with self.lock:
            if job.get("unit_sha256") and self.installer.remove(paths["unit_name"], job["unit_sha256"]):
                removed.append("unit")
                self.installer.daemon_reload()
            for label, key in (("instance_dir", "target"), ("staging", "staging")):
                if self._remove_owned_tree(paths[key], job["id"]):
                    removed.append(label)
        job["owned_artifacts"] = []
        job["cleaned"] = True
        job["reservation_active"] = False
        job["cleanup_report"] = removed
        return removed

    def reconcile_job(self, job_id: str) -> dict[str, Any]:
        with self.store.lock:
            job = self.store.load(job_id)
            if job is None:
                raise JobNotFound("Unknown job")
            if job["status"] == "succeeded" or job_id in self._active:
                return job
            if job["status"] in ("failed", "cancelled") and job.get("cleaned"):
                return job
            if job["status"] == "queued" and job_id in self._inputs:
                return job
            if self._committed(job):
                self._finish_success(job)
                return job
            interrupted = job["status"] in ("running", "queued")
            self._rollback(job)
            if interrupted:
                job.update({"status": "failed", "error": "Interrupted before completion; rolled back"})
            job["reservation_active"] = False
            self.store.save(job)
            return job

    def reconcile_all(self) -> list[str]:
        """Startup recovery: roll back or finish every job that did not reach a clean terminal state."""
        touched = []
        for job in self.store.all():
            before = (job["status"], job.get("cleaned"))
            after = self.reconcile_job(job["id"])
            if (after["status"], after.get("cleaned")) != before:
                touched.append(job["id"])
        return touched

    # -- worker ------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    ran = self.run_next()
                except Exception:
                    ran = None
                if ran is None:
                    self._wake.wait(0.5)
                    self._wake.clear()

        self._thread = threading.Thread(target=loop, name="provisioning-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)


# --------------------------------------------------------------------------
# Operator CLI: python3 -m jobs mint-approval --plan-digest <sha256>
# --------------------------------------------------------------------------

def default_state_root(project_root: Path, environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = env.get("DAYZ_JOBS_STATE_DIR")
    return Path(override).expanduser() if override else Path(project_root) / "state" / "jobs"


def main(argv: list[str] | None = None, *, project_root: Path | None = None, out: Any = None,
         environ: dict[str, str] | None = None) -> int:
    out = sys.stdout if out is None else out
    root = Path(project_root) if project_root else Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(prog="python3 -m jobs")
    sub = parser.add_subparsers(dest="command", required=True)
    mint = sub.add_parser("mint-approval", help="mint a one-use approval token for a previewed plan")
    mint.add_argument("--plan-digest", required=True)
    mint.add_argument("--state-root")
    mint.add_argument("--config")
    args = parser.parse_args(argv)
    try:
        config = P.load_config(root, Path(args.config) if args.config else None, environ)
        if config is None or config.authorization_mode != "local_token":
            print("Provisioning is disabled (authorization_mode is not local_token); no token minted.", file=out)
            return 3
        state = Path(args.state_root) if args.state_root else default_state_root(root, environ)
        store = ApprovalStore(ensure_private_dir(state))
        token, expires = store.mint(args.plan_digest)
    except (P.ProvisioningError, OSError) as exc:
        print("Could not mint approval: " + sanitize_error(exc), file=out)
        return 2
    print("Approval token (shown once, expires in " + str(int(APPROVAL_TTL / 60)) + " minutes, bound to this plan):", file=out)
    print(token, file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

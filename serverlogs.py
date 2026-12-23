"""Bounded, sanitized per-instance log reading (V3 M3). Read-only; no caller-supplied paths."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

KINDS: dict[str, str] = {"rpt": "*.RPT", "script": "script_*.log", "error": "error_*.log",
                         "adm": "*.ADM", "console": "server_console.log"}
DEFAULT_TAIL, MAX_TAIL = 200, 2000
MAX_READ_BYTES = 1 << 20

# Startup evidence markers. VERSION-DEPENDENT: wording comes from the DayZ server
# build and may change between releases; absence is "not observed", never proof of failure.
MISSION_READY_MARKERS = ("Mission read", "Player connect enabled")
STARTUP_FAILURE_PATTERNS = (r"SCRIPT\s+\(E\)", r"Can't compile", r"Error loading", r"Cannot load addon",
                            r"Unable to open")
LOGIN_RE = re.compile(r"LoginMachine|StateMachine|kicked from server|has connected|is connected")

_STEAM64 = re.compile(r"(?<!\d)\d{17}(?!\d)")
_UID = re.compile(r"(?i)\b(uid[ =:]+)[A-Za-z0-9+/=_-]{16,}")
_IP_PORT = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}:(\d{1,5})\b")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def sanitize_line(line: str) -> str:
    line = _STEAM64.sub("[steam64]", line)
    line = _UID.sub(lambda m: m.group(1) + "[uid]", line)
    line = _IP_PORT.sub(lambda m: "[ip]:" + m.group(1), line)
    return _IP.sub("[ip]", line)


def newest_log(profiles_dir: Path, kind: str) -> Path | None:
    pattern = KINDS[kind]
    best: tuple[float, Path] | None = None
    try:
        candidates = list(Path(profiles_dir).glob(pattern))
    except OSError:
        return None
    for path in candidates:
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):          # skips symlinks, dirs, specials
            continue
        if best is None or info.st_mtime > best[0]:
            best = (info.st_mtime, path)
    return best[1] if best else None


def _open(path: Path):
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")


def read_tail_text(path: Path, max_bytes: int = MAX_READ_BYTES) -> tuple[str, bool, int]:
    """Last <=max_bytes of the file as text. Returns (text, truncated_at_start, size)."""
    with _open(path) as handle:
        size = os.fstat(handle.fileno()).st_size
        start = max(0, size - max_bytes)
        handle.seek(start)
        raw = handle.read(max_bytes)
    text = raw.decode("utf-8", "replace")
    if start > 0:
        text = text.split("\n", 1)[1] if "\n" in text else ""
    return text, start > 0, size


def read_head_text(path: Path, max_bytes: int = 256 * 1024) -> str:
    with _open(path) as handle:
        return handle.read(max_bytes).decode("utf-8", "replace")


def read_log(profiles_dir: Path, kind: str, tail: int = DEFAULT_TAIL, *, raw: bool = False,
             login_only: bool = False) -> dict[str, Any]:
    path = newest_log(profiles_dir, kind)
    out: dict[str, Any] = {"file": kind, "available": False, "sanitized": not raw,
                           "filter": "login" if login_only else None,
                           "lines": [], "login_events": [], "truncated": False}
    if path is None:
        out["reason"] = "No log file of this kind exists yet"
        return out
    try:
        text, truncated, size = read_tail_text(path)
        mtime = os.stat(path).st_mtime
    except OSError:
        out["reason"] = "Log file could not be read"
        return out
    lines = text.splitlines()
    login = [ln for ln in lines if LOGIN_RE.search(ln)]
    chosen = login if login_only else lines
    clean = (lambda rows: list(rows)) if raw else (lambda rows: [sanitize_line(r) for r in rows])
    out.update(available=True, name=path.name, size=size, mtime=mtime, truncated=truncated,
               lines=clean(chosen[-tail:]), login_events=clean(login[-tail:]), tail=tail)
    return out


def readiness_evidence(profiles_dir: Path) -> dict[str, Any]:
    """Look for startup markers in the newest RPT (head and tail windows)."""
    path = newest_log(profiles_dir, "rpt")
    if path is None:
        return {"mission_ready": None, "reason": "No RPT log found", "log": None, "failures": []}
    try:
        text = read_head_text(path) + "\n" + read_tail_text(path, 512 * 1024)[0]
    except OSError:
        return {"mission_ready": None, "reason": "RPT log could not be read", "log": path.name, "failures": []}
    marker = next((m for m in MISSION_READY_MARKERS if m in text), None)
    failures = []
    for line in text.splitlines():
        if any(re.search(p, line) for p in STARTUP_FAILURE_PATTERNS):
            failures.append(sanitize_line(line.strip())[:200])
            if len(failures) >= 5:
                break
    if marker:
        return {"mission_ready": True, "marker": marker, "log": path.name, "failures": failures}
    return {"mission_ready": False if failures else None,
            "reason": "Script/config failure evidence in RPT" if failures else "Startup marker not observed yet",
            "log": path.name, "failures": failures}

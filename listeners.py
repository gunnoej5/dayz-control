"""Observed-listener inspection with process ownership (V3 M3). Read-only; never kills anything."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable, Iterable

_PID = re.compile(r"pid=(\d+)")


class ListenerError(RuntimeError):
    pass


def parse_ss_pids(text: str, proto: str) -> list[tuple[str, int, int | None]]:
    """Parse 'ss -lunpH' / 'ss -ltnpH' into (proto, port, pid|None). Unknown owner => None."""
    rows: list[tuple[str, int, int | None]] = []
    for line in text.splitlines():
        cols = line.split()
        if len(cols) < 5:
            continue
        tail = cols[3].rsplit(":", 1)[-1]
        if not tail.isdigit() or not 0 < int(tail) <= 65535:
            continue
        pids = [int(p) for p in _PID.findall(line)]
        if pids:
            rows.extend((proto, int(tail), pid) for pid in dict.fromkeys(pids))
        else:
            rows.append((proto, int(tail), None))
    return rows


def listeners_with_pids(run: Callable[..., object] = subprocess.run,
                        timeout: float = 5.0) -> list[tuple[str, int, int | None]]:
    rows: list[tuple[str, int, int | None]] = []
    for flag, proto in (("-lunpH", "udp"), ("-ltnpH", "tcp")):
        try:
            result = run(["ss", flag], capture_output=True, text=True, check=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ListenerError("Could not inspect host listeners") from exc
        rows.extend(parse_ss_pids(result.stdout, proto))
    return rows


def pid_belongs_to_unit(pid: int, unit_name: str, main_pid: int | None, proc_root: str = "/proc") -> bool:
    if main_pid and pid == main_pid:
        return True
    try:
        return unit_name in Path(proc_root, str(pid), "cgroup").read_text(errors="replace")
    except OSError:
        return False

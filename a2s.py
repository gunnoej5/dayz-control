"""Bounded Steam A2S_INFO client for local DayZ query checks (V3 M3).

Only ever talks to an explicit host/port with a hard overall deadline. Any
timeout, truncated/malformed packet, fragmented reply or identity mismatch
yields verified=False: an unverified result is never reported as success.
A reply proves the query socket answers; it is NOT proof of LAN browser listing.
"""
from __future__ import annotations

import socket
import struct
import time
from typing import Any, Callable

HEADER = b"\xff\xff\xff\xff"
INFO_REQUEST = HEADER + b"TSource Engine Query\x00"
S2C_INFO = 0x49
S2C_CHALLENGE = 0x41
MAX_PACKET = 1400
MAX_CHALLENGES = 2


class A2SError(ValueError):
    """Malformed, truncated or unsupported reply."""


def build_request(challenge: bytes | None = None) -> bytes:
    return INFO_REQUEST + (challenge or b"")


def _cstr(data: bytes, pos: int) -> tuple[str, int]:
    end = data.find(b"\x00", pos)
    if end < 0:
        raise A2SError("unterminated string")
    return data[pos:end].decode("utf-8", "replace"), end + 1


def parse_info(data: bytes) -> dict[str, Any]:
    if len(data) < 6 or data[:4] != HEADER:
        raise A2SError("not a single-packet A2S reply")
    if data[4] != S2C_INFO:
        raise A2SError("not an A2S_INFO reply")
    pos = 6                      # skip header byte and protocol version
    protocol = data[5]
    name, pos = _cstr(data, pos)
    map_name, pos = _cstr(data, pos)
    folder, pos = _cstr(data, pos)
    game, pos = _cstr(data, pos)
    try:
        app_id, players, max_players, bots = struct.unpack_from("<HBBB", data, pos)
        pos += 5
        server_type, environment, visibility, vac = struct.unpack_from("<cccB", data, pos)
        pos += 4
    except struct.error as exc:
        raise A2SError("truncated A2S_INFO reply") from exc
    version, pos = _cstr(data, pos)
    return {"protocol": protocol, "name": name, "map": map_name, "folder": folder, "game": game,
            "app_id": app_id, "players": players, "max_players": max_players, "bots": bots,
            "server_type": server_type.decode("ascii", "replace"),
            "environment": environment.decode("ascii", "replace"),
            "visibility": visibility[0] if visibility else 0, "vac": bool(vac), "version": version}


def name_matches(reported: str, expected: str) -> bool:
    """Exact match, or the engine truncated the configured hostname (reported is a prefix)."""
    a, b = reported.strip().casefold(), expected.strip().casefold()
    return bool(a) and (a == b or b.startswith(a))


def _result(verified: bool, reason: str, info: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"verified": verified, "reason": reason, "info": info}


def query_info(host: str, port: int, *, timeout: float = 1.5, expected_name: str | None = None,
               sock_factory: Callable[[], socket.socket] | None = None) -> dict[str, Any]:
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        return _result(False, "no_query_port")
    deadline = time.monotonic() + timeout
    sock = sock_factory() if sock_factory else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        challenge: bytes | None = None
        challenges = 0
        sock.sendto(build_request(), (host, port))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _result(False, "timeout")
            sock.settimeout(remaining)
            try:
                data, addr = sock.recvfrom(MAX_PACKET + 64)
            except socket.timeout:
                return _result(False, "timeout")
            except OSError:
                return _result(False, "socket_error")
            if addr[0] != host or addr[1] != port:
                continue                       # ignore datagrams from anywhere else
            if len(data) > MAX_PACKET + 32:
                return _result(False, "oversized_reply")
            if data[:4] == b"\xff\xff\xff\xfe":
                return _result(False, "fragmented_reply_unsupported")
            if len(data) >= 9 and data[:4] == HEADER and data[4] == S2C_CHALLENGE:
                challenges += 1
                if challenges > MAX_CHALLENGES:
                    return _result(False, "challenge_loop")
                challenge = data[5:9]
                sock.sendto(build_request(challenge), (host, port))
                continue
            try:
                info = parse_info(data)
            except A2SError:
                return _result(False, "malformed_reply")
            if expected_name is not None and not name_matches(info["name"], expected_name):
                return _result(False, "identity_mismatch", info)
            return _result(True, "ok", info)
    except OSError:
        return _result(False, "socket_error")
    finally:
        sock.close()

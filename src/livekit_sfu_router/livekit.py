"""Wire-format helpers for LiveKit's ListRooms API."""

import json
import time
from pathlib import Path

import jwt


class ProbeError(Exception):
    pass


def list_rooms_token(key_file: str | Path) -> str:
    with Path(key_file).open(encoding="utf-8") as keys:
        for raw in keys:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, _, secret = (part.strip() for part in line.partition(":"))
            if key and secret:
                now = int(time.time())
                claims = {"iss": key, "nbf": now - 5, "exp": now + 30, "video": {"roomList": True}}
                return jwt.encode(claims, secret, algorithm="HS256")
            break
    raise ProbeError("Invalid LiveKit key file")


def parse_list_rooms(raw: bytes | bytearray) -> dict[str, int]:
    data = json.loads(raw)
    rooms = data.get("rooms", []) if isinstance(data, dict) else None
    if not isinstance(rooms, list):
        raise ProbeError("Invalid ListRooms response")
    active = {}
    for room in rooms:
        if not isinstance(room, dict):
            raise ProbeError("Invalid ListRooms response")
        name = room.get("name")
        count = room.get("num_participants", room.get("numParticipants", 0))
        if not isinstance(name, str) or type(count) is not int or count < 0:
            raise ProbeError("Invalid ListRooms response")
        active[name] = count
    return active

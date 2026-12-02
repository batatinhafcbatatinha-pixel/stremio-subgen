"""Watch party: keeps players in a room in sync (play, pause, position).

Clients connect to ``WS /party/{room}`` and send JSON messages:

* ``{"type": "join", "name": "...", "media": "..."}`` once;
* ``{"type": "state", "paused": bool, "time": ms}`` on play / pause / seek,
  and periodically from whoever acted last (the leader) while playing.

The server relays states to the other members with its own timestamp, keeps
the last one and hands it (advanced to now) to whoever joins later. Rooms
live in memory and disappear when the last member leaves.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

ROOM_PATTERN = re.compile(r"^[A-Za-z0-9-]{3,32}$")
MAX_MEMBERS = 16


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class Member:
    id: int
    name: str
    send: object  # async callable(dict)


@dataclass
class Room:
    name: str
    media: str | None = None
    members: dict[int, Member] = field(default_factory=dict)
    state: dict | None = None  # {"paused", "time", "at", "by"}

    def current_state(self, at: int | None = None) -> dict | None:
        if self.state is None:
            return None
        at = now_ms() if at is None else at
        state = dict(self.state)
        if not state["paused"]:
            state["time"] = state["time"] + (at - state["at"])
        state["at"] = at
        return state

    def roster(self) -> list[str]:
        return [member.name for member in self.members.values()]


class PartyHub:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}
        self._next_id = 0
        self._lock = asyncio.Lock()

    @staticmethod
    def valid_room(name: str) -> bool:
        return bool(ROOM_PATTERN.match(name))

    async def join(self, room_name: str, name: str, media: str | None, send) -> tuple[Room, Member]:
        async with self._lock:
            room = self.rooms.setdefault(room_name, Room(room_name))
            if len(room.members) >= MAX_MEMBERS:
                raise ValueError("room is full")
            self._next_id += 1
            member = Member(self._next_id, (name or "Guest")[:32], send)
            room.members[member.id] = member
            if room.media is None and media:
                room.media = media
        await send({"type": "welcome", "id": member.id, "media": room.media, "state": room.current_state()})
        await self.broadcast(room, {"type": "members", "members": room.roster()})
        return room, member

    async def leave(self, room: Room, member: Member) -> None:
        async with self._lock:
            room.members.pop(member.id, None)
            if not room.members:
                self.rooms.pop(room.name, None)
                return
        await self.broadcast(room, {"type": "members", "members": room.roster()})

    async def update(self, room: Room, member: Member, message: dict) -> None:
        paused = bool(message.get("paused"))
        position = message.get("time")
        if not isinstance(position, (int, float)) or position < 0:
            return
        room.state = {"paused": paused, "time": int(position), "at": now_ms(), "by": member.name}
        await self.broadcast(room, {"type": "state", **room.state}, exclude=member.id)

    async def broadcast(self, room: Room, message: dict, exclude: int | None = None) -> None:
        for member in list(room.members.values()):
            if member.id == exclude:
                continue
            try:
                await member.send(message)
            except Exception:  # noqa: BLE001 - a closed socket is removed on its own
                pass

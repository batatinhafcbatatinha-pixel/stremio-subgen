"""Watch party: keeps players in a room in sync (play, pause, position).

Clients connect to ``WS /party/{room}`` and send JSON messages:

* ``{"type": "join", "name": "...", "media": "..."}`` once;
* ``{"type": "state", "paused": bool, "time": ms}`` on play / pause / seek,
  and periodically from whoever acted last (the leader) while playing;
* ``{"type": "emote", "emote": "funny"}`` to react (theater view). The server
  sends ``{"type": "emote", "id", "name", "emote"}`` to everyone, the sender
  included, at most one every ``EMOTE_GAP_MS`` per member.

``members`` messages carry the names (``members``) and, for the theater
seats, ``people``: ``[{"id", "name"}]`` in the order they joined.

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
EMOTES = frozenset({"funny", "love", "wow", "scared", "sad", "angry", "bored", "clap"})
EMOTE_GAP_MS = 700
# Avatar "look code": one base-36 digit per avatar part (stremio-web
# PartyTheater/avatarModel.js). Passed through as is, only checked for shape.
AVATAR_PATTERN = re.compile(r"^[0-9a-z]{1,40}$")


def clean_avatar(value) -> str | None:
    return value if isinstance(value, str) and AVATAR_PATTERN.match(value) else None


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class Member:
    id: int
    name: str
    send: object  # async callable(dict)
    last_emote: int = 0
    avatar: str | None = None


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

    def roster_message(self) -> dict:
        people = [{"id": member.id, "name": member.name, "avatar": member.avatar} for member in self.members.values()]
        return {"type": "members", "members": self.roster(), "people": people}


class PartyHub:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}
        self._next_id = 0
        self._lock = asyncio.Lock()

    @staticmethod
    def valid_room(name: str) -> bool:
        return bool(ROOM_PATTERN.match(name))

    async def join(self, room_name: str, name: str, media: str | None, send, avatar=None) -> tuple[Room, Member]:
        async with self._lock:
            room = self.rooms.setdefault(room_name, Room(room_name))
            if len(room.members) >= MAX_MEMBERS:
                raise ValueError("room is full")
            self._next_id += 1
            member = Member(self._next_id, (name or "Guest")[:32], send, avatar=clean_avatar(avatar))
            room.members[member.id] = member
            if room.media is None and media:
                room.media = media
        await send({"type": "welcome", "id": member.id, "media": room.media, "state": room.current_state()})
        await self.broadcast(room, room.roster_message())
        return room, member

    async def leave(self, room: Room, member: Member) -> None:
        async with self._lock:
            room.members.pop(member.id, None)
            if not room.members:
                self.rooms.pop(room.name, None)
                return
        await self.broadcast(room, room.roster_message())

    async def update(self, room: Room, member: Member, message: dict) -> None:
        paused = bool(message.get("paused"))
        position = message.get("time")
        if not isinstance(position, (int, float)) or position < 0:
            return
        room.state = {"paused": paused, "time": int(position), "at": now_ms(), "by": member.name}
        await self.broadcast(room, {"type": "state", **room.state}, exclude=member.id)

    async def emote(self, room: Room, member: Member, message: dict) -> None:
        emote = message.get("emote")
        at = now_ms()
        if emote not in EMOTES or at - member.last_emote < EMOTE_GAP_MS:
            return
        member.last_emote = at
        await self.broadcast(room, {"type": "emote", "id": member.id, "name": member.name, "emote": emote})

    async def set_avatar(self, room: Room, member: Member, message: dict) -> None:
        avatar = clean_avatar(message.get("avatar"))
        if avatar is None or avatar == member.avatar:
            return
        member.avatar = avatar
        await self.broadcast(room, room.roster_message())

    async def broadcast(self, room: Room, message: dict, exclude: int | None = None) -> None:
        for member in list(room.members.values()):
            if member.id == exclude:
                continue
            try:
                await member.send(message)
            except Exception:  # noqa: BLE001 - a closed socket is removed on its own
                pass

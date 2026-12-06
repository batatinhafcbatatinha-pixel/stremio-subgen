"""Device sync for the Stremio fork: the settings each device keeps locally
(custom lists, per-series choices, intro marks, shortcuts, extensions...).

Library and progress already sync through the Stremio account; its datastore
takes no other collections, so the devices on the network meet here. One
document per account (an opaque id the app derives); each entry carries the
time it changed and the most recent change wins, entry by entry, so two
devices changing different things never undo each other.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

ACCOUNT = re.compile(r"^[a-f0-9]{16,64}$")
KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
MAX_VALUE = 512 * 1024  # characters per entry
MAX_ENTRIES = 64


class SyncStore:
    def __init__(self, folder: str):
        self.folder = folder
        self._lock = threading.Lock()

    def _path(self, account: str) -> str:
        if not ACCOUNT.match(account):
            raise ValueError("invalid account")
        return os.path.join(self.folder, f"{account}.json")

    def _read(self, account: str) -> dict:
        try:
            with open(self._path(account), encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, account: str) -> dict:
        self._path(account)  # validates
        with self._lock:
            return self._read(account)

    def merge(self, account: str, changes: dict) -> dict:
        """Applies {key: {"value": str | None, "updatedAt": ms}}; returns the whole document.
        A value of None is a deletion (kept, so it reaches the other devices)."""
        if not isinstance(changes, dict):
            raise ValueError("changes must be an object")
        clean = {}
        for key, entry in changes.items():
            if not KEY.match(str(key)) or not isinstance(entry, dict):
                raise ValueError(f"invalid entry: {key}")
            value, stamp = entry.get("value"), entry.get("updatedAt")
            if value is not None and (not isinstance(value, str) or len(value) > MAX_VALUE):
                raise ValueError(f"invalid value: {key}")
            if not isinstance(stamp, (int, float)) or stamp <= 0:
                raise ValueError(f"invalid updatedAt: {key}")
            # A clock far in the future would win forever.
            stamp = min(int(stamp), int(time.time() * 1000) + 60_000)
            clean[key] = {"value": value, "updatedAt": stamp}
        with self._lock:
            data = self._read(account)
            for key, entry in clean.items():
                current = data.get(key)
                if current is None or entry["updatedAt"] > current.get("updatedAt", 0):
                    data[key] = entry
            if len(data) > MAX_ENTRIES:
                raise ValueError("too many entries")
            os.makedirs(self.folder, exist_ok=True)
            path = self._path(account)
            temp = f"{path}.tmp"
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
            os.replace(temp, path)
            return data

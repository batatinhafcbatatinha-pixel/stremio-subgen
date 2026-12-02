"""Small seek-preview frames for TVs.

The streaming server extracts frames at full resolution (up to 4K, often
1-2 MB each). This runs on the same PC, fetches the frame over localhost and
re-encodes it small (a few dozen KB), so the TV downloads and decodes far
less per preview.
"""

from __future__ import annotations

import subprocess
import threading
from collections import OrderedDict
from urllib.parse import urlparse

from .config import Config
from .pipeline import find_ffmpeg

MAX_ENTRIES = 400
TIMEOUT_S = 25
WIDTHS = (240, 320, 384, 480)


def valid_source(url: str) -> bool:
    """Only streaming-server frame URLs (``.../thumb.jpg``) are accepted."""
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and parsed.path.endswith("/thumb.jpg")


def nearest_width(width: int | None) -> int:
    if not width:
        return 384
    return min(WIDTHS, key=lambda candidate: abs(candidate - width))


class ThumbCache:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.entries: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, url: str, width: int) -> bytes:
        key = (url, width)
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key]
        data = self.render(url, width)
        with self.lock:
            self.entries[key] = data
            while len(self.entries) > MAX_ENTRIES:
                self.entries.popitem(last=False)
        return data

    def render(self, url: str, width: int) -> bytes:
        command = [
            find_ffmpeg(self.config), "-hide_banner", "-loglevel", "error",
            "-i", url, "-frames:v", "1", "-vf", f"scale={width}:-2",
            "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "pipe:1",
        ]
        result = subprocess.run(command, capture_output=True, timeout=TIMEOUT_S, check=False)
        if result.returncode != 0 or not result.stdout:
            raise RuntimeError(result.stderr.decode("utf-8", "replace").strip()[-300:] or "ffmpeg failed")
        return result.stdout

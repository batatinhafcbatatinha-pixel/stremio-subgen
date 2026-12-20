"""Speech in a few windows of a video, for the TV app's automatic subtitle
timing.

The TV detects speech by loudness, which music and effects fool: a correct
subtitle often failed to line up and was hidden. Here Silero VAD (shipped
with faster-whisper) marks speech per 20 ms bin in windows spread over the
video; the app lines each subtitle up against them. Windows are pulled from
the streaming server with ffmpeg, a few at a time, and kept per video.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import numpy as np

from .config import Config
from .pipeline import find_ffmpeg

WINDOW_COUNT = 12
WINDOW_MS = 30000
BIN_MS = 20
SAMPLE_RATE = 16000
PARALLEL = 3
log = logging.getLogger(__name__)
CACHED_VIDEOS = 16
MIN_WINDOWS = 3
TORRENT_PATH = re.compile(r"/[0-9a-fA-F]{40}/-?\d+/?$")


def pick_windows(duration_ms: int, count: int = WINDOW_COUNT, window_ms: int = WINDOW_MS) -> list[int]:
    """Window starts (ms) spread over the video, as the app picks them."""
    usable = max(0, duration_ms - window_ms)
    if usable <= 0:
        return [0]
    return [round(usable * (index + 0.5) / count) for index in range(count)]


def read_audio(config: Config, url: str, start: float, seconds: float, timeout: float = 300) -> np.ndarray:
    """Mono 16 kHz samples of a stretch of the video."""
    network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"] if url.startswith("http") else []
    command = [
        find_ffmpeg(config), "-hide_banner", "-nostdin", "-v", "error", *network, "-ss", f"{max(0.0, start):.3f}", "-i", url,
        "-t", f"{seconds:.3f}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        # A stalled next piece shouldn't discard complete windows already read.
        if not error.stdout or len(error.stdout) < MIN_WINDOWS * WINDOW_MS * SAMPLE_RATE // 1000 * 2:
            raise
        return np.frombuffer(error.stdout, dtype=np.int16, count=len(error.stdout) // 2).astype(np.float32) / 32768.0
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError("ffmpeg failed: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def speech_runs(audio: np.ndarray) -> list[list[int]]:
    """Speech as [first_bin, end_bin) runs of 20 ms bins."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    if audio.size == 0:
        return []
    options = VadOptions(threshold=0.5, min_speech_duration_ms=100, min_silence_duration_ms=150, speech_pad_ms=30)
    samples_per_bin = SAMPLE_RATE * BIN_MS // 1000
    return [[segment["start"] // samples_per_bin, -(-segment["end"] // samples_per_bin)]
            for segment in get_speech_timestamps(audio, options)]


class SpeechCache:
    def __init__(self, config: Config, reader=read_audio) -> None:
        self.config = config
        self.read_audio = reader
        self.entries: OrderedDict[tuple[str, int, int], dict] = OrderedDict()
        self.pending: dict[tuple[str, int, int], threading.Event] = {}
        self.lock = threading.Lock()

    def _window(self, url: str, start: int) -> dict | None:
        try:
            audio = self.read_audio(self.config, url, start / 1000, WINDOW_MS / 1000, timeout=300)
        except Exception as error:  # noqa: BLE001 - a missing window only lowers the evidence
            log.warning("speech window at %d ms not read: %s", start, error)
            return None
        bins = len(audio) * 1000 // SAMPLE_RATE // BIN_MS
        if bins < WINDOW_MS // BIN_MS // 2:
            return None
        return {"start": start, "bins": bins, "runs": speech_runs(audio)}

    def _torrent_windows(self, url: str, duration_ms: int, position_ms: int) -> list[dict]:
        # A single sequential read shares pieces with the player. Twelve seeks
        # around the file otherwise compete with the TV for the same swarm.
        span = min(duration_ms, 6 * WINDOW_MS)
        start = min(max(0, position_ms - WINDOW_MS), duration_ms - span)
        try:
            audio = self.read_audio(self.config, url, start / 1000, span / 1000, timeout=90)
        except Exception as error:
            log.warning("torrent speech read failed: %s", type(error).__name__)
            return []
        size = SAMPLE_RATE * WINDOW_MS // 1000
        windows = []
        for i in range(len(audio) // size):
            runs = speech_runs(audio[i * size:(i + 1) * size])
            if runs:
                windows.append({"start": start + i * WINDOW_MS, "bins": WINDOW_MS // BIN_MS, "runs": runs})
        return windows

    def _compute(self, url: str, duration_ms: int, position_ms: int) -> dict:
        if TORRENT_PATH.search(urlsplit(url).path):
            windows = self._torrent_windows(url, duration_ms, position_ms)
            return {"durationMs": duration_ms, "binMs": BIN_MS, "windows": windows}
        starts = pick_windows(duration_ms)
        with ThreadPoolExecutor(PARALLEL) as pool:
            windows = [window for window in pool.map(lambda start: self._window(url, start), starts) if window]
        return {"durationMs": duration_ms, "binMs": BIN_MS, "windows": windows}

    def get(self, url: str, duration_ms: int, position_ms: int = 0) -> dict:
        # One computation per video, whoever asks first; the others wait for it.
        # Nearby playheads share work, but a new stretch must get fresh audio.
        position_ms = max(0, min(position_ms, duration_ms))
        region = position_ms // (6 * WINDOW_MS) if TORRENT_PATH.search(urlsplit(url).path) else 0
        key = (url, duration_ms // 1000, region)
        while True:
            with self.lock:
                if key in self.entries:
                    self.entries.move_to_end(key)
                    return self.entries[key]
                event = self.pending.get(key)
                if event is None:
                    event = self.pending[key] = threading.Event()
                    break
            event.wait(600)
        try:
            result = self._compute(url, duration_ms, position_ms)
            with self.lock:
                if len(result["windows"]) >= MIN_WINDOWS:
                    self.entries[key] = result
                    while len(self.entries) > CACHED_VIDEOS:
                        self.entries.popitem(last=False)
            return result
        finally:
            with self.lock:
                self.pending.pop(key, None)
            event.set()

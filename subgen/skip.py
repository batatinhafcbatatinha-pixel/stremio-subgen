"""Skip segments: intro, recap and credits times for episodes.

Sources, best first:
1. marks made by the user in the player (stored here, per episode);
2. detection by audio fingerprint: the opening/credits music is the same in
   every episode of a season, so the common stretch between two episodes is
   the intro (first minutes) or the credits (last minutes);
3. community databases: IntroDB (introdb.app) and TheIntroDB (skipdb.tv).

Fingerprints are kept per episode, so detection learns as episodes are
watched: from the second episode of a season on, both get their times.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from .config import Config
from .pipeline import find_ffmpeg

SAMPLE_RATE = 8000
FRAME = 2048
HOP = 512  # 0.064 s per hash
HOP_SECONDS = HOP / SAMPLE_RATE
BANDS = 33  # 32 band energies -> 31 + 1 bits

HEAD_SECONDS = 600  # intros/recaps live in the first 10 minutes
TAIL_SECONDS = 420  # credits in the last 7 minutes

MIN_INTRO_SECONDS = 12
MAX_INTRO_SECONDS = 150
MIN_OUTRO_SECONDS = 15
MATCH_BITS = 12  # mean differing bits (of 32) for "same audio"; unrelated audio is ~16
SMOOTH_FRAMES = 32
MAX_GAP_FRAMES = int(4 / (HOP / SAMPLE_RATE))  # a few noisy seconds inside the theme

DB_TTL = 7 * 24 * 3600
EPISODE_ID = re.compile(r"^(tt\d+):(\d+):(\d+)$")

_POPCOUNT16 = np.array([bin(value).count("1") for value in range(1 << 16)], dtype=np.uint8)


# ---------------------------------------------------------------------------
# Fingerprints


def fingerprint(samples: np.ndarray) -> np.ndarray:
    """Haitsma-Kalker style hashes: signs of band energy differences in time and frequency."""
    if len(samples) < FRAME * 2:
        return np.zeros(0, dtype=np.uint32)
    frames = (len(samples) - FRAME) // HOP + 1
    index = np.arange(FRAME)[None, :] + HOP * np.arange(frames)[:, None]
    window = np.hanning(FRAME).astype(np.float32)
    spectrum = np.abs(np.fft.rfft(samples[index] * window, axis=1)) ** 2
    freqs = np.fft.rfftfreq(FRAME, 1 / SAMPLE_RATE)
    edges = np.geomspace(300, 3000, BANDS + 1)
    energies = np.stack([
        spectrum[:, (freqs >= low) & (freqs < high)].sum(axis=1)
        for low, high in zip(edges[:-1], edges[1:])
    ], axis=1)
    energies = np.log1p(energies)
    diff = energies[:, :-1] - energies[:, 1:]          # frequency difference
    bits = (diff[1:] - diff[:-1]) > 0                 # time difference
    weights = (1 << np.arange(bits.shape[1], dtype=np.uint64)).astype(np.uint64)
    return (bits.astype(np.uint64) @ weights).astype(np.uint32)


def _popcount(values: np.ndarray) -> np.ndarray:
    if hasattr(np, "bitwise_count"):  # numpy >= 2.0: one native pass
        return np.bitwise_count(values)
    return _POPCOUNT16[values & 0xFFFF] + _POPCOUNT16[values >> 16]


def _window_sums(values: np.ndarray, width: int = SMOOTH_FRAMES) -> np.ndarray:
    """Sum of each centred window of `width` values, clipped at the edges.

    Same numbers as np.convolve(values, np.ones(width), mode="same") (for
    len(values) >= width), from a cumulative sum instead of `width` passes.
    """
    count, before, after = len(values), width // 2, (width + 1) // 2
    if count < width:
        return np.convolve(values.astype(np.int64), np.ones(width, dtype=np.int64), mode="same")
    sums = np.zeros(count + 1, dtype=np.int64)
    np.cumsum(values, out=sums[1:])
    # Window i covers values[max(0, i - before):min(count, i + after)].
    high = np.concatenate((sums[after:], np.full(after - 1, sums[-1])))
    low = np.concatenate((np.zeros(before, dtype=np.int64), sums[:count - before]))
    return high - low


def _runs(mask: np.ndarray, max_gap: int = 0) -> list[tuple[int, int]]:
    """Runs of True; runs separated by up to max_gap False frames are joined."""
    padded = np.concatenate([[False], mask, [False]])
    changes = np.flatnonzero(padded[1:] != padded[:-1])
    runs: list[tuple[int, int]] = []
    for start, end in zip(changes[::2], changes[1::2]):
        if runs and start - runs[-1][1] <= max_gap:
            runs[-1] = (runs[-1][0], end)
        else:
            runs.append((start, end))
    return runs


def common_segment(a: np.ndarray, b: np.ndarray, min_seconds: float, max_seconds: float | None = None) -> tuple[float, float, float, float, float] | None:
    """Longest stretch of the same audio in a and b.

    Returns (start_a, end_a, start_b, end_b, score) in seconds relative to
    each fingerprint, or None.
    """
    if len(a) == 0 or len(b) == 0:
        return None
    best = None
    min_frames = int(min_seconds / HOP_SECONDS)
    # Smoothed errors are window sums / SMOOTH_FRAMES; compare the sums, exactly.
    limit = MATCH_BITS * SMOOTH_FRAMES
    for lag in range(-(len(b) - min_frames), len(a) - min_frames):
        a0, b0 = max(0, lag), max(0, -lag)
        length = min(len(a) - a0, len(b) - b0)
        # A run is never longer than the overlap: such a lag cannot beat the best.
        if length < min_frames or (best is not None and length <= best[1] - best[0]):
            continue
        sums = _window_sums(_popcount(a[a0:a0 + length] ^ b[b0:b0 + length]))
        for start, end in _runs(sums < limit, MAX_GAP_FRAMES):
            frames = end - start
            if frames < min_frames:
                continue
            if best is None or frames > best[1] - best[0]:
                best = (a0 + start, a0 + end, b0 + start, b0 + end, float(sums[start:end].mean()) / SMOOTH_FRAMES)
    if best is None:
        return None
    start_a, end_a, start_b, end_b, score = best
    seconds = (end_a - start_a) * HOP_SECONDS
    if max_seconds is not None and seconds > max_seconds:
        return None
    return start_a * HOP_SECONDS, end_a * HOP_SECONDS, start_b * HOP_SECONDS, end_b * HOP_SECONDS, score


def locate(reference: np.ndarray, target: np.ndarray) -> tuple[float, float] | None:
    """Where the reference audio (a marked intro) plays inside target.

    Returns (start, score) in seconds relative to target, or None when it is
    not there.
    """
    size = len(reference)
    if size < SMOOTH_FRAMES or len(target) < size:
        return None
    best = None
    for lag in range(0, len(target) - size + 1):
        score = float(_popcount(reference ^ target[lag:lag + size]).mean())
        if best is None or score < best[1]:
            best = (lag, score)
    if best is None or best[1] >= MATCH_BITS:
        return None
    return best[0] * HOP_SECONDS, best[1]


DARK_LEVEL = 40  # pixel value (0-255) below which a pixel counts as dark
DARK_SHARE = 0.85  # share of dark pixels for a "black screen" frame (credits text on black)
MIN_DARK_SECONDS = 15
DARK_GAP_SECONDS = 3


def dark_tail(frames: np.ndarray, fps: float = 1.0) -> float | None:
    """Start (seconds into frames) of the dark stretch that runs to the end.

    frames: (count, pixels) of 8-bit luma. Rolling credits are light text on
    black, so most pixels stay dark; a short bright shot inside is allowed.
    """
    if frames.ndim != 2 or len(frames) == 0:
        return None
    dark = (frames < DARK_LEVEL).mean(axis=1) >= DARK_SHARE
    runs = _runs(dark, int(DARK_GAP_SECONDS * fps))
    if not runs:
        return None
    start, end = runs[-1]
    if end < len(frames) - int(DARK_GAP_SECONDS * fps) or (end - start) / fps < MIN_DARK_SECONDS:
        return None
    return start / fps


def read_frames(config: Config, url: str, start: float, seconds: float, timeout: float = 600) -> np.ndarray:
    """Tiny grey frames (32x18, one per second) of a stretch of the video."""
    ffmpeg = find_ffmpeg(config)
    network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"] if url.startswith("http") else []
    command = [
        ffmpeg, "-hide_banner", "-nostdin", "-v", "error", *network, "-ss", f"{max(0.0, start):.3f}", "-i", url,
        "-t", f"{seconds:.3f}", "-an", "-sn", "-dn", "-vf", "fps=1,scale=32:18", "-pix_fmt", "gray", "-f", "rawvideo", "-",
    ]
    result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError("ffmpeg failed: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
    data = np.frombuffer(result.stdout, dtype=np.uint8)
    return data[: len(data) // 576 * 576].reshape(-1, 576)


def read_audio(config: Config, url: str, start: float | None, seconds: float, timeout: float = 600) -> np.ndarray:
    ffmpeg = find_ffmpeg(config)
    network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"] if url.startswith("http") else []
    seek = ["-ss", f"{max(0.0, start):.3f}"] if start else []
    command = [
        ffmpeg, "-hide_banner", "-nostdin", "-v", "error", *network, *seek, "-i", url,
        "-t", f"{seconds:.3f}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
    ]
    result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError("ffmpeg failed: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32) / 32768.0


# ---------------------------------------------------------------------------
# Community databases


def _get_json(url: str, timeout: float = 8) -> dict | None:
    request = urllib.request.Request(url, headers={"User-Agent": "stremio-subgen", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - network errors mean "no data"
        return None


def _segment(kind: str, start_ms, end_ms, source: str, confidence=None) -> dict | None:
    if not isinstance(start_ms, (int, float)) or not isinstance(end_ms, (int, float)) or end_ms <= start_ms:
        return None
    return {"type": kind, "start": int(start_ms), "end": int(end_ms), "source": source, "confidence": confidence}


def from_introdb(imdb: str, season: int, episode: int) -> list[dict]:
    query = urllib.parse.urlencode({"imdb_id": imdb, "season": season, "episode": episode})
    data = _get_json(f"https://api.introdb.app/segments?{query}") or {}
    segments = []
    for kind, key in (("intro", "intro"), ("recap", "recap"), ("outro", "outro")):
        item = data.get(key) or {}
        segment = _segment(kind, item.get("start_ms"), item.get("end_ms"), "introdb", item.get("confidence"))
        if segment:
            segments.append(segment)
    return segments


def from_skipdb(imdb: str, season: int, episode: int, duration_ms: int | None) -> list[dict]:
    params = {"imdb_id": imdb, "season": season, "episode": episode}
    if duration_ms:
        params["duration"] = round(duration_ms / 1000)
    data = _get_json(f"https://api.skipdb.tv/api/segments?{urllib.parse.urlencode(params)}") or {}
    segments = []
    for kind in ("intro", "recap", "outro"):
        item = (data.get("segments") or {}).get(kind) or {}
        if item.get("match") == "out-of-range":
            continue
        segment = _segment(kind, item.get("start_ms"), item.get("end_ms"), "theintrodb", item.get("confidence"))
        if segment:
            segments.append(segment)
    return segments


# ---------------------------------------------------------------------------
# Store and detection queue


@dataclass
class DetectRequest:
    imdb: str
    season: int
    episode: int
    url: str
    duration: float  # seconds


def parse_episode(episode_id: str) -> tuple[str, int, int] | None:
    match = EPISODE_ID.match(episode_id or "")
    return (match.group(1), int(match.group(2)), int(match.group(3))) if match else None


class SkipStore:
    def __init__(self, config: Config):
        self.config = config
        self.root = os.path.join(config.cache_dir, "skip")
        os.makedirs(self.root, exist_ok=True)
        self.lock = threading.Lock()
        self.queue: "queue.Queue[DetectRequest]" = queue.Queue()
        self.pending: set[str] = set()
        self.status: dict[str, str] = {}
        threading.Thread(target=self._worker, name="skip-worker", daemon=True).start()

    # -- files ----------------------------------------------------------------

    def _season_dir(self, imdb: str, season: int) -> str:
        path = os.path.join(self.root, imdb, f"s{season:02d}")
        os.makedirs(path, exist_ok=True)
        return path

    def _read(self, path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {}

    def _write(self, path: str, data: dict) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    def _episode_path(self, imdb: str, season: int, episode: int) -> str:
        return os.path.join(self._season_dir(imdb, season), f"e{episode:03d}.json")

    def episode(self, imdb: str, season: int, episode: int) -> dict:
        return self._read(self._episode_path(imdb, season, episode))

    def _update(self, imdb: str, season: int, episode: int, **changes) -> None:
        with self.lock:
            path = self._episode_path(imdb, season, episode)
            data = self._read(path)
            data.update(changes)
            self._write(path, data)

    # -- public ---------------------------------------------------------------

    def segments(self, imdb: str, season: int, episode: int, duration_ms: int | None) -> dict:
        data = self.episode(imdb, season, episode)
        database = data.get("database")
        if not database or time.time() - database.get("at", 0) > DB_TTL:
            with ThreadPoolExecutor(2) as pool:
                introdb = pool.submit(from_introdb, imdb, season, episode)
                skipdb = pool.submit(from_skipdb, imdb, season, episode, duration_ms)
                database = {"at": time.time(), "segments": introdb.result() + skipdb.result()}
            self._update(imdb, season, episode, database=database)
        merged: dict[str, dict] = {}
        # Later sources only fill what earlier ones do not have.
        for source in (data.get("marks") or [], data.get("detected") or [], database.get("segments") or []):
            for segment in source:
                merged.setdefault(segment["type"], segment)
        key = f"{imdb}:{season}:{episode}"
        return {
            "segments": sorted(merged.values(), key=lambda s: s["start"]),
            "detection": self.status.get(key, "done" if data.get("fingerprint") else "none"),
        }

    def mark(self, imdb: str, season: int, episode: int, kind: str, start_ms: int | None, end_ms: int | None) -> None:
        data = self.episode(imdb, season, episode)
        marks = [m for m in data.get("marks") or [] if m["type"] != kind]
        segment = _segment(kind, start_ms, end_ms, "manual", 1.0) if start_ms is not None else None
        if segment:
            marks.append(segment)
        self._update(imdb, season, episode, marks=marks)
        if segment:
            try:
                self.propagate_marks(imdb, season)
            except Exception:  # noqa: BLE001 - the mark itself is saved
                pass

    def propagate_marks(self, imdb: str, season: int) -> int:
        """Find each manually marked stretch in the season's other episodes.

        Uses the audio of the mark as a reference; an episode that has its
        own manual mark of that kind keeps it. Returns how many were found.
        """
        folder = self._season_dir(imdb, season)
        prints: dict[int, dict] = {}
        for name in os.listdir(folder):
            match = re.match(r"e(\d+)\.npz$", name)
            if match:
                data = self._load_fp(os.path.join(folder, name))
                if data is not None:
                    prints[int(match.group(1))] = data
        found = 0
        for source, source_fp in prints.items():
            for mark in self.episode(imdb, season, source).get("marks") or []:
                if mark["type"] not in ("intro", "recap", "outro") or mark.get("end") is None:
                    continue
                section = "tail" if mark["type"] == "outro" else "head"
                offset = float(source_fp["tail_start"][0]) if section == "tail" else 0.0
                first = int((mark["start"] / 1000 - offset) / HOP_SECONDS)
                last = int((mark["end"] / 1000 - offset) / HOP_SECONDS)
                reference = source_fp[section][max(0, first):max(0, last)]
                length_ms = mark["end"] - mark["start"]
                for target, target_fp in prints.items():
                    if target == source:
                        continue
                    data = self.episode(imdb, season, target)
                    if any(m["type"] == mark["type"] for m in data.get("marks") or []):
                        continue
                    hit = locate(reference, target_fp[section])
                    if hit is None:
                        continue
                    target_offset = float(target_fp["tail_start"][0]) if section == "tail" else 0.0
                    start_ms = (target_offset + hit[0]) * 1000
                    segment = _segment(mark["type"], start_ms, start_ms + length_ms, "manual-match", round(1 - hit[1] / 32, 2))
                    detected = [s for s in data.get("detected") or [] if s["type"] != mark["type"]] + [segment]
                    self._update(imdb, season, target, detected=detected)
                    found += 1
        return found

    def detect(self, request: DetectRequest) -> str:
        key = f"{request.imdb}:{request.season}:{request.episode}"
        with self.lock:
            if key in self.pending:
                return "queued"
            # Also re-run for fingerprinted episodes: new episodes may match now.
            self.pending.add(key)
            self.status[key] = "queued"
        self.queue.put(request)
        return "queued"

    # -- detection --------------------------------------------------------------

    def _fp_path(self, imdb: str, season: int, episode: int) -> str:
        return os.path.join(self._season_dir(imdb, season), f"e{episode:03d}.npz")

    def _load_fp(self, path: str) -> dict | None:
        try:
            with np.load(path) as data:
                return {key: data[key] for key in data.files}
        except (OSError, ValueError):
            return None

    def _fingerprint_episode(self, request: DetectRequest) -> dict:
        path = self._fp_path(request.imdb, request.season, request.episode)
        cached = self._load_fp(path)
        if cached is not None:
            return cached
        head = fingerprint(read_audio(self.config, request.url, None, HEAD_SECONDS))
        tail_start = max(0.0, request.duration - TAIL_SECONDS) if request.duration else 0.0
        tail = fingerprint(read_audio(self.config, request.url, tail_start, TAIL_SECONDS)) if tail_start > HEAD_SECONDS else np.zeros(0, dtype=np.uint32)
        data = {"head": head, "tail": tail, "tail_start": np.array([tail_start]), "duration": np.array([request.duration])}
        np.savez_compressed(path, **data)
        return data

    def _others(self, request: DetectRequest) -> list[tuple[int, dict]]:
        folder = self._season_dir(request.imdb, request.season)
        result = []
        for name in sorted(os.listdir(folder)):
            match = re.match(r"e(\d+)\.npz$", name)
            if match and int(match.group(1)) != request.episode:
                data = self._load_fp(os.path.join(folder, name))
                if data is not None:
                    result.append((int(match.group(1)), data))
        # Closest episodes first: same intro version most likely.
        result.sort(key=lambda item: abs(item[0] - request.episode))
        return result[:3]

    def _run(self, request: DetectRequest) -> None:
        self._match(request)
        # Manual marks of other episodes win over plain fingerprint matches.
        self.propagate_marks(request.imdb, request.season)
        data = self.episode(request.imdb, request.season, request.episode)
        has_outro = any(s["type"] == "outro" for s in (data.get("marks") or []) + (data.get("detected") or []))
        if not has_outro and request.duration and request.duration > TAIL_SECONDS:
            start = request.duration - TAIL_SECONDS
            dark = dark_tail(read_frames(self.config, request.url, start, TAIL_SECONDS))
            if dark is not None:
                segment = _segment("outro", (start + dark) * 1000, request.duration * 1000, "blackscreen", 0.6)
                self._update(request.imdb, request.season, request.episode, detected=(data.get("detected") or []) + [segment])

    def _match(self, request: DetectRequest) -> None:
        mine = self._fingerprint_episode(request)
        self._update(request.imdb, request.season, request.episode, fingerprint=True)
        for other_episode, other in self._others(request):
            found: dict[str, list[dict]] = {"mine": [], "other": []}
            intro = common_segment(mine["head"], other["head"], MIN_INTRO_SECONDS, MAX_INTRO_SECONDS)
            if intro:
                start_a, end_a, start_b, end_b, score = intro
                found["mine"].append(_segment("intro", start_a * 1000, end_a * 1000, "fingerprint", round(1 - score / 32, 2)))
                found["other"].append(_segment("intro", start_b * 1000, end_b * 1000, "fingerprint", round(1 - score / 32, 2)))
            if len(mine["tail"]) and len(other["tail"]):
                outro = common_segment(mine["tail"], other["tail"], MIN_OUTRO_SECONDS)
                if outro:
                    start_a, end_a, start_b, end_b, score = outro
                    mine_offset = float(mine["tail_start"][0])
                    other_offset = float(other["tail_start"][0])
                    # Credits run to the end of the episode when the match reaches the end of the window.
                    mine_end = float(mine["duration"][0]) if end_a > TAIL_SECONDS - 20 else mine_offset + end_a
                    other_end = float(other["duration"][0]) if end_b > TAIL_SECONDS - 20 else other_offset + end_b
                    found["mine"].append(_segment("outro", (mine_offset + start_a) * 1000, mine_end * 1000, "fingerprint", round(1 - score / 32, 2)))
                    found["other"].append(_segment("outro", (other_offset + start_b) * 1000, other_end * 1000, "fingerprint", round(1 - score / 32, 2)))
            if found["mine"]:
                self._update(request.imdb, request.season, request.episode, detected=[s for s in found["mine"] if s])
                previous = self.episode(request.imdb, request.season, other_episode).get("detected") or []
                kinds = {s["type"] for s in previous}
                additions = [s for s in found["other"] if s and s["type"] not in kinds]
                if additions:
                    self._update(request.imdb, request.season, other_episode, detected=previous + additions)
                return

    def _worker(self) -> None:
        while True:
            request = self.queue.get()
            key = f"{request.imdb}:{request.season}:{request.episode}"
            self.status[key] = "running"
            try:
                self._run(request)
                self.status[key] = "done"
            except Exception as error:  # noqa: BLE001 - keep the worker alive
                self.status[key] = f"failed: {error}"[:200]
            finally:
                with self.lock:
                    self.pending.discard(key)

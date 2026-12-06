"""Seek-preview sprite sheets: every frame of a video, made once, in the background.

Frames (one every few seconds) go into 10x10 JPEG sheets with a WebVTT index
(``sheet.jpg#xywh=x,y,w,h``), the format players use for thumbnails. The app
then shows previews by cropping a sheet it already has, with no request per
frame. Sheets and the index grow as frames are made, so they are usable before
the job ends.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

from .config import Config
from .pipeline import find_ffmpeg

TILE_W, TILE_H = 256, 144
COLUMNS = ROWS = 10
PER_SHEET = COLUMNS * ROWS
MAX_FRAMES = 400
MIN_INTERVAL = 5
WORKERS = 3
FRAME_TIMEOUT_S = 40


def sprite_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def interval_for(duration: float) -> int:
    """Seconds between frames: at most MAX_FRAMES for the whole video."""
    return max(MIN_INTERVAL, math.ceil(duration / MAX_FRAMES))


def _stamp(seconds: float) -> str:
    hours, rest = divmod(int(seconds * 1000), 3600_000)
    minutes, rest = divmod(rest, 60_000)
    return f"{hours:02d}:{minutes:02d}:{rest // 1000:02d}.{rest % 1000:03d}"


def build_vtt(done: list[int], interval: int, duration: float) -> str:
    """WebVTT cues for the frames made so far (frame numbers)."""
    lines = ["WEBVTT", ""]
    for frame in sorted(done):
        start = frame * interval
        end = min(duration, start + interval)
        sheet, cell = divmod(frame, PER_SHEET)
        row, column = divmod(cell, COLUMNS)
        lines += [f"{_stamp(start)} --> {_stamp(end)}", f"{sheet}.jpg#xywh={column * TILE_W},{row * TILE_H},{TILE_W},{TILE_H}", ""]
    return "\n".join(lines)


class SpriteStore:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.root = os.path.join(config.cache_dir, "sprites")
        os.makedirs(self.root, exist_ok=True)
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}

    def folder(self, key_id: str) -> str:
        return os.path.join(self.root, key_id)

    def status(self, key_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(key_id)
            if job is not None:
                return {k: v for k, v in job.items() if k != "done"} | {"made": len(job["done"])}
        path = os.path.join(self.folder(key_id), "job.json")
        try:
            with open(path, encoding="utf-8") as file:
                return json.load(file)
        except (OSError, ValueError):
            return None

    def start(self, media_url: str, key: str, duration: float) -> dict:
        key_id = sprite_id(key)
        current = self.status(key_id)
        if current is not None and current.get("status") in ("running", "done"):
            return current | {"id": key_id}
        interval = interval_for(duration)
        total = max(1, math.ceil(duration / interval))
        job = {"id": key_id, "status": "running", "interval": interval, "total": total, "duration": duration, "done": set()}
        with self.lock:
            self.jobs[key_id] = job
        os.makedirs(self.folder(key_id), exist_ok=True)
        threading.Thread(target=self._run, args=(job, media_url), name=f"sprites-{key_id}", daemon=True).start()
        return self.status(key_id) | {"id": key_id}

    def _frame(self, url: str, seconds: float) -> bytes:
        network = ["-reconnect", "1", "-reconnect_streamed", "1"] if url.startswith("http") else []
        command = [
            find_ffmpeg(self.config), "-hide_banner", "-nostdin", "-loglevel", "error", *network,
            "-ss", f"{seconds:.3f}", "-i", url, "-frames:v", "1", "-an", "-sn",
            "-vf", f"scale={TILE_W}:{TILE_H}:force_original_aspect_ratio=decrease,pad={TILE_W}:{TILE_H}:(ow-iw)/2:(oh-ih)/2",
            "-f", "image2", "-c:v", "mjpeg", "pipe:1",
        ]
        result = subprocess.run(command, capture_output=True, timeout=FRAME_TIMEOUT_S, check=False)
        if result.returncode != 0 or not result.stdout:
            raise RuntimeError(result.stderr.decode("utf-8", "replace").strip()[-200:] or "ffmpeg failed")
        return result.stdout

    def _run(self, job: dict, url: str) -> None:
        from PIL import Image

        folder = self.folder(job["id"])
        sheets: dict[int, Image.Image] = {}
        failures = 0

        def make(frame: int):
            at = frame * job["interval"] + min(1.0, job["interval"] / 2)
            try:
                return frame, self._frame(url, at)
            except Exception:  # noqa: BLE001 - one retry for flaky sources
                return frame, self._frame(url, at + 0.5)

        with ThreadPoolExecutor(WORKERS) as pool:
            for future in [pool.submit(make, frame) for frame in range(job["total"])]:
                try:
                    frame, data = future.result()
                except Exception:  # noqa: BLE001 - a missing frame is left out
                    failures += 1
                    continue
                sheet_number, cell = divmod(frame, PER_SHEET)
                sheet = sheets.get(sheet_number)
                if sheet is None:
                    sheet = sheets[sheet_number] = Image.new("RGB", (COLUMNS * TILE_W, ROWS * TILE_H))
                row, column = divmod(cell, COLUMNS)
                sheet.paste(Image.open(io.BytesIO(data)).convert("RGB"), (column * TILE_W, row * TILE_H))
                with self.lock:
                    job["done"].add(frame)
                # Rewrite the sheet and the index every few frames, so they can be used already.
                if len(job["done"]) % 10 == 0 or frame == job["total"] - 1:
                    self._save(job, sheets, sheet_number)
        for number in sheets:
            self._save(job, sheets, number)
        with self.lock:
            job["status"] = "done" if job["done"] else "failed"
            record = {k: v for k, v in job.items() if k != "done"} | {"made": len(job["done"]), "failures": failures}
        with open(os.path.join(folder, "job.json"), "w", encoding="utf-8") as file:
            json.dump(record, file)

    def _save(self, job: dict, sheets: dict, number: int) -> None:
        folder = self.folder(job["id"])
        temporary = os.path.join(folder, f"{number}.tmp.jpg")
        sheets[number].save(temporary, "JPEG", quality=70)
        os.replace(temporary, os.path.join(folder, f"{number}.jpg"))
        with self.lock:
            text = build_vtt(list(job["done"]), job["interval"], job["duration"])
        with open(os.path.join(folder, "sprites.tmp.vtt"), "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(os.path.join(folder, "sprites.tmp.vtt"), os.path.join(folder, "sprites.vtt"))

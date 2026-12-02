"""Media analysis with ffprobe: codecs, HDR format, colour, audio layout.

Used by the player's technical panel and by source ranking. Only the
container header and the first frames are read, so it is quick even for
remote files.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections import OrderedDict
from fractions import Fraction

from .config import Config
from .pipeline import find_ffmpeg

_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_CACHE_SIZE = 64
_LOCK = threading.Lock()


def find_ffprobe(config: Config) -> str:
    ffmpeg = find_ffmpeg(config)
    sibling = os.path.join(os.path.dirname(ffmpeg), "ffprobe" + (".exe" if ffmpeg.lower().endswith(".exe") else ""))
    for candidate in (sibling, shutil.which("ffprobe")):
        if candidate and os.path.isfile(candidate):
            return candidate
    raise RuntimeError("ffprobe not found next to ffmpeg")


def _rate(value: str | None) -> float | None:
    try:
        rate = float(Fraction(value)) if value else 0.0
    except (ValueError, ZeroDivisionError):
        return None
    return round(rate, 3) if rate > 0 else None


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ratio(value) -> float | None:
    """ffprobe side data gives luminance/primaries as 'num/den' strings."""
    try:
        return float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return None


def _bit_depth(stream: dict) -> int | None:
    bits = _int(stream.get("bits_per_raw_sample"))
    if bits:
        return bits
    pix_fmt = stream.get("pix_fmt") or ""
    for depth in (16, 12, 10):
        if f"p{depth}" in pix_fmt:
            return depth
    return 8 if pix_fmt else None


def hdr_format(stream: dict) -> dict:
    """Classify HDR from colour metadata and side data of the first frames."""
    side = list(stream.get("side_data_list") or [])
    for frame in stream.get("_frames") or []:
        side.extend(frame.get("side_data_list") or [])
    kinds = {item.get("side_data_type", "") for item in side}
    frames = stream.get("_frames") or []
    transfer = stream.get("color_transfer") or next((f.get("color_transfer") for f in frames if f.get("color_transfer")), None)
    dovi = next((item for item in side if "DOVI" in item.get("side_data_type", "")), None)

    formats = []
    if dovi is not None:
        profile = dovi.get("dv_profile")
        compat = dovi.get("dv_bl_signal_compatibility_id")
        formats.append(f"Dolby Vision {profile}" + (f".{compat}" if isinstance(compat, int) and compat else "") if profile is not None else "Dolby Vision")
    if any("SMPTE2094-40" in kind or "HDR10+" in kind for kind in kinds):
        formats.append("HDR10+")
    mastering_present = any(kind == "Mastering display metadata" for kind in kinds)
    if transfer == "smpte2084" or (transfer is None and mastering_present):
        formats.append("HDR10")
    elif transfer == "arib-std-b67":
        formats.append("HLG")

    mastering = next((item for item in side if item.get("side_data_type") == "Mastering display metadata"), None)
    light = next((item for item in side if item.get("side_data_type") == "Content light level metadata"), None)
    return {
        "formats": formats,
        "hdr": bool(formats),
        "dolbyVisionProfile": dovi.get("dv_profile") if dovi else None,
        "masteringDisplay": {
            "minLuminance": _ratio(mastering.get("min_luminance")),
            "maxLuminance": _ratio(mastering.get("max_luminance")),
        } if mastering else None,
        "maxCll": _int(light.get("max_content")) if light else None,
        "maxFall": _int(light.get("max_average")) if light else None,
    }


def _frame_value(stream: dict, key: str):
    """Colour tags may only be set on frames (e.g. Matroska without colour elements)."""
    return stream.get(key) or next((f.get(key) for f in stream.get("_frames") or [] if f.get(key)), None)


def summarize(raw: dict) -> dict:
    fmt = raw.get("format") or {}
    video = None
    audio = []
    subtitles = []
    for stream in raw.get("streams") or []:
        kind = stream.get("codec_type")
        tags = stream.get("tags") or {}
        if kind == "video" and video is None and not (stream.get("disposition") or {}).get("attached_pic"):
            video = {
                "codec": stream.get("codec_name"),
                "profile": stream.get("profile"),
                "width": stream.get("width"),
                "height": stream.get("height"),
                "fps": _rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate")),
                "bitDepth": _bit_depth(stream),
                "pixFmt": stream.get("pix_fmt"),
                "colorPrimaries": _frame_value(stream, "color_primaries"),
                "colorTransfer": _frame_value(stream, "color_transfer"),
                "colorSpace": _frame_value(stream, "color_space"),
                "bitrate": _int(stream.get("bit_rate")) or _int(tags.get("BPS")),
                **hdr_format(stream),
            }
        elif kind == "audio":
            audio.append({
                "codec": stream.get("codec_name"),
                "profile": stream.get("profile"),
                "channels": stream.get("channels"),
                "layout": stream.get("channel_layout"),
                "sampleRate": _int(stream.get("sample_rate")),
                "bitrate": _int(stream.get("bit_rate")) or _int(tags.get("BPS")),
                "language": tags.get("language"),
                "title": tags.get("title"),
                "default": bool((stream.get("disposition") or {}).get("default")),
            })
        elif kind == "subtitle":
            subtitles.append({"codec": stream.get("codec_name"), "language": tags.get("language"), "title": tags.get("title")})
    duration = fmt.get("duration")
    return {
        "container": fmt.get("format_name"),
        "duration": float(duration) if duration else None,
        "size": _int(fmt.get("size")),
        "bitrate": _int(fmt.get("bit_rate")),
        "video": video,
        "audio": audio,
        "subtitles": subtitles,
    }


def probe(config: Config, url: str, timeout: float = 60) -> dict:
    with _LOCK:
        if url in _CACHE:
            _CACHE.move_to_end(url)
            return _CACHE[url]
    ffprobe = find_ffprobe(config)
    network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"] if url.startswith("http") else []
    base = [ffprobe, "-hide_banner", "-v", "error", *network, "-of", "json"]
    result = subprocess.run(
        [*base, "-show_format", "-show_streams", url],
        capture_output=True, timeout=timeout, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "replace").strip()[-400:] or "ffprobe failed")
    raw = json.loads(result.stdout or b"{}")
    # HDR10+ and Dolby Vision RPU live in frame side data: read a few frames.
    video_index = next((s.get("index") for s in raw.get("streams") or [] if s.get("codec_type") == "video"), None)
    if video_index is not None:
        frames = subprocess.run(
            [*base, "-select_streams", f"{video_index}", "-read_intervals", "%+#3", "-show_frames", "-show_entries", "frame=side_data_list,color_transfer,color_primaries,color_space", url],
            capture_output=True, timeout=timeout, check=False,
        )
        if frames.returncode == 0:
            try:
                parsed = json.loads(frames.stdout or b"{}")
                for stream in raw["streams"]:
                    if stream.get("index") == video_index:
                        stream["_frames"] = parsed.get("frames") or []
            except json.JSONDecodeError:
                pass
    info = summarize(raw)
    with _LOCK:
        _CACHE[url] = info
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
    return info

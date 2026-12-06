"""Subtitles made by people (no AI transcription), as a Stremio add-on.

Searches OpenSubtitles (its key-free REST API) for English and Portuguese and
picks, per language, the subtitles that fit the file being played:

1. made for this exact file (OpenSubtitles hash of the video, sent by Stremio
   as ``videoHash``): right timing from start to end;
2. otherwise the release whose name is closest to the file name (same group,
   source and resolution usually means the same cut);
3. the web app then aligns what is left to the audio (its subtitle sync).

When nobody made Portuguese subtitles (e.g. Anthony Bourdain: No Reservations),
the best English ones are translated by the local model: the timing still comes
from the people's subtitles; only the words are translated.
"""

from __future__ import annotations

import gzip
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher

import requests

from .config import Config
from .pipeline import Cue, to_srt, translate_cues

API = "https://rest.opensubtitles.org"
USER_AGENT = "TemporaryUserAgent"
# OpenSubtitles language ids -> Stremio (ISO 639-2) and labels.
LANGUAGES = {"eng": ("eng", "English"), "pob": ("por", "Português (Brasil)"), "por": ("por", "Português")}
PER_LANGUAGE = 3
SEARCH_TTL = 6 * 3600
TRANSLATED = "pt-BR"

_TOKEN = re.compile(r"[a-z0-9]+")
# Words of a release name that say which cut/encode it is.
_KNOWN = re.compile(r"^(\d{3,4}p|web|webrip|webdl|dl|bluray|bdrip|brrip|hdtv|dvdrip|remux|x264|x265|h264|h265|hevc|amzn|nf|dsnp|hmax|atvp|hulu|proper|repack|extended|uncut|imax)$")


@dataclass
class Found:
    file_id: str
    lang: str  # OpenSubtitles id: eng, pob, por
    release: str
    download: str
    encoding: str | None
    downloads: int
    hash_match: bool
    score: float = 0.0


def parse_id(stremio_id: str) -> tuple[str, int | None, int | None] | None:
    parts = stremio_id.split(":")
    if not re.fullmatch(r"tt\d+", parts[0]):
        return None
    season = int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None
    episode = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    return parts[0][2:].zfill(7), season, episode


def _tokens(name: str) -> list[str]:
    stem = re.sub(r"\.(mkv|mp4|avi|srt|sub|m4v|ts|webm)$", "", name.lower())
    return _TOKEN.findall(stem.replace("web-dl", "webdl"))


def _group(name: str) -> str | None:
    match = re.search(r"-([a-z0-9]+)(?:\[[^\]]*\])?(?:\.[a-z0-9]{2,4})?$", name.lower())
    return match.group(1) if match else None


def similarity(filename: str | None, release: str) -> float:
    """0..1: how likely the subtitles were made for this release."""
    if not filename:
        return 0.0
    a, b = _tokens(filename), _tokens(release)
    if not a or not b:
        return 0.0
    known_a = {t for t in a if _KNOWN.match(t)}
    known_b = {t for t in b if _KNOWN.match(t)}
    known = len(known_a & known_b) / max(1, len(known_a | known_b)) if known_a or known_b else 0.0
    group_a, group_b = _group(filename), _group(release)
    group = 1.0 if group_a and group_a == group_b else 0.0
    text = SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    return 0.4 * text + 0.35 * known + 0.25 * group


def rank(found: list[Found], filename: str | None) -> list[Found]:
    for item in found:
        item.score = (1000.0 if item.hash_match else 0.0) + 100.0 * similarity(filename, item.release) + math.log10(1 + item.downloads)
    return sorted(found, key=lambda item: -item.score)


# Lines OpenSubtitles and fansub sites add to the file (ads, credits with links).
_AD = re.compile(r"osdb\.link|opensubtitles|www\.|https?://|\.(com|org|net|link)\b|advertise your product|support us and become vip|subtitles by|legendas?:\s|sincroniza(do|ção)\s*:?|downloaded from", re.IGNORECASE)


def is_ad(text: str) -> bool:
    return _AD.search(text) is not None


def parse_srt(text: str) -> list[Cue]:
    cues = []
    time_line = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("﻿", "")):
        lines = block.strip().splitlines()
        for index, line in enumerate(lines):
            match = time_line.search(line)
            if match:
                g = [int(x) for x in match.groups()]
                start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 10 ** len(match.group(4))
                end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 10 ** len(match.group(8))
                body = "\n".join(lines[index + 1:]).strip()
                if body and not is_ad(body):
                    cues.append(Cue(start, end, body))
                break
    return cues


class HumanSubtitles:
    def __init__(self, config: Config, session: requests.Session | None = None):
        self.config = config
        self.http = session or requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self.dir = os.path.join(config.cache_dir, "human")
        os.makedirs(self.dir, exist_ok=True)
        self._searches: dict[str, tuple[float, list[dict]]] = {}
        self._known: dict[str, Found] = {}
        self._translations: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    # -- OpenSubtitles -------------------------------------------------------

    def _search(self, path: str) -> list[dict]:
        cached = self._searches.get(path)
        if cached and time.time() - cached[0] < SEARCH_TTL:
            return cached[1]
        try:
            response = self.http.get(f"{API}/search/{path}", timeout=20)
            response.raise_for_status()
            data = response.json()
            result = data if isinstance(data, list) else []
        except (requests.RequestException, ValueError):
            return []
        self._searches[path] = (time.time(), result)
        return result

    def search(self, stremio_id: str, video_hash: str | None = None, size: int | None = None, filename: str | None = None) -> list[Found]:
        parsed = parse_id(stremio_id)
        if parsed is None:
            return []
        imdb, season, episode = parsed
        found: dict[str, Found] = {}

        def add(rows: list[dict], by_hash: bool) -> None:
            for row in rows:
                file_id, lang, link = row.get("IDSubtitleFile"), row.get("SubLanguageID"), row.get("SubDownloadLink")
                if not file_id or lang not in LANGUAGES or not link or row.get("SubFormat", "srt").lower() != "srt":
                    continue
                if season is not None and (str(row.get("SeriesSeason")) != str(season) or str(row.get("SeriesEpisode")) != str(episode)):
                    continue
                hash_match = by_hash or (video_hash is not None and row.get("MovieHash") == video_hash)
                if file_id in found:
                    found[file_id].hash_match |= hash_match
                    continue
                found[file_id] = Found(
                    file_id=str(file_id), lang=lang, release=row.get("MovieReleaseName") or row.get("SubFileName") or "",
                    download=link, encoding=row.get("SubEncoding"), downloads=int(row.get("SubDownloadsCnt") or 0), hash_match=hash_match,
                )

        # One language per query (the API refuses lists).
        for language in LANGUAGES:
            if video_hash and size:
                add(self._search(f"moviebytesize-{size}/moviehash-{video_hash}/sublanguageid-{language}"), True)
            if season is not None:
                add(self._search(f"episode-{episode}/imdbid-{imdb}/season-{season}/sublanguageid-{language}"), False)
            else:
                add(self._search(f"imdbid-{imdb}/sublanguageid-{language}"), False)
        ranked = rank(list(found.values()), filename)
        best: list[Found] = []
        for lang in LANGUAGES:
            best.extend([item for item in ranked if item.lang == lang][:PER_LANGUAGE])
        for item in best:
            self._known[item.file_id] = item
        return best

    # -- Files -----------------------------------------------------------------

    def _path(self, file_id: str, suffix: str = "") -> str:
        return os.path.join(self.dir, f"{re.sub(r'[^0-9A-Za-z_-]', '', file_id)}{suffix}.srt")

    def srt(self, file_id: str) -> str | None:
        """The subtitles as UTF-8 SRT (downloaded once, then from disk)."""
        path = self._path(file_id)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        item = self._known.get(file_id)
        if item is None:
            return None
        response = self.http.get(item.download, timeout=30)
        response.raise_for_status()
        raw = response.content
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass  # not compressed
        text = None
        for encoding in [item.encoding, "utf-8", "cp1252", "latin-1"]:
            if not encoding:
                continue
            try:
                text = raw.decode(encoding)
                break
            except (LookupError, UnicodeDecodeError):
                continue
        if text is None:
            return None
        cues = parse_srt(text)
        text = to_srt(cues) if cues else text
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return text

    # -- Portuguese from English ---------------------------------------------------

    def translated(self, file_id: str, wait: float = 0.0) -> str | None:
        """Portuguese translation of English subtitles (timing kept). Starts
        it if needed; waits up to `wait` seconds for it."""
        path = self._path(file_id, f".{TRANSLATED}")
        if not os.path.exists(path):
            self.start_translation(file_id)
            thread = self._translations.get(file_id)
            if thread is not None and wait > 0:
                thread.join(wait)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        return None

    def start_translation(self, file_id: str) -> None:
        if os.path.exists(self._path(file_id, f".{TRANSLATED}")):
            return
        with self._lock:
            running = self._translations.get(file_id)
            if running is not None and running.is_alive():
                return

            def work() -> None:
                try:
                    text = self.srt(file_id)
                    if not text:
                        return
                    cues = translate_cues(self.config, parse_srt(text), TRANSLATED, lambda *_: None)
                    with open(self._path(file_id, f".{TRANSLATED}"), "w", encoding="utf-8") as handle:
                        handle.write(to_srt(cues))
                except Exception as error:  # noqa: BLE001 - logged, the add-on keeps the English ones
                    print(f"[human] translation of {file_id} failed: {error}")

            thread = threading.Thread(target=work, daemon=True)
            self._translations[file_id] = thread
            thread.start()

    # -- Add-on answer -------------------------------------------------------------

    def listing(self, base: str, stremio_id: str, video_hash: str | None, size: int | None, filename: str | None, can_translate: bool) -> list[dict]:
        found = self.search(stremio_id, video_hash, size, filename)
        result = []
        for item in found:
            stremio_lang, label = LANGUAGES[item.lang]
            result.append({
                "id": f"human-{item.file_id}",
                "url": f"{base}/human/sub/{item.file_id}.srt",
                "lang": stremio_lang,
                "label": label,
                "release": item.release,
                "exact": item.hash_match,
            })
        has_portuguese = any(item.lang in ("pob", "por") for item in found)
        english = [item for item in found if item.lang == "eng"]
        if not has_portuguese and english and can_translate:
            source = english[0]
            self.start_translation(source.file_id)
            result.append({
                "id": f"human-{source.file_id}-{TRANSLATED}",
                "url": f"{base}/human/sub/{source.file_id}/{TRANSLATED}.srt",
                "lang": "por",
                "label": "Português (Brasil) · traduzida da legenda em inglês",
                "release": source.release,
                "exact": source.hash_match,
                "translated": True,
            })
        return result

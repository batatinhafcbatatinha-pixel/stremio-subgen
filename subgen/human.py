"""Subtitles made by people (no AI anywhere), as a Stremio add-on.

Searches every source in ``sources.py`` at once (OpenSubtitles, SubDL,
SubSource, Addic7ed via Gestdown, YIFY, TVsubtitles, Subtitulamos, BSPlayer,
Legendei) for English and Portuguese and picks, per language, the subtitles that fit the file being
played:

1. made for this exact file (OpenSubtitles hash of the video, sent by Stremio
   as ``videoHash``): right timing from start to end;
2. otherwise the release whose name is closest to the file name (same group,
   source and resolution usually means the same cut);
3. the web app then aligns what is left to the audio (its subtitle sync).
"""

from __future__ import annotations

import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from difflib import SequenceMatcher

import requests

from .config import Config
from .pipeline import Cue, to_srt
from .sources import SOURCES, Candidate, Query, decode, unpack

# Source language ids -> Stremio (ISO 639-2) and labels.
LANGUAGES = {"eng": ("eng", "English"), "pob": ("por", "Português (Brasil)"), "por": ("por", "Português")}
PER_LANGUAGE = 5
SPARE = 3  # per language, in case some files do not open
PREFETCH_WAIT = 10  # seconds
SEARCH_TTL = 6 * 3600
SOURCE_WAIT = 25  # seconds; a slow source is left out of this answer
CINEMETA = "https://v3-cinemeta.strem.io/meta"

_TOKEN = re.compile(r"[a-z0-9]+")
# Words of a release name that say which cut/encode it is.
_KNOWN = re.compile(r"^(\d{3,4}p|web|webrip|webdl|dl|bluray|bdrip|brrip|hdtv|dvdrip|remux|x264|x265|h264|h265|hevc|xvid|amzn|nf|dsnp|hmax|atvp|hulu|proper|repack|extended|uncut|imax)$")


def parse_id(stremio_id: str) -> tuple[str, int | None, int | None] | None:
    parts = stremio_id.split(":")
    if not re.fullmatch(r"tt\d+", parts[0]):
        return None
    season = int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None
    episode = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    return parts[0], season, episode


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


_CUTS = {
    "director": re.compile(r"\bdirector(?:['’ ]?s)? cut\b"),
    "unrated": re.compile(r"\bunrated\b"),
    "theatrical": re.compile(r"\btheatrical\b"),
    "extended": re.compile(r"\bextended\b"),
    "uncut": re.compile(r"\buncut\b"),
}


def _cuts(name: str | None) -> set[str]:
    text = re.sub(r"[._-]+", " ", (name or "").lower())
    return {key for key, pattern in _CUTS.items() if pattern.search(text)}


def rank(found: list[Candidate], filename: str | None) -> list[Candidate]:
    wanted = _cuts(filename)

    def priority(item: Candidate):
        cuts = _cuts(item.release)
        # Exact video hashes win. Otherwise prefer matching edits over unknown
        # ones and keep other cuts as fallbacks, never as a verified match.
        edition = 0
        if wanted and cuts:
            edition = 1 if wanted & cuts else -1
        score = 100.0 * similarity(filename, item.release) + math.log10(1 + item.downloads)
        return item.hash_match, edition, score

    return sorted(found, key=priority, reverse=True)


# Lines sites add to the file (ads, credits with links).
_AD = re.compile(r"osdb\.link|opensubtitles|subdl\.com|subsource|addic7ed|tvsubtitles|yifysubtitles|subtitulamos|www\.|https?://"
                 r"|\.(com|org|net|link|tv)\b|advertise your product|support us and become vip|subtitles by|legendas?:\s"
                 r"|sincroniza(do|ção)\s*:?|downloaded from", re.IGNORECASE)


def is_ad(text: str) -> bool:
    return _AD.search(text) is not None


def _ass_time(value: str) -> float:
    hours, minutes, seconds = value.strip().split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def parse_ass(text: str) -> list[Cue]:
    """Dialogue lines of an ASS/SSA file (styles and drawing codes dropped)."""
    cues = []
    columns: list[str] | None = None
    in_events = False
    for line in text.replace("﻿", "").splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_events = stripped.lower() == "[events]"
            continue
        if not in_events:
            continue
        lower = stripped.lower()
        if lower.startswith("format:"):
            columns = [column.strip().lower() for column in stripped[7:].split(",")]
        elif lower.startswith("dialogue:") and columns:
            row = dict(zip(columns, stripped[9:].split(",", len(columns) - 1)))
            body = re.sub(r"\{[^}]*\}", "", row.get("text", ""))
            body = body.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ").strip()
            try:
                start, end = _ass_time(row["start"]), _ass_time(row["end"])
            except (KeyError, ValueError):
                continue
            if body and not is_ad(body):
                cues.append(Cue(start, end, body))
    return sorted(cues, key=lambda cue: cue.start)


def parse_any(text: str) -> list[Cue]:
    if re.search(r"^\[events\]", text, re.IGNORECASE | re.MULTILINE):
        return parse_ass(text)
    return parse_srt(text)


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


def fits_duration(text: str, duration_ms: int) -> bool:
    # Credits and silence can legitimately leave a gap at the end. Ignore
    # isolated stray credits, but never accept a whole scene beyond the end.
    cues = [cue for cue in parse_srt(text) if cue.end > cue.start]
    limit = duration_ms / 1000
    return any(cue.start < limit for cue in cues) and sum(cue.start > limit + 30 for cue in cues) < 3


def _preview_candidates(picked: list[Candidate], duration_ms: int | None) -> list[Candidate]:
    """Use spare downloads to check different edits without increasing the budget."""
    budget = PER_LANGUAGE + SPARE
    if not duration_ms or duration_ms <= 0 or len(picked) <= budget:
        return picked[:budget]
    selected = {i for i, item in enumerate(picked[:budget]) if i < PER_LANGUAGE or item.hash_match}
    seen = {frozenset(_cuts(picked[i].release)) for i in selected}
    for i, item in enumerate(picked):
        if len(selected) == budget:
            break
        edition = frozenset(_cuts(item.release))
        if edition not in seen:
            selected.add(i)
            seen.add(edition)
    for i in range(budget):
        if len(selected) == budget:
            break
        selected.add(i)
    return [picked[i] for i in sorted(selected)]


class HumanSubtitles:
    def __init__(self, config: Config, session: requests.Session | None = None, sources=None):
        self.config = config
        self.http = session or requests.Session()
        self.sources = sources if sources is not None else SOURCES
        self.dir = os.path.join(config.cache_dir, "human")
        os.makedirs(self.dir, exist_ok=True)
        self._searches: dict[str, tuple[float, list[Candidate]]] = {}
        self._known: dict[str, tuple[Candidate, int | None, int | None]] = {}
        self._meta: dict[str, tuple[str | None, int | None]] = {}
        self._broken: set[str] = set()
        self._pool = ThreadPoolExecutor(max_workers=8)

    # -- Title and year (the sources search by name) ----------------------------

    def meta(self, imdb: str, series: bool) -> tuple[str | None, int | None]:
        if imdb not in self._meta:
            name, year = None, None
            try:
                response = self.http.get(f"{CINEMETA}/{'series' if series else 'movie'}/{imdb}.json", timeout=15)
                data = response.json().get("meta") or {}
                name = data.get("name")
                found = re.search(r"\d{4}", str(data.get("year") or data.get("releaseInfo") or ""))
                year = int(found.group(0)) if found else None
            except (requests.RequestException, ValueError):
                pass
            self._meta[imdb] = (name, year)
        return self._meta[imdb]

    # -- Search ---------------------------------------------------------------

    def _from_source(self, name: str, query: Query) -> list[Candidate]:
        key = f"{name}|{query.imdb}|{query.season}|{query.episode}|{query.video_hash if name in ('OpenSubtitles', 'BSPlayer') else ''}"
        cached = self._searches.get(key)
        if cached and time.time() - cached[0] < SEARCH_TTL:
            return cached[1]
        try:
            found = self.sources[name](self.http, query)
        except Exception as error:  # noqa: BLE001 - one broken source must not hide the others
            print(f"[human] {name}: {error}")
            return []
        self._searches[key] = (time.time(), found)
        return found

    def search(self, stremio_id: str, video_hash: str | None = None, size: int | None = None, filename: str | None = None, duration_ms: int | None = None) -> list[Candidate]:
        parsed = parse_id(stremio_id)
        if parsed is None:
            return []
        imdb, season, episode = parsed
        title, year = self.meta(imdb, season is not None)
        query = Query(imdb, season, episode, title, year, video_hash, size, filename)
        futures = [self._pool.submit(self._from_source, name, query) for name in self.sources]
        done, _ = wait(futures, timeout=SOURCE_WAIT)
        found: list[Candidate] = []
        for future in done:
            found.extend(future.result())
        ranked = rank(found, filename)
        best: list[Candidate] = []
        for lang in LANGUAGES:
            # The same release from several sites is usually the same file: once.
            seen: set[str] = set()
            picked = []
            for item in ranked:
                release = " ".join(_tokens(item.release))
                if item.lang != lang or item.key in self._broken or release in seen:
                    continue
                seen.add(release)
                picked.append(item)
            best.extend(_preview_candidates(picked, duration_ms))
        for item in best:
            self._known[item.key] = (item, season, episode)
        # Downloaded now, a few spares included: choosing one is then instant,
        # and files that do not open (unreadable archive, empty) never reach
        # the menu. A slow download stays listed (fetched when chosen).
        downloads = {self._pool.submit(self._prefetch, item.key, duration_ms): item.key for item in best}
        done, _ = wait(downloads, timeout=PREFETCH_WAIT)
        if duration_ms and duration_ms > 0:
            # This verdict belongs to the current video only. A longer cut of
            # the same film may need the very subtitles that run past this one.
            valid = {downloads[f] for f in done if f.result()}
            best = [item for item in best if item.key in valid]
        result = []
        for lang in LANGUAGES:
            result.extend([item for item in best if item.lang == lang and item.key not in self._broken][:PER_LANGUAGE])
        return result

    def _prefetch(self, key: str, duration_ms: int | None) -> bool:
        """Never offer unverified downloads when the video length is known."""
        try:
            text = self.srt(key)
            if text is None:
                self._broken.add(key)
                return False
            return not duration_ms or duration_ms <= 0 or fits_duration(text, duration_ms)
        except Exception:  # noqa: BLE001
            self._broken.add(key)
            return False

    # -- Files ------------------------------------------------------------------

    def _path(self, key: str) -> str:
        return os.path.join(self.dir, f"{re.sub(r'[^0-9A-Za-z_-]', '', key)}.srt")

    def srt(self, key: str) -> str | None:
        """The subtitles as UTF-8 SRT without ads (downloaded once, then from disk)."""
        path = self._path(key)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        known = self._known.get(key)
        if known is None:
            return None
        item, season, episode = known
        response = self.http.get(item.download_url(), headers=item.headers, timeout=30)
        response.raise_for_status()
        raw = unpack(response.content, season, episode)
        text = decode(raw, item.encoding) if raw else None
        if not text:
            return None
        cues = parse_any(text)
        if not cues:
            return None
        text = to_srt(cues)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return text

    # -- Add-on answer ------------------------------------------------------------

    def listing(self, base: str, stremio_id: str, video_hash: str | None, size: int | None, filename: str | None, duration_ms: int | None = None) -> list[dict]:
        result = []
        for item in self.search(stremio_id, video_hash, size, filename, duration_ms):
            stremio_lang, label = LANGUAGES[item.lang]
            result.append({
                "id": f"human-{item.key}",
                "url": f"{base}/human/sub/{item.key}.srt",
                "lang": stremio_lang,
                "label": f"{label} · {item.source}",
                "source": item.source,
                "release": item.release,
                "exact": item.hash_match,
            })
        return result

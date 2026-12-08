"""Where subtitles made by people come from (no AI anywhere).

Each source answers ``search(http, query)`` with ``Candidate`` items in
English (``eng``), Brazilian Portuguese (``pob``) or Portuguese (``por``).
A candidate carries how to download it: a direct URL or a function that finds
the URL when it is chosen (sources that hand out short-lived links). The
file may be a zip (season packs: the episode is picked inside), gzip or a
plain SRT.

Sources and what each covers:

* OpenSubtitles: movies and series; also by the file's hash (exact file).
* SubDL: movies and series (site pages).
* SubSource: movies and series (the site's own API).
* Gestdown (Addic7ed): series, English and Brazilian Portuguese.
* YIFY Subtitles: movies.
* TVsubtitles: series.
* Subtitulamos: series, English only (Spanish site).
* BSPlayer: by the file's hash only (exact file), English and Portuguese.
* Legendei: Brazilian Portuguese, by release name (movies and episodes).

Not used: Podnapisi and My-Subs (the sites do not answer), Kitsunekko
(Japanese only), Pipocas, Legendas.net and LegendasDivx (account needed),
SubtitleCat (machine translations) and Subtitld (online videos, not films).
BSPlayer's protocol follows the Bazarr+ provider catalog (LavX, MIT).
"""

from __future__ import annotations

import gzip
import io
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import quote

import requests

BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
TIMEOUT = 20


@dataclass
class Query:
    imdb: str  # tt1234567
    season: int | None
    episode: int | None
    title: str | None = None
    year: int | None = None
    video_hash: str | None = None
    size: int | None = None
    filename: str | None = None

    @property
    def series(self) -> bool:
        return self.season is not None


@dataclass
class Candidate:
    source: str
    key: str
    lang: str  # eng | pob | por
    release: str
    downloads: int = 0
    hash_match: bool = False
    url: str | None = None
    resolve: Callable[[], str] | None = field(default=None, repr=False)
    headers: dict = field(default_factory=dict, repr=False)
    encoding: str | None = None
    score: float = 0.0

    def download_url(self) -> str:
        if self.url is None and self.resolve is not None:
            self.url = self.resolve()
        if not self.url:
            raise RuntimeError("no download link")
        return self.url


# ---------------------------------------------------------------------------
# Helpers


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower().replace("&", "and")).strip()


_EPISODE = re.compile(r"s(\d{1,2})[ ._-]?e(\d{1,3})|\b(\d{1,2})x(\d{2,3})\b", re.IGNORECASE)


def episodes_in(name: str) -> list[tuple[int, int]]:
    found = []
    for m in _EPISODE.finditer(name):
        if m.group(1):
            found.append((int(m.group(1)), int(m.group(2))))
        else:
            found.append((int(m.group(3)), int(m.group(4))))
    return found


def episode_fits(name: str, season: int | None, episode: int | None) -> bool:
    """False when the name is for another episode (packs and unknown pass)."""
    if season is None:
        return True
    if re.search(r"s(xx|\d{1,2})[ ._-]?exx\b", name, re.IGNORECASE):
        return False  # specials without a number ("SxxExx")
    found = episodes_in(name)
    if found:
        return (season, episode) in found
    other_season = re.search(r"\bs(?:eason)?[ ._-]?(\d{1,2})\b", name, re.IGNORECASE)
    return other_season is None or int(other_season.group(1)) == season


def search_text(title: str) -> str:
    """The title as the sites' search boxes want it (no colons and such)."""
    return re.sub(r"\s+", " ", re.sub(r"[:;!?,/\\]+", " ", title)).strip()


def strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


def unescape(text: str) -> str:
    import html
    return html.unescape(text)


def decode(raw: bytes, encoding: str | None = None) -> str | None:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    for name in [encoding, "utf-8", "cp1252", "latin-1"]:
        if not name:
            continue
        try:
            return raw.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return None


SUBTITLE_EXT = (".srt", ".ass", ".ssa")
# Windows 10+ ships bsdtar (libarchive), which also opens RAR archives.
WINDOWS_TAR = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tar.exe")


def _rar_files(raw: bytes) -> dict[str, bytes]:
    tar = WINDOWS_TAR if os.path.exists(WINDOWS_TAR) else shutil.which("bsdtar")
    if tar is None:
        return {}
    with tempfile.TemporaryDirectory() as folder:
        archive = os.path.join(folder, "subs.rar")
        with open(archive, "wb") as handle:
            handle.write(raw)
        out = os.path.join(folder, "out")
        os.makedirs(out)
        subprocess.run([tar, "-xf", archive, "-C", out], capture_output=True, timeout=60, check=False)
        files = {}
        for root, _, names in os.walk(out):
            for name in names:
                path = os.path.join(root, name)
                with open(path, "rb") as handle:
                    files[os.path.relpath(path, out).replace(os.sep, "/")] = handle.read()
        return files


def _archive_files(raw: bytes) -> dict[str, bytes] | None:
    """Files of a zip or RAR archive; None when it is not an archive."""
    if raw[:2] == b"PK":
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            return {}
        return {n: archive.read(n) for n in archive.namelist() if not n.endswith("/")}
    if raw[:4] == b"Rar!":
        return _rar_files(raw)
    return None


def unpack(raw: bytes, season: int | None, episode: int | None) -> bytes | None:
    """The subtitle bytes (SRT or ASS): from a zip or RAR (the right episode
    in a pack), gzip or plain."""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            return None
    files = _archive_files(raw)
    if files is None:
        return raw
    names = [n for n in files if n.lower().endswith(SUBTITLE_EXT) and not n.startswith("__MACOSX")]
    if not names:
        return None
    # SRT over ASS when both are there.
    names = [n for n in names if n.lower().endswith(".srt")] or names
    if season is not None:
        exact = [n for n in names if (season, episode) in episodes_in(n.rsplit("/", 1)[-1])]
        if exact:
            names = exact
        elif len(names) > 1:
            # A pack without this episode, or names without numbers: by position.
            numbered = [n for n in names if episodes_in(n)]
            if numbered:
                return None
            ordered = sorted(names)
            if episode is not None and 1 <= episode <= len(ordered):
                names = [ordered[episode - 1]]
    return files[max(names, key=lambda n: len(files[n]))]


def title_matches(wanted: str | None, found: str, wanted_year: int | None = None, found_year: int | None = None) -> bool:
    if not wanted:
        return False
    if norm(wanted) != norm(found):
        return False
    return wanted_year is None or found_year is None or abs(wanted_year - found_year) <= 1


# ---------------------------------------------------------------------------
# OpenSubtitles (key-free REST API)

OS_API = "https://rest.opensubtitles.org"
OS_LANGUAGES = ("eng", "pob", "por")


def opensubtitles(http: requests.Session, q: Query) -> list[Candidate]:
    imdb = q.imdb[2:].zfill(7)
    headers = {"User-Agent": "TemporaryUserAgent"}
    found: dict[str, Candidate] = {}

    def add(rows, by_hash: bool) -> None:
        for row in rows if isinstance(rows, list) else []:
            file_id, lang, link = row.get("IDSubtitleFile"), row.get("SubLanguageID"), row.get("SubDownloadLink")
            if not file_id or lang not in OS_LANGUAGES or not link or row.get("SubFormat", "srt").lower() != "srt":
                continue
            if q.series and (str(row.get("SeriesSeason")) != str(q.season) or str(row.get("SeriesEpisode")) != str(q.episode)):
                continue
            hash_match = by_hash or (q.video_hash is not None and row.get("MovieHash") == q.video_hash)
            key = f"os-{file_id}"
            if key in found:
                found[key].hash_match |= hash_match
                continue
            found[key] = Candidate(
                "OpenSubtitles", key, lang, row.get("MovieReleaseName") or row.get("SubFileName") or "",
                downloads=int(row.get("SubDownloadsCnt") or 0), hash_match=hash_match, url=link,
                headers=headers, encoding=row.get("SubEncoding"),
            )

    for lang in OS_LANGUAGES:  # one language per query: the API refuses lists
        paths = []
        if q.video_hash and q.size:
            paths.append((f"moviebytesize-{q.size}/moviehash-{q.video_hash}/sublanguageid-{lang}", True))
        if q.series:
            paths.append((f"episode-{q.episode}/imdbid-{imdb}/season-{q.season}/sublanguageid-{lang}", False))
        else:
            paths.append((f"imdbid-{imdb}/sublanguageid-{lang}", False))
        for path, by_hash in paths:
            response = http.get(f"{OS_API}/search/{path}", headers=headers, timeout=TIMEOUT)
            response.raise_for_status()
            add(response.json(), by_hash)
    return list(found.values())


# ---------------------------------------------------------------------------
# SubDL (site pages)

SUBDL = "https://subdl.com"
SUBDL_LANGUAGES = {"english": "eng", "brazillian-portuguese": "pob", "portuguese": "por"}
ORDINALS = ["specials", "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
            "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth",
            "nineteenth", "twentieth"]


def subdl_rows(page: str) -> list[tuple[str, int | None, str]]:
    """(release, episode badge, zip URL) for each row of a language page."""
    rows = []
    parts = re.split(r'<a data-subtitle-download href="([^"]+)"', page)
    # parts: [before0, url0, before1, url1, ...]; each row's text sits before its link.
    for index in range(1, len(parts), 2):
        before = parts[index - 1]
        titles = re.findall(r"<h4[^>]*>(.*?)</h4>", before, re.S)
        if not titles:
            continue
        badge = re.findall(r">\s*E(\d{1,3})\s*<", before[before.rfind("<h4"):])
        rows.append((unescape(strip_tags(titles[-1])), int(badge[-1]) if badge else None, unescape(parts[index])))
    return rows


def subdl(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.title:
        return []
    page = http.get(f"{SUBDL}/search/{quote(search_text(q.title))}", headers={"User-Agent": BROWSER}, timeout=TIMEOUT).text
    link = None
    for m in re.finditer(r'<a href="(/subtitle/sd\d+/[a-z0-9-]+)">.{0,1200}?<h3[^>]*>([^<]*)</h3>', page, re.S):
        name = unescape(m.group(2)).strip()
        year_match = re.search(r"\((\d{4})\)\s*$", name)
        year = int(year_match.group(1)) if year_match else None
        if title_matches(q.title, re.sub(r"\s*\(\d{4}\)\s*$", "", name), q.year, year):
            link = m.group(1)
            break
    if link is None:
        return []
    if q.series:
        if q.season is None or q.season >= len(ORDINALS):
            return []
        link = f"{link}/{ORDINALS[q.season]}-season"
    result = []
    for slug, lang in SUBDL_LANGUAGES.items():
        response = http.get(f"{SUBDL}{link}/{slug}", headers={"User-Agent": BROWSER}, timeout=TIMEOUT)
        if response.status_code != 200:
            continue
        for release, badge, url in subdl_rows(response.text):
            if q.series and badge is not None and badge != q.episode:
                continue
            if not episode_fits(release, q.season, q.episode):
                continue
            ident = re.search(r"/subtitle/([0-9-]+)\.zip", url)
            result.append(Candidate("SubDL", f"subdl-{ident.group(1) if ident else abs(hash(url))}", lang, release, url=url,
                                    headers={"User-Agent": BROWSER, "Referer": f"{SUBDL}/"}))
    return result


# ---------------------------------------------------------------------------
# SubSource (the site's API)

SUBSOURCE = "https://api.subsource.net"
SUBSOURCE_LANGUAGES = {"english": "eng", "brazilian_portuguese": "pob", "portuguese": "por"}
SUBSOURCE_HEADERS = {"User-Agent": BROWSER, "Origin": "https://subsource.net", "Referer": "https://subsource.net/"}


def subsource(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.title:
        return []
    response = http.post(f"{SUBSOURCE}/v1/movie/search", json={"query": search_text(q.title), "includeSeasons": q.series, "limit": 15},
                         headers=SUBSOURCE_HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    item_id = None
    for item in response.json().get("results", []):
        if not title_matches(q.title, item.get("title", ""), q.year if not q.series else None, item.get("releaseYear")):
            continue
        if q.series != (item.get("type") == "tvseries"):
            continue
        if q.series:
            season = next((s for s in item.get("seasons", []) if s.get("season") == q.season), None)
            item_id = season.get("id") if season else None
        else:
            item_id = item.get("id")
        if item_id:
            break
    if not item_id:
        return []
    detail = http.get(f"{SUBSOURCE}/v1/movie/{item_id}", headers=SUBSOURCE_HEADERS, timeout=TIMEOUT).json()
    path = str(detail.get("link", "")).removeprefix("/subtitles/")
    if not path:
        return []
    listing = http.get(f"{SUBSOURCE}/v1/subtitles/{path}", params={"language": ",".join(SUBSOURCE_LANGUAGES)},
                       headers=SUBSOURCE_HEADERS, timeout=TIMEOUT).json()
    result = []
    for sub in listing.get("subtitles", []):
        lang = SUBSOURCE_LANGUAGES.get(sub.get("language"))
        release = sub.get("release_info") or ""
        if lang is None or not sub.get("link") or not episode_fits(release, q.season, q.episode):
            continue

        def resolve(link=sub["link"]) -> str:
            token = http.get(f"{SUBSOURCE}/v1/subtitle/{link}", headers=SUBSOURCE_HEADERS, timeout=TIMEOUT).json()["subtitle"]["download_token"]
            return f"{SUBSOURCE}/v1/subtitle/download/{token}"

        result.append(Candidate("SubSource", f"subsource-{sub['id']}", lang, release, resolve=resolve, headers=SUBSOURCE_HEADERS))
    return result


# ---------------------------------------------------------------------------
# Gestdown (Addic7ed), series

GESTDOWN = "https://api.gestdown.info"


def gestdown(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.series or not q.title:
        return []
    response = http.get(f"{GESTDOWN}/shows/search/{quote(search_text(q.title))}", timeout=TIMEOUT)
    data = response.json() if response.status_code == 200 else {}
    shows = data.get("shows", []) if isinstance(data, dict) else []
    show = next((s for s in shows if norm(s.get("name", "")) == norm(q.title)), None)
    if show is None:
        return []
    result = []
    for code, lang in (("en", "eng"), ("pt-BR", "pob")):
        response = http.get(f"{GESTDOWN}/subtitles/get/{show['id']}/{q.season}/{q.episode}/{code}", timeout=TIMEOUT)
        if response.status_code != 200:
            continue
        for sub in response.json().get("matchingSubtitles", []):
            if sub.get("completed") is False or not sub.get("downloadUri"):
                continue
            release = f"{show['name']} S{q.season:02}E{q.episode:02} {sub.get('version') or ''}".strip()
            result.append(Candidate("Addic7ed", f"gestdown-{sub['subtitleId']}", lang, release,
                                    downloads=int(sub.get("downloadCount") or 0), url=f"{GESTDOWN}{sub['downloadUri']}"))
    return result


# ---------------------------------------------------------------------------
# YIFY Subtitles, movies

YIFY = "https://yifysubtitles.ch"
YIFY_LANGUAGES = {"english": "eng", "brazilian portuguese": "pob", "portuguese": "por"}


def yify(http: requests.Session, q: Query) -> list[Candidate]:
    if q.series:
        return []
    response = http.get(f"{YIFY}/movie-imdb/{q.imdb}", headers={"User-Agent": BROWSER}, timeout=TIMEOUT)
    if response.status_code != 200:
        return []
    result = []
    for row in re.findall(r'<tr data-id="\d+">(.*?)</tr>', response.text, re.S):
        language = re.search(r'class="sub-lang">([^<]+)<', row)
        link = re.search(r'href="/subtitles/([^"]+)"[^>]*>(.*?)</a>', row, re.S)
        if not language or not link:
            continue
        lang = YIFY_LANGUAGES.get(language.group(1).strip().lower())
        if lang is None:
            continue
        release = unescape(strip_tags(link.group(2)).removeprefix("subtitle").strip())
        rating = re.search(r'class="label[^"]*">(-?\d+)<', row)
        result.append(Candidate("YIFY", f"yify-{link.group(1)}", lang, release,
                                downloads=max(0, int(rating.group(1))) if rating else 0,
                                url=f"{YIFY}/subtitle/{link.group(1)}.zip",
                                headers={"User-Agent": BROWSER, "Referer": f"{YIFY}/subtitles/{link.group(1)}"}))
    return result


# ---------------------------------------------------------------------------
# TVsubtitles, series

TVSUBTITLES = "https://www.tvsubtitles.net"
TVSUBTITLES_LANGUAGES = {"english": "eng", "brazilian": "pob", "portuguese": "por", "brazilian portuguese": "pob"}


def tvsubtitles_download(http: requests.Session, sub_id: str) -> str:
    page = http.get(f"{TVSUBTITLES}/download-{sub_id}.html", headers={"User-Agent": BROWSER}, timeout=TIMEOUT).text
    pieces = dict(re.findall(r"var (s\d+)\s*=\s*'([^']*)'", page))
    path = "".join(pieces[name] for name in sorted(pieces, key=lambda n: int(n[1:])))
    if not path:
        raise RuntimeError("TVsubtitles: no file")
    return f"{TVSUBTITLES}/{quote(path)}"


def tvsubtitles(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.series or not q.title:
        return []
    headers = {"User-Agent": BROWSER}
    page = http.post(f"{TVSUBTITLES}/search2.php", data={"qs": search_text(q.title)}, headers=headers, timeout=TIMEOUT).text
    show_id = None
    for sid, name in re.findall(r'href="/tvshow-(\d+)\.html">([^<]+)<', page):
        years = re.search(r"\((\d{4})", name)
        if title_matches(q.title, re.sub(r"\s*\([^)]*\)\s*$", "", name), q.year, int(years.group(1)) if years else None):
            show_id = sid
            break
    if show_id is None:
        return []
    season_page = http.get(f"{TVSUBTITLES}/tvshow-{show_id}-{q.season}.html", headers=headers, timeout=TIMEOUT).text
    episode_id = re.search(rf"<td>{q.season}x{q.episode:02}</td>\s*<td[^>]*><a href=\"episode-(\d+)\.html\"", season_page)
    if episode_id is None:
        return []
    page = http.get(f"{TVSUBTITLES}/episode-{episode_id.group(1)}.html", headers=headers, timeout=TIMEOUT).content.decode("latin-1")
    result = []
    sections = re.split(r"<b>([A-Za-z ]+) subtitles</b>", page)
    for index in range(1, len(sections), 2):
        lang = TVSUBTITLES_LANGUAGES.get(sections[index].strip().lower())
        if lang is None:
            continue
        for sub_id, body in re.findall(r'<a href="/subtitle-(\d+)\.html">(.*?)</a>', sections[index + 1], re.S):
            text = strip_tags(body)
            release = re.search(r"\(([^)]+)\)", text)
            downloads = re.findall(r"(\d+)\s*$", text)
            result.append(Candidate("TVsubtitles", f"tvsubtitles-{sub_id}", lang,
                                    f"{q.title} {q.season}x{q.episode:02} {release.group(1) if release else ''}".strip(),
                                    downloads=int(downloads[-1]) if downloads else 0,
                                    resolve=lambda sub_id=sub_id: tvsubtitles_download(http, sub_id), headers=headers))
    return result


# ---------------------------------------------------------------------------
# Subtitulamos, series (English; the rest is Spanish, French, Catalan, Galician)

SUBTITULAMOS = "https://www.subtitulamos.tv"


def _choice(page: str, block: str, number: int) -> str | None:
    area = re.search(rf'id="{block}"[^>]*>(.*?)</div>', page, re.S)
    if area is None:
        return None
    for href, label in re.findall(r'<a href="([^"]+)"[^>]*>\s*(\d+)\s*</a>', area.group(1)):
        if int(label) == number:
            return href
    return None


def subtitulamos(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.series or not q.title:
        return []
    headers = {"User-Agent": BROWSER}
    shows = http.get(f"{SUBTITULAMOS}/search/query", params={"q": search_text(q.title)}, headers=headers, timeout=TIMEOUT).json()
    show = next((s for s in shows if norm(s.get("show_name", "")) == norm(q.title)), None)
    if show is None:
        return []
    page = http.get(f"{SUBTITULAMOS}/shows/{show['show_id']}", headers=headers, timeout=TIMEOUT).text
    season = _choice(page, "season-choices", q.season)
    if season is None:
        return []
    page = http.get(f"{SUBTITULAMOS}{season}", headers=headers, timeout=TIMEOUT).text
    episode = _choice(page, "episode-choices", q.episode)
    if episode is None:
        return []
    page = http.get(f"{SUBTITULAMOS}{episode}", headers=headers, timeout=TIMEOUT).text
    result = []
    for block in page.split('class="language-container')[1:]:
        name = re.search(r'class="[^"]*language-name"[^>]*>([^<]+)<', block)
        if name is None or name.group(1).strip().lower() != "english":
            continue
        versions = re.findall(r'<p class="text tiny spaced bold">([^<]*)</p>', block)
        downloads = re.findall(r'href="/?subtitles/(\d+)/download"', block)
        for index, sub_id in enumerate(downloads):
            version = versions[index] if index < len(versions) else ""
            result.append(Candidate("Subtitulamos", f"subtitulamos-{sub_id}", "eng",
                                    f"{q.title} {q.season}x{q.episode:02} {unescape(version)}".strip(),
                                    url=f"{SUBTITULAMOS}/subtitles/{sub_id}/download", headers=headers))
    return result


# ---------------------------------------------------------------------------
# BSPlayer, by the file's hash (a SOAP API without account)

BSPLAYER_NS = "http://api.bsplayer-subtitles.com/v1.php"
BSPLAYER_HOSTS = ("s1", "s2", "s3", "s4", "s5", "s101", "s102", "s103")
BSPLAYER_HEADERS = {"User-Agent": "BSPlayer/2.x (1022.12360)", "Content-Type": "text/xml; charset=utf-8"}
BSPLAYER_LANGUAGES = {"eng": "eng", "pob": "pob", "por": "por"}


def _bsplayer_call(http: requests.Session, url: str, name: str, params: str) -> str:
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:SOAP-ENC="http://schemas.xmlsoap.org/soap/encoding/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        f'xmlns:ns1="{BSPLAYER_NS}">'
        '<SOAP-ENV:Body SOAP-ENV:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<ns1:{name}>{params}</ns1:{name}></SOAP-ENV:Body></SOAP-ENV:Envelope>"
    )
    response = http.post(url, data=body.encode(), headers={**BSPLAYER_HEADERS, "SOAPAction": f'"{BSPLAYER_NS}#{name}"'}, timeout=TIMEOUT)
    response.raise_for_status()
    return response.text


def _xml_value(block: str, tag: str) -> str:
    found = re.search(rf"<{tag}[^>]*>([^<]*)</{tag}>", block)
    return unescape(found.group(1)).strip() if found else ""


def bsplayer(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.video_hash or not q.size:
        return []
    url = token = None
    for host in BSPLAYER_HOSTS:
        candidate = f"http://{host}.api.bsplayer-subtitles.com/v1.php"
        try:
            answer = _bsplayer_call(http, candidate, "logIn", "<username></username><password></password><AppID>BSPlayer v2.67</AppID>")
        except requests.RequestException:
            continue
        if _xml_value(answer, "status").upper() == "OK" and _xml_value(answer, "data"):
            url, token = candidate, _xml_value(answer, "data")
            break
    if token is None:
        return []
    try:
        params = (f"<handle>{token}</handle><movieHash>{q.video_hash}</movieHash><movieSize>{q.size}</movieSize>"
                  f"<languageId>eng,pob,por</languageId><imdbId>{q.imdb.removeprefix('tt')}</imdbId>")
        answer = _bsplayer_call(http, url, "searchSubtitles", params)
    finally:
        try:
            _bsplayer_call(http, url, "logOut", f"<handle>{token}</handle>")
        except requests.RequestException:
            pass
    result = []
    for item in re.findall(r"<item[^>]*>(.*?)</item>", answer, re.S):
        sub_id, link = _xml_value(item, "subID"), _xml_value(item, "subDownloadLink")
        lang = BSPLAYER_LANGUAGES.get(_xml_value(item, "subLang").lower())
        if not sub_id or sub_id == "0" or not link or lang is None:
            continue
        release = _xml_value(item, "subName") or f"BSPlayer {sub_id}"
        result.append(Candidate("BSPlayer", f"bsp-{sub_id}", lang, re.sub(r"\.(srt|sub|ssa|ass)$", "", release, flags=re.I),
                                hash_match=True, url=link, headers={"User-Agent": "Mozilla/4.0 (compatible; Synapse)"}))
    return result


# ---------------------------------------------------------------------------
# Legendei, Brazilian Portuguese (WordPress: posts named after the release)

LEGENDEI = "https://legendei.net"
_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")


def legendei_fits(post_title: str, q: Query) -> bool:
    """The post is for this title (and episode, or year for a movie)."""
    if not q.title:
        return False
    name, wanted = norm(post_title), norm(q.title)
    if not name.startswith(wanted + " "):
        return False
    rest = name[len(wanted):]
    if q.series:
        return bool(episodes_in(rest)) and episode_fits(rest, q.season, q.episode)
    if episodes_in(rest):
        return False
    years = [int(year) for year in _YEAR.findall(rest[:12])]
    return q.year is None or not years or abs(years[0] - q.year) <= 1


def _legendei_download(http: requests.Session, page: str) -> str:
    response = http.get(page, headers={"User-Agent": BROWSER}, timeout=TIMEOUT)
    found = re.search(r'href="([^"]*\?download=\d+)"', response.text)
    if not found:
        raise RuntimeError("no download link")
    return unescape(found.group(1))


def legendei(http: requests.Session, q: Query) -> list[Candidate]:
    if not q.title:
        return []
    text = search_text(q.title) + (f" S{q.season:02}E{q.episode:02}" if q.series else "")
    response = http.get(f"{LEGENDEI}/wp-json/wp/v2/posts", params={"search": text, "per_page": 30, "_fields": "id,link,title"},
                        headers={"User-Agent": BROWSER}, timeout=TIMEOUT)
    posts = response.json() if response.status_code == 200 else []
    result = []
    for post in posts if isinstance(posts, list) else []:
        title = unescape(strip_tags((post.get("title") or {}).get("rendered") or ""))
        link = post.get("link")
        if not link or not legendei_fits(title, q):
            continue
        result.append(Candidate("Legendei", f"legendei-{post['id']}", "pob", title,
                                resolve=lambda page=link: _legendei_download(http, page),
                                headers={"User-Agent": BROWSER, "Referer": link}))
    return result


SOURCES: dict[str, Callable[[requests.Session, Query], list[Candidate]]] = {
    "OpenSubtitles": opensubtitles,
    "SubDL": subdl,
    "SubSource": subsource,
    "Addic7ed": gestdown,
    "YIFY": yify,
    "TVsubtitles": tvsubtitles,
    "Subtitulamos": subtitulamos,
    "BSPlayer": bsplayer,
    "Legendei": legendei,
}

"""HTTP API (for the Stremio fork) and Stremio subtitles add-on (for any Stremio app)."""

from __future__ import annotations

import os
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, pipeline, probe as media_probe
from . import network
from .party import PartyHub
from .thumbs import ThumbCache, nearest_width, valid_source
from .sprites import SpriteStore
from .skip import DetectRequest, SkipStore, parse_episode
from .config import Config
from .jobs import JobManager, job_id_for
from .human import HumanSubtitles, fits_duration
from .sync import SyncStore
from .speech import SpeechCache
from . import xray as face_xray, cast as cast_lookup

# Stremio uses ISO 639-2 codes for subtitles.
STREMIO_LANG = {"en": "eng", "pt-BR": "por", "pt": "por", "es": "spa", "fr": "fre", "de": "ger", "it": "ita", "ja": "jpn"}
LABEL = {"en": "English", "pt-BR": "Português (Brasil)", "pt": "Português", "es": "Español"}


class JobRequest(BaseModel):
    mediaUrl: str
    key: str | None = None
    targets: list[str] = ["pt-BR"]
    sourceLanguage: str | None = None
    stremioId: str | None = None
    filename: str | None = None
    videoHash: str | None = None


class DetectBody(BaseModel):
    url: str
    duration: int | None = None  # ms


class CastBody(BaseModel):
    imdbId: str
    billing: list[str]
    dubbed: bool = False


class XrayBody(BaseModel):
    url: str
    time: int  # ms
    cast: list[dict]  # [{"actor": "...", "photo": "https://..."}]


class SpriteBody(BaseModel):
    mediaUrl: str
    key: str
    duration: float


class MarkBody(BaseModel):
    type: str
    start: int | None = None  # ms; null clears
    end: int | None = None


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config()
    jobs = JobManager(config)
    skips = SkipStore(config)
    party = PartyHub()
    thumbs = ThumbCache(config)
    sprites = SpriteStore(config)
    speech = SpeechCache(config)
    faces = face_xray.FaceXray(config)
    human = HumanSubtitles(config)
    sync = SyncStore(os.path.join(config.cache_dir, "sync"))
    app = FastAPI(title="stremio-subgen", version=__version__)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    def job_payload(request: Request, job) -> dict:
        base = str(request.base_url).rstrip("/")
        data = job.public()
        data["subtitles"] = [
            {"lang": lang, "label": LABEL.get(lang, lang), "url": f"{base}/subs/{job.id}/{lang}.vtt", "srt": f"{base}/subs/{job.id}/{lang}.srt"}
            for lang in job.outputs
        ]
        return data

    @app.get("/health")
    def health():
        return {
            "version": __version__,
            "model": config.model,
            "device": config.device,
            "translation": {"model": pipeline.translation_model(config)},
        }

    @app.get("/probe")
    def probe(url: str):
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "url must be http(s)")
        try:
            return media_probe.probe(config, url)
        except Exception as error:  # noqa: BLE001 - reported to the client
            raise HTTPException(502, str(error)) from error

    def episode_or_400(episode_id: str):
        parsed = parse_episode(episode_id)
        if parsed is None:
            raise HTTPException(400, "id must be tt<imdb>:<season>:<episode>")
        return parsed

    @app.get("/segments/{episode_id}")
    def segments(episode_id: str, duration: int | None = None):
        imdb, season, episode = episode_or_400(episode_id)
        return skips.segments(imdb, season, episode, duration)

    @app.post("/segments/{episode_id}/detect")
    def detect_segments(episode_id: str, body: DetectBody):
        imdb, season, episode = episode_or_400(episode_id)
        if not body.url.startswith(("http://", "https://")):
            raise HTTPException(400, "url must be http(s)")
        return {"detection": skips.detect(DetectRequest(imdb, season, episode, body.url, body.duration / 1000 if body.duration else 0))}

    @app.post("/segments/{episode_id}/mark")
    def mark_segment(episode_id: str, body: MarkBody):
        imdb, season, episode = episode_or_400(episode_id)
        if body.type not in ("intro", "recap", "outro"):
            raise HTTPException(400, "type must be intro, recap or outro")
        skips.mark(imdb, season, episode, body.type, body.start, body.end)
        return skips.segments(imdb, season, episode, None)

    @app.get("/xray/info")
    def xray_info():
        return {"faces": face_xray.available()}

    @app.post("/xray/cast")
    def xray_cast(body: CastBody):
        cast = cast_lookup.resolve(body.imdbId, body.billing[:12], body.dubbed)
        faces.warm(cast)
        return cast

    @app.post("/xray/faces")
    def xray_faces(body: XrayBody):
        """Who is on screen at `time` in the media: X-Ray for TVs."""
        if not face_xray.available():
            raise HTTPException(503, "face models not installed")
        if not body.url.startswith(("http://", "https://")) or body.time < 0:
            raise HTTPException(400, "url must be http(s) and time in ms")
        try:
            return faces.who(body.url, body.time / 1000, body.cast)
        except Exception as error:  # noqa: BLE001 - reported to the client
            raise HTTPException(502, str(error)) from error

    @app.get("/thumb")
    def thumb(src: str, w: int | None = None):
        if not valid_source(src):
            raise HTTPException(400, "src must be a streaming server thumb.jpg URL")
        try:
            data = thumbs.get(src, nearest_width(w))
        except Exception as error:  # noqa: BLE001 - reported to the client
            raise HTTPException(502, str(error)) from error
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    # Speech in windows of the video (Silero VAD), for automatic subtitle timing.
    @app.get("/speech")
    def speech_windows(media: str, duration_ms: int, position_ms: int = 0):
        if not media.startswith(("http://", "https://")) or not (90_000 <= duration_ms <= 24 * 3600 * 1000):
            raise HTTPException(400, "media must be an http(s) URL and duration_ms 90 s to 24 h")
        result = speech.get(media, duration_ms, position_ms=position_ms)
        if not result["windows"]:
            raise HTTPException(502, "no audio could be read")
        return result

    @app.post("/sprites")
    def sprites_start(body: SpriteBody):
        if not body.mediaUrl.startswith(("http://", "https://")) or not (0 < body.duration < 24 * 3600):
            raise HTTPException(400, "mediaUrl must be http(s) and duration in seconds")
        return sprites.start(body.mediaUrl, body.key, body.duration)

    @app.get("/sprites/{key_id}/{name}")
    def sprites_file(key_id: str, name: str):
        if not key_id.isalnum() or not (name == "sprites.vtt" or (name.endswith(".jpg") and name[:-4].isdigit())):
            raise HTTPException(404)
        path = os.path.join(sprites.folder(key_id), name)
        if not os.path.isfile(path):
            raise HTTPException(404)
        kind = "text/vtt" if name.endswith(".vtt") else "image/jpeg"
        return FileResponse(path, media_type=kind, headers={"Cache-Control": "no-cache"})

    @app.get("/sprites/{key_id}")
    def sprites_status(key_id: str):
        status = sprites.status(key_id) if key_id.isalnum() else None
        if status is None:
            raise HTTPException(404)
        return status

    @app.get("/sync/{account}")
    def sync_get(account: str):
        try:
            return {"entries": sync.get(account)}
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/sync/{account}")
    async def sync_post(account: str, request: Request):
        try:
            body = await request.json()
            return {"entries": sync.merge(account, body.get("changes", {}) if isinstance(body, dict) else None)}
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.get("/party/info")
    def party_info(request: Request):
        """Addresses other devices can use to reach this service, and whether it serves the app."""
        port = request.url.port or config.port
        return {"urls": [f"http://{address}:{port}" for address in network.lan_addresses()], "app": bool(config.web_dir)}

    @app.websocket("/party/{room_name}")
    async def party_room(websocket: WebSocket, room_name: str):
        if not party.valid_room(room_name):
            await websocket.close(code=4400)
            return
        await websocket.accept()
        try:
            hello = await websocket.receive_json()
        except Exception:  # noqa: BLE001
            await websocket.close()
            return
        if not isinstance(hello, dict) or hello.get("type") != "join":
            await websocket.close(code=4400)
            return
        try:
            room, member = await party.join(room_name, str(hello.get("name") or ""), hello.get("media"), websocket.send_json, hello.get("avatar"))
        except ValueError as error:
            await websocket.send_json({"type": "error", "message": str(error)})
            await websocket.close()
            return
        try:
            while True:
                message = await websocket.receive_json()
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "state":
                    await party.update(room, member, message)
                elif message.get("type") == "emote":
                    await party.emote(room, member, message)
                elif message.get("type") == "avatar":
                    await party.set_avatar(room, member, message)
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            await party.leave(room, member)

    @app.post("/jobs")
    def create_job(body: JobRequest, request: Request):
        if not body.mediaUrl.startswith(("http://", "https://")):
            raise HTTPException(400, "mediaUrl must be http(s)")
        job = jobs.submit(body.mediaUrl, body.key, body.targets, body.sourceLanguage, body.stremioId, body.filename, body.videoHash)
        return job_payload(request, job)

    @app.get("/jobs")
    def lookup_job(key: str, request: Request):
        job = jobs.get(job_id_for(key))
        if job is None:
            raise HTTPException(404, "unknown job")
        return job_payload(request, job)

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str, request: Request):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "unknown job")
        return job_payload(request, job)

    @app.get("/subs/{job_id}/{name}")
    def get_subtitle(job_id: str, name: str):
        language, _, extension = name.rpartition(".")
        if extension not in ("vtt", "srt") or not jobs.get(job_id):
            raise HTTPException(404)
        path = jobs.output_path(job_id, language, extension)
        if not os.path.isfile(path):
            raise HTTPException(404)
        return FileResponse(path, media_type="text/vtt; charset=utf-8" if extension == "vtt" else "application/x-subrip; charset=utf-8")

    # -- Stremio add-on -----------------------------------------------------

    @app.get("/manifest.json")
    def manifest():
        return {
            "id": "org.stremio.subgen.local",
            "version": __version__,
            "name": "Legendas IA (local)",
            "description": "Subtitles transcribed from the audio of the file with Whisper and translated by a local model. Generated from the Stremio fork; listed here for any Stremio app.",
            "resources": ["subtitles"],
            "types": ["movie", "series"],
            "idPrefixes": ["tt"],
            "catalogs": [],
        }

    def addon_subtitles(request: Request, stremio_id: str, extra: str | None):
        params = _extra(extra)
        duration = _duration(request, params)
        found = jobs.find(stremio_id=stremio_id, filename=params.get("filename"), video_hash=params.get("videoHash"), duration_ms=duration)
        base = str(request.base_url).rstrip("/")
        subtitles = [
            {"id": f"subgen-{job.id}-{lang}", "url": f"{base}/subs/{job.id}/{lang}.srt", "lang": STREMIO_LANG.get(lang, lang)}
            for job in found for lang in job.outputs
            if not duration or _fits_job(job.id, lang, duration)
        ]
        return JSONResponse({"subtitles": subtitles, "cacheMaxAge": 60})

    @app.get("/subtitles/{kind}/{stremio_id}.json")
    def subtitles(kind: str, stremio_id: str, request: Request):
        return addon_subtitles(request, unquote(stremio_id), None)

    @app.get("/subtitles/{kind}/{stremio_id}/{extra}")
    def subtitles_extra(kind: str, stremio_id: str, extra: str, request: Request):
        return addon_subtitles(request, unquote(stremio_id), extra)

    # -- Subtitles made by people (OpenSubtitles), as a second add-on -----------

    def _duration(request: Request, params: dict[str, str]) -> int | None:
        raw = request.query_params.get("duration_ms") or params.get("duration_ms") or params.get("durationMs")
        return int(raw) if raw and raw.isascii() and raw.isdigit() and len(raw) <= 10 else None

    def _fits_job(job_id: str, lang: str, duration: int) -> bool:
        try:
            with open(jobs.output_path(job_id, lang, "srt"), encoding="utf-8") as handle:
                return fits_duration(handle.read(), duration)
        except (OSError, UnicodeError):
            return False

    def _extra(extra: str | None) -> dict[str, str]:
        params: dict[str, str] = {}
        if extra:
            for pair in unquote(extra).removesuffix(".json").split("&"):
                key, _, value = pair.partition("=")
                params[key] = value
        return params

    def _human_list(request: Request, stremio_id: str, video_hash: str | None, size: str | None, filename: str | None, duration_ms: int | None = None):
        base = str(request.base_url).rstrip("/")
        size_number = int(size) if size and size.isdigit() else None
        return human.listing(base, stremio_id, video_hash or None, size_number, filename or None, duration_ms)

    @app.get("/human/manifest.json")
    def human_manifest():
        return {
            "id": "org.stremio.subgen.human",
            "version": __version__,
            "name": "Legendas (feitas por pessoas)",
            "description": "English and Portuguese subtitles made by people, from OpenSubtitles, SubDL, SubSource, Addic7ed, YIFY, TVsubtitles, Subtitulamos, BSPlayer and Legendei. The ones made for the file being played come first, then the closest release.",
            "resources": ["subtitles"],
            "types": ["movie", "series"],
            "idPrefixes": ["tt"],
            "catalogs": [],
        }

    def human_addon(request: Request, stremio_id: str, extra: str | None):
        params = _extra(extra)
        found = _human_list(request, stremio_id, params.get("videoHash"), params.get("videoSize"), params.get("filename"), _duration(request, params))
        return JSONResponse({"subtitles": [{"id": item["id"], "url": item["url"], "lang": item["lang"]} for item in found], "cacheMaxAge": 3600})

    @app.get("/human/subtitles/{kind}/{stremio_id}.json")
    def human_subtitles(kind: str, stremio_id: str, request: Request):
        return human_addon(request, unquote(stremio_id), None)

    @app.get("/human/subtitles/{kind}/{stremio_id}/{extra}")
    def human_subtitles_extra(kind: str, stremio_id: str, extra: str, request: Request):
        return human_addon(request, unquote(stremio_id), extra)

    # For the fork's player: labels, release names and whether it fits the file.
    @app.get("/human/list")
    def human_listing(request: Request, id: str, hash: str | None = None, size: str | None = None, filename: str | None = None, duration_ms: int | None = None):
        return {"subtitles": _human_list(request, id, hash, size, filename, duration_ms)}

    @app.get("/human/sub/{key}.srt")
    def human_file(key: str):
        try:
            text = human.srt(key)
        except Exception as error:  # noqa: BLE001
            raise HTTPException(502, f"download failed: {error}") from error
        if text is None:
            raise HTTPException(404, "unknown subtitles")
        return Response(text, media_type="application/x-subrip; charset=utf-8")

    if config.web_dir and os.path.isdir(config.web_dir):
        @app.get("/app")
        def app_root():
            return RedirectResponse("/app/")

        app.mount("/app", StaticFiles(directory=config.web_dir, html=True), name="app")

    return app

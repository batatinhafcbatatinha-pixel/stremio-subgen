"""HTTP API (for the Stremio fork) and Stremio subtitles add-on (for any Stremio app)."""

from __future__ import annotations

import os
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import __version__, pipeline, probe as media_probe
from .config import Config
from .jobs import JobManager, job_id_for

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


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config()
    jobs = JobManager(config)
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
        params = {}
        if extra:
            for pair in unquote(extra).removesuffix(".json").split("&"):
                key, _, value = pair.partition("=")
                params[key] = value
        found = jobs.find(stremio_id=stremio_id, filename=params.get("filename"), video_hash=params.get("videoHash"))
        base = str(request.base_url).rstrip("/")
        subtitles = [
            {"id": f"subgen-{job.id}-{lang}", "url": f"{base}/subs/{job.id}/{lang}.srt", "lang": STREMIO_LANG.get(lang, lang)}
            for job in found for lang in job.outputs
        ]
        return JSONResponse({"subtitles": subtitles, "cacheMaxAge": 60})

    @app.get("/subtitles/{kind}/{stremio_id}.json")
    def subtitles(kind: str, stremio_id: str, request: Request):
        return addon_subtitles(request, unquote(stremio_id), None)

    @app.get("/subtitles/{kind}/{stremio_id}/{extra}")
    def subtitles_extra(kind: str, stremio_id: str, extra: str, request: Request):
        return addon_subtitles(request, unquote(stremio_id), extra)

    return app

"""Job queue: one worker (the GPU does one thing at a time), results cached on disk."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field

from . import pipeline
from .config import Config

STAGES = {"queued": (0.0, 0.0), "audio": (0.0, 0.15), "transcribe": (0.15, 0.75), "translate": (0.75, 1.0)}


@dataclass
class Job:
    id: str
    key: str
    targets: list[str]
    source_language: str | None = None
    stremio_id: str | None = None
    filename: str | None = None
    video_hash: str | None = None
    status: str = "queued"  # queued | running | done | failed
    stage: str = "queued"
    progress: float = 0.0
    error: str | None = None
    language: str | None = None
    outputs: list[str] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    finished: float | None = None
    duration_ms: int | None = None

    def public(self) -> dict:
        data = asdict(self)
        data.pop("key", None)
        return data


def job_id_for(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


class JobManager:
    def __init__(self, config: Config):
        self.config = config
        self.jobs: dict[str, Job] = {}
        self.media_urls: dict[str, str] = {}  # never written to disk: may carry tokens
        self.queue: "queue.Queue[str]" = queue.Queue()
        self.lock = threading.Lock()
        os.makedirs(config.cache_dir, exist_ok=True)
        self._load()
        threading.Thread(target=self._worker, name="subgen-worker", daemon=True).start()

    # -- persistence --------------------------------------------------------

    def _dir(self, job_id: str) -> str:
        return os.path.join(self.config.cache_dir, job_id)

    def _save(self, job: Job) -> None:
        os.makedirs(self._dir(job.id), exist_ok=True)
        with open(os.path.join(self._dir(job.id), "job.json"), "w", encoding="utf-8") as handle:
            json.dump(asdict(job), handle, ensure_ascii=False, indent=1)

    def _load(self) -> None:
        for name in os.listdir(self.config.cache_dir):
            path = os.path.join(self.config.cache_dir, name, "job.json")
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    job = Job(**json.load(handle))
            except (ValueError, TypeError):
                continue
            if job.status in ("queued", "running"):
                job.status, job.error = "failed", "interrupted (service restarted)"
            self.jobs[job.id] = job

    def output_path(self, job_id: str, language: str, extension: str) -> str:
        return os.path.join(self._dir(job_id), f"{language}.{extension}")

    # -- API ----------------------------------------------------------------

    def submit(self, media_url: str, key: str | None, targets: list[str], source_language: str | None,
               stremio_id: str | None, filename: str | None, video_hash: str | None) -> Job:
        key = key or media_url
        job_id = job_id_for(key)
        with self.lock:
            existing = self.jobs.get(job_id)
            missing = [t for t in targets if existing is None or t not in existing.outputs]
            if existing is not None and (existing.status in ("queued", "running") or (existing.status == "done" and not missing)):
                return existing
            job = Job(id=job_id, key=key, targets=sorted(set(targets) | set(existing.outputs if existing else [])),
                      source_language=source_language, stremio_id=stremio_id or (existing.stremio_id if existing else None),
                      filename=filename or (existing.filename if existing else None),
                      video_hash=video_hash or (existing.video_hash if existing else None),
                      duration_ms=existing.duration_ms if existing else None,
                      language=existing.language if existing else None,
                      outputs=list(existing.outputs) if existing else [])
            self.jobs[job_id] = job
            self.media_urls[job_id] = media_url
            self._save(job)
        self.queue.put(job_id)
        return job

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def find(self, stremio_id: str | None = None, filename: str | None = None, video_hash: str | None = None, duration_ms: int | None = None) -> list[Job]:
        result = []
        for job in self.jobs.values():
            if job.status != "done":
                continue
            if video_hash and job.video_hash and video_hash.lower() != job.video_hash.lower():
                continue
            if duration_ms and job.duration_ms and abs(duration_ms - job.duration_ms) > 30000:
                continue
            if (video_hash and job.video_hash and job.video_hash.lower() == video_hash.lower()) or (filename and job.filename == filename) or (stremio_id and job.stremio_id == stremio_id):
                result.append(job)
        return result

    # -- worker -------------------------------------------------------------

    def _progress(self, job: Job):
        def report(stage: str, value: float) -> None:
            start, end = STAGES[stage]
            job.stage = stage
            job.progress = round(start + (end - start) * value, 4)
        return report

    def _worker(self) -> None:
        while True:
            job_id = self.queue.get()
            job = self.jobs.get(job_id)
            media_url = self.media_urls.pop(job_id, None)
            if job is None or media_url is None:
                continue
            job.status = "running"
            self._save(job)
            wav = None
            try:
                report = self._progress(job)
                cached = self._read_source(job)
                if cached is not None:
                    language, cues = cached
                    if language not in job.outputs and os.path.isfile(self.output_path(job.id, language, "srt")):
                        job.outputs.append(language)
                else:
                    wav, duration = pipeline.extract_audio(self.config, media_url, report)
                    job.duration_ms = round(duration * 1000) if duration > 0 else None
                    words, language = pipeline.transcribe(self.config, wav, duration, job.source_language, report)
                    cues = pipeline.words_to_cues(words)
                    if not cues:
                        raise RuntimeError("no speech found")
                    self._write_source(job, language, cues)
                    self._write(job, language, cues)
                job.language = language
                if any(target.split("-")[0] != language and target not in job.outputs for target in job.targets):
                    pipeline.unload_model()
                for target in job.targets:
                    if target.split("-")[0] == language or target in job.outputs:
                        continue
                    if not pipeline.ollama_available(self.config):
                        raise RuntimeError("no translation model available in Ollama")
                    self._write(job, target, pipeline.translate_cues(self.config, cues, target, report))
                job.status, job.stage, job.progress = "done", "done", 1.0
            except Exception as error:  # report any failure to the client
                traceback.print_exc()
                job.status, job.error = "failed", str(error)[:500]
            finally:
                job.finished = time.time()
                if wav:
                    try:
                        os.unlink(wav)
                    except OSError:
                        pass  # a leftover temp file must not stop the queue
                try:
                    self._save(job)
                except OSError:
                    traceback.print_exc()

    def _source_path(self, job: Job) -> str:
        return os.path.join(self._dir(job.id), "source.json")

    def _write_source(self, job: Job, language: str, cues: list) -> None:
        os.makedirs(self._dir(job.id), exist_ok=True)
        with open(self._source_path(job), "w", encoding="utf-8") as handle:
            json.dump({"language": language, "cues": [[c.start, c.end, c.text] for c in cues]}, handle, ensure_ascii=False)

    def _read_source(self, job: Job):
        """The transcription of an earlier run, so adding a language does not transcribe again."""
        try:
            with open(self._source_path(job), encoding="utf-8") as handle:
                data = json.load(handle)
            return data["language"], [pipeline.Cue(*cue) for cue in data["cues"]]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _write(self, job: Job, language: str, cues: list) -> None:
        os.makedirs(self._dir(job.id), exist_ok=True)
        for extension, render in (("vtt", pipeline.to_vtt), ("srt", pipeline.to_srt)):
            with open(self.output_path(job.id, language, extension), "w", encoding="utf-8") as handle:
                handle.write(render(cues))
        if language not in job.outputs:
            job.outputs.append(language)
        self._save(job)

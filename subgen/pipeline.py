"""Subtitle generation pipeline: audio -> transcription -> cues -> translation."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Callable, Iterable

import requests

from .config import Config

ProgressFn = Callable[[str, float], None]


@dataclass
class Cue:
    start: float
    end: float
    text: str


@dataclass
class Word:
    start: float
    end: float
    text: str


# ---------------------------------------------------------------------------
# Audio


def find_ffmpeg(config: Config) -> str:
    candidates = [
        config.ffmpeg,
        shutil.which("ffmpeg"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Stremio\ffmpeg.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Stremio Fork\ffmpeg.exe"),
        # The one that comes with the streaming server, in a folder next to this repo.
        str(Path(__file__).resolve().parents[2] / "stremio-streaming-server" / "ffmpeg.exe"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise RuntimeError("ffmpeg not found: set SUBGEN_FFMPEG")


_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_DURATION_RE = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")


def _seconds(match: re.Match) -> float:
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def extract_audio(config: Config, media_url: str, progress: ProgressFn) -> tuple[str, float]:
    """Decode the media's audio to a 16 kHz mono WAV. Returns (path, duration)."""
    ffmpeg = find_ffmpeg(config)
    handle, path = tempfile.mkstemp(suffix=".wav", prefix="subgen-")
    os.close(handle)
    network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"] if media_url.startswith(("http://", "https://")) else []
    command = [
        ffmpeg, "-hide_banner", "-nostdin", "-y", *network,
        "-i", media_url,
        "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", path,
    ]
    process = subprocess.Popen(command, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, errors="replace")
    duration = 0.0
    tail: list[str] = []
    assert process.stderr is not None
    for line in iter(process.stderr.readline, ""):
        tail = (tail + [line])[-20:]
        if not duration:
            match = _DURATION_RE.search(line)
            if match:
                duration = _seconds(match)
        match = _TIME_RE.search(line)
        if match and duration:
            progress("audio", min(1.0, _seconds(match) / duration))
    if process.wait() != 0:
        os.unlink(path)
        raise RuntimeError("ffmpeg failed: " + "".join(tail[-5:]).strip())
    progress("audio", 1.0)
    return path, duration


# ---------------------------------------------------------------------------
# Transcription

_model = None
_model_key = None


def _register_cuda_dlls() -> None:
    """Windows: CTranslate2 loads cuBLAS/cuDNN from PATH; the pip wheels keep them in site-packages."""
    if os.name != "nt":
        return
    try:
        import nvidia  # namespace package from nvidia-*-cu12 wheels
    except ImportError:
        return
    for root in list(getattr(nvidia, "__path__", [])):
        for package in ("cublas", "cudnn", "cuda_nvrtc"):
            directory = os.path.join(root, package, "bin")
            if os.path.isdir(directory):
                os.add_dll_directory(directory)
                os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")


def _load_model(config: Config):
    global _model, _model_key
    key = (config.model, config.device, config.compute_type)
    if _model is None or _model_key != key:
        _register_cuda_dlls()
        from faster_whisper import WhisperModel  # heavy import, only when needed

        try:
            _model = WhisperModel(config.model, device=config.device, compute_type=config.compute_type)
        except Exception:
            if config.device == "cpu":
                raise
            # No usable GPU: fall back to CPU instead of failing.
            _model = WhisperModel(config.model, device="cpu", compute_type="int8")
        _model_key = key
    return _model


_WAV_CHUNK = 16000 * 60  # samples: one minute of audio


def _read_wav(path: str):
    """16 kHz mono PCM WAV (written by extract_audio) as float32 samples."""
    import wave

    import numpy as np

    with wave.open(path, "rb") as handle:
        if handle.getframerate() != 16000 or handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise RuntimeError("expected 16 kHz mono 16-bit WAV")
        # Converted in chunks into one float32 array: a whole film read at
        # once kept the raw bytes and two float32 copies alive together.
        audio = np.empty(handle.getnframes(), dtype=np.float32)
        filled = 0
        while filled < len(audio):
            chunk = np.frombuffer(handle.readframes(min(_WAV_CHUNK, len(audio) - filled)), dtype=np.int16)
            if not chunk.size:
                break
            audio[filled:filled + chunk.size] = chunk
            filled += chunk.size
    audio = audio[:filled]
    audio /= 32768.0
    return audio


def unload_model() -> None:
    """Free the GPU for the translation model."""
    global _model, _model_key
    _model = None
    _model_key = None
    import gc

    gc.collect()


def transcribe(config: Config, wav_path: str, duration: float, language: str | None, progress: ProgressFn) -> tuple[list[Word], str]:
    model = _load_model(config)
    segments, info = model.transcribe(
        _read_wav(wav_path),
        language=language,
        task="transcribe",
        beam_size=5,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=False,
    )
    words: list[Word] = []
    total = duration or info.duration or 1.0
    for segment in segments:
        for word in segment.words or []:
            text = word.word
            if text.strip():
                words.append(Word(word.start, word.end, text))
        progress("transcribe", min(1.0, segment.end / total))
    progress("transcribe", 1.0)
    return words, info.language


# ---------------------------------------------------------------------------
# Cues

MAX_LINE = 42
MAX_CHARS = 2 * MAX_LINE
MAX_DURATION = 6.0
MIN_DURATION = 1.0
MAX_GAP = 1.2
SENTENCE_END = re.compile(r"[.!?…]['\"”’)]*$")
CLAUSE_END = re.compile(r"[,;:]['\"”’)]*$")


def _wrap(text: str) -> str:
    """Break a cue in two balanced lines when it is too long for one."""
    text = " ".join(text.split())
    if len(text) <= MAX_LINE:
        return text
    words = text.split(" ")
    best = None
    for index in range(1, len(words)):
        first = " ".join(words[:index])
        second = " ".join(words[index:])
        score = abs(len(first) - len(second)) + (0 if CLAUSE_END.search(first) or SENTENCE_END.search(first) else 8)
        if best is None or score < best[0]:
            best = (score, first, second)
    return f"{best[1]}\n{best[2]}" if best else text


def words_to_cues(words: Iterable[Word]) -> list[Cue]:
    cues: list[Cue] = []
    current: list[Word] = []

    def flush():
        if current:
            text = "".join(word.text for word in current).strip()
            cues.append(Cue(current[0].start, current[-1].end, text))
            current.clear()

    for word in words:
        if current:
            text = "".join(w.text for w in current).strip()
            gap = word.start - current[-1].end
            too_long = len(text) + len(word.text) > MAX_CHARS or word.end - current[0].start > MAX_DURATION
            sentence_done = SENTENCE_END.search(text) and len(text) >= 18
            if gap > MAX_GAP or too_long or sentence_done or (CLAUSE_END.search(text) and len(text) > MAX_LINE):
                flush()
        current.append(word)
    flush()

    # Comfortable reading time, without overlapping the next cue.
    for index, cue in enumerate(cues):
        limit = cues[index + 1].start - 0.05 if index + 1 < len(cues) else cue.end + MIN_DURATION
        if cue.end - cue.start < MIN_DURATION:
            cue.end = max(cue.end, min(cue.start + MIN_DURATION, limit))
        cue.text = _wrap(cue.text)
    return cues


# ---------------------------------------------------------------------------
# Translation (local LLM through Ollama)

LANGUAGE_NAMES = {
    "pt-BR": "Brazilian Portuguese",
    "pt": "Brazilian Portuguese",
    "es": "Spanish",
    "en": "English",
}

SYSTEM_PROMPT = (
    "You are a professional subtitle translator for TV documentaries. "
    "Translate each subtitle line into natural, fluent {language}, as a native speaker would say it on TV. "
    "Keep the meaning, tone, humor and profanity; translate idioms by meaning, not word by word; "
    "keep names of people, places and dishes; keep it concise enough to read on screen. "
    "Never merge, split, drop or reorder lines. "
    "Answer only with JSON: {{\"lines\": [\"...\"]}} with exactly {count} strings, one per input line, in order."
)


# Installed models that translate well, best first (matched against `ollama list`).
# gemma4:e4b fits in 8 GB of VRAM: ~5x faster than a 12B split with the CPU, same quality.
PREFERRED_MODELS = [r"^gemma4:e4b", r"gemma-?4", r"gemma-?3", r"qwen3(?!.*[0-4]b)", r"mistral|nemo", r"llama-?3", r"qwen"]


def installed_models(config: Config) -> list[str]:
    try:
        response = requests.get(f"{config.ollama_url}/api/tags", timeout=3)
        return [
            model["name"] for model in response.json().get("models", [])
            if model.get("size", 0) > 0 and "embed" not in model["name"]
        ]
    except (requests.RequestException, ValueError, KeyError):
        return []


def translation_model(config: Config) -> str | None:
    names = installed_models(config)
    if config.ollama_model:
        wanted = config.ollama_model if ":" in config.ollama_model else f"{config.ollama_model}:latest"
        return config.ollama_model if wanted in names or config.ollama_model in names else None
    for pattern in PREFERRED_MODELS:
        for name in names:
            if re.search(pattern, name, re.IGNORECASE):
                return name
    return names[0] if names else None


def _chat(config: Config, model: str, system: str, user: str) -> str:
    response = requests.post(
        f"{config.ollama_url}/api/chat",
        json={
            "model": model,
            "stream": False,
            "think": False,
            "format": "json",
            "keep_alive": "5m",
            "options": {"temperature": 0.2},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        },
        timeout=600,
    )
    response.raise_for_status()
    return response.json()["message"]["content"]


def _translate_batch(config: Config, model: str, lines: list[str], context: list[str], language: str) -> list[str]:
    system = SYSTEM_PROMPT.format(language=language, count=len(lines))
    payload = {"previous_lines_for_context_only": context, "lines": [line.replace("\n", " ") for line in lines]}
    for _ in range(3):
        try:
            data = json.loads(_chat(config, model, system, json.dumps(payload, ensure_ascii=False)))
            result = data.get("lines") if isinstance(data, dict) else data
            if isinstance(result, list) and len(result) == len(lines) and all(isinstance(item, str) for item in result):
                return [item.strip() for item in result]
        except (ValueError, requests.RequestException):
            pass
    if len(lines) == 1:
        return lines  # give up on this line: keep the original
    middle = len(lines) // 2
    return _translate_batch(config, model, lines[:middle], context, language) + _translate_batch(config, model, lines[middle:], lines[:middle][-3:], language)


def translate_cues(config: Config, cues: list[Cue], target: str, progress: ProgressFn, batch_size: int = 30) -> list[Cue]:
    language = LANGUAGE_NAMES.get(target, target)
    model = translation_model(config)
    if model is None:
        raise RuntimeError("no translation model installed in Ollama")
    translated: list[Cue] = []
    for start in range(0, len(cues), batch_size):
        batch = cues[start:start + batch_size]
        context = [cue.text.replace("\n", " ") for cue in cues[max(0, start - 4):start]]
        texts = _translate_batch(config, model, [cue.text for cue in batch], context, language)
        translated.extend(Cue(cue.start, cue.end, _wrap(text)) for cue, text in zip(batch, texts))
        progress("translate", min(1.0, (start + len(batch)) / len(cues)))
    progress("translate", 1.0)
    return translated


def ollama_available(config: Config) -> bool:
    return translation_model(config) is not None


# ---------------------------------------------------------------------------
# Output


def _timestamp(seconds: float, separator: str) -> str:
    millis = max(0, int(round(seconds * 1000)))
    hours, millis = divmod(millis, 3600000)
    minutes, millis = divmod(millis, 60000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{separator}{millis:03d}"


def to_vtt(cues: list[Cue]) -> str:
    body = "\n\n".join(
        f"{index}\n{_timestamp(cue.start, '.')} --> {_timestamp(cue.end, '.')}\n{cue.text}"
        for index, cue in enumerate(cues, 1)
    )
    return f"WEBVTT\n\n{body}\n"


def to_srt(cues: list[Cue]) -> str:
    return "\n\n".join(
        f"{index}\n{_timestamp(cue.start, ',')} --> {_timestamp(cue.end, ',')}\n{cue.text}"
        for index, cue in enumerate(cues, 1)
    ) + "\n"

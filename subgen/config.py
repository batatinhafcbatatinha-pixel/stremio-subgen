"""Settings, from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


@dataclass
class Config:
    host: str = field(default_factory=lambda: _env("SUBGEN_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("SUBGEN_PORT", "7861")))
    cache_dir: str = field(default_factory=lambda: _env("SUBGEN_CACHE", os.path.join(os.path.expanduser("~"), ".stremio-subgen")))
    model: str = field(default_factory=lambda: _env("SUBGEN_MODEL", "large-v3-turbo"))
    device: str = field(default_factory=lambda: _env("SUBGEN_DEVICE", "cuda"))
    compute_type: str = field(default_factory=lambda: _env("SUBGEN_COMPUTE", "int8_float16"))
    ffmpeg: str = field(default_factory=lambda: _env("SUBGEN_FFMPEG", ""))
    ollama_url: str = field(default_factory=lambda: _env("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"))
    ollama_model: str = field(default_factory=lambda: _env("SUBGEN_TRANSLATION_MODEL", ""))  # empty: best installed
    # Built stremio-web (its `build` folder), served at /app/ so a watch party
    # invite opens on any phone, PC or TV of the network. Empty: not served.
    web_dir: str = field(default_factory=lambda: _env("SUBGEN_WEB_DIR", ""))

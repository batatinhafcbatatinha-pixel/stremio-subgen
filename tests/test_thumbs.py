import os
import subprocess

from fastapi.testclient import TestClient

from subgen.app import create_app
from subgen.config import Config
from subgen.pipeline import find_ffmpeg
from subgen.thumbs import nearest_width, valid_source


def test_rules():
    assert valid_source("http://127.0.0.1:11470/thumb.jpg?from=x&at=5")
    assert valid_source("http://192.168.0.2:11470/abc/0/thumb.jpg?at=5")
    assert not valid_source("http://example.com/secret")
    assert not valid_source("file:///etc/passwd")
    assert nearest_width(None) == 384
    assert nearest_width(300) == 320
    assert nearest_width(5000) == 480


def test_downscales(tmp_path):
    config = Config()
    config.cache_dir = str(tmp_path)
    big = tmp_path / "big.jpg"
    subprocess.run([find_ffmpeg(config), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=3840x2160", "-frames:v", "1", str(big)], check=True)
    client = TestClient(create_app(config))
    # A local file served through the thumb.jpg rule: use the cache directly.
    from subgen.thumbs import ThumbCache
    data = ThumbCache(config).render(str(big), 320)
    assert data[:2] == b"\xff\xd8" and len(data) < os.path.getsize(big) / 5
    assert client.get("/thumb", params={"src": "http://example.com/x"}).status_code == 400

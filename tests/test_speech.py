import threading
import subprocess
import time

import numpy as np

from subgen.config import Config
from subgen.speech import SAMPLE_RATE, WINDOW_MS, SpeechCache, pick_windows, speech_runs


def test_windows_are_spread_like_the_app_picks_them():
    assert pick_windows(5_975_011) == [round((5_975_011 - 30_000) * (i + 0.5) / 12) for i in range(12)]
    assert pick_windows(20_000) == [0]


def test_silence_and_noise_are_not_speech():
    assert speech_runs(np.zeros(SAMPLE_RATE * 5, dtype=np.float32)) == []
    hum = (0.3 * np.sin(2 * np.pi * 60 * np.arange(SAMPLE_RATE * 5) / SAMPLE_RATE)).astype(np.float32)
    assert speech_runs(hum) == []
    assert speech_runs(np.zeros(0, dtype=np.float32)) == []


def _reader(calls, fail_at=()):
    def read(config, url, start, seconds, timeout=300):
        calls.append(start)
        time.sleep(0.01)
        if round(start * 1000) in fail_at:
            raise RuntimeError("torrent stalled")
        return np.zeros(int(seconds * SAMPLE_RATE), dtype=np.float32)
    return read


def test_reads_each_window_once_per_video_and_skips_failures():
    calls = []
    starts = pick_windows(600_000)
    cache = SpeechCache(Config(), reader=_reader(calls, fail_at={starts[3]}))
    first = cache.get("http://192.168.15.8:11470/abc/0", 600_000)
    assert [window["start"] for window in first["windows"]] == [start for start in starts if start != starts[3]]
    assert all(window["bins"] == WINDOW_MS // 20 and window["runs"] == [] for window in first["windows"])
    assert cache.get("http://192.168.15.8:11470/abc/0", 600_400) is first
    assert len(calls) == 12


def test_concurrent_requests_share_one_computation():
    calls = []
    cache = SpeechCache(Config(), reader=_reader(calls))
    results = []
    threads = [threading.Thread(target=lambda: results.append(cache.get("http://x/abc/0", 600_000))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 12
    assert all(result is results[0] for result in results)


def test_a_video_that_cannot_be_read_is_retried_later():
    calls = []
    cache = SpeechCache(Config(), reader=_reader(calls, fail_at=set(pick_windows(600_000))))
    assert cache.get("http://x/abc/0", 600_000)["windows"] == []
    cache.get("http://x/abc/0", 600_000)
    assert len(calls) == 24


def test_one_window_does_not_poison_cache(monkeypatch):
    monkeypatch.setattr("subgen.speech.speech_runs", lambda audio: [[10, 45]])
    missing = set(pick_windows(600_000)[1:])
    calls = []
    cache = SpeechCache(Config(), reader=_reader(calls, fail_at=missing))
    assert len(cache.get("http://x/movie", 600_000)["windows"]) == 1
    missing.clear()
    assert len(cache.get("http://x/movie", 600_000)["windows"]) == 12


def test_torrent_uses_one_bounded_read_near_playback(monkeypatch):
    monkeypatch.setattr("subgen.speech.speech_runs", lambda audio: [[10, 45]])
    calls = []
    cache = SpeechCache(Config(), reader=_reader(calls))
    url = "http://pc:11470/" + "a" * 40 + "/0"
    result = cache.get(url, 600_000, position_ms=250_000)
    assert calls == [220]
    assert [w["start"] for w in result["windows"]] == list(range(220_000, 400_000, 30_000))
    assert cache.get(url, 600_000, position_ms=260_000) is result
    later = cache.get(url, 600_000, position_ms=430_000)
    assert later["windows"][0]["start"] == 400_000
    assert calls == [220, 400]


def test_timeout_keeps_complete_torrent_windows(monkeypatch):
    def stalled(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 90, output=bytes(SAMPLE_RATE * 91 * 2 + 1))

    monkeypatch.setattr("subgen.speech.find_ffmpeg", lambda _: "ffmpeg")
    monkeypatch.setattr("subgen.speech.subprocess.run", stalled)
    monkeypatch.setattr("subgen.speech.speech_runs", lambda audio: [[10, 45]])
    result = SpeechCache(Config()).get("http://pc:11470/" + "a" * 40 + "/0", 600_000)
    assert len(result["windows"]) == 3

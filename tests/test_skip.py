import numpy as np

from subgen.skip import HOP_SECONDS, SAMPLE_RATE, common_segment, fingerprint, parse_episode


def _music(seconds: float, seed: int) -> np.ndarray:
    """A 'theme': a sequence of chords with an envelope, like an opening song."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(int(seconds / 0.5)):
        t = np.arange(int(0.5 * SAMPLE_RATE)) / SAMPLE_RATE
        freqs = rng.uniform(200, 2500, 3)
        note = sum(np.sin(2 * np.pi * f * t) for f in freqs) * np.exp(-3 * t)
        out.append(note)
    return np.concatenate(out).astype(np.float32) * 0.2


def _speech_like(seconds: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise = rng.normal(0, 0.1, int(seconds * SAMPLE_RATE)).astype(np.float32)
    envelope = (np.sin(np.arange(len(noise)) / SAMPLE_RATE * 2 * np.pi * 3) > 0).astype(np.float32)
    return noise * envelope


def test_finds_shared_intro_at_different_offsets():
    theme = _music(40, seed=1)
    rng = np.random.default_rng(9)
    # Different encodes: small noise and gain differences.
    episode_a = np.concatenate([_speech_like(95, 2), theme * 1.0, _speech_like(120, 3)])
    episode_b = np.concatenate([_speech_like(30, 4), theme * 0.8 + rng.normal(0, 0.005, len(theme)).astype(np.float32), _speech_like(150, 5)])
    found = common_segment(fingerprint(episode_a), fingerprint(episode_b), 12, 150)
    assert found is not None
    start_a, end_a, start_b, end_b, _ = found
    assert abs(start_a - 95) < 2 and abs(end_a - 135) < 2
    assert abs(start_b - 30) < 2 and abs(end_b - 70) < 2


def test_no_match_between_unrelated_audio():
    found = common_segment(fingerprint(_speech_like(120, 6)), fingerprint(_music(120, 7)), 12, 150)
    assert found is None


def test_parse_episode():
    assert parse_episode("tt0903747:1:2") == ("tt0903747", 1, 2)
    assert parse_episode("tt0903747") is None
    assert 0.03 < HOP_SECONDS < 0.2


def test_locates_marked_intro_in_another_episode():
    from subgen.skip import locate
    theme = _music(30, seed=11)
    marked = fingerprint(np.concatenate([_speech_like(20, 12), theme, _speech_like(40, 13)]))
    reference = marked[int(20 / HOP_SECONDS):int(50 / HOP_SECONDS)]
    other = fingerprint(np.concatenate([_speech_like(64, 14), theme * 0.9, _speech_like(30, 15)]))
    hit = locate(reference, other)
    assert hit is not None and abs(hit[0] - 64) < 1.5
    assert locate(reference, fingerprint(_speech_like(120, 16))) is None


def test_dark_tail_finds_credits_on_black():
    from subgen.skip import dark_tail
    rng = np.random.default_rng(3)
    scene = rng.integers(60, 255, (200, 576), dtype=np.uint8)
    credits = np.full((90, 576), 8, dtype=np.uint8)
    credits[:, ::12] = 230  # light text lines
    credits[40] = 200  # one bright shot inside
    assert dark_tail(np.concatenate([scene, credits])) == 200
    assert dark_tail(scene) is None
    # A dark scene in the middle is not credits.
    assert dark_tail(np.concatenate([scene[:50], credits, scene])) is None


def test_manual_mark_is_reused_in_other_episodes(tmp_path):
    import os
    from subgen.config import Config
    from subgen.skip import SkipStore
    config = Config()
    config.cache_dir = str(tmp_path)
    store = SkipStore(config)
    theme = _music(30, seed=21)
    episodes = {1: np.concatenate([_speech_like(20, 22), theme, _speech_like(40, 23)]), 2: np.concatenate([_speech_like(64, 24), theme, _speech_like(30, 25)])}
    folder = store._season_dir("tt0000001", 1)
    for number, audio in episodes.items():
        np.savez_compressed(os.path.join(folder, f"e{number:03d}.npz"), head=fingerprint(audio), tail=np.zeros(0, dtype=np.uint32), tail_start=np.array([0.0]), duration=np.array([0.0]))
    store.mark("tt0000001", 1, 1, "intro", 20000, 50000)
    detected = store.episode("tt0000001", 1, 2)["detected"]
    assert detected[0]["type"] == "intro" and detected[0]["source"] == "manual-match"
    assert abs(detected[0]["start"] - 64000) < 1500 and detected[0]["end"] - detected[0]["start"] == 30000


def test_window_sums_match_centred_convolution():
    from subgen.skip import SMOOTH_FRAMES, _window_sums
    rng = np.random.default_rng(4)
    for size in (1, 15, 31, 32, 33, 500):
        errors = rng.integers(0, 33, size).astype(np.uint8)
        expected = np.convolve(errors.astype(np.int64), np.ones(SMOOTH_FRAMES, dtype=np.int64), mode="same")
        assert np.array_equal(_window_sums(errors), expected), size

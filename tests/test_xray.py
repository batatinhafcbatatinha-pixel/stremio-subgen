from subgen.xray import assign, frontal


def test_assign_needs_score_and_margin():
    # Clear match, a near tie (guess), and a stranger.
    scores = [[0.62, 0.20, 0.10], [0.40, 0.38, 0.10], [0.20, 0.25, 0.30]]
    assert assign(scores) == [0, None, None]


def test_assign_clear_winner_with_an_old_photo():
    # A recent photo against a young face: low, but far ahead of the cast.
    assert assign([[0.316, 0.155, 0.113]]) == [0]
    # Low and close to another actor: still a guess.
    assert assign([[0.30, 0.22, 0.10]]) == [None]
    # Ahead of everyone but too low to be anyone.
    assert assign([[0.24, 0.05, 0.02]]) == [None]


def test_clear_winner_needs_another_usable_photo():
    assert assign([[0.316]]) == [None]
    assert assign([[-1.0, 0.316, -1.0]]) == [None]
    assert assign([[-1.0, 0.50]]) == [1]


def test_one_face_per_actor():
    scores = [[0.50, 0.10], [0.70, 0.10]]
    assert assign(scores) == [None, 0]


def test_side_view_is_not_frontal():
    face = [0, 0, 100, 120, 40, 50, 70, 50, 55, 70, 45, 90, 65, 90, 0.9]
    side = [0, 0, 100, 120, 60, 50, 70, 50, 70, 70, 65, 90, 72, 90, 0.9]
    assert frontal(face) and not frontal(side)


def test_photo_processing_overlaps_downloads_and_reuses_cache():
    from threading import Event
    from subgen.xray import FaceXray

    model = FaceXray(None)
    started = Event()
    downloads = []

    def download(url):
        downloads.append(url)
        if url == "slow" and not started.wait(2):
            return None
        return url

    def feature(url, image):
        if url == "fast":
            started.set()
        return image

    model._download = download
    model._photo_feature = feature
    for _ in range(2):
        assert model.photo_features(["slow", "fast"]) == {"slow": "slow", "fast": "fast"}
    assert sorted(downloads) == ["fast", "slow"]


def test_frame_falls_back_to_the_full_open():
    from types import SimpleNamespace

    import cv2
    import numpy as np
    from subgen.xray import FaceXray

    _, picture = cv2.imencode(".jpg", np.zeros((8, 8, 3), np.uint8))
    model = FaceXray(None)
    asked = []

    def extract(url, seconds, options):
        asked.append(options)
        return SimpleNamespace(returncode=1 if options else 0, stdout=b"" if options else picture.tobytes(), stderr=b"")

    model._extract = extract
    assert model.frame("http://pc/video", 12.0).shape == (8, 8, 3)
    assert "noref" in asked[0] and asked[1] == []


def test_photo_vectors_survive_a_restart(tmp_path):
    from types import SimpleNamespace

    import numpy as np
    from subgen.xray import FaceXray

    config = SimpleNamespace(cache_dir=str(tmp_path))
    vector = np.arange(128, dtype=np.float32).reshape(1, 128)
    first = FaceXray(config)
    first._download = lambda url: url
    first._photo_feature = lambda url, image: vector if url == "face" else None
    first.photo_features(["face", "none"])

    second = FaceXray(config)
    asked = []
    second._download = lambda url: asked.append(url)
    second._photo_feature = lambda url, image: None
    assert np.array_equal(second.photo_features(["face", "none"])["face"], vector)
    # No face found, or a failed download: tried again.
    assert asked == ["none"]

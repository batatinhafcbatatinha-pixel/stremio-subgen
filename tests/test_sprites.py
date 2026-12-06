from subgen import sprites


def test_interval_and_vtt():
    assert sprites.interval_for(60) == 5
    assert sprites.interval_for(7200) == 18
    text = sprites.build_vtt([0, 1, 101], 10, 1015)
    assert text.startswith("WEBVTT")
    assert "00:00:10.000 --> 00:00:20.000\n0.jpg#xywh=256,0,256,144" in text
    # Frame 101: second sheet, row 0, column 1.
    assert "00:16:50.000 --> 00:16:55.000\n1.jpg#xywh=256,0,256,144" in text


def test_sheet_from_frames(tmp_path, monkeypatch):
    import io
    from PIL import Image
    from subgen.config import Config
    config = Config()
    config.cache_dir = str(tmp_path)
    store = sprites.SpriteStore(config)

    def fake_frame(_self, _url, seconds):
        buffer = io.BytesIO()
        Image.new("RGB", (256, 144), (int(seconds) % 255, 0, 0)).save(buffer, "JPEG")
        return buffer.getvalue()

    monkeypatch.setattr(sprites.SpriteStore, "_frame", fake_frame)
    job = store.start("http://127.0.0.1:11470/x/0", "url:x", 130)
    import time
    for _ in range(100):
        if store.status(job["id"])["status"] == "done":
            break
        time.sleep(0.05)
    status = store.status(job["id"])
    assert status["status"] == "done" and status["made"] == 26
    folder = store.folder(job["id"])
    assert Image.open(f"{folder}/0.jpg").size == (2560, 1440)
    assert open(f"{folder}/sprites.vtt", encoding="utf-8").read().count("#xywh=") == 26

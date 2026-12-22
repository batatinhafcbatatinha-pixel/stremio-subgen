"""X-Ray by faces: who is on screen in a paused frame.

The TV (an old browser) cannot run a face model, so it sends the media URL,
the time and the cast (name and photo) here. ffmpeg pulls that one frame,
YuNet finds the faces with their eyes, nose and mouth, and SFace turns each
face (aligned by those points) into a vector that is compared with the
vectors of the cast photos. A face only gets a name when it is close enough
to one actor and clearly closer to that actor than to the next one: a side
view or a stranger stays unnamed instead of guessed. Same rules as the
Android app (MobileFaceNet there).

Models (OpenCV Zoo): face_detection_yunet_2023mar.onnx (MIT) and
face_recognition_sface_2021dec.onnx (Apache-2.0), in subgen/models.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from .config import Config
from .pipeline import find_ffmpeg

MODELS = os.path.join(os.path.dirname(__file__), "models")
DETECTOR = os.path.join(MODELS, "face_detection_yunet_2023mar.onnx")
RECOGNIZER = os.path.join(MODELS, "face_recognition_sface_2021dec.onnx")

# SFace's own cosine threshold for "same person"; a photo shoot against a
# film frame (light, angle, years) rarely scores much above it.
MATCH = 0.363
# And this far ahead of the next actor, or it is a guess.
MARGIN = 0.05
# Or a clear winner among the cast: the actor's photo is often decades
# newer than the film (Keanu Reeves in 2026 against The Matrix: 0.316, the
# rest of the cast 0.155 at best). Faces of no one in the cast score below
# 0.25, and not this far ahead of everyone else.
CLEAR_MATCH = 0.28
CLEAR_MARGIN = 0.12
# YuNet's confidence for a face, and the smallest face worth naming (px).
FACE_SCORE = 0.8
MIN_FACE = 36
# Eye distance over face width below this: a side view, left unnamed.
MIN_EYES = 0.28
MAX_CAST = 40
MAX_PHOTO_BYTES = 5 * 1024 * 1024
PHOTO_CACHE = 600
FRAME_WIDTH = 1280
TIMEOUT_S = 30


def available() -> bool:
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return os.path.isfile(DETECTOR) and os.path.isfile(RECOGNIZER)


def frontal(face) -> bool:
    """Both eyes well apart for the face's width: not a side view."""
    width = float(face[2])
    right_eye_x, left_eye_x = float(face[4]), float(face[6])
    return width > 0 and abs(left_eye_x - right_eye_x) / width >= MIN_EYES


def named(top: float, second: float, match: float = MATCH, margin: float = MARGIN) -> bool:
    """Sure enough to name: close to the photo, or far ahead of the rest."""
    # -1 marks a missing photo or an absent runner-up, not evidence of a clear lead.
    return (top >= match and top - second >= margin) or (
        second > -1.0 and top >= CLEAR_MATCH and top - second >= CLEAR_MARGIN
    )


def assign(scores: list[list[float]], match: float = MATCH, margin: float = MARGIN) -> list[int | None]:
    """For each face (a row of similarities to each actor), the actor index,
    or None. An actor is given to one face at most: the closest one."""
    best: list[int | None] = []
    for row in scores:
        if not row:
            best.append(None)
            continue
        order = sorted(range(len(row)), key=lambda index: row[index], reverse=True)
        top = order[0]
        second = row[order[1]] if len(order) > 1 else -1.0
        best.append(top if named(row[top], second, match, margin) else None)
    for actor in {index for index in best if index is not None}:
        faces = [face for face, index in enumerate(best) if index == actor]
        if len(faces) > 1:
            keep = max(faces, key=lambda face: scores[face][actor])
            for face in faces:
                if face != keep:
                    best[face] = None
    return best


class FaceXray:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.lock = threading.Lock()
        self.photo_batch = threading.Lock()
        self.detector = None
        self.recognizer = None
        self.photos: OrderedDict[str, object] = OrderedDict()
        self.photos_lock = threading.Lock()
        self.photos_read = False
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "stremio-subgen-xray/1.0"

    # -- models -----------------------------------------------------------

    def _models(self):
        import cv2

        if self.detector is None:
            cv2.setNumThreads(1)
            self.detector = cv2.FaceDetectorYN.create(DETECTOR, "", (320, 320), FACE_SCORE, 0.3, 50)
            self.recognizer = cv2.FaceRecognizerSF.create(RECOGNIZER, "")
        return self.detector, self.recognizer

    def _faces(self, image):
        detector, _ = self._models()
        height, width = image.shape[:2]
        detector.setInputSize((width, height))
        _, faces = detector.detect(image)
        return [] if faces is None else list(faces)

    def _feature(self, image, face):
        _, recognizer = self._models()
        return recognizer.feature(recognizer.alignCrop(image, face)).copy()

    def _similarity(self, one, other) -> float:
        import cv2

        _, recognizer = self._models()
        return float(recognizer.match(one, other, cv2.FaceRecognizerSF_FR_COSINE))

    # -- inputs -----------------------------------------------------------

    def _extract(self, media_url: str, seconds: float, options: list[str]):
        network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        return subprocess.run([
            find_ffmpeg(self.config), "-hide_banner", "-loglevel", "error", "-nostdin", *options,
            # -ss before -i: a fast seek by ranges, then on to the moment.
            "-ss", f"{max(0.0, seconds):.3f}", *network, "-threads", "4", "-i", media_url,
            "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale='min({FRAME_WIDTH},iw)':-2",
            "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1",
        ], capture_output=True, timeout=TIMEOUT_S)

    def frame(self, media_url: str, seconds: float):
        import cv2
        import numpy as np

        # The exact moment, not the nearest keyframe: seconds away can be
        # another scene. A quick open, and frames no other frame needs are
        # not decoded: that lands within a few frames (~0.1 s) of the pause
        # in a half to a third of the time on 4K HEVC.
        quick = ["-analyzeduration", "0", "-probesize", "1000000", "-skip_frame", "noref"]
        result = self._extract(media_url, seconds, quick)
        if result.returncode != 0 or not result.stdout:
            result = self._extract(media_url, seconds, [])
        if result.returncode != 0 or not result.stdout:
            raise RuntimeError("ffmpeg could not read the frame: " + result.stderr.decode(errors="replace").strip()[-300:])
        image = cv2.imdecode(np.frombuffer(result.stdout, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError("the frame could not be decoded")
        return image

    def _download(self, url: str):
        import cv2
        import numpy as np

        response = self.session.get(url, timeout=4, stream=True)
        response.raise_for_status()
        data = b""
        for chunk in response.iter_content(65536):
            data += chunk
            if len(data) > MAX_PHOTO_BYTES:
                raise ValueError("photo too large")
        return cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)

    def _photo_feature(self, url: str, image):
        """The vector of the photo's main face (the biggest), or None."""
        if image is None:
            return None
        # Small photos (TVmaze's are 210 px wide): enlarge so YuNet sees the face.
        height, width = image.shape[:2]
        if width < 400:
            import cv2

            scale = 400 / width
            image = cv2.resize(image, (400, int(height * scale)))
        faces = self._faces(image)
        if not faces:
            return None
        face = max(faces, key=lambda item: float(item[2]) * float(item[3]))
        return self._feature(image, face)

    # The vectors outlive a restart: ~0.3 s a photo on a slow PC, a whole
    # cast at the first pause.
    def _photos_file(self) -> str | None:
        return os.path.join(self.config.cache_dir, "xray-photos.json") if self.config else None

    def _read_photos(self) -> None:
        self.photos_read = True
        path = self._photos_file()
        if not path or not os.path.isfile(path):
            return
        import numpy as np

        try:
            with open(path, encoding="utf-8") as file:
                saved = json.load(file)
            for url, vector in saved.items():
                self.photos.setdefault(url, np.frombuffer(base64.b64decode(vector), np.float32).reshape(1, 128).copy())
        except (OSError, ValueError, AttributeError, TypeError):
            pass  # made again from the photos

    def _write_photos(self) -> None:
        path = self._photos_file()
        if not path:
            return
        saved = {url: base64.b64encode(vector.tobytes()).decode() for url, vector in self.photos.items() if vector is not None}
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as file:
                json.dump(saved, file)
            os.replace(path + ".tmp", path)
        except OSError:
            pass

    def warm(self, cast: list[dict]) -> None:
        """The cast's photos (and the models) ready before the first pause."""
        urls = [member.get("photo") for member in cast[:MAX_CAST]]
        urls = list(dict.fromkeys(url for url in urls if isinstance(url, str) and url.startswith("https://")))

        def work() -> None:
            with self.photo_batch:
                self.photo_features(urls)

        if urls and available():
            threading.Thread(target=work, name="xray-photos", daemon=True).start()

    def photo_features(self, urls: list[str]) -> dict[str, object]:
        with self.photos_lock:
            if not self.photos_read:
                self._read_photos()
            known = {url: self.photos[url] for url in urls if url in self.photos}
        missing = [url for url in urls if url not in known]
        if missing:
            def fetch(url: str):
                try:
                    return url, self._download(url)
                except Exception:  # noqa: BLE001 - a missing photo only leaves that actor out
                    return url, None

            with ThreadPoolExecutor(max_workers=6) as pool:
                # Start inference as soon as a photo arrives. Only the model
                # needs serialization, never the wait for the next download.
                pending = [pool.submit(fetch, url) for url in missing]
                for future in as_completed(pending):
                    url, image = future.result()
                    try:
                        with self.lock:
                            known[url] = self._photo_feature(url, image)
                    except Exception:  # noqa: BLE001
                        known[url] = None
            with self.photos_lock:
                for url in missing:
                    self.photos[url] = known[url]
                    self.photos.move_to_end(url)
                while len(self.photos) > PHOTO_CACHE:
                    self.photos.popitem(last=False)
                self._write_photos()
        return known

    # -- the question -----------------------------------------------------

    def who(self, media_url: str, seconds: float, cast: list[dict]) -> dict:
        """Faces in the frame at `seconds`, each with the actor's index in
        `cast` (or None) and its box as fractions of the frame."""
        cast = [member for member in cast[:MAX_CAST] if isinstance(member, dict)]
        urls = [member.get("photo") for member in cast]
        usable = [url for url in urls if isinstance(url, str) and url.startswith("https://")]
        # Overlap portrait I/O with the seek. Serialize batches so rapid
        # pauses share the same cached embeddings, even on a cold start.
        with ThreadPoolExecutor(max_workers=1) as pool:
            frame = pool.submit(self.frame, media_url, seconds)
            with self.photo_batch:
                features = self.photo_features(list(dict.fromkeys(usable)))
            image = frame.result()
        height, width = image.shape[:2]
        with self.lock:
            faces = [face for face in self._faces(image) if float(face[2]) >= MIN_FACE and float(face[3]) >= MIN_FACE]
            named = [face for face in faces if frontal(face)]
            vectors = [self._feature(image, face) for face in named]
            scores = [
                [self._similarity(vector, features[url]) if isinstance(url, str) and features.get(url) is not None else -1.0 for url in urls]
                for vector in vectors
            ]
        chosen = assign(scores)
        result = []
        for face, actor, row in zip(named, chosen, scores):
            result.append({
                "actor": actor,
                "score": round(row[actor], 3) if actor is not None else None,
                "box": [round(float(face[0]) / width, 4), round(float(face[1]) / height, 4), round(float(face[2]) / width, 4), round(float(face[3]) / height, 4)],
            })
        return {"faces": result, "seen": len(faces), "photos": sum(1 for url in set(usable) if features.get(url) is not None)}

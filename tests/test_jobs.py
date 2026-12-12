import os
import tempfile
import time
import unittest

from subgen import jobs, pipeline
from subgen.config import Config


class JobManagerTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.saved = {name: getattr(pipeline, name) for name in ("extract_audio", "transcribe", "translate_cues", "ollama_available")}

        def extract_audio(config, url, progress):
            self.calls.append("audio")
            handle, path = tempfile.mkstemp()
            os.close(handle)
            return path, 10.0

        def transcribe(config, wav, duration, language, progress):
            self.calls.append("transcribe")
            return [pipeline.Word(0, 1, "Hello there.")], "en"

        def translate_cues(config, cues, target, progress):
            self.calls.append("translate:" + target)
            return cues

        pipeline.extract_audio = extract_audio
        pipeline.transcribe = transcribe
        pipeline.translate_cues = translate_cues
        pipeline.ollama_available = lambda config: True
        self.config = Config()
        self.config.cache_dir = tempfile.mkdtemp()
        self.manager = jobs.JobManager(self.config)

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(pipeline, name, value)

    def wait(self, job):
        deadline = time.time() + 10
        while self.manager.get(job.id).status in ("queued", "running") and time.time() < deadline:
            time.sleep(0.02)
        return self.manager.get(job.id)

    def test_adding_a_language_reuses_the_transcription(self):
        job = self.wait(self.manager.submit("http://x/a.mkv", "k", ["en"], None, None, None, None))
        self.assertEqual((job.status, job.outputs), ("done", ["en"]))
        job = self.wait(self.manager.submit("http://x/a.mkv", "k", ["en", "pt-BR"], None, None, None, None))
        self.assertEqual((job.status, sorted(job.outputs)), ("done", ["en", "pt-BR"]))
        self.assertEqual(self.calls, ["audio", "transcribe", "translate:pt-BR"])

    def test_done_job_is_not_requeued(self):
        self.wait(self.manager.submit("http://x/a.mkv", "k", ["pt-BR"], None, None, None, None))
        self.manager.submit("http://x/a.mkv", "k", ["pt-BR"], None, None, None, None)
        time.sleep(0.2)
        self.assertEqual(self.calls.count("transcribe"), 1)

    def test_state_survives_restart(self):
        job = self.wait(self.manager.submit("http://x/a.mkv", "k", ["pt-BR"], None, "tt1:1:1", None, None))
        restarted = jobs.JobManager(self.config)
        self.assertEqual(sorted(restarted.get(job.id).outputs), ["en", "pt-BR"])
        self.assertEqual([j.id for j in restarted.find(stremio_id="tt1:1:1")], [job.id])

    def test_failure_does_not_stop_the_queue(self):
        pipeline.transcribe = lambda *args: (_ for _ in ()).throw(RuntimeError("boom"))
        failed = self.wait(self.manager.submit("http://x/a.mkv", "a", ["en"], None, None, None, None))
        self.assertEqual((failed.status, failed.error), ("failed", "boom"))
        pipeline.transcribe = lambda *args: ([pipeline.Word(0, 1, "Hi.")], "en")
        self.assertEqual(self.wait(self.manager.submit("http://x/b.mkv", "b", ["en"], None, None, None, None)).status, "done")


if __name__ == "__main__":
    unittest.main()


def test_different_hash_or_duration_excludes_generated_subtitle(tmp_path):
    manager = jobs.JobManager(Config(cache_dir=str(tmp_path)))
    job = jobs.Job("job", "key", ["en"], status="done", stremio_id="tt1", video_hash="abc", duration_ms=5312056)
    manager.jobs[job.id] = job
    assert manager.find("tt1", video_hash="ABC", duration_ms=5312000) == [job]
    assert manager.find("tt1", video_hash="def") == []
    assert manager.find("tt1", duration_ms=5980000) == []
    assert manager.find("tt1") == [job]

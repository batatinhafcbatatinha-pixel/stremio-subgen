import unittest

from subgen.pipeline import Cue, Word, _wrap, to_srt, to_vtt, words_to_cues


def words(text, start=0.0, step=0.3):
    result = []
    for index, token in enumerate(text.split(" ")):
        result.append(Word(start + index * step, start + index * step + 0.25, (" " if index else "") + token))
    return result


class CueTests(unittest.TestCase):
    def test_sentence_boundaries(self):
        cues = words_to_cues(words("I was born on Mardi Gras. My mother spoke French."))
        self.assertEqual([c.text for c in cues], ["I was born on Mardi Gras.", "My mother spoke French."])

    def test_long_pause_splits(self):
        cues = words_to_cues(words("so this is", 0) + words(" the place", 5))
        self.assertEqual(len(cues), 2)

    def test_limits(self):
        cues = words_to_cues(words(" ".join(["word"] * 80)))
        for cue in cues:
            self.assertLessEqual(len(cue.text.replace("\n", " ")), 84)
            self.assertLessEqual(cue.end - cue.start, 6.0 + 0.3)
            for line in cue.text.split("\n"):
                self.assertLessEqual(len(line), 50)

    def test_minimum_duration_without_overlap(self):
        cues = words_to_cues([Word(1.0, 1.2, "Yes."), Word(1.5, 1.7, " No."), Word(5.0, 5.2, " Maybe.")])
        for current, following in zip(cues, cues[1:]):
            self.assertLessEqual(current.end, following.start)

    def test_wrap_balanced(self):
        first, second = _wrap("Restaurant critic Tom Fitzmaurice is the host of a daily New Orleans radio program,").split("\n")
        self.assertLess(abs(len(first) - len(second)), 15)


class FormatTests(unittest.TestCase):
    def test_vtt_and_srt(self):
        cues = [Cue(3723.004, 3724.5, "Hi")]
        self.assertIn("01:02:03.004 --> 01:02:04.500", to_vtt(cues))
        self.assertTrue(to_vtt(cues).startswith("WEBVTT"))
        self.assertIn("01:02:03,004 --> 01:02:04,500", to_srt(cues))


class WavTests(unittest.TestCase):
    def test_read_wav_matches_samples(self):
        import os
        import tempfile
        import wave

        import numpy as np

        from subgen import pipeline

        samples = np.array([-32768, -1, 0, 1, 12345, 32767] * 50001, dtype=np.int16)
        handle, path = tempfile.mkstemp(suffix=".wav")
        os.close(handle)
        try:
            with wave.open(path, "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(16000)
                out.writeframes(samples.tobytes())
            original_chunk, pipeline._WAV_CHUNK = pipeline._WAV_CHUNK, 7777  # several chunks, last one partial
            try:
                audio = pipeline._read_wav(path)
            finally:
                pipeline._WAV_CHUNK = original_chunk
        finally:
            os.unlink(path)
        self.assertEqual(audio.dtype, np.float32)
        np.testing.assert_array_equal(audio, samples.astype(np.float32) / 32768.0)


if __name__ == "__main__":
    unittest.main()

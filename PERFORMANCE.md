# Performance notes

## 2026-12-16

Machine: Windows 11, Python 3.12.10, numpy 2.5.5. All numbers measured on this machine; A/B runs were
interleaved (old, new, old, new, ...) and the median is reported. "Old" is the code at `69167ec`.

| Metric | Before | After |
| --- | --- | --- |
| `skip.common_segment`, two 600 s heads (9375 hashes each), CPU time per comparison | 3.34 s | 1.13 s |
| `pipeline._read_wav`, 1 h of 16 kHz audio: peak working set of the process | 587 MB | 259 MB |
| `pipeline._read_wav`, 1 h of 16 kHz audio: time | 0.197 s | 0.147 s |

### What changed

- **Skip detection (`subgen/skip.py`).** `common_segment` slides one episode's fingerprint over another's
  (~18,000 lags for the 10-minute heads, each over up to 9,375 hashes). Per lag it smoothed the bit errors
  with `np.convolve` (32 multiply-adds per hash), which dominated. The smoothing is now a window sum from a
  cumulative sum (`_window_sums`), compared against `MATCH_BITS * SMOOTH_FRAMES` in integers, and the
  popcount uses `np.bitwise_count` when numpy has it (>= 2.0, table fallback kept). Lags whose overlap is no
  longer than the best run found are skipped, since a run cannot be longer than the overlap and only a
  strictly longer run replaces the best. Results are bit-identical: the old convolution of integers with
  1/32 is exact in float64, so the old smoothed values are exactly the new sums / 32, and the score
  (mean / 32) rounds the same way. Each detection compares the episode with up to 3 others (head and tail),
  so a detection drops from roughly 3 x (3.3 s + the tail) of CPU to about a third of that.
- **Transcription audio (`subgen/pipeline.py`).** `_read_wav` read the whole WAV as bytes, then made a
  float32 copy and a second float32 copy for the division, all alive at once (about 2.5x the final array).
  It now fills one preallocated float32 array a minute at a time and divides in place. Same samples
  (division by 2^15 is exact), peak memory for a 2-hour film drops by about 650 MB.

### Method

Scripts lived in the session scratchpad (not committed); they are short enough to redo:

- `common_segment`: two random 600 s fingerprints (`int(600 / HOP_SECONDS)` uint32 hashes) sharing a 40 s
  stretch with 10% flipped bits at different offsets; `time.perf_counter()` around one
  `common_segment(a, b, MIN_INTRO_SECONDS, MAX_INTRO_SECONDS)` call, 3 interleaved runs per version.
- Equivalence: the old and new `skip.py` were imported side by side and compared on 240 random cases
  (planted shared stretches with 5-45% flipped bits, sizes 200-2500 hashes, `min_seconds` 1/5/12/15, with and
  without `max_seconds`), plus `locate` and `_popcount`: all results identical.
- `_read_wav`: a 60-minute random 16 kHz mono 16-bit WAV (110 MB); peak working set read with
  `GetProcessMemoryInfo` right after the call (38 MB before the call in both versions), 5 interleaved runs;
  SHA-1 of the returned array identical.
- Tests: `pytest tests` -> 53 passed. 4 tests fail the same way before and after because this machine's
  venv lacks `faster_whisper` (`test_speech.py`) and `Pillow` (`test_sprites.py`). New tests:
  `test_window_sums_match_centred_convolution`, `WavTests.test_read_wav_matches_samples`.

### Not changed, and why

- Whisper model loading is already lazy and kept loaded between jobs (`_load_model`), and unloaded only to
  free the GPU for the translation model; generated subtitles and the transcription (`source.json`) are
  already cached on disk. Nothing to gain there.
- End-to-end transcription and translation speed could not be measured here: `faster-whisper` and its
  models are not installed in this environment, and Ollama translation is an external service (not called).
  The `_read_wav` saving is only the part before `model.transcribe`; faster-whisper's own copies are
  unchanged.
- `words_to_cues` re-joins the current cue's words per word, but a cue holds at most ~84 characters, so
  this is bounded and negligible next to transcription.
- The remaining cost of `common_segment` is the per-lag cumulative sum (about 30 us of 60 us per lag); a
  fully vectorised 2D version would need hundreds of MB per block for a small further gain.

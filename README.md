**English** | [Português (Brasil)](README.pt-BR.md)

# stremio-subgen

AI subtitles made from the audio of the file you're watching, translated by a local model. It all runs on your PC, for free.

- **Transcription:** [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`large-v3-turbo` on an NVIDIA GPU, falling back to the CPU). The timing comes from the audio itself, so the subtitle is in sync with that exact release.
- **Translation:** a local model in [Ollama](https://ollama.com). It picks the best one installed, preferring Gemma, or the one in `SUBGEN_TRANSLATION_MODEL`. It translates 20 lines at a time with context, keeping names, tone and slang.
- **Cache:** each video is processed once (`~/.stremio-subgen`).

It's also the companion service for the fork's apps ([web](https://github.com/batatinhafcbatatinha-pixel/stremio-web), [TV](https://github.com/batatinhafcbatatinha-pixel/stremio-tv), [Android](https://github.com/batatinhafcbatatinha-pixel/stremio-mobile), [PC](https://github.com/batatinhafcbatatinha-pixel/stremio-native)):

- **X-Ray by face** (`/xray`): says who from the cast is in the paused frame. It only names someone when it's sure; profiles and unknown faces stay unnamed.
- **Watch party** (`/party`): keeps play, pause and position the same for everyone in the room, with avatars and reactions.
- **Seek bar previews:** sprite sheets of the whole video made in the background (`/sprites`), and smaller frames for TVs (`/thumb`).
- **Subtitles made by people** (`/human`): searches OpenSubtitles, SubDL, SubSource, Addic7ed (Gestdown), YIFY, TVsubtitles, Subtitulamos, BSPlayer (by file hash) and Legendei (Brazilian Portuguese), drops broken files and puts the best first. Nothing here is translated by AI: if there's no Portuguese subtitle, none shows up in Portuguese.
- **Skip intro, recap and credits** (`/segments`): marks made in the player, detection by audio fingerprint (the opening song repeats across a season, so from the second episode you watch, both get times), and the IntroDB and TheIntroDB databases.
- **Subtitle timing** (`/speech`): finds where there is speech in 12 parts of the video with Silero VAD. The apps use it to fix each subtitle's timing (delay, 25/24 fps, different cuts) and to hide subtitles that belong to another video.
- **Technical panel** (`/probe`): codecs, HDR format, color and audio of the file, reading only its start.
- **Sync between devices** (`/sync`): the settings each app keeps on the device, per account. The latest change wins, item by item.

![X-Ray](docs/img/xray.jpg)

## Use

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
start-subgen.bat
```

To run it without a window, with an icon by the clock, use `start-subgen-tray.bat`. The icon's menu has Start with Windows.

For X-Ray, download the face models once with `fetch-xray-models.bat`.

The service runs at `http://<PC IP>:7861`. In the fork, the subtitle menu shows Generate subtitles with AI. TVs reach the same address over the local network.

It's also a Stremio addon: install `http://<PC IP>:7861/manifest.json` in any Stremio app, including the official TV app, and the subtitles you've already generated show up there.

## API

| Method | Path | |
|---|---|---|
| `POST` | `/jobs` | `{ mediaUrl, key?, targets: ["pt-BR"], sourceLanguage?, stremioId?, filename?, videoHash? }` → job |
| `GET` | `/jobs?key=...` | looks up a job by key (doesn't create one) |
| `GET` | `/jobs/{id}` | `status` (`queued`/`running`/`done`/`failed`), `stage`, `progress` (0-1), `subtitles[]` |
| `GET` | `/subs/{id}/{lang}.vtt` / `.srt` | subtitle |
| `GET` | `/health` | model, device, whether translation is available |
| `GET` | `/manifest.json`, `/subtitles/...` | Stremio addon |
| `GET` | `/segments/{tt:s:e}` | intro, recap and credits of the episode |
| `POST` | `/segments/{tt:s:e}/detect` · `/mark` | detect from the audio · save a mark made in the player |
| `GET` | `/probe?url=...` | codecs, HDR, color and audio tracks of the file (ffprobe) |
| `GET` | `/thumb?src=...&w=384` | smaller preview frame (the streaming server sends full size) |
| `WS` | `/party/{room}` | watch party: `join`, `state` (`paused`, `time` in ms), `avatar` and reactions, shared between members |
| `GET` | `/party/info` | the service's network addresses (for invites) and whether it serves the app |
| `POST` | `/sprites` | `{ mediaUrl, key, duration }` → builds sprite sheets of the whole video in the background |
| `GET` | `/sprites/{id}` · `/sprites/{id}/sprites.vtt` · `/sprites/{id}/{n}.jpg` | progress, WebVTT index (`#xywh=`) and 10x10 sheets |
| `GET` | `/human/manifest.json`, `/human/subtitles/...` | addon with subtitles made by people (no AI) |
| `GET` | `/human/list?id=...&hash=&size=&filename=&duration_ms=` | the same list, for the app |
| `GET` | `/human/sub/{key}.srt` | downloads one of those subtitles |
| `GET` | `/speech?media=...&duration_ms=` | speech in 12 parts of 30 s: `{windows: [{start, bins, runs: [[from, to], ...]}]}` in 20 ms bins |
| `GET` `POST` | `/sync/{account}` | sync: `GET` returns `{entries}`; `POST {changes: {key: {value, updatedAt}}}` merges (latest wins; `value: null` deletes) |
| `POST` | `/xray/cast` | `{ imdbId, billing, dubbed }` Movie credits and portraits. Looks up the title ID on Wikidata or Cinemeta and actor names on TVmaze or Wikipedia. |
| `POST` | `/xray/faces` | `{ url, time (ms), cast: [{actor, photo}] }` → faces in the frame with the actor's index in `cast` (or `null` when unsure) and the box as fractions of the frame; `GET /xray/info` says whether the models are installed |
| `GET` | `/app/` | the web app (only with `SUBGEN_WEB_DIR`): watch party invite links open here |

## Settings (environment variables)

| Variable | Default |
|---|---|
| `SUBGEN_HOST` / `SUBGEN_PORT` | `0.0.0.0` / `7861` |
| `SUBGEN_MODEL` | `large-v3-turbo` |
| `SUBGEN_DEVICE` / `SUBGEN_COMPUTE` | `cuda` / `int8_float16` |
| `SUBGEN_TRANSLATION_MODEL` | (automatic) |
| `OLLAMA_URL` | `http://127.0.0.1:11434` |
| `SUBGEN_FFMPEG` | ffmpeg from the PATH or Stremio's |
| `SUBGEN_CACHE` | `~/.stremio-subgen` |
| `SUBGEN_WEB_DIR` | (empty) the `stremio-web` `build` folder; with it, the service serves the app at `/app/` for invites |

## Tests

```bat
.venv\Scripts\pip install pytest
.venv\Scripts\python -m pytest
```

## Warnings

- The service listens on the local network (so TVs can reach it) and downloads the audio of any URL it gets. Don't expose port 7861 to the internet.
- For torrents, the audio comes from Stremio's streaming server and the whole file is read once.

## Legal

Unofficial project, not affiliated with Stremio. Transcription, translation and X-Ray run on your PC and only process what you ask for. What leaves your PC: the name, hash and ID of what's playing go to the subtitle sites (`/human`) and the intro databases (`/segments`), and X-Ray cast photos are downloaded from wherever the app points.

## License

MIT.

## Credits

- [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (MIT) and OpenAI's [Whisper](https://github.com/openai/whisper) (MIT)
- [Ollama](https://ollama.com) (MIT) and the [Gemma](https://ai.google.dev/gemma) model, under Google's terms of use
- [FastAPI](https://fastapi.tiangolo.com), [FFmpeg](https://ffmpeg.org)
- X-Ray: [OpenCV](https://opencv.org) (Apache-2.0) with the [OpenCV Zoo](https://github.com/opencv/opencv_zoo) YuNet (MIT) and SFace (Apache-2.0) models
- [Silero VAD](https://github.com/snakers4/silero-vad) (MIT)

# stremio-subgen

Legendas geradas por IA **a partir do áudio do próprio arquivo** que você está assistindo, com tradução por um modelo local. Tudo roda no seu PC, de graça.

- **Transcrição:** [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`large-v3-turbo`, GPU NVIDIA; cai para CPU se não houver GPU). O tempo de cada fala vem do próprio áudio, então a legenda já nasce sincronizada com aquele release.
- **Tradução:** modelo local no [Ollama](https://ollama.com) (escolhe o melhor instalado, preferindo Gemma; ou `SUBGEN_TRANSLATION_MODEL`), em blocos de 20 falas com contexto, mantendo nomes, tom e gírias.
- **Cache:** cada vídeo é processado uma vez (`~/.stremio-subgen`).

## Como usar

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
start-subgen.bat
```

O serviço sobe em `http://<IP do PC>:7861`. No fork do Stremio, o menu de legendas mostra **Gerar legenda com IA**. A TV usa o mesmo endereço pela rede local.

Ele também é um **addon do Stremio**: instale `http://<IP do PC>:7861/manifest.json` em qualquer app Stremio (inclusive o oficial da TV) e as legendas já geradas aparecem lá.

## API

| Método | Caminho | |
|---|---|---|
| `POST` | `/jobs` | `{ mediaUrl, key?, targets: ["pt-BR"], sourceLanguage?, stremioId?, filename?, videoHash? }` → tarefa |
| `GET` | `/jobs?key=...` | procura uma tarefa pela chave (não cria) |
| `GET` | `/jobs/{id}` | `status` (`queued`/`running`/`done`/`failed`), `stage`, `progress` (0–1), `subtitles[]` |
| `GET` | `/subs/{id}/{lang}.vtt` / `.srt` | legenda |
| `GET` | `/health` | modelo, dispositivo, se a tradução está disponível |
| `GET` | `/manifest.json`, `/subtitles/...` | addon do Stremio |
| `GET` | `/segments/{tt:s:e}` (+ `/detect`, `/mark`) | abertura, recap e créditos |
| `GET` | `/thumb?src=...&w=384` | quadro do preview reduzido (o servidor de streaming manda em resolução cheia) |
| `WS` | `/party/{sala}` | assistir juntos: `join` e `state` (`paused`, `time` em ms) sincronizados entre os membros |

## Configuração (variáveis de ambiente)

| Variável | Padrão |
|---|---|
| `SUBGEN_HOST` / `SUBGEN_PORT` | `0.0.0.0` / `7861` |
| `SUBGEN_MODEL` | `large-v3-turbo` |
| `SUBGEN_DEVICE` / `SUBGEN_COMPUTE` | `cuda` / `int8_float16` |
| `SUBGEN_TRANSLATION_MODEL` | (automático) |
| `OLLAMA_URL` | `http://127.0.0.1:11434` |
| `SUBGEN_FFMPEG` | ffmpeg do PATH ou o do Stremio |
| `SUBGEN_CACHE` | `~/.stremio-subgen` |

## Avisos

- O serviço escuta na rede local (para a TV alcançar) e baixa o áudio de qualquer URL que receber. Não exponha a porta 7861 para a internet.
- Para torrents, o áudio vem do servidor de streaming do Stremio; o arquivo inteiro é lido uma vez.

## Legal

Projeto não oficial, sem ligação com a Stremio. Só processa o arquivo que você está assistindo, e só quando você pede. Nada sai do seu PC.

## Licença

MIT.

## Créditos

- [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (MIT) e [Whisper](https://github.com/openai/whisper) da OpenAI (MIT)
- [Ollama](https://ollama.com) (MIT) e o modelo [Gemma](https://ai.google.dev/gemma), sujeito aos termos de uso do Google
- [FastAPI](https://fastapi.tiangolo.com), [FFmpeg](https://ffmpeg.org)

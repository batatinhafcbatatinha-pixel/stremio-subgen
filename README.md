# stremio-subgen

Legendas geradas por IA **a partir do áudio do próprio arquivo** que você está assistindo, com tradução por um modelo local. Tudo roda no seu PC, de graça.

- **Transcrição:** [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`large-v3-turbo`, GPU NVIDIA; cai para CPU se não houver GPU). O tempo de cada fala vem do próprio áudio, então a legenda já nasce sincronizada com aquele release.
- **Tradução:** modelo local no [Ollama](https://ollama.com) (escolhe o melhor instalado, preferindo Gemma; ou `SUBGEN_TRANSLATION_MODEL`), em blocos de 20 falas com contexto, mantendo nomes, tom e gírias.
- **Cache:** cada vídeo é processado uma vez (`~/.stremio-subgen`).

Também serve:

- **Legendas feitas por pessoas** (addon `/human`): busca no OpenSubtitles, SubDL, SubSource, Addic7ed (Gestdown), YIFY, TVsubtitles, Subtitulamos, BSPlayer (pelo hash do arquivo) e Legendei (português do Brasil), descarta arquivos quebrados e põe as melhores primeiro. Nada é traduzido por IA: quando não existe em português, não aparece em português.
- **Pular abertura, recap e créditos** (`/segments`): marcações feitas no player, detecção pela impressão digital do áudio (a música da abertura se repete em todos os episódios da temporada; a partir do segundo episódio assistido, os dois ganham os tempos) e as bases comunitárias IntroDB e TheIntroDB.
- **Legenda no tempo certo, sozinha** (`/speech`): detecta onde há fala em 12 trechos do vídeo com o Silero VAD; o app da TV usa isso para acertar o tempo de cada legenda (atraso, 25/24 fps e versões com cortes diferentes) e esconder as que não são do vídeo.
- **Assistir juntos** (`/party`): mantém play, pausa e posição iguais para todos da sala, com reações.
- **Prévias da barra de tempo**: folhas de quadros do vídeo inteiro feitas em segundo plano (`/sprites`) e quadros reduzidos para a TV (`/thumb`).
- **X-Ray por rosto** (`/xray`): diz quem do elenco está na tela no quadro pausado. Só dá nome quando tem certeza; rosto de perfil ou desconhecido fica sem nome.
- **Painel técnico** (`/probe`): codecs, formato de HDR, cores e áudio do arquivo, lendo só o começo dele.
- **Sincronização entre dispositivos** (`/sync`): as configurações que o app guarda em cada aparelho, por conta, e a mudança mais recente vence, item por item.

## Como usar

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
start-subgen.bat
```

Para rodar sem janela, com um ícone perto do relógio, use `start-subgen-tray.bat`. O menu do ícone tem **Iniciar com o Windows**.

Para o X-Ray, baixe os modelos de rosto uma vez com `fetch-xray-models.bat`.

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
| `GET` | `/segments/{tt:s:e}` | abertura, recap e créditos do episódio |
| `POST` | `/segments/{tt:s:e}/detect` · `/mark` | detecta pelo áudio · grava uma marcação feita no player |
| `GET` | `/probe?url=...` | codecs, HDR, cores e faixas de áudio do arquivo (ffprobe) |
| `GET` | `/thumb?src=...&w=384` | quadro do preview reduzido (o servidor de streaming manda em resolução cheia) |
| `WS` | `/party/{sala}` | assistir juntos: `join`, `state` (`paused`, `time` em ms), `avatar` e reações, sincronizados entre os membros |
| `GET` | `/party/info` | endereços do serviço na rede (para o convite) e se ele serve o app |
| `POST` | `/sprites` | `{ mediaUrl, key, duration }` → monta em segundo plano folhas com os quadros do vídeo inteiro |
| `GET` | `/sprites/{id}` · `/sprites/{id}/sprites.vtt` · `/sprites/{id}/{n}.jpg` | andamento, índice WebVTT (`#xywh=`) e folhas 10x10 |
| `GET` | `/human/manifest.json`, `/human/subtitles/...` | addon de legendas feitas por pessoas (sem IA) |
| `GET` | `/human/list?id=...&hash=&size=&filename=&duration_ms=` | a mesma lista, para o app |
| `GET` | `/human/sub/{key}.srt` | baixa uma dessas legendas |
| `GET` | `/speech?media=...&duration_ms=` | fala em 12 trechos de 30 s do vídeo: `{windows: [{start, bins, runs: [[de, até], ...]}]}` em blocos de 20 ms |
| `GET` `POST` | `/sync/{conta}` | sincronização: `GET` devolve `{entries}`; `POST {changes: {chave: {value, updatedAt}}}` junta (o mais recente vence; `value: null` apaga) |
| `POST` | `/xray/faces` | `{ url, time (ms), cast: [{actor, photo}] }` → rostos do quadro com o índice do ator em `cast` (ou `null` quando não dá para ter certeza) e a caixa em frações do quadro; `GET /xray/info` diz se os modelos estão instalados |
| `GET` | `/app/` | o app web (só com `SUBGEN_WEB_DIR`): o link do convite do Assistir juntos abre por aqui |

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
| `SUBGEN_WEB_DIR` | (vazio) pasta `build` do `stremio-web`; com ela, o serviço serve o app em `/app/` para os convites |

## Testes

```bat
.venv\Scripts\pip install pytest
.venv\Scripts\python -m pytest
```

## Avisos

- O serviço escuta na rede local (para a TV alcançar) e baixa o áudio de qualquer URL que receber. Não exponha a porta 7861 para a internet.
- Para torrents, o áudio vem do servidor de streaming do Stremio; o arquivo inteiro é lido uma vez.

## Legal

Quando o player envia a duração em milissegundos (`duration_ms`), o Subgen oculta legendas sem falas durante o vídeo ou com três ou mais falas iniciadas mais de 30 segundos após o fim. Créditos e silêncio podem fazer a última fala terminar antes do vídeo. Legendas geradas para outro hash ou com diferença de duração superior a 30 segundos também ficam de fora. Sem duração, o serviço mantém a busca por arquivo e edição.

Projeto não oficial, sem ligação com a Stremio. A transcrição, a tradução e o X-Ray rodam no seu PC e só processam o que você pede. O que sai do PC: o nome, o hash e o ID do que está passando vão para os sites de legendas (`/human`) e para as bases de abertura (`/segments`), e as fotos do elenco do X-Ray são baixadas de onde o app indicar.

## Licença

MIT.

## Créditos

- [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (MIT) e [Whisper](https://github.com/openai/whisper) da OpenAI (MIT)
- [Ollama](https://ollama.com) (MIT) e o modelo [Gemma](https://ai.google.dev/gemma), sujeito aos termos de uso do Google
- [FastAPI](https://fastapi.tiangolo.com), [FFmpeg](https://ffmpeg.org)
- X-Ray: [OpenCV](https://opencv.org) (Apache-2.0) com os modelos do [OpenCV Zoo](https://github.com/opencv/opencv_zoo) YuNet (MIT) e SFace (Apache-2.0); baixe com `fetch-xray-models.bat`

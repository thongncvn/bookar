# bookar

Upload an ebook (EPUB or PDF), browse its table of contents, get **key takeaways** or a **summary** of any chapter in Vietnamese, and listen to it read aloud.

1. **Convert**: an LLM agent ([pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) running DeepSeek) writes and runs a conversion script that turns the book into a TOC tree plus one plain-text file per item. Its tools only act inside a locked-down Docker container (no network, read-only filesystem, all capabilities dropped, only the book's directory mounted).
2. **Generate**: pick a TOC item and DeepSeek writes the takeaways or summary of that item and everything under it. Long items are summarized part by part, then combined.
3. **Speak**: the text is streamed to a text-to-speech server and played in the browser while it is being made. You can also download it as an MP3, or let it read item after item on its own.

Everything is content-addressed under `data/`, so the same book, the same text with the same prompt and model, and the same audio are never made twice.

The web UI and the generated text are in Vietnamese. The book can be in any language.

## Requirements

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- [pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) (found on `PATH`, at `~/.pi/agent/bin/pi`, or set `BOOKAR_PI`)
- A [DeepSeek](https://platform.deepseek.com/) API key
- Docker (the `bookar-sandbox` image is built from `sandbox/Dockerfile` on first use)
- ffmpeg (for MP3 download)
- A TTS server with an OpenAI-style `POST /v1/audio/speech` endpoint that can return raw 24 kHz PCM, plus `GET /health` (only needed for reading aloud)

## Run

```sh
s/run
```

This serves the app on your Tailscale IP if you have one, otherwise on `127.0.0.1`, port 47214. Open it, go to **⚙ Cài đặt** (Settings), enter your DeepSeek API key, then upload a book.

> [!WARNING]
> bookar has **no authentication**. Anyone who can reach the port can upload files, spend your DeepSeek credit and read everything you have converted. Run it only on localhost or a private network.

### Environment

| Variable | Default | |
|---|---|---|
| `HOST`, `PORT` | Tailscale IP or `127.0.0.1`, `47214` | where to listen |
| `DEEPSEEK_API_KEY` | | used when no key is saved in Settings |
| `BOOKAR_DATA` | `./data` | books, outputs, audio, settings |
| `BOOKAR_PI` | `pi` on `PATH` | path to the pi binary |
| `VITTS_URL` | `http://127.0.0.1:47213` | TTS server |
| `VITTS_VOICE` | `Thiền Tâm Đức` | voice name sent to the TTS server |
| `VITTS_API_KEY` | | sent as `Authorization: Bearer …` |

The API key saved in Settings is stored in `data/settings.json` (mode 600).

## Layout

```
bookar/app.py         FastAPI server: upload, convert, generate, speech
bookar/pi_sandbox.ts  pi extension: read/write/edit/bash tools that run inside the sandbox container
prompts/              convert.md (agent instructions), summary.md, takeaways.md
sandbox/Dockerfile    the convert sandbox: Python, PyMuPDF, BeautifulSoup, lxml, poppler
static/index.html     the web UI
scene/index.html      an animated 3D explainer of how bookar works (serve with s/3d)
```

## License

[MIT](LICENSE)

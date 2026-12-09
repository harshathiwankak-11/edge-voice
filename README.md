# edge-voice

A tiny local text-to-speech server with an OpenAI-style API, built on Microsoft Edge's
free neural voices (via the [`edge-tts`](https://github.com/rany2/edge-tts) package).

I made it so voice-agent tools like [VoiceMode](https://github.com/mbailey/voicemode)
start talking about a second after a reply, on a laptop that can't run local TTS models.
The free cloud voices I tried took 4–10 seconds before the first word. On my Windows laptop
over home internet, edge-voice's first audio typically arrives in **about 0.8–0.9 seconds**
(median of my tests). When Microsoft's service is having a bad moment, some replies still take
several seconds. Your numbers will vary with your connection.

## How it gets fast

- **Phrase splitting:** Edge sends no audio until it has synthesized a whole sentence, so long
  opening sentences mean long silences. Replies are split into short phrases. The first phrase
  is spoken right away while later phrases are synthesized in parallel and played in order.
- **Hedged first request:** if the first phrase has no audio after 1.5 s, a backup request is
  raced against it. A fast failure is retried once.
- **Short timeouts:** a connection that goes quiet for 8 s is dropped and retried, instead of
  `edge-tts`'s default 60 s wait.
- **Silence capping:** Edge pads every phrase with up to ~1.3 s of silence. In PCM/WAV output,
  long pauses are trimmed to at most 0.32 s, without ever delaying speech.
- **Warm-up:** the first Edge connection in a new process is slow, so one is made at startup.

## Requirements

- Python 3.10+
- Internet access (Edge voices are a Microsoft online service)
- [ffmpeg](https://ffmpeg.org/) on your PATH, only for `pcm` and `wav` output.
  On Windows: `winget install Gyan.FFmpeg`

## Install and run

```bash
git clone https://github.com/harshathiwankak-11/edge-voice
cd edge-voice
pip install -r requirements.txt
python server.py
```

It listens on `http://127.0.0.1:5055` (this computer only). Set `EDGE_VOICE_PORT` to change
the port. Logs go to `server.log` next to `server.py`.

Quick test:

```bash
curl http://127.0.0.1:5055/v1/audio/speech \
  -H "Content-Type: application/json" \
  -d '{"input": "Hello! This is edge-voice.", "voice": "onyx"}' \
  -o hello.mp3
```

## API

| Endpoint | What it does |
| --- | --- |
| `POST /v1/audio/speech` | Body: `{"input": "...", "voice": "onyx", "response_format": "mp3" \| "pcm" \| "wav", "speed": 1.0}` |
| `GET /v1/models` | A small model list, for clients that check it |
| `GET /health` | Returns `ok` |

- `mp3` and `pcm` are streamed as they are generated. `wav` is returned whole.
- `pcm` is raw 16-bit mono at 24 kHz.
- `speed` is clamped to 0.5–2.0.
- The `model` field and any API key are ignored.

## Voices

OpenAI-style voice names map to Edge voices:

| Name | Edge voice |
| --- | --- |
| `onyx` (default) | en-US-AndrewMultilingualNeural |
| `echo` | en-US-BrianMultilingualNeural |
| `fable` | en-GB-RyanNeural |
| `alloy` | en-US-JennyNeural |
| `nova` | en-US-AvaMultilingualNeural |
| `shimmer` | en-US-EmmaMultilingualNeural |

Kokoro-style names map by prefix: `af_*`, `am_*`, `bf_*` and `bm_*`. You can also pass any Edge
voice id ending in `Neural` directly, e.g. `en-AU-NatashaNeural`. List them with
`edge-tts --list-voices`. Edit `VOICES` in `server.py` to change the mapping.

## Use with VoiceMode

VoiceMode only accepts OpenAI or Kokoro voice names, which is why those names are mapped above.
Add these to `~/.voicemode/voicemode.env`:

```
VOICEMODE_TTS_BASE_URLS=http://127.0.0.1:5055/v1
VOICEMODE_TTS_AUDIO_FORMAT=pcm
VOICEMODE_STREAMING_ENABLED=true
VOICEMODE_VOICES=onyx
```

You can list a second TTS URL after the first, separated by a comma, as a fallback.

## Start at login (Windows, optional)

Press Win+R, type `shell:startup`, and in that folder create a shortcut to:

```
pythonw.exe "C:\path\to\edge-voice\server.py"
```

`pythonw` runs it without a console window. If a copy is already running on the port, a new
one exits quietly.

## Notes

- No authentication: it only listens on 127.0.0.1, so keep it that way.
- Not affiliated with Microsoft or OpenAI. `edge-tts` uses Microsoft Edge's online Read Aloud
  service; use it in line with Microsoft's terms.
- Built with help from [Claude Code](https://claude.com/claude-code).

## License

MIT

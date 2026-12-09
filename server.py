"""Edge Voice: a tiny local text-to-speech server with an OpenAI-style API.

Uses Microsoft Edge neural voices (the free `edge-tts` package) and streams audio
as it is generated, so a voice app (VoiceMode) can start talking in about a second.

  POST /v1/audio/speech   {"input": "...", "voice": "onyx", "response_format": "pcm|mp3|wav", "speed": 1.0}
  GET  /v1/models         model list (for clients that probe it)
  GET  /health            "ok"

Listens on 127.0.0.1 only (port 5055, or set EDGE_VOICE_PORT). Logs to server.log
next to this file. To change how a voice name sounds, edit VOICES below and restart.
"""
import asyncio
import logging
import os
import re
import shutil
import socket
import struct
import sys
import time
from array import array

import edge_tts
from aiohttp import web

HOST = "127.0.0.1"
PORT = int(os.environ.get("EDGE_VOICE_PORT", "5055"))
HERE = os.path.dirname(os.path.abspath(__file__))
FFMPEG = shutil.which("ffmpeg")
SAMPLE_RATE = 24000  # Edge voices are 24 kHz mono; VoiceMode plays PCM at 24 kHz.

# OpenAI-style voice names (what VoiceMode sends) -> Edge neural voices.
VOICES = {
    "onyx": "en-US-AndrewMultilingualNeural",   # warm, confident male
    "echo": "en-US-BrianMultilingualNeural",    # relaxed male
    "fable": "en-GB-RyanNeural",                # British male
    "alloy": "en-US-JennyNeural",               # friendly female
    "nova": "en-US-AvaMultilingualNeural",      # bright female
    "shimmer": "en-US-EmmaMultilingualNeural",  # soft female
}
# Kokoro-style names (af_*, am_*, bf_*, bm_*) by prefix.
PREFIX_VOICES = {
    "af_": "en-US-AvaMultilingualNeural",
    "am_": "en-US-AndrewMultilingualNeural",
    "bf_": "en-GB-SoniaNeural",
    "bm_": "en-GB-RyanNeural",
}
DEFAULT_VOICE = "en-US-AndrewMultilingualNeural"

logging.basicConfig(
    filename=os.path.join(HERE, "server.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("edge-voice")


def edge_voice(name):
    n = (name or "").strip()
    if n.endswith("Neural"):
        return n  # already an Edge voice id
    key = n.lower()
    if key in VOICES:
        return VOICES[key]
    for prefix, voice in PREFIX_VOICES.items():
        if key.startswith(prefix):
            return voice
    return DEFAULT_VOICE


def rate_for(speed):
    try:
        s = float(speed)
    except (TypeError, ValueError):
        s = 1.0
    s = min(max(s, 0.5), 2.0)
    return f"{round((s - 1) * 100):+d}%"


def error(status, message):
    return web.json_response({"error": {"message": message, "type": "server_error"}}, status=status)


def wav_header(n_bytes):
    return b"RIFF" + struct.pack("<I", 36 + n_bytes) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16
    ) + b"data" + struct.pack("<I", n_bytes)


# edge-tts waits up to 60 s for a stalled connection by default; give up sooner so
# the retry / backup request below can take over.
CONNECT_TIMEOUT = 5   # seconds to open the connection
RECEIVE_TIMEOUT = 8   # seconds of silence from Edge before giving up on a request


async def mp3_chunks(text, voice, rate):
    comm = edge_tts.Communicate(text, voice, rate=rate,
                                connect_timeout=CONNECT_TIMEOUT, receive_timeout=RECEIVE_TIMEOUT)
    async for chunk in comm.stream():
        if chunk["type"] == "audio" and chunk["data"]:
            yield chunk["data"]


# Edge sends no audio until it has synthesized the whole first sentence, so a long
# opening sentence means a long silence. Replies are split into short phrases: the
# first phrase is spoken at once while the rest are synthesized in the background.
SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
CLAUSE_BREAK = re.compile(r"[,;:—–]\s")
FIRST_MAX = 60       # characters in the first phrase (keeps first audio quick)
LATER_MAX = 180      # characters in later phrases
PARALLEL = 3         # Edge connections at once
HEDGE_AFTER = 1.5    # seconds before a second, backup request for the first phrase


def split_text(text):
    pieces = []
    for s in (p.strip() for p in SENTENCE_END.split(text)):
        if not s:
            continue
        limit = FIRST_MAX if not pieces else LATER_MAX
        while len(s) > limit:
            cuts = [m.end() for m in CLAUSE_BREAK.finditer(s[: limit + 1]) if m.end() >= 12]
            cut = cuts[-1] if cuts else s.rfind(" ", 12, limit + 1)
            if cut <= 0:
                break
            pieces.append(s[:cut].strip())
            s = s[cut:].strip()
            limit = LATER_MAX
        if s:
            pieces.append(s)
    return pieces or [text]


async def pump(gen, queue):
    """Copy an audio generator into a queue, ending with None (done) or the exception."""
    try:
        async for data in gen:
            await queue.put(data)
        await queue.put(None)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        await queue.put(e)
    finally:
        await gen.aclose()


async def retrying(text, voice, rate):
    for attempt in range(2):
        got = False
        try:
            async for data in mp3_chunks(text, voice, rate):
                got = True
                yield data
            return
        except Exception:
            if got or attempt:
                raise
            log.info("retrying phrase after an Edge error")


async def hedged(text, voice, rate):
    """Start one request; if no audio within HEDGE_AFTER, race a second one. First to answer wins."""
    attempts = []

    def start():
        q = asyncio.Queue()
        attempts.append((asyncio.create_task(pump(mp3_chunks(text, voice, rate), q)), q))
        return asyncio.create_task(q.get()), attempts[-1]

    getters = dict([start()])
    done, _ = await asyncio.wait(set(getters), timeout=HEDGE_AFTER)
    if not done:
        g, a = start()
        getters[g] = a
        log.info("first phrase slow; sent a backup request")
    winner, first_item, last, pending = None, None, None, set(getters)
    try:
        while winner is None:
            if not pending:
                if len(attempts) >= 2:  # both attempts failed or were empty
                    if isinstance(last, Exception):
                        raise last
                    return
                g, a = start()  # first attempt failed fast: retry once
                getters[g] = a
                pending = {g}
                log.info("first phrase failed; retrying")
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for g in done:
                item = g.result()
                if item is not None and not isinstance(item, Exception):
                    winner, first_item = getters[g], item
                    break
                last = item
    finally:
        for g in pending:
            g.cancel()
        for task, q in attempts:
            if winner is None or task is not winner[0]:
                task.cancel()
    yield first_item
    task, q = winner
    while True:
        item = await q.get()
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item


async def edge_stream(text, voice, rate):
    """MP3 audio for the whole text: phrases synthesized in parallel, played in order."""
    pieces = split_text(text)
    sem = asyncio.Semaphore(PARALLEL)
    queues = [asyncio.Queue() for _ in pieces]

    async def produce(i):
        async with sem:
            gen = hedged(pieces[0], voice, rate) if i == 0 else retrying(pieces[i], voice, rate)
            await pump(gen, queues[i])

    tasks = [asyncio.create_task(produce(i)) for i in range(len(pieces))]
    try:
        for q in queues:
            while True:
                item = await q.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
    finally:
        for t in tasks:
            t.cancel()


SILENCE_PEAK = 300                    # samples quieter than this (about -40 dB) count as silence
FRAME_BYTES = 480                     # 10 ms of 16-bit mono audio at 24 kHz
MAX_PAUSE_BYTES = int(0.32 * SAMPLE_RATE) * 2   # longest pause kept (between phrases too)
PRE_ROLL_BYTES = FRAME_BYTES * 3      # 30 ms kept before the first word


def frame_silent(frame):
    a = array("h")
    a.frombytes(frame)
    return max(a) < SILENCE_PEAK and -min(a) < SILENCE_PEAK


class SilenceCapper:
    """Streams PCM through, trimming leading/trailing silence and capping long pauses.

    Edge pads every phrase with silence (up to ~1.3 s at the end), which would leave
    long gaps between phrases. Silence is held back and only released, capped, when
    speech resumes, so speech itself is never delayed.
    """

    def __init__(self):
        self.partial = b""
        self.held = bytearray()
        self.started = False

    def feed(self, data):
        data = self.partial + data
        n = len(data) - len(data) % FRAME_BYTES
        self.partial = data[n:]
        out = bytearray()
        for i in range(0, n, FRAME_BYTES):
            frame = data[i:i + FRAME_BYTES]
            if frame_silent(frame):
                if not self.started:
                    self.held = (self.held + frame)[-PRE_ROLL_BYTES:]
                elif len(self.held) < MAX_PAUSE_BYTES:
                    self.held += frame
            else:
                out += self.held
                self.held.clear()
                self.started = True
                out += frame
        return bytes(out)


async def pcm_chunks(text, voice, rate, timing=None):
    """Decode Edge's MP3 stream to raw 16-bit PCM on the fly with ffmpeg."""
    timing = timing if timing is not None else {}
    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
        "-f", "mp3", "-i", "pipe:0",
        "-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
        "-flush_packets", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )

    async def feed():
        try:
            async for data in edge_stream(text, voice, rate):
                timing.setdefault("edge_first", time.perf_counter() - t0)
                proc.stdin.write(data)
                await proc.stdin.drain()
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    feeder = asyncio.create_task(feed())
    capper = SilenceCapper()
    try:
        while True:
            data = await proc.stdout.read(4800)  # 0.1 s of audio
            if not data:
                break
            data = capper.feed(data)
            if data:
                yield data
        await feeder  # surfaces an Edge error if nothing was produced
    finally:
        if not feeder.done():
            feeder.cancel()
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


async def speech(request):
    try:
        body = await request.json()
    except Exception:
        return error(400, "Invalid JSON body")
    text = str(body.get("input") or "").strip()
    if not text:
        return error(400, "`input` is required")
    voice = edge_voice(body.get("voice"))
    rate = rate_for(body.get("speed", 1.0))
    fmt = str(body.get("response_format") or "mp3").lower()
    if fmt not in ("mp3", "pcm", "wav"):
        return error(400, f"Unsupported response_format '{fmt}' (use mp3, pcm or wav)")
    if fmt != "mp3" and not FFMPEG:
        return error(500, "ffmpeg not found on PATH (needed for pcm/wav)")

    started = time.perf_counter()
    timing = {}
    gen = edge_stream(text, voice, rate) if fmt == "mp3" else pcm_chunks(text, voice, rate, timing)
    log.info("request fmt=%s voice=%s rate=%s keys=%s", fmt, voice, rate, sorted(k for k in body if k != "input"))

    if fmt == "wav":
        try:
            pcm = b"".join([c async for c in gen])
        except Exception as e:
            log.warning("edge-tts failed: %s", e)
            return error(502, f"Edge voice failed: {e}")
        if not pcm:
            return error(502, "Edge voice returned no audio")
        log.info("wav voice=%s chars=%d %.2fs", voice, len(text), time.perf_counter() - started)
        return web.Response(body=wav_header(len(pcm)) + pcm, content_type="audio/wav")

    # Streamed mp3 / pcm: hold the response until the first audio arrives, so
    # an upstream failure can still be reported as an error status.
    try:
        first = await gen.__anext__()
    except StopAsyncIteration:
        return error(502, "Edge voice returned no audio")
    except Exception as e:
        log.warning("edge-tts failed: %s", e)
        return error(502, f"Edge voice failed: {e}")

    resp = web.StreamResponse(headers={"Content-Type": "audio/mpeg" if fmt == "mp3" else "audio/pcm"})
    await resp.prepare(request)
    first_at = time.perf_counter() - started
    await resp.write(first)
    try:
        async for data in gen:
            await resp.write(data)
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception as e:
        log.warning("stream ended early: %s", e)
    await resp.write_eof()
    log.info("%s voice=%s chars=%d edge-first=%s first-audio=%.2fs total=%.2fs", fmt, voice, len(text),
             f"{timing['edge_first']:.2f}s" if "edge_first" in timing else "-", first_at, time.perf_counter() - started)
    return resp


async def models(_request):
    return web.json_response({"object": "list", "data": [{"id": "tts-1", "object": "model"}, {"id": "edge", "object": "model"}]})


async def health(_request):
    return web.Response(text="ok")


def port_in_use():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((HOST, PORT)) == 0


def main():
    if port_in_use():
        log.info("port %d already in use; another copy is probably running. Exiting.", PORT)
        sys.exit(0)
    app = web.Application()

    async def warm_up(_app):
        # The first Edge request in a new process is slow (connection setup); do it now,
        # in the background, so the first real reply starts quickly.
        async def run():
            try:
                async for _ in mp3_chunks("Ready.", DEFAULT_VOICE, "+0%"):
                    pass
                log.info("warm-up done")
            except Exception as e:
                log.info("warm-up failed: %s", e)
        _app["warm_up"] = asyncio.create_task(run())

    app.on_startup.append(warm_up)
    app.router.add_post("/v1/audio/speech", speech)
    app.router.add_post("/audio/speech", speech)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/health", health)
    log.info("Edge Voice listening on http://%s:%d (ffmpeg: %s)", HOST, PORT, FFMPEG or "missing")
    web.run_app(app, host=HOST, port=PORT, print=None, access_log=None)


if __name__ == "__main__":
    main()

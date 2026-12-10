"""claub-stt: Whisper speech recognition for Claub's dictation, one HTTP endpoint on the claub network.

``POST /v1/transcribe?prompt=...`` takes raw 16 kHz mono 16-bit little-endian PCM (at most
``MAX_SECONDS``) and answers ``{"text": ...}``. ``prompt`` (optional) is Whisper's initial prompt:
the words to expect and the text that came before. With ``words=1`` the answer also has
``words``, each ``{"word", "start", "end"}`` (seconds into the audio; the same model, a little more
work), which Claub uses to put a dictation's marks (a photo taken mid-sentence) between the words. ``GET /healthz`` answers 200 once the model is
loaded. Requests are recognized one at a time (one model, ``STT_THREADS`` CPU threads each).

Nothing is kept and no speech content is logged (Claub AGENTS.md, "No speech content in logs"):
only durations, lengths and timings. See README.md.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np

log = logging.getLogger("claub-stt")

SAMPLE_RATE = 16000
MAX_SECONDS = 120
MODEL = os.environ.get("STT_MODEL", "mobiuslabsgmbh/faster-whisper-large-v3-turbo")
# Pinned: a new upload of the model is a deliberate change.
REVISION = os.environ.get("STT_REVISION", "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf")
THREADS = int(os.environ.get("STT_THREADS", "6"))
BEAM = int(os.environ.get("STT_BEAM", "5"))
PORT = int(os.environ.get("STT_PORT", "10302"))


class Recognizer:
    """The loaded model behind a lock: one recognition at a time."""

    def __init__(self, model) -> None:
        self._model = model
        self._lock = threading.Lock()

    def transcribe(self, pcm: bytes, prompt: str | None, words: bool = False) -> dict:
        """``{"text"}``, and with *words* each word's ``{"word", "start", "end"}`` in seconds."""
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        with self._lock:
            extra = {"word_timestamps": True} if words else {}
            segments, _ = self._model.transcribe(
                audio, language="en", beam_size=BEAM, initial_prompt=prompt or None,
                vad_filter=True, condition_on_previous_text=True, **extra)
            segments = list(segments)
            result: dict = {"text": " ".join(s.text.strip() for s in segments).strip()}
            if words:
                result["words"] = [
                    {"word": w.word.strip(), "start": round(float(w.start), 3), "end": round(float(w.end), 3)}
                    for s in segments for w in (getattr(s, "words", None) or []) if w.word.strip()
                ]
            return result


def load() -> Recognizer:
    from faster_whisper import WhisperModel  # noqa: PLC0415 (slow import; tests pass their own model)
    from huggingface_hub import snapshot_download  # noqa: PLC0415

    started = time.monotonic()
    path = snapshot_download(MODEL, revision=REVISION)
    model = WhisperModel(path, device="cpu", compute_type="int8", cpu_threads=THREADS)
    log.info("Loaded %s@%s in %.1f s (%d threads, beam %d)", MODEL, REVISION[:8], time.monotonic() - started,
             THREADS, BEAM)
    return Recognizer(model)


def make_handler(state: dict):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:  # the default logs every request line, queries included
            pass

        def _reply(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if urlsplit(self.path).path != "/healthz":
                return self._reply(404, {"error": "not_found"})
            if state.get("recognizer") is None:
                return self._reply(503, {"error": "loading"})
            self._reply(200, {"ok": True, "model": MODEL})

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            if url.path != "/v1/transcribe":
                return self._reply(404, {"error": "not_found"})
            length = int(self.headers.get("Content-Length") or 0)
            pcm = self.rfile.read(length)  # read even what is refused, so the client hears why
            if length % 2 or length > MAX_SECONDS * SAMPLE_RATE * 2:
                return self._reply(413 if length % 2 == 0 else 400, {"error": "bad_audio"})
            recognizer = state.get("recognizer")
            if recognizer is None:
                return self._reply(503, {"error": "loading"})
            query = parse_qs(url.query)
            prompt = (query.get("prompt") or [""])[0]
            words = (query.get("words") or [""])[0] == "1"
            started = time.monotonic()
            try:
                result = recognizer.transcribe(pcm, prompt, words)
            except Exception as exc:
                log.error("Recognition failed: %s", type(exc).__name__)
                return self._reply(500, {"error": "recognition_failed"})
            log.info("Heard %.1f s in %.1f s: %d chars", length / 2 / SAMPLE_RATE, time.monotonic() - started,
                     len(result["text"]))
            self._reply(200, result)

    return Handler


def serve(state: dict, port: int = PORT) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(state))
    server.daemon_threads = True
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    state: dict = {}
    server = serve(state)
    # Healthz answers 503 while the model downloads (first start) and loads.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["recognizer"] = load()
    log.info("Listening on :%d", PORT)
    threading.Event().wait()


if __name__ == "__main__":
    main()

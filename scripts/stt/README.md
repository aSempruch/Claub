# claub-stt

Whisper speech recognition for the app's dictation (`WS /app/v2/dictate`, `bot/src/claude_assistant/dictation.py`)
when the speech server's own dictation (`CLAUB_DICTATION_SERVER_URL`, flash-voice-server's `/v1/dictate`, Whisper on the
Mac Mini's GPU, used first since 2026-12-16) is unreachable or fails: Claub then hears the whole dictation here.
Dictation is sent without being read, so it uses the most accurate model that runs well here rather than the live
streaming recognizer calls use (Nemotron on the Mac Mini's flash-voice-server).

- **Model:** `mobiuslabsgmbh/faster-whisper-large-v3-turbo` (CTranslate2), pinned to a revision in `server.py`,
  loaded int8 on the CPU with 6 threads, beam search 5, English, Silero VAD on. About 2 GB of memory, resident.
- **API:** `POST /v1/transcribe?prompt=…` with raw 16 kHz mono 16-bit little-endian PCM (at most 120 s) answers
  `{"text": …}`; `prompt` is Whisper's initial prompt (Claub sends the words to expect, then the text before the
  segment). With `words=1` the answer also has `words`, each `{"word", "start", "end"}` in seconds (word timestamps
  from the same model; Claub asks only for a segment holding a dictation mark, to place a photo between the words).
  `GET /healthz` is 200 once the model is loaded (503 while it downloads and loads). One recognition at a
  time; a request whose client has gone is still recognized (a decode cannot be stopped), which is why Claub keeps
  at most one speculative request per dictation in flight (Claub sends a dictation's open segment ahead at a 0.7 s
  pause, and its closed segments as the user goes on: `dictation.py`, "Speculative recognition").
- **Privacy:** no audio is kept and nothing it hears is logged (request lines are not logged at all, since the
  prompt carries earlier text): only durations, lengths and timings.

## Where it runs

On Homelab, as the `stt` service of the `claub-link` stack (`/mnt/vol2/docker/claub/link/compose.yaml`), on the
`claub` network only (alias `stt`, no published port). The instances reach it as `CLAUB_DICTATION_STT_URL=http://stt:10302`.
The image `claub-stt:latest` is built by `shared/deploy.sh` from `docker/stt/Dockerfile` (repo root context);
the model downloads into `link/stt-models/` on first start (about 1.6 GB). Measured on the playground (same i7-10700):
a 17 s clip in about 6 s.

## Developing

```
cd scripts/stt && uv run pytest -q          # the HTTP surface, with a stand-in model
docker build -f docker/stt/Dockerfile -t claub-stt:dev .   # from the repo root
docker run --rm -p 127.0.0.1:10302:10302 -v ~/.cache/huggingface:/models claub-stt:dev
curl --data-binary @clip.pcm 'localhost:10302/v1/transcribe?prompt=Claub,%20Homelab.'
```

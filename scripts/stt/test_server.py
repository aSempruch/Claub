"""claub-stt's HTTP surface, with a stand-in for the model."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

import server


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def transcribe(self, audio, **kwargs):
        self.calls.append({"seconds": len(audio) / 16000, **kwargs})
        words = [SimpleNamespace(word=" hello", start=0.1, end=0.4)], [SimpleNamespace(word=" world", start=0.5, end=0.9)]
        return iter([SimpleNamespace(text=" hello ", words=words[0]), SimpleNamespace(text="world ", words=words[1])]), None


@pytest.fixture
def stt():
    state: dict = {}
    httpd = server.serve(state, port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield state, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def call(url: str, data: bytes | None = None) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_health_waits_for_the_model(stt) -> None:
    state, base = stt
    assert call(base + "/healthz")[0] == 503
    state["recognizer"] = server.Recognizer(FakeModel())
    assert call(base + "/healthz") == (200, {"ok": True, "model": server.MODEL})


def test_transcribe_passes_the_audio_and_prompt(stt) -> None:
    state, base = stt
    model = FakeModel()
    state["recognizer"] = server.Recognizer(model)
    status, body = call(base + "/v1/transcribe?prompt=Claub%2C%20Homelab", bytes(32000))
    assert (status, body) == (200, {"text": "hello world"})
    assert model.calls[0]["seconds"] == 1.0
    assert model.calls[0]["initial_prompt"] == "Claub, Homelab"
    assert model.calls[0]["language"] == "en"


def test_bad_audio_and_loading_are_refused(stt) -> None:
    state, base = stt
    assert call(base + "/v1/transcribe", bytes(3))[0] == 400
    assert call(base + "/v1/transcribe", bytes(10))[0] == 503
    state["recognizer"] = server.Recognizer(FakeModel())
    assert call(base + "/v1/transcribe", bytes(server.MAX_SECONDS * 32000 + 2))[0] == 413


def test_words_come_with_their_times_only_when_asked(stt) -> None:
    state, base = stt
    model = FakeModel()
    state["recognizer"] = server.Recognizer(model)
    status, body = call(base + "/v1/transcribe?words=1", bytes(32000))
    assert status == 200
    assert body == {"text": "hello world", "words": [
        {"word": "hello", "start": 0.1, "end": 0.4}, {"word": "world", "start": 0.5, "end": 0.9}]}
    assert model.calls[0]["word_timestamps"] is True
    assert call(base + "/v1/transcribe", bytes(32000)) == (200, {"text": "hello world"})
    assert "word_timestamps" not in model.calls[1]

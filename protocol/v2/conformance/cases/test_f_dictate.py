"""Group F: dictation (`/dictate`): speech in, its transcript out, nothing asked or stored."""
import json
import math
import struct
import time

import pytest
from websockets.exceptions import ConnectionClosed

from client import Client, validate


def speech(frames: int = 12) -> list[bytes]:
    """20 ms frames (16 kHz mono) of a loud 440 Hz tone."""
    return [struct.pack("<320h", *(int(8000 * math.sin(2 * math.pi * 440 * (f * 320 + i) / 16000))
                                   for i in range(320))) for f in range(frames)]


def dictate(client: Client, *, frames: int = 12, pause: int = 0, path: str = "/dictate") -> list[dict]:
    """One dictation: speech, an optional pause of silent frames and more speech, then `end`; the frames back."""
    ws = client.socket(path)
    out: list[dict] = []
    try:
        for frame in speech(frames):
            ws.send(frame)
        if pause:
            for _ in range(pause):
                ws.send(bytes(640))
            for frame in speech(frames):
                ws.send(frame)
        ws.send(json.dumps({"type": "end"}))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                data = ws.recv(timeout=max(0.01, deadline - time.monotonic()))
            except ConnectionClosed:
                break
            assert isinstance(data, str), "dictation sends no audio"
            frame = json.loads(data)
            validate("DictateFrame", frame, f"/dictate frame {frame.get('type')}")
            if frame["type"] != "received":
                out.append(frame)
    finally:
        ws.close()
    return out


def conversations(client: Client) -> list[str]:
    return sorted(c["id"] for c in client.sync()["conversations"])


@pytest.mark.needs("dictate")
def test_dictation_gives_the_transcript_and_stores_nothing(client: Client) -> None:
    assert "dictate" in client.sync()["server"]["capabilities"]
    client.test("POST", "/voice", {"transcript": "remind me to buy milk"}, expect=200)
    before = conversations(client)
    frames = dictate(client, pause=100)  # two seconds of silence do not end it
    assert frames[-1] == {"type": "final", "text": "remind me to buy milk"}
    assert all(f["type"] == "partial" for f in frames[:-1])
    assert conversations(client) == before


@pytest.mark.needs("dictate")
def test_nothing_heard_ends_no_speech(client: Client) -> None:
    assert dictate(client, frames=0) == [{"type": "ended", "reason": "no_speech"}]


@pytest.mark.needs("dictate_resume")
def test_a_named_dictation_carries_on_after_its_socket_drops(client: Client) -> None:
    assert "dictate_resume" in client.sync()["server"]["capabilities"]
    client.test("POST", "/voice", {"transcript": "remind me to buy milk"}, expect=200)
    ws = client.socket("/dictate?dictation=conf-1")
    for frame in speech(12):
        ws.send(frame)
    time.sleep(0.2)
    ws.close()  # dropped before `end`: what it heard is kept
    frames = dictate(client, frames=0, path="/dictate?dictation=conf-1")
    assert frames[-1] == {"type": "final", "text": "remind me to buy milk"}


@pytest.mark.needs("dictate_resume")
def test_a_named_dictation_gives_its_final_to_a_socket_that_missed_it(client: Client) -> None:
    client.test("POST", "/voice", {"transcript": "remind me to buy milk"}, expect=200)
    ws = client.socket("/dictate?dictation=conf-2")
    for frame in speech(12):
        ws.send(frame)
    ws.send(json.dumps({"type": "end"}))
    ws.close()  # gone before the final came
    frames = dictate(client, frames=0, path="/dictate?dictation=conf-2")
    assert frames[-1] == {"type": "final", "text": "remind me to buy milk"}


@pytest.mark.needs("dictate")
def test_without_a_name_a_dropped_dictation_is_gone(client: Client) -> None:
    ws = client.socket("/dictate")
    for frame in speech(12):
        ws.send(frame)
    ws.close()
    assert dictate(client, frames=0) == [{"type": "ended", "reason": "no_speech"}]


@pytest.mark.needs("dictate_resume")
def test_a_resumed_socket_is_told_first_how_many_frames_came(client: Client) -> None:
    def received(ws, want: int) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            frame = json.loads(ws.recv(timeout=10))
            if frame["type"] == "received" and frame["count"] == want:
                return
        raise AssertionError(f"never received {want}")

    ws = client.socket("/dictate?dictation=conf-3")
    assert json.loads(ws.recv(timeout=10)) == {"type": "received", "count": 0}
    for frame in speech(9):
        ws.send(frame)
    ws.send(json.dumps({"type": "mark", "name": "a.jpg"}))
    received(ws, 10)
    ws.close()
    ws = client.socket("/dictate?dictation=conf-3")
    first = json.loads(ws.recv(timeout=10))
    validate("DictateFrame", first, "/dictate received")
    assert first == {"type": "received", "count": 10}
    for frame in speech(3):
        ws.send(frame)
    ws.send(json.dumps({"type": "end"}))
    received(ws, 13)
    ws.close()

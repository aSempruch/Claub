"""Group I: a running background task's live view (2.51)."""
import pytest

from client import Client, top_level, validate


@pytest.mark.needs("background_switch", "background_view_switch", "send")
def test_a_running_task_shows_what_it_does_until_it_ends(client: Client) -> None:
    cid = client.start("call them", top_level(client.sync())[0]["id"])["conversation"]["id"]
    task = {"id": "b1", "description": "Phone call to Tony's", "kind": "phone_call", "started_at": 1.0}
    client.test("POST", "/background", {"conversation_id": cid, "tasks": [task]}, expect=200)
    view = {"status": "On the line", "items": [], "running": [], "output": None,
            "lines": [{"speaker": "them", "text": "Hello?", "at": 1.5}]}
    client.test("POST", "/background_view", {"conversation_id": cid, "task_id": "b1", "view": view}, expect=200)
    got = client.get(f"/conversations/{cid}/background/b1", expect=200).body
    validate("BackgroundView", got)
    assert got == view
    client.get(f"/conversations/{cid}/background/other", expect=404)
    client.test("POST", "/background", {"conversation_id": cid, "tasks": []}, expect=200)
    client.get(f"/conversations/{cid}/background/b1", expect=404)
